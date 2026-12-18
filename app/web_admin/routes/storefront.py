"""Public Persian RTL AI-Accounts Web Storefront (`https://ai.ehalvp.com/` & `/store`)."""

from __future__ import annotations

import asyncio
import hmac
import re
import secrets
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.bot.handlers.admin.common import render_i18n_template
from app.bot.keyboards.common_kb import SupCB
from app.bot.keyboards.deposit_kb import build_admin_payment_review_kb
from app.bot.keyboards.shop_kb import build_admin_order_notify_kb
from app.config import Settings
from app.core.constants import (
    Currency,
    DEFAULT_LANGUAGE,
    DeliveryType,
    FiatMethodType,
    OrderStatus,
    PaymentCategory,
    SenderRole,
    SettingKey,
    TicketCategory,
)
from app.core.exceptions import ShopBotError, ValidationError
from app.core.logging import get_logger
from app.core.security import (
    create_access_token,
    create_telegram_link_token,
    escape_html,
    generate_csrf_token,
    sanitize_customer_fulfillment_note,
    sanitize_username,
    validate_manual_fulfillment_input,
    validate_receipt_image,
)
from app.locales.i18n import TranslationService
from app.services.dtos import (
    FiatDepositCreateDTO,
    OrderDTO,
    PaymentDTO,
    ProductDetailDTO,
    PurchaseRequestDTO,
    SupportTicketDetailDTO,
    UserDTO,
)
from app.services.interfaces import (
    PaymentServiceProtocol,
    ShopServiceProtocol,
    SupportServiceProtocol,
    UserServiceProtocol,
)
from app.services.lootpaglu_service import (
    LootPagluIntegrationService,
    detect_lootpaglu_product_spec,
)
from app.services.muse_service import (
    MuseIntegrationService,
    detect_muse_product_spec,
    extract_muse_boost_id,
    fetch_inbox_verification_code,
    parse_delivered_account_credential,
)
from app.web_admin.deps import (
    CUSTOMER_CSRF_COOKIE_NAME,
    CustomerPrincipal,
    attach_customer_auth_cookies,
    clear_customer_auth_cookies,
    get_app_settings,
    get_cms_service,
    get_current_customer,
    get_or_init_customer_csrf_sid,
    get_payment_service,
    get_shop_service,
    get_support_service,
    get_translation_service,
    get_user_service,
    is_request_https,
    issue_customer_csrf_token,
    require_customer_csrf,
    require_customer_preauth_csrf,
    templates,
    try_get_current_customer,
    try_resolve_optional_service,
)

logger = get_logger(__name__)
router = APIRouter(tags=["storefront"])

STOREFRONT_LANG = "fa"
STOREFRONT_HOSTS = frozenset({"ai.ehalvp.com", "www.ai.ehalvp.com"})
_PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩،,", "01234567890123456789  ")
_MD_LINK_RE = re.compile(r"\[([^\[\]]+)\]\((https?://[^\s<>()\"']+)\)")


def is_storefront_host(host_header: str | None) -> bool:
    """Return True when the incoming HTTP Host header targets the public AI storefront."""
    host = (host_header or "").split(":", 1)[0].strip().lower()
    return host in STOREFRONT_HOSTS


def _is_safe_http_url(url: str | None) -> bool:
    if not url:
        return False
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 500 or any(ch.isspace() for ch in cleaned):
        return False
    parsed = urlparse(cleaned)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _normalize_persian_number(raw: str | int | float | None) -> str:
    if raw is None:
        return ""
    return str(raw).translate(_PERSIAN_DIGITS).replace(" ", "").replace(",", "").strip()


def _parse_positive_irt(raw: Any) -> Decimal:
    cleaned = _normalize_persian_number(raw)
    if not cleaned:
        raise ValidationError("لطفاً مبلغ واریزی را به تومان وارد کنید")
    try:
        val = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValidationError("مبلغ وارد شده معتبر نیست") from exc
    if not val.is_finite() or val <= Decimal("0"):
        raise ValidationError("مبلغ باید عددی مثبت باشد")
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _parse_positive_int(raw: Any, *, field_label: str, min_val: int = 1, max_val: int = 1000) -> int:
    cleaned = _normalize_persian_number(raw)
    if not cleaned or not cleaned.isdigit():
        raise ValidationError(f"{field_label} معتبر نیست")
    val = int(cleaned)
    if val < min_val or val > max_val:
        raise ValidationError(f"{field_label} باید بین {min_val} تا {max_val} باشد")
    return val


def _issue_customer_session(
    settings: Settings,
    user: UserDTO,
) -> tuple[str, str, str]:
    sub = f"web:{user.id}"
    csrf_sid = hmac.new(
        settings.effective_csrf_secret.encode("utf-8"),
        f"{sub}:{secrets.token_hex(16)}".encode("utf-8"),
        "sha256",
    ).hexdigest()[:32]
    access_token = create_access_token(
        subject=sub,
        secret_key=settings.JWT_SECRET_KEY,
        expires_minutes=settings.JWT_EXPIRE_MINUTES,
        algorithm=settings.JWT_ALGORITHM,
        extra_claims={
            "role": "customer",
            "user_id": user.id,
            "email": user.email,
            "full_name": user.full_name,
            "csrf_sid": csrf_sid,
        },
    )
    csrf_token = generate_csrf_token(settings.effective_csrf_secret, csrf_sid)
    return access_token, csrf_sid, csrf_token


def _serialize_customer_order(order: OrderDTO) -> dict[str, Any]:
    dumped = order.model_dump(mode="json")
    dumped["fulfillment_note"] = sanitize_customer_fulfillment_note(order.fulfillment_note)
    return dumped


def _serialize_customer(user: UserDTO) -> dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name or user.first_name or "",
        "telegram_id": user.telegram_id,
        "username": user.username,
        "language_code": user.language_code,
        "balance_irt": str(user.balance_irt),
        "balance_usd": str(user.balance_usd),
        "telegram_linked": user.telegram_id is not None,
        "created_at": user.created_at.isoformat(),
    }


def _render_safe_manual_prompt(
    raw_prompt: str,
    *,
    guide_url: str,
    guide_label: str,
) -> tuple[str, str | None]:
    """Build sanitized HTML manual prompt plus optional validated guide button URL."""
    safe_cms_url = guide_url.strip() if _is_safe_http_url(guide_url) else ""
    inline_urls: list[str] = []
    parts: list[str] = []
    pos = 0
    for match in _MD_LINK_RE.finditer(raw_prompt):
        parts.append(escape_html(raw_prompt[pos : match.start()]))
        label_txt, url_txt = match.group(1), match.group(2)
        if _is_safe_http_url(url_txt):
            parts.append(
                f'<a href="{escape_html(url_txt)}" target="_blank" rel="noopener noreferrer" '
                f'class="underline text-sky-300 hover:text-sky-200">{escape_html(label_txt)}</a>'
            )
            inline_urls.append(url_txt)
        else:
            parts.append(escape_html(match.group(0)))
        pos = match.end()
    parts.append(escape_html(raw_prompt[pos:]))
    rendered = "".join(parts)

    effective_url = safe_cms_url or (inline_urls[0] if inline_urls else "")
    if "{guide_url}" in rendered:
        rendered = rendered.replace(
            "{guide_url}",
            escape_html(effective_url) if effective_url else "",
        )
    if "{guide}" in rendered:
        if effective_url:
            rendered = rendered.replace(
                "{guide}",
                f'<a href="{escape_html(effective_url)}" target="_blank" rel="noopener noreferrer" '
                f'class="underline text-sky-300 hover:text-sky-200">{escape_html(guide_label)}</a>',
            )
        else:
            rendered = rendered.replace("{guide}", "")
    return rendered.strip(), (effective_url or None)


async def _resolve_guide_url_and_maintenance(
    request: Request,
    settings: Settings,
) -> tuple[str, bool]:
    cms_svc = await try_resolve_optional_service(request, get_cms_service, settings=settings)
    guide_url = ""
    maintenance_mode = False
    if cms_svc is not None:
        try:
            raw_guide = await cms_svc.get_setting(SettingKey.GUIDE_URL.value, default="")
            if _is_safe_http_url(raw_guide):
                guide_url = str(raw_guide).strip()
        except Exception as exc:
            logger.debug("Storefront failed reading guide_url: %s", exc)
        try:
            raw_maint = await cms_svc.get_setting(SettingKey.MAINTENANCE_MODE.value, default="false")
            maintenance_mode = str(raw_maint).strip().lower() in {"1", "true", "yes", "on"}
        except Exception as exc:
            logger.debug("Storefront failed reading maintenance_mode: %s", exc)
    return guide_url, maintenance_mode


async def _resolve_bot_username(request: Request, settings: Settings) -> str:
    configured = (settings.TELEGRAM_BOT_USERNAME or "").strip().lstrip("@")
    if configured:
        return configured
    cached = getattr(request.app.state, "bot_username", None)
    if cached:
        return str(cached).lstrip("@")
    bot = getattr(request.app.state, "bot", None)
    if bot is not None:
        try:
            me = await bot.get_me()
            if getattr(me, "username", None):
                request.app.state.bot_username = me.username
                return str(me.username)
        except Exception as exc:
            logger.debug("Could not resolve bot username from Telegram get_me: %s", exc)
    return ""


async def _resolve_manual_prompt_for_product(
    detail: ProductDetailDTO,
    *,
    translation_service: TranslationService,
    guide_url: str,
    guide_label: str,
) -> tuple[bool, str, str | None]:
    muse_spec = detect_muse_product_spec(detail)
    if (muse_spec is not None and muse_spec.mode == "redeem") or detect_lootpaglu_product_spec(detail) is not None:
        return False, "", None

    raw_prompt = (
        detail.manual_prompts_json.get(STOREFRONT_LANG)
        or detail.manual_prompts_json.get(DEFAULT_LANGUAGE)
        or ""
    ).strip()
    if not raw_prompt and detail.manual_prompt_key:
        try:
            candidate = await translation_service.get_text(
                detail.manual_prompt_key,
                STOREFRONT_LANG,
                guide="",
                guide_url="",
            )
            if candidate and candidate != detail.manual_prompt_key:
                raw_prompt = candidate
        except Exception:
            raw_prompt = ""

    requires_input = detail.delivery_type == DeliveryType.MANUAL and bool(
        raw_prompt or (detail.manual_prompt_key and detail.manual_prompt_key.strip())
    )
    if not raw_prompt:
        return requires_input, "", (guide_url or None)
    rendered_html, effective_guide_url = _render_safe_manual_prompt(
        raw_prompt,
        guide_url=guide_url,
        guide_label=guide_label,
    )
    return requires_input, rendered_html, effective_guide_url


def _format_user_admin_label(user: UserDTO) -> str:
    parts: list[str] = []
    if user.full_name:
        parts.append(escape_html(user.full_name))
    elif user.first_name:
        parts.append(escape_html(user.first_name))
    if user.email:
        parts.append(f"<code>{escape_html(user.email)}</code>")
    if user.telegram_id:
        parts.append(f"TG:<code>{user.telegram_id}</code> ({sanitize_username(user.username)})")
    else:
        parts.append(f"Web#{user.id}")
    return " | ".join(parts)


async def _notify_admins_web_manual_order(
    request: Request,
    settings: Settings,
    *,
    order: OrderDTO,
    user: UserDTO,
) -> None:
    bot = getattr(request.app.state, "bot", None)
    if bot is None or not settings.admin_ids:
        return
    amount_str = f"{int(order.total_amount):,} IRT" if order.currency.value == "IRT" else f"${order.total_amount}"
    text = (
        f"🌐 <b>New Web Order Pending Fulfillment</b>\n\n"
        f"🧾 Order: <code>{escape_html(order.order_number)}</code>\n"
        f"👤 Customer: {_format_user_admin_label(user)}\n"
        f"📦 Product ID: <code>{order.product_id}</code> × <b>{order.quantity}</b>\n"
        f"💰 Total: <b>{escape_html(amount_str)}</b>\n"
        f"📝 Customer Input:\n<pre>{escape_html(order.fulfillment_input or '-')}</pre>"
    )
    kb = build_admin_order_notify_kb(order.id)
    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(chat_id=admin_id, text=text, reply_markup=kb, parse_mode="HTML")
        except Exception as exc:
            logger.warning("Failed to notify admin %s for web order %s: %s", admin_id, order.id, exc)


async def _notify_admins_web_card_deposit(
    request: Request,
    settings: Settings,
    *,
    user: UserDTO,
    payment: PaymentDTO,
    method_title: str,
    receipt_disk_path: Path | None,
) -> None:
    bot = getattr(request.app.state, "bot", None)
    if bot is None or not settings.admin_ids:
        return

    amount_display = f"{int(payment.amount_irt):,} IRT (~${payment.amount_usd.normalize()})"
    track_line = (
        f"\n🆔 <b>Tracking:</b> <code>{escape_html(payment.authority_track_id)}</code>"
        if payment.authority_track_id
        else ""
    )
    note_line = f"\n📝 <b>Note:</b> {escape_html(payment.receipt_note)}" if payment.receipt_note else ""
    admin_text = (
        f"🌐 <b>New Web Card-to-Card Deposit #{payment.id}</b>\n\n"
        f"👤 <b>Customer:</b> {_format_user_admin_label(user)}\n"
        f"💳 <b>Card Method:</b> {escape_html(method_title)}\n"
        f"💰 <b>Amount:</b> <b>{escape_html(amount_display)}</b>"
        f"{track_line}{note_line}"
    )
    kb = build_admin_payment_review_kb(payment.id)
    for admin_id in settings.admin_ids:
        try:
            if receipt_disk_path is not None and receipt_disk_path.is_file():
                from aiogram.types import FSInputFile

                await bot.send_photo(
                    chat_id=admin_id,
                    photo=FSInputFile(receipt_disk_path),
                    caption=admin_text,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            else:
                await bot.send_message(chat_id=admin_id, text=admin_text, reply_markup=kb, parse_mode="HTML")
        except Exception as exc:
            logger.warning("Failed to notify admin %s for web payment %s: %s", admin_id, payment.id, exc)


async def _notify_admins_web_ticket(
    request: Request,
    settings: Settings,
    *,
    user: UserDTO,
    ticket: SupportTicketDetailDTO,
    message_text: str,
    is_new: bool,
) -> None:
    bot = getattr(request.app.state, "bot", None)
    if bot is None or not settings.admin_ids:
        return
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    heading = "🌐 <b>New Web Support Ticket</b>" if is_new else "🌐 <b>New Web Support Reply</b>"
    caption = (
        f"{heading}\n\n"
        f"🎫 Ticket: <code>{escape_html(ticket.ticket_number)}</code>\n"
        f"📂 Category: <b>{escape_html(ticket.category.value)}</b>\n"
        f"👤 Customer: {_format_user_admin_label(user)}\n\n"
        f"📝 Message:\n{escape_html(message_text)}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💬 Reply", callback_data=SupCB(action="reply", id=ticket.id).pack()),
                InlineKeyboardButton(text="🔒 Close", callback_data=SupCB(action="close", id=ticket.id).pack()),
            ],
            [
                InlineKeyboardButton(text="👁 View Thread", callback_data=SupCB(action="view", id=ticket.id).pack()),
            ],
        ]
    )
    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(chat_id=admin_id, text=caption, reply_markup=kb, parse_mode="HTML")
        except Exception as exc:
            logger.warning("Failed to notify admin %s for web ticket %s: %s", admin_id, ticket.id, exc)


async def _save_web_receipt_upload(
    upload: UploadFile,
    upload_dir: str,
    max_bytes: int,
) -> tuple[str, Path]:
    """Validate uploaded card-to-card receipt via magic bytes and save inside UPLOAD_DIR/receipts/."""
    raw = await upload.read()
    mime = validate_receipt_image(
        raw,
        filename=upload.filename,
        content_type=upload.content_type,
        max_bytes=max_bytes,
    )
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[mime]
    base_dir = Path(upload_dir).resolve()
    receipts_dir = base_dir / "receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    safe_name = f"receipt_{uuid.uuid4().hex}.{ext}"
    dest = (receipts_dir / safe_name).resolve()
    if not dest.is_relative_to(base_dir):
        raise ValidationError("Invalid receipt upload path")
    await asyncio.to_thread(dest.write_bytes, raw)
    return f"receipts/{safe_name}", dest


async def _serialize_catalog_payload(
    request: Request,
    *,
    settings: Settings,
    shop_service: ShopServiceProtocol,
    payment_service: PaymentServiceProtocol,
    translation_service: TranslationService,
) -> dict[str, Any]:
    categories = await shop_service.list_categories(active_only=True)
    products = await shop_service.list_products(active_only=True)
    exchange_rate = await payment_service.get_exchange_rate()
    fiat_methods = await payment_service.list_fiat_methods(active_only=True)
    card_methods = [m for m in fiat_methods if m.method_type == FiatMethodType.CARD_TO_CARD]

    guide_url, maintenance_mode = await _resolve_guide_url_and_maintenance(request, settings)
    guide_label = await translation_service.get_text("shop.guide_link_label", STOREFRONT_LANG)
    if not guide_label or guide_label == "shop.guide_link_label":
        guide_label = "📖 راهنمای ساخت ایمیل / دریافت اطلاعات"

    serialized_categories: list[dict[str, Any]] = []
    for cat in categories:
        serialized_categories.append(
            {
                "id": cat.id,
                "slug": cat.slug,
                "name": cat.names_json.get(STOREFRONT_LANG) or cat.names_json.get(DEFAULT_LANGUAGE) or cat.slug,
                "description": cat.descriptions_json.get(STOREFRONT_LANG)
                or cat.descriptions_json.get(DEFAULT_LANGUAGE)
                or "",
                "color_emoji": cat.color_emoji,
                "color_hex": cat.color_hex,
                "sort_order": cat.sort_order,
            }
        )

    rate = exchange_rate.usd_to_toman_rate
    serialized_products: list[dict[str, Any]] = []
    for prod in products:
        detail = await shop_service.get_product_detail(prod.id)
        if detail.price_irt is None or (
            Decimal(detail.price_irt) <= Decimal("0") and Decimal(detail.price_usd) > Decimal("0")
        ):
            continue
        price_irt = detail.price_irt
        tiers_out: list[dict[str, Any]] = []
        for t in sorted(detail.bulk_tiers, key=lambda x: x.min_qty):
            t_irt = (
                t.unit_price_irt
                if t.unit_price_irt is not None
                else (t.unit_price_usd * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
            tiers_out.append(
                {
                    "min_qty": t.min_qty,
                    "unit_price_irt": str(t_irt),
                    "unit_price_usd": str(t.unit_price_usd),
                }
            )
        requires_input, manual_prompt_html, effective_guide = await _resolve_manual_prompt_for_product(
            detail,
            translation_service=translation_service,
            guide_url=guide_url,
            guide_label=guide_label,
        )
        serialized_products.append(
            {
                "id": detail.id,
                "category_id": detail.category_id,
                "slug": detail.slug,
                "title": detail.titles_json.get(STOREFRONT_LANG)
                or detail.titles_json.get(DEFAULT_LANGUAGE)
                or detail.slug,
                "description": detail.descriptions_json.get(STOREFRONT_LANG)
                or detail.descriptions_json.get(DEFAULT_LANGUAGE)
                or "",
                "rules": detail.rules_json.get(STOREFRONT_LANG)
                or detail.rules_json.get(DEFAULT_LANGUAGE)
                or "",
                "delivery_type": detail.delivery_type.value,
                "requires_input": requires_input,
                "manual_prompt_html": manual_prompt_html,
                "guide_url": effective_guide,
                "guide_label": guide_label,
                "price_irt": str(price_irt),
                "price_usd": str(detail.price_usd),
                "color_emoji": detail.color_emoji,
                "color_hex": detail.color_hex,
                "is_pinned": detail.is_pinned,
                "available_stock": detail.available_stock,
                "manual_stock_count": detail.manual_stock_count,
                "sold_count": detail.sold_count,
                "bulk_tiers": tiers_out,
            }
        )

    return {
        "maintenance_mode": maintenance_mode,
        "usd_to_toman_rate": str(rate),
        "categories": serialized_categories,
        "products": serialized_products,
        "card_methods": [
            {
                "id": m.id,
                "title": m.title,
                "bank_name": m.bank_name,
                "card_number": m.card_number,
                "cardholder_name": m.cardholder_name,
                "min_deposit_irt": str(m.min_deposit_irt),
                "instructions": m.instructions,
            }
            for m in card_methods
        ],
    }


async def render_storefront_page(
    request: Request,
    settings: Settings | None = None,
) -> Response:
    """Render the 100% Persian RTL Storefront SPA HTML page."""
    resolved_settings = settings or get_app_settings(request)
    customer = await try_get_current_customer(request, resolved_settings)
    csrf_sid = get_or_init_customer_csrf_sid(request, customer)
    csrf_token = generate_csrf_token(resolved_settings.effective_csrf_secret, csrf_sid)
    bot_username = await _resolve_bot_username(request, resolved_settings)

    response = templates.TemplateResponse(
        request=request,
        name="storefront.html",
        context={
            "request": request,
            "app_name": "فروشگاه اکانت هوش مصنوعی",
            "csrf_token": csrf_token,
            "bot_username": bot_username,
        },
    )
    if getattr(request.state, "customer_csrf_sid_is_new", False) or CUSTOMER_CSRF_COOKIE_NAME not in request.cookies:
        response.set_cookie(
            key=CUSTOMER_CSRF_COOKIE_NAME,
            value=csrf_sid,
            max_age=resolved_settings.JWT_EXPIRE_MINUTES * 60,
            httponly=True,
            samesite="lax",
            secure=is_request_https(request),
            path="/",
        )
    return response


@router.get("/store", include_in_schema=False)
@router.get("/store/", include_in_schema=False)
async def storefront_page(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> Response:
    """Serve the Persian RTL web storefront directly."""
    return await render_storefront_page(request, settings)


@router.get("/store/api/csrf")
async def storefront_csrf(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """Issue/refresh storefront CSRF token cookie."""
    customer = await try_get_current_customer(request, settings)
    csrf_sid = get_or_init_customer_csrf_sid(request, customer)
    csrf_token = generate_csrf_token(settings.effective_csrf_secret, csrf_sid)
    resp = JSONResponse({"ok": True, "csrf_token": csrf_token})
    if getattr(request.state, "customer_csrf_sid_is_new", False) or CUSTOMER_CSRF_COOKIE_NAME not in request.cookies:
        resp.set_cookie(
            key=CUSTOMER_CSRF_COOKIE_NAME,
            value=csrf_sid,
            max_age=settings.JWT_EXPIRE_MINUTES * 60,
            httponly=True,
            samesite="lax",
            secure=is_request_https(request),
            path="/",
        )
    return resp


@router.get("/store/api/bootstrap")
async def storefront_bootstrap_api(
    request: Request,
    settings: Settings = Depends(get_app_settings),
    shop_service: ShopServiceProtocol = Depends(get_shop_service),
    payment_service: PaymentServiceProtocol = Depends(get_payment_service),
    translation_service: TranslationService = Depends(get_translation_service),
) -> JSONResponse:
    """Public storefront catalog, Toman prices, bulk discount tiers, and card-to-card deposit info."""
    customer = await try_get_current_customer(request, settings)
    csrf_sid = get_or_init_customer_csrf_sid(request, customer)
    csrf_token = generate_csrf_token(settings.effective_csrf_secret, csrf_sid)
    catalog_data = await _serialize_catalog_payload(
        request,
        settings=settings,
        shop_service=shop_service,
        payment_service=payment_service,
        translation_service=translation_service,
    )
    bot_username = await _resolve_bot_username(request, settings)

    resp = JSONResponse(
        {
            "ok": True,
            "csrf_token": csrf_token,
            "bot_username": bot_username,
            "user": _serialize_customer(customer.user) if customer and customer.user else None,
            **catalog_data,
        }
    )
    if getattr(request.state, "customer_csrf_sid_is_new", False) or CUSTOMER_CSRF_COOKIE_NAME not in request.cookies:
        resp.set_cookie(
            key=CUSTOMER_CSRF_COOKIE_NAME,
            value=csrf_sid,
            max_age=settings.JWT_EXPIRE_MINUTES * 60,
            httponly=True,
            samesite="lax",
            secure=is_request_https(request),
            path="/",
        )
    return resp


@router.post("/store/api/auth/register")
async def storefront_register_api(
    request: Request,
    _csrf: None = Depends(require_customer_preauth_csrf),
    settings: Settings = Depends(get_app_settings),
    user_service: UserServiceProtocol = Depends(get_user_service),
) -> JSONResponse:
    """Register a standalone email + password web storefront customer."""
    payload = await request.json()
    email = str(payload.get("email") or "").strip()
    password = str(payload.get("password") or "")
    full_name = str(payload.get("full_name") or "").strip() or None

    user = await user_service.register_web_user(
        email=email,
        password=password,
        full_name=full_name,
        language_code=STOREFRONT_LANG,
    )
    access_token, csrf_sid, csrf_token = _issue_customer_session(settings, user)
    resp = JSONResponse(
        {
            "ok": True,
            "csrf_token": csrf_token,
            "user": _serialize_customer(user),
        }
    )
    attach_customer_auth_cookies(
        resp,
        request,
        access_token=access_token,
        csrf_sid=csrf_sid,
        expires_minutes=settings.JWT_EXPIRE_MINUTES,
    )
    return resp


@router.post("/store/api/auth/login")
async def storefront_login_api(
    request: Request,
    _csrf: None = Depends(require_customer_preauth_csrf),
    settings: Settings = Depends(get_app_settings),
    user_service: UserServiceProtocol = Depends(get_user_service),
) -> JSONResponse:
    """Authenticate an existing email + password web storefront customer."""
    payload = await request.json()
    email = str(payload.get("email") or "").strip()
    password = str(payload.get("password") or "")

    user = await user_service.authenticate_web_user(email=email, password=password)
    access_token, csrf_sid, csrf_token = _issue_customer_session(settings, user)
    resp = JSONResponse(
        {
            "ok": True,
            "csrf_token": csrf_token,
            "user": _serialize_customer(user),
        }
    )
    attach_customer_auth_cookies(
        resp,
        request,
        access_token=access_token,
        csrf_sid=csrf_sid,
        expires_minutes=settings.JWT_EXPIRE_MINUTES,
    )
    return resp


@router.post("/store/api/auth/logout")
async def storefront_logout_api(
    request: Request,
    _csrf: None = Depends(require_customer_preauth_csrf),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """Log out of customer storefront session and issue fresh guest CSRF cookie."""
    fresh_sid = secrets.token_hex(16)
    csrf_token = generate_csrf_token(settings.effective_csrf_secret, fresh_sid)
    resp = JSONResponse({"ok": True, "csrf_token": csrf_token})
    clear_customer_auth_cookies(resp)
    resp.set_cookie(
        key=CUSTOMER_CSRF_COOKIE_NAME,
        value=fresh_sid,
        max_age=settings.JWT_EXPIRE_MINUTES * 60,
        httponly=True,
        samesite="lax",
        secure=is_request_https(request),
        path="/",
    )
    return resp


@router.post("/store/api/telegram-link")
async def storefront_telegram_link_api(
    request: Request,
    customer: CustomerPrincipal = Depends(require_customer_csrf),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """Generate a single-use Telegram deep link to link/merge this web account with @bot."""
    bot_username = await _resolve_bot_username(request, settings)
    if not bot_username:
        raise ValidationError("نام کاربری ربات تلگرام پیکربندی نشده است")
    token = create_telegram_link_token(customer.user_id, settings.effective_csrf_secret, ttl_seconds=600)
    return JSONResponse(
        {
            "ok": True,
            "url": f"https://t.me/{bot_username}?start=link_{token}",
            "expires_in": 600,
        }
    )


@router.get("/store/api/me")
async def storefront_me_api(
    customer: CustomerPrincipal = Depends(get_current_customer),
    user_service: UserServiceProtocol = Depends(get_user_service),
    shop_service: ShopServiceProtocol = Depends(get_shop_service),
    payment_service: PaymentServiceProtocol = Depends(get_payment_service),
    support_service: SupportServiceProtocol = Depends(get_support_service),
) -> JSONResponse:
    """Return authenticated customer's live wallet balance, ledger, orders, card deposits, and tickets."""
    user = await user_service.get_by_id(customer.user_id)
    orders_summary = await shop_service.list_user_orders(user.id, limit=50)
    orders_out: list[dict[str, Any]] = []
    for o in orders_summary:
        detail = o
        if o.status == OrderStatus.PENDING_FULFILLMENT and extract_muse_boost_id(o.fulfillment_note):
            try:
                active_muse = MuseIntegrationService(
                    session_factory=getattr(shop_service, "_session_factory", None),
                )
                detail = await active_muse.sync_boost_order_status(o, shop_service)
            except Exception:
                detail = o
        if detail.status == OrderStatus.COMPLETED:
            try:
                detail = await shop_service.get_order_detail(detail.id, decrypt_items=True)
            except Exception as exc:
                logger.warning("Could not decrypt items for order %s: %s", detail.id, exc)
        orders_out.append(_serialize_customer_order(detail))

    payments = await payment_service.list_payments(user_id=user.id, limit=50)
    ledger = await user_service.get_wallet_history(user.id, limit=30)

    tickets_summary = await support_service.list_user_tickets(user.id, limit=30)
    tickets_out: list[dict[str, Any]] = []
    for t in tickets_summary:
        try:
            td = await support_service.get_ticket_detail(t.id)
            tickets_out.append(td.model_dump(mode="json"))
        except Exception:
            tickets_out.append(t.model_dump(mode="json"))

    return JSONResponse(
        {
            "ok": True,
            "user": _serialize_customer(user),
            "orders": orders_out,
            "payments": [p.model_dump(mode="json") for p in payments],
            "wallet_ledger": [entry.model_dump(mode="json") for entry in ledger],
            "tickets": tickets_out,
        }
    )


@router.post("/store/api/purchase")
async def storefront_purchase_api(
    request: Request,
    customer: CustomerPrincipal = Depends(require_customer_csrf),
    settings: Settings = Depends(get_app_settings),
    shop_service: ShopServiceProtocol = Depends(get_shop_service),
    user_service: UserServiceProtocol = Depends(get_user_service),
) -> JSONResponse:
    """Execute atomic IRT purchase from customer wallet and notify admins if manual fulfillment."""
    _guide_url, maintenance_mode = await _resolve_guide_url_and_maintenance(request, settings)
    if maintenance_mode:
        raise ValidationError("فروشگاه موقتاً در حال بروزرسانی است. لطفاً کمی بعد تلاش کنید.")

    payload = await request.json()
    product_id = _parse_positive_int(payload.get("product_id"), field_label="شناسه محصول", min_val=1, max_val=1_000_000)
    quantity = _parse_positive_int(payload.get("quantity", 1), field_label="تعداد", min_val=1, max_val=1000)
    fulfillment_input = str(payload.get("fulfillment_input") or "").strip() or None

    detail = await shop_service.get_product_detail(product_id)
    lp_spec = detect_lootpaglu_product_spec(detail)
    if lp_spec is not None:
        user = await user_service.get_by_id(customer.user_id)
        active_lp = LootPagluIntegrationService(
            session_factory=getattr(request.app.state, "session_factory", None)
            or getattr(shop_service, "_session_factory", None),
            settings=settings,
        )
        outcome = await active_lp.fulfill_order(
            shop_service=shop_service,
            user=user,
            product=detail,
            spec=lp_spec,
            quantity=quantity,
            currency=Currency.IRT,
            lang=STOREFRONT_LANG,
            bot=getattr(request.app.state, "bot", None),
            settings=settings,
        )
        refreshed_user = await user_service.get_by_id(customer.user_id)
        return JSONResponse(
            {
                "ok": True,
                "order": _serialize_customer_order(outcome.order),
                "delivered_items": outcome.delivered_items,
                "new_balance": str(outcome.new_balance),
                "user": _serialize_customer(refreshed_user),
            }
        )

    muse_spec = detect_muse_product_spec(detail)
    if muse_spec is not None:
        user = await user_service.get_by_id(customer.user_id)
        active_muse = MuseIntegrationService(
            session_factory=getattr(request.app.state, "session_factory", None)
            or getattr(shop_service, "_session_factory", None),
            settings=settings,
        )
        outcome = await active_muse.fulfill_order(
            shop_service=shop_service,
            user=user,
            product=detail,
            spec=muse_spec,
            quantity=quantity,
            currency=Currency.IRT,
            lang=STOREFRONT_LANG,
            invite_code=fulfillment_input,
            bot=getattr(request.app.state, "bot", None),
            settings=settings,
        )
        refreshed_user = await user_service.get_by_id(customer.user_id)
        return JSONResponse(
            {
                "ok": True,
                "order": _serialize_customer_order(outcome.order),
                "delivered_items": outcome.delivered_items,
                "new_balance": str(outcome.new_balance),
                "user": _serialize_customer(refreshed_user),
            }
        )

    has_manual_prompt = detail.delivery_type == DeliveryType.MANUAL and bool(
        (detail.manual_prompt_key and detail.manual_prompt_key.strip())
        or (detail.manual_prompts_json and any(str(v).strip() for v in detail.manual_prompts_json.values()))
    )
    if has_manual_prompt:
        is_valid, _err_html, err_plain = validate_manual_fulfillment_input(
            fulfillment_input or "",
            manual_prompts_json=detail.manual_prompts_json,
            manual_prompt_key=detail.manual_prompt_key,
            rules_json=detail.rules_json,
            lang=STOREFRONT_LANG,
        )
        if not is_valid:
            raise ValidationError(err_plain or "لطفاً اطلاعات مورد نیاز برای فعال‌سازی محصول را به فرمت صحیح وارد کنید.")

    result = await shop_service.purchase_product(
        PurchaseRequestDTO(
            user_id=customer.user_id,
            product_id=product_id,
            quantity=quantity,
            currency=Currency.IRT,
            fulfillment_input=fulfillment_input,
        )
    )
    user = await user_service.get_by_id(customer.user_id)

    if result.order.status == OrderStatus.PENDING_FULFILLMENT:
        await _notify_admins_web_manual_order(request, settings, order=result.order, user=user)

    return JSONResponse(
        {
            "ok": True,
            "order": result.order.model_dump(mode="json"),
            "delivered_items": result.delivered_items,
            "new_balance": str(result.new_balance),
            "user": _serialize_customer(user),
        }
    )


@router.post("/store/api/orders/{order_id}/input")
async def storefront_order_input_api(
    request: Request,
    order_id: int,
    customer: CustomerPrincipal = Depends(require_customer_csrf),
    settings: Settings = Depends(get_app_settings),
    shop_service: ShopServiceProtocol = Depends(get_shop_service),
    user_service: UserServiceProtocol = Depends(get_user_service),
) -> JSONResponse:
    """Submit missing manual fulfillment input for a pending_input order."""
    payload = await request.json()
    fulfillment_input = str(payload.get("fulfillment_input") or "").strip()
    existing_order = await shop_service.get_order_detail(order_id, decrypt_items=False)
    if existing_order.user_id == customer.user_id:
        existing_product = await shop_service.get_product_detail(existing_order.product_id)
        is_valid, _err_html, err_plain = validate_manual_fulfillment_input(
            fulfillment_input,
            manual_prompts_json=existing_product.manual_prompts_json,
            manual_prompt_key=existing_product.manual_prompt_key,
            rules_json=existing_product.rules_json,
            lang=STOREFRONT_LANG,
        )
        if not is_valid:
            raise ValidationError(err_plain or "لطفاً اطلاعات فعال‌سازی را به فرمت صحیح وارد کنید")
    elif not fulfillment_input:
        raise ValidationError("لطفاً اطلاعات فعال‌سازی را وارد کنید")

    order = await shop_service.submit_manual_fulfillment_input(
        order_id,
        customer.user_id,
        fulfillment_input,
    )
    user = await user_service.get_by_id(customer.user_id)
    await _notify_admins_web_manual_order(request, settings, order=order, user=user)
    return JSONResponse({"ok": True, "order": order.model_dump(mode="json")})


@router.post("/store/api/orders/{order_id}/code")
async def storefront_order_fetch_code_api(
    request: Request,
    order_id: int,
    customer: CustomerPrincipal = Depends(require_customer_csrf),
    shop_service: ShopServiceProtocol = Depends(get_shop_service),
) -> JSONResponse:
    """Fetch verification code directly from a delivered Muse account's inbox link."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    item_index = int(payload.get("item_index", 0) or 0)
    if item_index < 0 or item_index >= 50:
        raise ValidationError("شناسه اکانت معتبر نیست")

    order = await shop_service.get_order_detail(order_id, decrypt_items=True)
    if order.user_id != customer.user_id:
        raise ValidationError("دسترسی به این سفارش مجاز نیست")

    delivered = [item.decrypted_payload for item in order.items if item.decrypted_payload]
    if item_index >= len(delivered):
        raise ValidationError("اطلاعات این اکانت یافت نشد")

    parsed = parse_delivered_account_credential(delivered[item_index])
    if not parsed.inbox_url:
        raise ValidationError("این اکانت لینک دریافت کد آنلاین ندارد")

    res = await fetch_inbox_verification_code(
        parsed.inbox_url,
        email=parsed.email,
        attempts=2,
        retry_delay=1.5,
    )
    return JSONResponse(
        {
            "ok": True,
            "found": res.found,
            "code": res.code,
            "raw_preview": res.raw_preview,
            "email": parsed.email,
            "inbox_url": parsed.inbox_url,
        }
    )


@router.post("/store/api/deposits/card")
async def storefront_card_deposit_api(
    request: Request,
    customer: CustomerPrincipal = Depends(require_customer_csrf),
    settings: Settings = Depends(get_app_settings),
    payment_service: PaymentServiceProtocol = Depends(get_payment_service),
    user_service: UserServiceProtocol = Depends(get_user_service),
) -> JSONResponse:
    """Submit a Persian Card-to-Card deposit request with receipt image and/or tracking code."""
    form = await request.form()
    fiat_method_id = _parse_positive_int(
        form.get("fiat_method_id"),
        field_label="کارت بانکی",
        min_val=1,
        max_val=1_000_000,
    )
    amount_irt = _parse_positive_irt(form.get("amount_irt"))
    tracking_code = str(form.get("tracking_code") or "").strip() or None
    receipt_note = str(form.get("receipt_note") or "").strip() or None

    methods = await payment_service.list_fiat_methods(active_only=True)
    selected_method = next(
        (m for m in methods if m.id == fiat_method_id and m.method_type == FiatMethodType.CARD_TO_CARD),
        None,
    )
    if selected_method is None:
        raise ValidationError("روش کارت‌به‌کارت انتخاب‌شده معتبر یا فعال نیست")

    receipt_local_path: str | None = None
    receipt_disk_path: Path | None = None
    upload = form.get("receipt")
    if isinstance(upload, (StarletteUploadFile, UploadFile)) and upload.filename:
        receipt_local_path, receipt_disk_path = await _save_web_receipt_upload(
            upload,
            settings.UPLOAD_DIR,
            settings.MAX_UPLOAD_SIZE_BYTES,
        )

    if receipt_local_path is None and tracking_code is None:
        raise ValidationError("لطفاً تصویر فیش واریزی یا کد پیگیری تراکنش را وارد کنید")

    try:
        payment = await payment_service.create_fiat_deposit(
            FiatDepositCreateDTO(
                user_id=customer.user_id,
                fiat_method_id=selected_method.id,
                amount_irt=amount_irt,
                payment_category=PaymentCategory.FIAT_CARD,
                authority_track_id=tracking_code,
                receipt_local_path=receipt_local_path,
                receipt_note=receipt_note,
            )
        )
    except ShopBotError:
        if receipt_disk_path is not None and receipt_disk_path.is_file():
            try:
                receipt_disk_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    user = await user_service.get_by_id(customer.user_id)
    await _notify_admins_web_card_deposit(
        request,
        settings,
        user=user,
        payment=payment,
        method_title=selected_method.title,
        receipt_disk_path=receipt_disk_path,
    )

    return JSONResponse({"ok": True, "payment": payment.model_dump(mode="json")})


@router.post("/store/api/tickets")
async def storefront_create_ticket_api(
    request: Request,
    customer: CustomerPrincipal = Depends(require_customer_csrf),
    settings: Settings = Depends(get_app_settings),
    support_service: SupportServiceProtocol = Depends(get_support_service),
    user_service: UserServiceProtocol = Depends(get_user_service),
) -> JSONResponse:
    """Create a 2-way customer support ticket from the storefront."""
    payload = await request.json()
    raw_cat = str(payload.get("category") or TicketCategory.OTHER_ISSUE.value).strip().lower()
    if raw_cat not in {c.value for c in TicketCategory}:
        raw_cat = TicketCategory.OTHER_ISSUE.value
    subject = str(payload.get("subject") or "").strip() or None
    message_text = str(payload.get("message_text") or "").strip()
    if not message_text:
        raise ValidationError("متن پیام پشتیبانی نمی‌تواند خالی باشد")

    ticket = await support_service.create_ticket(
        customer.user_id,
        TicketCategory(raw_cat),
        subject=subject,
        message_text=message_text,
    )
    user = await user_service.get_by_id(customer.user_id)
    await _notify_admins_web_ticket(
        request,
        settings,
        user=user,
        ticket=ticket,
        message_text=message_text,
        is_new=True,
    )
    return JSONResponse({"ok": True, "ticket": ticket.model_dump(mode="json")})


@router.post("/store/api/tickets/{ticket_id}/reply")
async def storefront_reply_ticket_api(
    request: Request,
    ticket_id: int,
    customer: CustomerPrincipal = Depends(require_customer_csrf),
    settings: Settings = Depends(get_app_settings),
    support_service: SupportServiceProtocol = Depends(get_support_service),
    user_service: UserServiceProtocol = Depends(get_user_service),
) -> JSONResponse:
    """Append a customer reply to an owned open/answered support ticket."""
    payload = await request.json()
    message_text = str(payload.get("message_text") or "").strip()
    if not message_text:
        raise ValidationError("متن پاسخ نمی‌تواند خالی باشد")

    detail = await support_service.get_ticket_detail(ticket_id)
    if detail.user_id != customer.user_id:
        raise ValidationError("دسترسی به این تیکت مجاز نیست")

    user = await user_service.get_by_id(customer.user_id)
    msg = await support_service.add_message(
        ticket_id,
        SenderRole.USER,
        user.telegram_id,
        message_text=message_text,
    )
    updated_detail = await support_service.get_ticket_detail(ticket_id)
    await _notify_admins_web_ticket(
        request,
        settings,
        user=user,
        ticket=updated_detail,
        message_text=message_text,
        is_new=False,
    )
    return JSONResponse(
        {
            "ok": True,
            "message": msg.model_dump(mode="json"),
            "ticket": updated_detail.model_dump(mode="json"),
        }
    )
