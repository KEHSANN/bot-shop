"""Aiogram 3.x inline SPA handlers for Shop categories, products, bulk pricing, purchase, and order history."""

from __future__ import annotations

from decimal import Decimal
import asyncio
import math
import re
import time
from urllib.parse import urlparse

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from app.bot.keyboards.common_kb import (
    CatCB,
    MenuCB,
    OrderCB,
    ProdCB,
    QtyCB,
    build_back_kb,
    build_cancel_kb,
)
from app.bot.keyboards.shop_kb import (
    build_admin_order_notify_kb,
    build_categories_kb,
    build_code_check_kb,
    build_inbox_code_rows,
    build_order_detail_kb,
    build_order_history_kb,
    build_post_purchase_kb,
    build_product_detail_kb,
    build_products_kb,
    format_currency_amount,
    format_irt,
    format_usd,
)
from app.bot.states import ShopStates
from app.config import Settings, get_settings
from app.core.constants import Currency, DEFAULT_LANGUAGE, DeliveryType, OrderStatus, SettingKey
from app.core.exceptions import (
    InsufficientBalanceError,
    InsufficientStockError,
    InvalidStateTransitionError,
    NotFoundError,
    UserBlockedError,
    ValidationError,
)
from app.core.logging import get_logger
from app.core.security import (
    escape_html,
    sanitize_customer_fulfillment_note,
    sanitize_username,
    validate_manual_fulfillment_input,
)
from app.database.models import AppSetting
from app.locales.i18n import TranslationService
from app.services.dtos import OrderDTO, ProductDetailDTO, PurchaseRequestDTO, UserDTO
from app.services.interfaces import CMSServiceProtocol, ShopServiceProtocol
from app.services.lootpaglu_service import (
    LootPagluIntegrationService,
    detect_lootpaglu_product_spec,
    format_chatgpt_2fa_delivery_guide_html,
    is_full_warranty_chatgpt_product,
)
from app.services.muse_service import (
    CODE_WATCH_COOLDOWN_SECONDS,
    CODE_WATCH_DURATION_SECONDS,
    CODE_WATCH_MAX_CONCURRENT,
    CODE_WATCH_MAX_STEPS,
    CODE_WATCH_POLL_INTERVAL_SECONDS,
    MuseIntegrationService,
    _ACTIVE_CODE_WATCHERS,
    _ACTIVE_USER_WATCHERS,
    _CODE_WATCH_USER_COOLDOWNS,
    detect_muse_product_spec,
    extract_muse_boost_id,
    fetch_inbox_verification_code,
    format_delivered_accounts_html,
    has_2fa_secret_credentials,
    parse_delivered_account_credential,
    validate_muse_invite_code,
)

logger = get_logger(__name__)

router = Router(name="shop")


async def _safe_edit_or_send(
    callback: CallbackQuery,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Edit the existing message in place (SPA style), falling back cleanly if uneditable."""
    msg = callback.message
    if msg is None:
        return
    try:
        if getattr(msg, "photo", None) or getattr(msg, "document", None) or getattr(msg, "video", None):
            await msg.edit_caption(
                caption=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
        else:
            await msg.edit_text(
                text=text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
            )
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        await msg.answer(text=text, reply_markup=reply_markup, parse_mode=ParseMode.HTML)


_MD_LINK_RE = re.compile(r"\[([^\[\]]+)\]\((https?://[^\s<>()\"']+)\)")


def _is_safe_http_url(url: str | None) -> bool:
    if not url:
        return False
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 500 or any(ch.isspace() for ch in cleaned):
        return False
    parsed = urlparse(cleaned)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


async def _resolve_guide_url(
    *,
    cms_service: CMSServiceProtocol | None,
    shop_service: ShopServiceProtocol,
) -> str:
    if cms_service is not None:
        try:
            raw = (await cms_service.get_setting(SettingKey.GUIDE_URL.value, default="")) or ""
            cleaned = raw.strip()
            return cleaned if _is_safe_http_url(cleaned) else ""
        except Exception as exc:
            logger.warning("Failed reading guide_url from cms_service: %s", exc)
    session_factory = getattr(shop_service, "_session_factory", None)
    if session_factory is not None:
        try:
            async with session_factory() as session:
                raw = (
                    await session.execute(
                        select(AppSetting.value).where(AppSetting.key == SettingKey.GUIDE_URL.value)
                    )
                ).scalar_one_or_none()
            cleaned = (raw or "").strip()
            return cleaned if _is_safe_http_url(cleaned) else ""
        except Exception as exc:
            logger.warning("Failed reading guide_url from DB: %s", exc)
    return ""


def _render_manual_prompt_html(
    raw_prompt: str,
    *,
    guide_url: str,
    guide_label: str,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Escape untrusted prompt text while rendering safe http(s) links and {guide} placeholders."""
    safe_cms_url = guide_url.strip() if _is_safe_http_url(guide_url) else ""
    inline_urls: list[str] = []

    parts: list[str] = []
    pos = 0
    for match in _MD_LINK_RE.finditer(raw_prompt):
        parts.append(escape_html(raw_prompt[pos : match.start()]))
        label_txt, url_txt = match.group(1), match.group(2)
        if _is_safe_http_url(url_txt):
            parts.append(f'<a href="{escape_html(url_txt)}">{escape_html(label_txt)}</a>')
            inline_urls.append(url_txt)
        else:
            parts.append(escape_html(match.group(0)))
        pos = match.end()
    parts.append(escape_html(raw_prompt[pos:]))
    rendered = "".join(parts)

    effective_url = safe_cms_url or (inline_urls[0] if inline_urls else "")
    has_guide_placeholder = "{guide}" in rendered or "{guide_url}" in rendered

    if "{guide_url}" in rendered:
        rendered = rendered.replace("{guide_url}", escape_html(effective_url) if effective_url else "")

    if "{guide}" in rendered:
        if effective_url:
            guide_html = f'<a href="{escape_html(effective_url)}">{escape_html(guide_label)}</a>'
        else:
            guide_html = ""
        rendered = rendered.replace("{guide}", guide_html)

    if effective_url and not has_guide_placeholder and not inline_urls:
        rendered = f'{rendered.rstrip()}\n\n<a href="{escape_html(effective_url)}">{escape_html(guide_label)}</a>'

    rendered = rendered.strip()
    kb = (
        InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=guide_label, url=effective_url)]]
        )
        if effective_url
        else None
    )
    return rendered, kb


async def _clear_shop_fsm_if_active(state: FSMContext) -> None:
    current = await state.get_state()
    if current and current.startswith("ShopStates:"):
        await state.set_state(None)
        await state.update_data(manual_pending_purchase=None, manual_order_id=None)


async def _notify_admins_new_manual_order(
    *,
    bot: object | None,
    order: OrderDTO,
    user: UserDTO,
    settings: Settings | None,
) -> None:
    """Send best-effort notification to configured admin IDs for pending manual fulfillment."""
    if bot is None:
        return
    cfg = settings or get_settings()
    if not cfg.admin_ids:
        return

    amount_str = format_currency_amount(order.total_amount, order.currency)
    input_preview = escape_html(order.fulfillment_input or "-")
    text = (
        f"📥 <b>New Manual Order Pending Fulfillment</b>\n\n"
        f"🧾 Order: <code>{escape_html(order.order_number)}</code>\n"
        f"👤 User: <code>{user.telegram_id}</code> ({sanitize_username(user.username)})\n"
        f"📦 Product ID: <code>{order.product_id}</code> × <b>{order.quantity}</b>\n"
        f"💰 Total: <b>{escape_html(amount_str)}</b>\n"
        f"📝 Customer Input:\n<pre>{input_preview}</pre>"
    )
    kb = build_admin_order_notify_kb(order.id)
    for admin_id in cfg.admin_ids:
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.warning("Failed to notify admin %s for order %s: %s", admin_id, order.id, exc)


async def _render_product_card(
    *,
    product: ProductDetailDTO,
    selected_qty: int,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render localized product detail card text and quantity/purchase keyboard."""
    title = escape_html(
        product.titles_json.get(lang)
        or product.titles_json.get(DEFAULT_LANGUAGE)
        or product.slug
    )
    description = escape_html(
        product.descriptions_json.get(lang)
        or product.descriptions_json.get(DEFAULT_LANGUAGE)
        or ""
    )
    raw_rules = (
        product.rules_json.get(lang) or product.rules_json.get(DEFAULT_LANGUAGE) or ""
    ).strip()
    if raw_rules:
        rules_heading = await i18n.get_text("shop.rules_heading", lang)
        escaped_lines = [
            f"<b>{ln}</b>" if ln.startswith("🚨") else ln
            for ln in escape_html(raw_rules).splitlines()
        ]
        rules_block = f"\n{rules_heading}\n" + "\n".join(escaped_lines) + "\n"
    else:
        rules_block = ""

    usd_unit = await shop_service.calculate_unit_price(product.id, selected_qty, Currency.USD)
    price_parts = [f"<b>{format_usd(usd_unit)}</b>"]
    irt_unit: Decimal | None = None
    if lang == "fa" and product.price_irt is not None and (
        product.price_irt > Decimal("0") or product.price_usd <= Decimal("0")
    ):
        irt_unit = await shop_service.calculate_unit_price(product.id, selected_qty, Currency.IRT)
        price_parts.append(f"<b>{format_irt(irt_unit)} تومان</b>")
    price_line = " / ".join(price_parts)

    if selected_qty > 1:
        usd_total = format_usd(usd_unit * Decimal(selected_qty))
        if irt_unit is not None:
            irt_total = format_irt(irt_unit * Decimal(selected_qty))
            price_line += f"  (×{selected_qty} = {usd_total} / {irt_total} تومان)"
        else:
            price_line += f"  (×{selected_qty} = {usd_total})"

    if product.bulk_tiers:
        bulk_heading = await i18n.get_text("shop.bulk_discounts_heading", lang)
        tier_lines: list[str] = []
        for tier in sorted(product.bulk_tiers, key=lambda t: t.min_qty):
            tier_price = format_usd(tier.unit_price_usd)
            if lang == "fa" and tier.unit_price_irt is not None:
                tier_price = f"{tier_price} ({format_irt(tier.unit_price_irt)} تومان)"
            tier_lines.append(
                await i18n.get_text(
                    "shop.bulk_tier_line",
                    lang,
                    min_qty=tier.min_qty,
                    price=tier_price,
                )
            )
        bulk_section = f"\n{bulk_heading}\n" + "\n".join(tier_lines)
    else:
        bulk_section = ""

    if product.delivery_type == DeliveryType.MANUAL and product.manual_stock_count == -1:
        stock_text = await i18n.get_text("shop.unlimited_stock", lang)
    elif product.available_stock <= 0:
        stock_text = await i18n.get_text("shop.out_of_stock", lang)
    else:
        stock_text = str(product.available_stock)

    body = await i18n.get_text(
        "shop.product_detail",
        lang,
        emoji=escape_html(product.color_emoji),
        title=title,
        description=description,
        rules=rules_block,
        price_line=price_line,
        bulk_section=bulk_section,
        stock_text=escape_html(stock_text),
        sold_count=product.sold_count,
    )
    qty_prompt = await i18n.get_text("shop.select_qty_prompt", lang)
    full_text = f"{body}\n\n{qty_prompt}"

    kb = build_product_detail_kb(
        product,
        lang_code=lang,
        selected_qty=selected_qty,
        buy_usd_text=await i18n.get_text("shop.buy_with_usd", lang),
        buy_irt_text=await i18n.get_text("shop.buy_with_irt", lang),
        back_text=await i18n.get_text("btn.back", lang),
        main_menu_text=await i18n.get_text("btn.main_menu", lang),
    )
    return full_text, kb


async def _prepare_categories_view(
    state: FSMContext,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> tuple[str, InlineKeyboardMarkup]:
    await _clear_shop_fsm_if_active(state)
    categories = await shop_service.list_categories(active_only=True)
    text = (
        await i18n.get_text("shop.categories_title", lang)
        if categories
        else await i18n.get_text("shop.no_categories", lang)
    )
    kb = build_categories_kb(
        categories,
        lang_code=lang,
        order_history_text=await i18n.get_text("btn.order_history", lang),
        back_text=await i18n.get_text("btn.back", lang),
    )
    return text, kb


@router.message(Command("shop"))
async def cmd_shop(
    message: Message,
    state: FSMContext,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> None:
    """Handle `/shop` command by opening the active categories menu."""
    text, kb = await _prepare_categories_view(state, lang, i18n, shop_service)
    await message.answer(text, reply_markup=kb, parse_mode=ParseMode.HTML)


@router.callback_query(MenuCB.filter(F.action == "shop"))
async def cb_shop_categories(
    callback: CallbackQuery,
    state: FSMContext,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> None:
    """Open the Shop categories screen via in-place message edit."""
    text, kb = await _prepare_categories_view(state, lang, i18n, shop_service)
    await _safe_edit_or_send(callback, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(CatCB.filter())
async def cb_category_products(
    callback: CallbackQuery,
    callback_data: CatCB,
    state: FSMContext,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> None:
    """List active products inside the selected category with stock and color badges."""
    await _clear_shop_fsm_if_active(state)
    categories = await shop_service.list_categories(active_only=True)
    cat = next((c for c in categories if c.id == callback_data.id), None)
    if cat is None:
        await callback.answer("❌ Category not found", show_alert=True)
        return

    products = await shop_service.list_products(
        category_id=callback_data.id, active_only=True
    )
    cat_name = escape_html(
        cat.names_json.get(lang) or cat.names_json.get(DEFAULT_LANGUAGE) or cat.slug
    )
    text = (
        await i18n.get_text("shop.products_title", lang, category_name=cat_name)
        if products
        else await i18n.get_text("shop.no_products", lang)
    )
    kb = build_products_kb(
        products,
        category_id=callback_data.id,
        lang_code=lang,
        page=callback_data.page,
        stock_template=await i18n.get_text("shop.stock_label", lang),
        unlimited_text=await i18n.get_text("shop.unlimited_stock", lang),
        out_of_stock_text=await i18n.get_text("shop.out_of_stock", lang),
        back_text=await i18n.get_text("btn.back", lang),
    )
    await _safe_edit_or_send(callback, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(ProdCB.filter(F.action == "view"))
async def cb_product_detail(
    callback: CallbackQuery,
    callback_data: ProdCB,
    state: FSMContext,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> None:
    """Show the Product Detail card with bulk discounts, stock, and purchase options."""
    await _clear_shop_fsm_if_active(state)
    try:
        product = await shop_service.get_product_detail(callback_data.id)
    except NotFoundError:
        await callback.answer("❌ Product not found", show_alert=True)
        return

    await state.update_data(shop_prod_id=product.id, shop_qty=1)
    text, kb = await _render_product_card(
        product=product,
        selected_qty=1,
        lang=lang,
        i18n=i18n,
        shop_service=shop_service,
    )
    await _safe_edit_or_send(callback, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(QtyCB.filter())
async def cb_select_qty(
    callback: CallbackQuery,
    callback_data: QtyCB,
    state: FSMContext,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> None:
    """Select a preset quantity (`1`, `5`, `10`) and refresh bulk pricing in place."""
    if callback_data.qty < 1:
        await callback.answer(await i18n.get_text("shop.invalid_qty", lang), show_alert=True)
        return
    try:
        product = await shop_service.get_product_detail(callback_data.prod_id)
    except NotFoundError:
        await callback.answer("❌ Product not found", show_alert=True)
        return

    await state.update_data(shop_prod_id=product.id, shop_qty=callback_data.qty)
    text, kb = await _render_product_card(
        product=product,
        selected_qty=callback_data.qty,
        lang=lang,
        i18n=i18n,
        shop_service=shop_service,
    )
    await _safe_edit_or_send(callback, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(ProdCB.filter(F.action == "custom_qty"))
async def cb_custom_qty_prompt(
    callback: CallbackQuery,
    callback_data: ProdCB,
    state: FSMContext,
    lang: str,
    i18n: TranslationService,
) -> None:
    """Prompt the customer to enter a custom integer quantity."""
    await state.set_state(ShopStates.waiting_custom_qty)
    msg = callback.message
    await state.update_data(
        shop_prod_id=callback_data.id,
        shop_prompt_chat_id=msg.chat.id if msg else None,
        shop_prompt_msg_id=msg.message_id if msg else None,
    )
    prompt_text = await i18n.get_text("shop.enter_custom_qty", lang)
    cancel_kb = build_cancel_kb(
        text=await i18n.get_text("btn.cancel", lang),
        callback_data=ProdCB(id=callback_data.id, action="view"),
    )
    await _safe_edit_or_send(callback, prompt_text, reply_markup=cancel_kb)
    await callback.answer()


@router.message(ShopStates.waiting_custom_qty)
async def msg_custom_qty_input(
    message: Message,
    state: FSMContext,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> None:
    """Validate integer custom quantity input and re-render the Product Card."""
    raw = (message.text or "").strip()
    try:
        qty = int(raw)
    except ValueError:
        await message.answer(
            await i18n.get_text("shop.invalid_qty", lang),
            parse_mode=ParseMode.HTML,
        )
        return

    if qty < 1 or qty > 1000:
        await message.answer(
            await i18n.get_text("shop.invalid_qty", lang),
            parse_mode=ParseMode.HTML,
        )
        return

    fsm_data = await state.get_data()
    prod_id = fsm_data.get("shop_prod_id")
    if not prod_id:
        await state.set_state(None)
        text, kb = await _prepare_categories_view(state, lang, i18n, shop_service)
        await message.answer(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        return

    try:
        product = await shop_service.get_product_detail(int(prod_id))
    except NotFoundError:
        await state.set_state(None)
        await message.answer("❌ Product not found")
        return

    await state.set_state(None)
    await state.update_data(shop_prod_id=product.id, shop_qty=qty)
    text, kb = await _render_product_card(
        product=product,
        selected_qty=qty,
        lang=lang,
        i18n=i18n,
        shop_service=shop_service,
    )

    prompt_chat_id = fsm_data.get("shop_prompt_chat_id")
    prompt_msg_id = fsm_data.get("shop_prompt_msg_id")
    if message.bot is not None and prompt_chat_id and prompt_msg_id:
        try:
            await message.bot.edit_message_text(
                chat_id=prompt_chat_id,
                message_id=prompt_msg_id,
                text=text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return
        except TelegramBadRequest as exc:
            logger.debug("Could not edit custom qty prompt message %s: %s", prompt_msg_id, exc)
    await message.answer(text, reply_markup=kb, parse_mode=ParseMode.HTML)


def _product_requires_manual_input(product: ProductDetailDTO) -> bool:
    if product.delivery_type != DeliveryType.MANUAL:
        return False
    muse_spec = detect_muse_product_spec(product)
    if muse_spec is not None:
        return muse_spec.mode == "boost"
    if detect_lootpaglu_product_spec(product) is not None:
        return False
    has_key = bool(product.manual_prompt_key and product.manual_prompt_key.strip())
    has_prompts = bool(
        product.manual_prompts_json
        and any(str(v).strip() for v in product.manual_prompts_json.values())
    )
    return has_key or has_prompts


def _resolve_muse_service(
    muse_service: MuseIntegrationService | None,
    shop_service: ShopServiceProtocol,
    settings: Settings | None,
) -> MuseIntegrationService:
    if muse_service is not None:
        return muse_service
    session_factory = getattr(shop_service, "_session_factory", None)
    return MuseIntegrationService(session_factory=session_factory, settings=settings)


def _resolve_lootpaglu_service(
    lootpaglu_service: LootPagluIntegrationService | None,
    shop_service: ShopServiceProtocol,
    settings: Settings | None,
) -> LootPagluIntegrationService:
    if lootpaglu_service is not None:
        return lootpaglu_service
    session_factory = getattr(shop_service, "_session_factory", None)
    return LootPagluIntegrationService(session_factory=session_factory, settings=settings)


def _extract_2fa_email_access_url(delivered_items: list[str] | tuple[str, ...]) -> str | None:
    """Return the first webmail/OTP access URL paired with a 2FA-secret credential, if any."""
    for raw in delivered_items:
        if not (raw or "").strip():
            continue
        parsed = parse_delivered_account_credential(raw)
        if parsed.totp_secret and parsed.inbox_url:
            return parsed.inbox_url
    return None


def _build_chatgpt_2fa_rows(
    lang: str,
    *,
    email_access_url: str | None = None,
) -> list[list[InlineKeyboardButton]]:
    twofa_url = "https://2fa.cn/" if email_access_url else "https://2fa.live/"
    twofa_label = (
        ("🔐 سایت کد 2FA (2fa.cn)" if lang == "fa" else "🔐 Open 2fa.cn")
        if email_access_url
        else ("🔐 سایت کد 2FA (2fa.live)" if lang == "fa" else "🔐 Open 2fa.live")
    )
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text=twofa_label, url=twofa_url),
            InlineKeyboardButton(
                text="🌐 ورود به ChatGPT" if lang == "fa" else "🌐 Open ChatGPT",
                url="https://chatgpt.com/",
            ),
        ]
    ]
    if email_access_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📬 سایت دسترسی به ایمیل" if lang == "fa" else "📬 Open Email Inbox",
                    url=email_access_url,
                )
            ]
        )
    return rows


def _format_muse_boost_queued_text(
    *,
    order: OrderDTO,
    boost_id: int,
    invite_code: str,
    uses: int,
    status: str,
    lang: str,
) -> str:
    if lang == "fa":
        return (
            f"⚡ <b>سفارش Muse Boost در صف اجرا قرار گرفت!</b>\n\n"
            f"🧾 شماره سفارش: <code>{escape_html(order.order_number)}</code>\n"
            f"🆔 شناسه بوست: <code>#{boost_id}</code>\n"
            f"🔑 کد دعوت: <code>{escape_html(invite_code)}</code>\n"
            f"📊 تعداد: <b>{uses}× Boost (1B)</b>\n"
            f"📌 وضعیت: <code>{escape_html(status)}</code>\n\n"
            f"⏱ بوست‌ها معمولاً ظرف حدود ۱ دقیقه ثبت و تکمیل می‌شوند. "
            f"به محض تکمیل به شما اطلاع می‌دهیم و هر زمان از بخش «سفارش‌های من» می‌توانید وضعیت زنده آن را ببینید."
        )
    return (
        f"⚡ <b>Muse Boost Queued!</b>\n\n"
        f"🧾 Order: <code>{escape_html(order.order_number)}</code>\n"
        f"🆔 Boost ID: <code>#{boost_id}</code>\n"
        f"🔑 Invite Code: <code>{escape_html(invite_code)}</code>\n"
        f"📊 Uses: <b>{uses}× Boost (1B)</b>\n"
        f"📌 Status: <code>{escape_html(status)}</code>\n\n"
        f"⏱ Boosts are normally submitted within ~1 minute. You will be notified once completed, "
        f"or check live status anytime in Order History."
    )


def _build_manual_prompt_kb(
    *,
    product_id: int,
    guide_kb: InlineKeyboardMarkup | None,
    cancel_text: str,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if guide_kb is not None:
        rows.extend(guide_kb.inline_keyboard)
    rows.append(
        [
            InlineKeyboardButton(
                text=cancel_text,
                callback_data=ProdCB(id=product_id, action="view").pack(),
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(ProdCB.filter(F.action.in_({"buy_usd", "buy_irt"})))
async def cb_purchase_product(
    callback: CallbackQuery,
    callback_data: ProdCB,
    state: FSMContext,
    user: UserDTO,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
    cms_service: CMSServiceProtocol | None = None,
    settings: Settings | None = None,
    muse_service: MuseIntegrationService | None = None,
    lootpaglu_service: LootPagluIntegrationService | None = None,
) -> None:
    """Execute atomic wallet purchase and deliver credentials (or Muse / LootPaglu API fulfillment) cleanly."""
    fsm_data = await state.get_data()
    if fsm_data.get("shop_prod_id") == callback_data.id:
        selected_qty = int(fsm_data.get("shop_qty", 1))
    else:
        selected_qty = 1

    currency = Currency.IRT if callback_data.action == "buy_irt" else Currency.USD

    try:
        product = await shop_service.get_product_detail(callback_data.id)
    except (UserBlockedError, ValidationError, NotFoundError) as exc:
        await callback.answer(exc.message[:190], show_alert=True)
        return

    muse_spec = detect_muse_product_spec(product)
    lp_spec = detect_lootpaglu_product_spec(product)

    # LootPaglu API instant automated order (POST /api/v1/order with Idempotency-Key)
    if lp_spec is not None:
        if user.is_blocked:
            await callback.answer("Account is blocked.", show_alert=True)
            return
        if not product.is_active:
            await callback.answer("Product is currently unavailable.", show_alert=True)
            return
        if selected_qty > lp_spec.max_qty:
            msg = (
                f"حداکثر تعداد در هر سفارش {lp_spec.max_qty} عدد است."
                if lang == "fa"
                else f"Maximum {lp_spec.max_qty} per order."
            )
            await callback.answer(msg[:190], show_alert=True)
            return
        if product.manual_stock_count != -1 and product.manual_stock_count < selected_qty:
            await callback.answer(
                await i18n.get_text("shop.insufficient_stock", lang, available=max(0, product.manual_stock_count)),
                show_alert=True,
            )
            return
        try:
            unit_price = await shop_service.calculate_unit_price(product.id, selected_qty, currency)
        except (ValidationError, NotFoundError) as exc:
            await callback.answer(exc.message[:190], show_alert=True)
            return
        total_cost = unit_price * selected_qty
        available_balance = user.balance_irt if currency == Currency.IRT else user.balance_usd
        if available_balance < total_cost:
            await callback.answer(
                await i18n.get_text("shop.insufficient_balance", lang),
                show_alert=True,
            )
            return

        active_lp = _resolve_lootpaglu_service(lootpaglu_service, shop_service, settings)
        try:
            outcome = await active_lp.fulfill_order(
                shop_service=shop_service,
                user=user,
                product=product,
                spec=lp_spec,
                quantity=selected_qty,
                currency=currency,
                lang=lang,
                bot=callback.bot,
                settings=settings,
            )
        except InsufficientStockError as exc:
            avail = exc.details.get("available", 0)
            await callback.answer(
                await i18n.get_text("shop.insufficient_stock", lang, available=avail),
                show_alert=True,
            )
            return
        except InsufficientBalanceError:
            await callback.answer(
                await i18n.get_text("shop.insufficient_balance", lang),
                show_alert=True,
            )
            return
        except (UserBlockedError, ValidationError, NotFoundError) as exc:
            await callback.answer(exc.message[:190], show_alert=True)
            return

        await state.update_data(shop_prod_id=product.id, shop_qty=1)
        code_rows = build_inbox_code_rows(
            outcome.order.id,
            outcome.delivered_items,
            lang_code=lang,
        )
        is_2fa_delivery = has_2fa_secret_credentials(outcome.delivered_items)
        is_fw_chatgpt = is_full_warranty_chatgpt_product(product)
        extra_rows = list(code_rows)
        if is_2fa_delivery:
            extra_rows.extend(_build_chatgpt_2fa_rows(lang))
        elif is_fw_chatgpt:
            extra_rows.append(
                [
                    InlineKeyboardButton(
                        text="🌐 ورود به ChatGPT" if lang == "fa" else "🌐 Open ChatGPT",
                        url="https://chatgpt.com/",
                    )
                ]
            )
        post_kb = build_post_purchase_kb(
            category_id=product.category_id,
            order_history_text=await i18n.get_text("btn.order_history", lang),
            back_text=await i18n.get_text("btn.back", lang),
            main_menu_text=await i18n.get_text("btn.main_menu", lang),
            extra_rows=extra_rows,
        )
        total_str = format_currency_amount(
            outcome.order.total_amount, outcome.order.currency, lang_code=lang
        )
        pretty_accounts = format_delivered_accounts_html(outcome.delivered_items, lang=lang)
        if pretty_accounts:
            if lang == "fa":
                text = (
                    f"✅ <b>خرید شما با موفقیت انجام شد!</b>\n\n"
                    f"🧾 شماره سفارش: <code>{escape_html(outcome.order.order_number)}</code>\n"
                    f"💰 مبلغ کل: <b>{escape_html(total_str)}</b>\n\n"
                    f"{pretty_accounts}"
                )
            else:
                text = (
                    f"✅ <b>Purchase Successful!</b>\n\n"
                    f"🧾 Order Number: <code>{escape_html(outcome.order.order_number)}</code>\n"
                    f"💰 Total Paid: <b>{escape_html(total_str)}</b>\n\n"
                    f"{pretty_accounts}"
                )
        else:
            items_escaped = escape_html("\n\n".join(outcome.delivered_items))
            text = await i18n.get_text(
                "shop.order_completed_auto",
                lang,
                order_number=escape_html(outcome.order.order_number),
                total=escape_html(total_str),
                items=items_escaped,
            )

        follow_up_guide: str | None = None
        if is_2fa_delivery or is_fw_chatgpt:
            guide_html = format_chatgpt_2fa_delivery_guide_html(
                lang=lang,
                full_warranty=is_fw_chatgpt,
                include_2fa=is_2fa_delivery,
            )
            if len(text) + len(guide_html) + 2 <= 4000:
                text = f"{text}\n\n{guide_html}"
            else:
                follow_up_guide = guide_html

        await _safe_edit_or_send(callback, text, reply_markup=post_kb)
        if follow_up_guide and callback.message is not None:
            try:
                await callback.message.answer(
                    follow_up_guide,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            except Exception:
                pass
        await callback.answer()
        return

    # Muse Partner API instant account redemption (POST /v1/redeem — 1 call per account with unique idempotency_key)
    if muse_spec is not None and muse_spec.mode == "redeem":
        if user.is_blocked:
            await callback.answer("Account is blocked.", show_alert=True)
            return
        if not product.is_active:
            await callback.answer("Product is currently unavailable.", show_alert=True)
            return
        if selected_qty > muse_spec.max_qty:
            msg = (
                f"حداکثر تعداد در هر سفارش {muse_spec.max_qty} عدد است."
                if lang == "fa"
                else f"Maximum {muse_spec.max_qty} per order."
            )
            await callback.answer(msg[:190], show_alert=True)
            return
        if product.manual_stock_count != -1 and product.manual_stock_count < selected_qty:
            await callback.answer(
                await i18n.get_text("shop.insufficient_stock", lang, available=max(0, product.manual_stock_count)),
                show_alert=True,
            )
            return
        try:
            unit_price = await shop_service.calculate_unit_price(product.id, selected_qty, currency)
        except (ValidationError, NotFoundError) as exc:
            await callback.answer(exc.message[:190], show_alert=True)
            return
        total_cost = unit_price * selected_qty
        available_balance = user.balance_irt if currency == Currency.IRT else user.balance_usd
        if available_balance < total_cost:
            await callback.answer(
                await i18n.get_text("shop.insufficient_balance", lang),
                show_alert=True,
            )
            return

        active_muse = _resolve_muse_service(muse_service, shop_service, settings)
        try:
            outcome = await active_muse.fulfill_order(
                shop_service=shop_service,
                user=user,
                product=product,
                spec=muse_spec,
                quantity=selected_qty,
                currency=currency,
                lang=lang,
                bot=callback.bot,
                settings=settings,
            )
        except InsufficientStockError as exc:
            avail = exc.details.get("available", 0)
            await callback.answer(
                await i18n.get_text("shop.insufficient_stock", lang, available=avail),
                show_alert=True,
            )
            return
        except InsufficientBalanceError:
            await callback.answer(
                await i18n.get_text("shop.insufficient_balance", lang),
                show_alert=True,
            )
            return
        except (UserBlockedError, ValidationError, NotFoundError) as exc:
            await callback.answer(exc.message[:190], show_alert=True)
            return

        await state.update_data(shop_prod_id=product.id, shop_qty=1)
        code_rows = build_inbox_code_rows(
            outcome.order.id,
            outcome.delivered_items,
            lang_code=lang,
        )
        post_kb = build_post_purchase_kb(
            category_id=product.category_id,
            order_history_text=await i18n.get_text("btn.order_history", lang),
            back_text=await i18n.get_text("btn.back", lang),
            main_menu_text=await i18n.get_text("btn.main_menu", lang),
            extra_rows=code_rows,
        )
        total_str = format_currency_amount(
            outcome.order.total_amount, outcome.order.currency, lang_code=lang
        )
        pretty_accounts = format_delivered_accounts_html(outcome.delivered_items, lang=lang)
        if pretty_accounts:
            if lang == "fa":
                text = (
                    f"✅ <b>خرید شما با موفقیت انجام شد!</b>\n\n"
                    f"🧾 شماره سفارش: <code>{escape_html(outcome.order.order_number)}</code>\n"
                    f"💰 مبلغ کل: <b>{escape_html(total_str)}</b>\n\n"
                    f"{pretty_accounts}"
                )
            else:
                text = (
                    f"✅ <b>Purchase Successful!</b>\n\n"
                    f"🧾 Order Number: <code>{escape_html(outcome.order.order_number)}</code>\n"
                    f"💰 Total Paid: <b>{escape_html(total_str)}</b>\n\n"
                    f"{pretty_accounts}"
                )
        else:
            items_escaped = escape_html("\n\n".join(outcome.delivered_items))
            text = await i18n.get_text(
                "shop.order_completed_auto",
                lang,
                order_number=escape_html(outcome.order.order_number),
                total=escape_html(total_str),
                items=items_escaped,
            )
        if code_rows:
            if lang == "fa":
                text += (
                    "\n\n📌 <b>راهنمای دریافت کد ورود:</b>\n"
                    "۱. اول وارد سایت https://muse.ai/ شوید.\n"
                    "۲. ایمیل بالا را در سایت وارد کنید تا درخواست کد تأیید ارسال شود.\n"
                    "۳. سپس دکمه <b>«⏱ دریافت کد خودکار (۵۰ث)»</b> را از طریق همین ربات بزنید تا کد به‌صورت خودکار برایتان ارسال شود!"
                )
            else:
                text += (
                    "\n\n📌 <b>How to get your login code:</b>\n"
                    "1. First open https://muse.ai/\n"
                    "2. Enter the email above so Muse sends a verification code.\n"
                    "3. Then tap <b>⏱ Auto Get Code (50s)</b> right here in the bot to receive your code automatically!"
                )
        if outcome.refunded_units > 0:
            ref_str = format_currency_amount(outcome.refunded_amount, outcome.order.currency, lang_code=lang)
            if lang == "fa":
                text += (
                    f"\n\n⚠️ <b>توجه:</b> از {selected_qty} اکانت درخواستی، "
                    f"<b>{len(outcome.delivered_items)}</b> اکانت تحویل شد و مبلغ <b>{outcome.refunded_units}</b> عدد "
                    f"(<b>{escape_html(ref_str)}</b>) به‌صورت خودکار به کیف پول شما برگشت داده شد."
                )
            else:
                text += (
                    f"\n\n⚠️ <b>Notice:</b> Delivered <b>{len(outcome.delivered_items)}/{selected_qty}</b> accounts. "
                    f"Refunded <b>{outcome.refunded_units}</b> unit(s) (<b>{escape_html(ref_str)}</b>) automatically."
                )
        await _safe_edit_or_send(callback, text, reply_markup=post_kb)
        await callback.answer()
        return

    # For manual products requiring activation details (e.g. Gmail / 2FA or Muse Boost invite_code),
    # collect and validate customer input BEFORE deducting wallet balance or creating the order.
    if _product_requires_manual_input(product):
        if user.is_blocked:
            await callback.answer("Account is blocked.", show_alert=True)
            return
        if not product.is_active:
            await callback.answer("Product is currently unavailable.", show_alert=True)
            return
        if muse_spec is not None and selected_qty > muse_spec.max_qty:
            msg = (
                f"حداکثر تعداد مجاز در هر سفارش بوست {muse_spec.max_qty} عدد است."
                if lang == "fa"
                else f"Maximum boost uses per order is {muse_spec.max_qty}."
            )
            await callback.answer(msg[:190], show_alert=True)
            return
        if product.manual_stock_count != -1 and product.manual_stock_count < selected_qty:
            await callback.answer(
                await i18n.get_text("shop.insufficient_stock", lang, available=max(0, product.manual_stock_count)),
                show_alert=True,
            )
            return
        try:
            unit_price = await shop_service.calculate_unit_price(product.id, selected_qty, currency)
        except (ValidationError, NotFoundError) as exc:
            await callback.answer(exc.message[:190], show_alert=True)
            return
        total_cost = unit_price * selected_qty
        available_balance = user.balance_irt if currency == Currency.IRT else user.balance_usd
        if available_balance < total_cost:
            await callback.answer(
                await i18n.get_text("shop.insufficient_balance", lang),
                show_alert=True,
            )
            return

        await state.set_state(ShopStates.waiting_manual_input)
        await state.update_data(
            manual_order_id=None,
            manual_pending_purchase={
                "product_id": product.id,
                "quantity": selected_qty,
                "currency": currency.value,
                "category_id": product.category_id,
            },
            manual_category_id=product.category_id,
        )

        custom_prompt = (
            product.manual_prompts_json.get(lang)
            or product.manual_prompts_json.get(DEFAULT_LANGUAGE)
            or ""
        ).strip()
        guide_url = await _resolve_guide_url(cms_service=cms_service, shop_service=shop_service)
        guide_label = await i18n.get_text("shop.guide_link_label", lang)
        cancel_text = await i18n.get_text("btn.cancel", lang)
        if custom_prompt:
            prompt_body, guide_kb = _render_manual_prompt_html(
                custom_prompt,
                guide_url=guide_url,
                guide_label=guide_label,
            )
        elif muse_spec is not None and muse_spec.mode == "boost":
            prompt_body = (
                "⚡ لطفاً <b>کد دعوت ۶ کاراکتری (invite_code)</b> اکانت Muse خود را ارسال کنید (فقط حروف انگلیسی و عدد، مثال: <code>ABC123</code>):"
                if lang == "fa"
                else "⚡ Please send your <b>6-character Muse invite code</b> (<code>A-Z</code>, <code>0-9</code>, e.g. <code>ABC123</code>):"
            )
            guide_kb = None
        else:
            prompt_body = await i18n.get_text("shop.manual_input_prompt", lang)
            guide_kb = (
                InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text=guide_label, url=guide_url)]]
                )
                if guide_url
                else None
            )
            if guide_url:
                prompt_body = f'{prompt_body}\n\n<a href="{escape_html(guide_url)}">{escape_html(guide_label)}</a>'

        title = escape_html(
            product.titles_json.get(lang) or product.titles_json.get(DEFAULT_LANGUAGE) or product.slug
        )
        total_str = format_currency_amount(total_cost, currency, lang_code=lang)
        header = f"🛍 <b>{title}</b> × <b>{selected_qty}</b> (<b>{escape_html(total_str)}</b>)"
        text = f"{header}\n\n{prompt_body}"
        kb = _build_manual_prompt_kb(
            product_id=product.id,
            guide_kb=guide_kb,
            cancel_text=cancel_text,
        )
        await _safe_edit_or_send(callback, text, reply_markup=kb)
        await callback.answer()
        return

    try:
        result = await shop_service.purchase_product(
            PurchaseRequestDTO(
                user_id=user.id,
                product_id=callback_data.id,
                quantity=selected_qty,
                currency=currency,
            )
        )
    except InsufficientStockError as exc:
        avail = exc.details.get("available", 0)
        await callback.answer(
            await i18n.get_text("shop.insufficient_stock", lang, available=avail),
            show_alert=True,
        )
        return
    except InsufficientBalanceError:
        await callback.answer(
            await i18n.get_text("shop.insufficient_balance", lang),
            show_alert=True,
        )
        return
    except (UserBlockedError, ValidationError, NotFoundError) as exc:
        await callback.answer(exc.message[:190], show_alert=True)
        return

    await state.update_data(shop_prod_id=product.id, shop_qty=1)

    order_history_text = await i18n.get_text("btn.order_history", lang)
    back_text = await i18n.get_text("btn.back", lang)
    main_menu_text = await i18n.get_text("btn.main_menu", lang)
    post_kb = build_post_purchase_kb(
        category_id=product.category_id,
        order_history_text=order_history_text,
        back_text=back_text,
        main_menu_text=main_menu_text,
    )

    if result.order.status == OrderStatus.COMPLETED:
        total_str = format_currency_amount(
            result.order.total_amount, result.order.currency, lang_code=lang
        )
        is_2fa_delivery = has_2fa_secret_credentials(result.delivered_items)
        email_access_url = _extract_2fa_email_access_url(result.delivered_items)
        is_fw_chatgpt = is_full_warranty_chatgpt_product(product)
        code_rows = build_inbox_code_rows(
            result.order.id,
            result.delivered_items,
            lang_code=lang,
        )
        extra_rows = list(code_rows)
        if is_2fa_delivery:
            extra_rows.extend(_build_chatgpt_2fa_rows(lang, email_access_url=email_access_url))
        if extra_rows:
            post_kb = build_post_purchase_kb(
                category_id=product.category_id,
                order_history_text=order_history_text,
                back_text=back_text,
                main_menu_text=main_menu_text,
                extra_rows=extra_rows,
            )

        pretty_accounts = (
            format_delivered_accounts_html(result.delivered_items, lang=lang)
            if (is_2fa_delivery or code_rows)
            else None
        )
        if pretty_accounts:
            if lang == "fa":
                text = (
                    f"✅ <b>خرید شما با موفقیت انجام شد!</b>\n\n"
                    f"🧾 شماره سفارش: <code>{escape_html(result.order.order_number)}</code>\n"
                    f"💰 مبلغ کل: <b>{escape_html(total_str)}</b>\n\n"
                    f"{pretty_accounts}"
                )
            else:
                text = (
                    f"✅ <b>Purchase Successful!</b>\n\n"
                    f"🧾 Order Number: <code>{escape_html(result.order.order_number)}</code>\n"
                    f"💰 Total Paid: <b>{escape_html(total_str)}</b>\n\n"
                    f"{pretty_accounts}"
                )
        else:
            items_escaped = escape_html("\n".join(result.delivered_items))
            text = await i18n.get_text(
                "shop.order_completed_auto",
                lang,
                order_number=escape_html(result.order.order_number),
                total=escape_html(total_str),
                items=items_escaped,
            )

        follow_up_guide: str | None = None
        if is_2fa_delivery:
            guide_html = format_chatgpt_2fa_delivery_guide_html(
                lang=lang,
                full_warranty=is_fw_chatgpt or bool(email_access_url),
                include_2fa=True,
                email_access_url=email_access_url,
            )
            if len(text) + len(guide_html) + 2 <= 4000:
                text = f"{text}\n\n{guide_html}"
            else:
                follow_up_guide = guide_html

        await _safe_edit_or_send(callback, text, reply_markup=post_kb)
        if follow_up_guide and callback.message is not None:
            try:
                await callback.message.answer(
                    follow_up_guide,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            except Exception:
                pass
        await callback.answer()
        return

    # OrderStatus.PENDING_FULFILLMENT (manual product without required prompt)
    text = await i18n.get_text(
        "shop.order_pending_fulfillment",
        lang,
        order_number=escape_html(result.order.order_number),
    )
    await _safe_edit_or_send(callback, text, reply_markup=post_kb)
    await callback.answer()
    await _notify_admins_new_manual_order(
        bot=callback.bot,
        order=result.order,
        user=user,
        settings=settings,
    )


@router.message(ShopStates.waiting_manual_input)
async def msg_manual_fulfillment_input(
    message: Message,
    state: FSMContext,
    user: UserDTO,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
    settings: Settings | None = None,
    muse_service: MuseIntegrationService | None = None,
) -> None:
    """Validate activation details (Gmail/format or Muse Boost invite_code), then commit order."""
    raw_input = (message.text or message.caption or "").strip()
    fsm_data = await state.get_data()
    pending = fsm_data.get("manual_pending_purchase")
    order_id = fsm_data.get("manual_order_id")
    category_id = int(fsm_data.get("manual_category_id") or 0)

    # Deferred manual purchase flow: validate input BEFORE charging wallet or creating order
    if isinstance(pending, dict) and pending.get("product_id"):
        product_id = int(pending["product_id"])
        quantity = int(pending.get("quantity", 1))
        currency = Currency(str(pending.get("currency", Currency.USD.value)))
        category_id = int(pending.get("category_id") or category_id)

        try:
            product = await shop_service.get_product_detail(product_id)
        except NotFoundError as exc:
            await state.set_state(None)
            await state.update_data(manual_pending_purchase=None)
            await message.answer(escape_html(exc.message), parse_mode=ParseMode.HTML)
            return

        muse_spec = detect_muse_product_spec(product)
        if muse_spec is not None and muse_spec.mode == "boost":
            ok_code, norm_code, code_err_html, _ = validate_muse_invite_code(raw_input, lang=lang)
            if not ok_code or not norm_code:
                cancel_text = await i18n.get_text("btn.cancel", lang)
                retry_kb = _build_manual_prompt_kb(
                    product_id=product.id,
                    guide_kb=None,
                    cancel_text=cancel_text,
                )
                await message.answer(
                    code_err_html or "❌ Invalid invite code.",
                    reply_markup=retry_kb,
                    parse_mode=ParseMode.HTML,
                )
                return

            active_muse = _resolve_muse_service(muse_service, shop_service, settings)
            try:
                outcome = await active_muse.fulfill_order(
                    shop_service=shop_service,
                    user=user,
                    product=product,
                    spec=muse_spec,
                    quantity=quantity,
                    currency=currency,
                    lang=lang,
                    invite_code=norm_code,
                    bot=message.bot,
                    settings=settings,
                )
            except InsufficientStockError as exc:
                await state.set_state(None)
                await state.update_data(manual_pending_purchase=None)
                avail = exc.details.get("available", 0)
                await message.answer(
                    await i18n.get_text("shop.insufficient_stock", lang, available=avail),
                    parse_mode=ParseMode.HTML,
                )
                return
            except InsufficientBalanceError:
                await state.set_state(None)
                await state.update_data(manual_pending_purchase=None)
                await message.answer(
                    await i18n.get_text("shop.insufficient_balance", lang),
                    parse_mode=ParseMode.HTML,
                )
                return
            except (UserBlockedError, ValidationError, NotFoundError) as exc:
                await state.set_state(None)
                await state.update_data(manual_pending_purchase=None)
                await message.answer(escape_html(exc.message), parse_mode=ParseMode.HTML)
                return

            await state.set_state(None)
            await state.update_data(
                manual_pending_purchase=None,
                manual_order_id=None,
                shop_prod_id=product_id,
                shop_qty=1,
            )
            post_kb = build_post_purchase_kb(
                category_id=category_id,
                order_history_text=await i18n.get_text("btn.order_history", lang),
                back_text=await i18n.get_text("btn.back", lang),
                main_menu_text=await i18n.get_text("btn.main_menu", lang),
            )
            br = outcome.boost_result
            boost_text = _format_muse_boost_queued_text(
                order=outcome.order,
                boost_id=br.boost_id if br else 0,
                invite_code=br.invite_code if br else norm_code,
                uses=br.uses if br else quantity,
                status=br.status if br else "queued",
                lang=lang,
            )
            await message.answer(boost_text, reply_markup=post_kb, parse_mode=ParseMode.HTML)
            return

        is_valid, err_html, _err_plain = validate_manual_fulfillment_input(
            raw_input,
            manual_prompts_json=product.manual_prompts_json,
            manual_prompt_key=product.manual_prompt_key,
            rules_json=product.rules_json,
            lang=lang,
        )
        if not is_valid:
            cancel_text = await i18n.get_text("btn.cancel", lang)
            retry_kb = _build_manual_prompt_kb(
                product_id=product.id,
                guide_kb=None,
                cancel_text=cancel_text,
            )
            await message.answer(
                err_html or await i18n.get_text("shop.manual_input_prompt", lang),
                reply_markup=retry_kb,
                parse_mode=ParseMode.HTML,
            )
            return

        try:
            result = await shop_service.purchase_product(
                PurchaseRequestDTO(
                    user_id=user.id,
                    product_id=product_id,
                    quantity=quantity,
                    currency=currency,
                    fulfillment_input=raw_input,
                )
            )
        except InsufficientStockError as exc:
            await state.set_state(None)
            await state.update_data(manual_pending_purchase=None)
            avail = exc.details.get("available", 0)
            await message.answer(
                await i18n.get_text("shop.insufficient_stock", lang, available=avail),
                parse_mode=ParseMode.HTML,
            )
            return
        except InsufficientBalanceError:
            await state.set_state(None)
            await state.update_data(manual_pending_purchase=None)
            await message.answer(
                await i18n.get_text("shop.insufficient_balance", lang),
                parse_mode=ParseMode.HTML,
            )
            return
        except (UserBlockedError, ValidationError, NotFoundError) as exc:
            await state.set_state(None)
            await state.update_data(manual_pending_purchase=None)
            await message.answer(escape_html(exc.message), parse_mode=ParseMode.HTML)
            return

        order = result.order
        await state.set_state(None)
        await state.update_data(
            manual_pending_purchase=None,
            manual_order_id=None,
            shop_prod_id=product_id,
            shop_qty=1,
        )
    else:
        # Legacy path for any pre-existing PENDING_INPUT order
        if not raw_input:
            await message.answer(
                await i18n.get_text("shop.manual_input_prompt", lang),
                parse_mode=ParseMode.HTML,
            )
            return
        if not order_id:
            await state.set_state(None)
            text, kb = await _prepare_categories_view(state, lang, i18n, shop_service)
            await message.answer(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return

        try:
            existing_order = await shop_service.get_order_detail(int(order_id), decrypt_items=False)
            existing_product = await shop_service.get_product_detail(existing_order.product_id)
            is_valid, err_html, _err_plain = validate_manual_fulfillment_input(
                raw_input,
                manual_prompts_json=existing_product.manual_prompts_json,
                manual_prompt_key=existing_product.manual_prompt_key,
                rules_json=existing_product.rules_json,
                lang=lang,
            )
            if not is_valid:
                await message.answer(
                    err_html or await i18n.get_text("shop.manual_input_prompt", lang),
                    parse_mode=ParseMode.HTML,
                )
                return
            order = await shop_service.submit_manual_fulfillment_input(
                order_id=int(order_id),
                user_id=user.id,
                fulfillment_input=raw_input,
            )
        except (ValidationError, NotFoundError, InvalidStateTransitionError) as exc:
            await message.answer(escape_html(exc.message), parse_mode=ParseMode.HTML)
            if not isinstance(exc, ValidationError):
                await state.set_state(None)
            return

        await state.set_state(None)
        await state.update_data(manual_order_id=None)

    post_kb = build_post_purchase_kb(
        category_id=category_id,
        order_history_text=await i18n.get_text("btn.order_history", lang),
        back_text=await i18n.get_text("btn.back", lang),
        main_menu_text=await i18n.get_text("btn.main_menu", lang),
    )
    text = await i18n.get_text(
        "shop.order_pending_fulfillment",
        lang,
        order_number=escape_html(order.order_number),
    )
    await message.answer(text, reply_markup=post_kb, parse_mode=ParseMode.HTML)
    await _notify_admins_new_manual_order(
        bot=message.bot,
        order=order,
        user=user,
        settings=settings,
    )


@router.callback_query(MenuCB.filter(F.action == "orders"))
@router.callback_query(OrderCB.filter(F.action == "list"))
async def cb_order_history(
    callback: CallbackQuery,
    state: FSMContext,
    user: UserDTO,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> None:
    """Display the authenticated user's order history in place."""
    await _clear_shop_fsm_if_active(state)
    orders = await shop_service.list_user_orders(user.id, limit=20, offset=0)
    back_text = await i18n.get_text("btn.back", lang)
    main_menu_text = await i18n.get_text("btn.main_menu", lang)

    if not orders:
        text = await i18n.get_text("shop.no_orders", lang)
        kb = build_back_kb(
            text=back_text,
            callback_data=MenuCB(action="shop"),
            main_menu_text=main_menu_text,
        )
    else:
        text = await i18n.get_text("shop.order_history_title", lang)
        kb = build_order_history_kb(
            orders,
            lang_code=lang,
            back_text=back_text,
            main_menu_text=main_menu_text,
        )
    await _safe_edit_or_send(callback, text, reply_markup=kb)
    await callback.answer()


@router.callback_query(OrderCB.filter(F.action == "view"))
async def cb_order_detail(
    callback: CallbackQuery,
    callback_data: OrderCB,
    user: UserDTO,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
    settings: Settings | None = None,
    muse_service: MuseIntegrationService | None = None,
) -> None:
    """Display a single order owned by the user, refreshing live Muse Boost status if queued."""
    try:
        order = await shop_service.get_order_detail(callback_data.id, decrypt_items=True)
    except NotFoundError:
        await callback.answer("❌ Order not found", show_alert=True)
        return

    if order.user_id != user.id:
        await callback.answer("⛔ Unauthorized", show_alert=True)
        return

    if order.status == OrderStatus.PENDING_FULFILLMENT and extract_muse_boost_id(order.fulfillment_note):
        active_muse = _resolve_muse_service(muse_service, shop_service, settings)
        refreshed = await active_muse.sync_boost_order_status(order, shop_service)
        if refreshed.id == order.id:
            try:
                order = await shop_service.get_order_detail(order.id, decrypt_items=True)
            except Exception:
                order = refreshed

    total_str = format_currency_amount(
        order.total_amount, order.currency, lang_code=lang
    )
    unit_str = format_currency_amount(
        order.unit_price, order.currency, lang_code=lang
    )
    lines = [
        f"🧾 <b>Order <code>{escape_html(order.order_number)}</code></b>",
        f"📌 Status: <b>{escape_html(order.status.value)}</b>",
        f"🔢 Qty: <b>{order.quantity}</b> × {escape_html(unit_str)}",
        f"💰 Total: <b>{escape_html(total_str)}</b>",
    ]
    if order.fulfillment_input:
        lines.append(f"📝 Input: <code>{escape_html(order.fulfillment_input)}</code>")
    public_note = sanitize_customer_fulfillment_note(order.fulfillment_note)
    if public_note:
        lines.append(f"💬 Note: {escape_html(public_note)}")

    delivered = [item.decrypted_payload for item in order.items if item.decrypted_payload]
    if delivered:
        pretty_accounts = format_delivered_accounts_html(delivered, lang=lang)
        if pretty_accounts:
            lines.append(f"\n{pretty_accounts}")
        else:
            lines.append(f"\n🔐 <b>Delivered:</b>\n<pre>{escape_html(chr(10).join(delivered))}</pre>")

    code_rows = build_inbox_code_rows(order.id, delivered, lang_code=lang)
    is_2fa_delivery = has_2fa_secret_credentials(delivered)
    extra_rows = list(code_rows)
    if code_rows:
        if lang == "fa":
            lines.append(
                "\n📌 <b>راهنمای دریافت کد ورود:</b>\n"
                "۱. اول وارد سایت https://muse.ai/ شوید.\n"
                "۲. ایمیل بالا را در سایت وارد کنید.\n"
                "۳. سپس دکمه <b>«⏱ دریافت کد خودکار (۵۰ث)»</b> را از طریق همین ربات بزنید تا کد خودکار برایتان ارسال شود."
            )
        else:
            lines.append(
                "\n📌 <b>How to get your login code:</b>\n"
                "1. Open https://muse.ai/ and enter the email above.\n"
                "2. Then tap <b>⏱ Auto Get Code (50s)</b> right here in the bot."
            )
    follow_up_guide: str | None = None
    if is_2fa_delivery:
        email_access_url = _extract_2fa_email_access_url(delivered)
        is_fw_order = bool(email_access_url)
        try:
            ord_prod = await shop_service.get_product_detail(order.product_id)
            if is_full_warranty_chatgpt_product(ord_prod):
                is_fw_order = True
        except Exception:
            pass
        extra_rows.extend(_build_chatgpt_2fa_rows(lang, email_access_url=email_access_url))
        guide_html = format_chatgpt_2fa_delivery_guide_html(
            lang=lang,
            full_warranty=is_fw_order,
            include_2fa=True,
            email_access_url=email_access_url,
        )
        current_text = "\n".join(lines)
        if len(current_text) + len(guide_html) + 2 <= 4000:
            lines.append(f"\n{guide_html}")
        else:
            follow_up_guide = guide_html

    kb = build_order_detail_kb(
        back_text=await i18n.get_text("btn.back", lang),
        main_menu_text=await i18n.get_text("btn.main_menu", lang),
        extra_rows=extra_rows,
    )
    await _safe_edit_or_send(callback, "\n".join(lines), reply_markup=kb)
    if follow_up_guide and callback.message is not None:
        try:
            await callback.message.answer(
                follow_up_guide,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:
            pass
    await callback.answer()


def _parse_code_action_index(action: str, prefix: str) -> int | None:
    raw = action.removeprefix(prefix)
    if not raw.isdigit():
        return None
    val = int(raw)
    return val if 0 <= val < 50 else None


def _format_code_result_message(
    *,
    order_number: str,
    email: str | None,
    code: str | None,
    raw_preview: str,
    found: bool,
    lang: str,
) -> str:
    email_disp = escape_html(email or "-")
    if found:
        if lang == "fa":
            parts = [
                f"✅ <b>کد تأیید ایمیل دریافت شد!</b>\n",
                f"🧾 سفارش: <code>{escape_html(order_number)}</code>",
                f"📧 ایمیل: <code>{email_disp}</code>",
            ]
            if code:
                parts.append(f"\n🔑 کد تأیید (برای کپی لمس کنید):\n<code>{escape_html(code)}</code>")
            if raw_preview and raw_preview != (code or ""):
                parts.append(f"\n📄 متن دریافتی:\n<pre>{escape_html(raw_preview)}</pre>")
            parts.append("\n<i>اگر کد جدیدی درخواست کردید، پس از ۵۰ ثانیه می‌توانید دوباره روی «⏱ دریافت کد خودکار» بزنید.</i>")
            return "\n".join(parts)
        parts = [
            f"✅ <b>Verification Code Received!</b>\n",
            f"🧾 Order: <code>{escape_html(order_number)}</code>",
            f"📧 Email: <code>{email_disp}</code>",
        ]
        if code:
            parts.append(f"\n🔑 Verification Code (tap to copy):\n<code>{escape_html(code)}</code>")
        if raw_preview and raw_preview != (code or ""):
            parts.append(f"\n📄 Inbox Message:\n<pre>{escape_html(raw_preview)}</pre>")
        parts.append("\n<i>If you request a newer code, tap Auto Get Code again after 50s.</i>")
        return "\n".join(parts)

    if lang == "fa":
        return (
            f"⏳ <b>هنوز کدی برای این ایمیل دریافت نشده است.</b>\n\n"
            f"🧾 سفارش: <code>{escape_html(order_number)}</code>\n"
            f"📧 ایمیل: <code>{email_disp}</code>\n\n"
            f"۱. اول وارد سایت https://muse.ai/ شوید و ایمیل بالا را وارد کنید.\n"
            f"۲. اگر قبلاً وارد کرده‌اید، روی <b>Resend</b> بزنید.\n"
            f"۳. سپس دکمه <b>«⏱ دریافت کد خودکار (۵۰ث)»</b> را بزنید تا کد خودکار همینجا برایتان ارسال شود."
        )
    return (
        f"⏳ <b>No verification code received yet.</b>\n\n"
        f"🧾 Order: <code>{escape_html(order_number)}</code>\n"
        f"📧 Email: <code>{escape_html(email_disp)}</code>\n\n"
        f"1. First open https://muse.ai/ and enter the email above (or click Resend).\n"
        f"2. Then tap <b>⏱ Auto Get Code (50s)</b> to receive the code automatically here."
    )


@router.callback_query(OrderCB.filter(F.action.startswith("code_")))
async def cb_order_fetch_code(
    callback: CallbackQuery,
    callback_data: OrderCB,
    user: UserDTO,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> None:
    """Fetch a Muse account's verification code directly from its delivered inbox URL inside Telegram."""
    item_idx = _parse_code_action_index(callback_data.action, "code_")
    if item_idx is None:
        await callback.answer("❌ Invalid item", show_alert=True)
        return

    try:
        order = await shop_service.get_order_detail(callback_data.id, decrypt_items=True)
    except NotFoundError:
        await callback.answer("❌ Order not found", show_alert=True)
        return

    if order.user_id != user.id:
        await callback.answer("⛔ Unauthorized", show_alert=True)
        return

    delivered = [item.decrypted_payload for item in order.items if item.decrypted_payload]
    if item_idx >= len(delivered):
        await callback.answer("❌ Account item not found", show_alert=True)
        return

    parsed = parse_delivered_account_credential(delivered[item_idx])
    if not parsed.inbox_url:
        msg = "این اکانت لینک دریافت کد آنلاین ندارد." if lang == "fa" else "This item has no online inbox link."
        await callback.answer(msg, show_alert=True)
        return

    res = await fetch_inbox_verification_code(
        parsed.inbox_url,
        email=parsed.email,
        attempts=2,
        retry_delay=1.5,
    )
    text = _format_code_result_message(
        order_number=order.order_number,
        email=parsed.email,
        code=res.code,
        raw_preview=res.raw_preview,
        found=res.found,
        lang=lang,
    )
    kb = build_code_check_kb(
        order_id=order.id,
        item_idx=item_idx,
        inbox_url=parsed.inbox_url,
        lang_code=lang,
        back_text=await i18n.get_text("btn.back", lang),
    )
    await _safe_edit_or_send(callback, text, reply_markup=kb)
    await callback.answer("✅ کد دریافت شد!" if (res.found and lang == "fa") else ("✅ Code received!" if res.found else None))


@router.callback_query(OrderCB.filter(F.action.startswith("watch_")))
async def cb_order_watch_code(
    callback: CallbackQuery,
    callback_data: OrderCB,
    user: UserDTO,
    lang: str,
    i18n: TranslationService,
    shop_service: ShopServiceProtocol,
) -> None:
    """Poll the user's Muse inbox URL for up to 60s and auto-send the verification code to Telegram."""
    item_idx = _parse_code_action_index(callback_data.action, "watch_")
    if item_idx is None:
        await callback.answer("❌ Invalid item", show_alert=True)
        return

    try:
        order = await shop_service.get_order_detail(callback_data.id, decrypt_items=True)
    except NotFoundError:
        await callback.answer("❌ Order not found", show_alert=True)
        return

    if order.user_id != user.id:
        await callback.answer("⛔ Unauthorized", show_alert=True)
        return

    delivered = [item.decrypted_payload for item in order.items if item.decrypted_payload]
    if item_idx >= len(delivered):
        await callback.answer("❌ Account item not found", show_alert=True)
        return

    parsed = parse_delivered_account_credential(delivered[item_idx])
    if not parsed.inbox_url:
        msg = "این اکانت لینک دریافت کد آنلاین ندارد." if lang == "fa" else "This item has no online inbox link."
        await callback.answer(msg, show_alert=True)
        return

    watch_key = (order.id, item_idx)
    now_mono = time.monotonic()

    # Clean up finished watcher entries before enforcing concurrency & cooldown limits
    for k, t in list(_ACTIVE_CODE_WATCHERS.items()):
        if t.done():
            _ACTIVE_CODE_WATCHERS.pop(k, None)
    for uid, t in list(_ACTIVE_USER_WATCHERS.items()):
        if t.done():
            _ACTIVE_USER_WATCHERS.pop(uid, None)

    existing_task = _ACTIVE_CODE_WATCHERS.get(watch_key) or _ACTIVE_USER_WATCHERS.get(user.id)
    if existing_task is not None and not existing_task.done():
        cooldown_until = _CODE_WATCH_USER_COOLDOWNS.get(user.id, now_mono + CODE_WATCH_COOLDOWN_SECONDS)
        rem_sec = max(1, math.ceil(cooldown_until - now_mono))
        already_msg = (
            f"⏳ دریافت خودکار کد از قبل فعال است! لطفاً تا {rem_sec} ثانیه دیگر صبر کنید."
            if lang == "fa"
            else f"⏳ Auto code check is already running! Please wait {rem_sec}s."
        )
        await callback.answer(already_msg, show_alert=True)
        return

    cooldown_until = _CODE_WATCH_USER_COOLDOWNS.get(user.id, 0.0)
    if cooldown_until > now_mono:
        rem_sec = max(1, math.ceil(cooldown_until - now_mono))
        wait_msg = (
            f"⏳ برای حفظ پایداری سرور، لطفاً {rem_sec} ثانیه دیگر دوباره روی دریافت کد خودکار بزنید."
            if lang == "fa"
            else f"⏳ Please wait {rem_sec}s before starting another auto code check."
        )
        await callback.answer(wait_msg, show_alert=True)
        return

    if len(_ACTIVE_CODE_WATCHERS) >= CODE_WATCH_MAX_CONCURRENT:
        busy_msg = (
            "⚠️ ترافیک بررسی کد بالاست؛ لطفاً ۱۰ ثانیه دیگر تلاش کنید یا از دکمه «باز کردن سایت کد» استفاده کنید."
            if lang == "fa"
            else "⚠️ Server is busy checking codes; please retry in 10s or open the inbox link directly."
        )
        await callback.answer(busy_msg, show_alert=True)
        return

    _CODE_WATCH_USER_COOLDOWNS[user.id] = now_mono + CODE_WATCH_COOLDOWN_SECONDS

    chat_id = (
        callback.message.chat.id
        if callback.message is not None and getattr(callback.message, "chat", None) is not None
        else user.telegram_id
    )
    bot_ref = callback.bot
    back_text = await i18n.get_text("btn.back", lang)
    kb = build_code_check_kb(
        order_id=order.id,
        item_idx=item_idx,
        inbox_url=parsed.inbox_url,
        lang_code=lang,
        back_text=back_text,
    )

    if lang == "fa":
        wait_text = (
            f"⏱ <b>دریافت خودکار کد فعال شد ({CODE_WATCH_DURATION_SECONDS} ثانیه)</b>\n\n"
            f"🧾 سفارش: <code>{escape_html(order.order_number)}</code>\n"
            f"📧 ایمیل شما: <code>{escape_html(parsed.email or '-')}</code>\n\n"
            f"اگر هنوز ایمیل را در https://muse.ai/ وارد نکرده‌اید همین الان وارد کنید (یا دکمه Resend بزنید).\n"
            f"به محض رسیدن کد، <b>به‌صورت خودکار همینجا برایتان ارسال می‌شود</b>!"
        )
    else:
        wait_text = (
            f"⏱ <b>Auto Get Code Active ({CODE_WATCH_DURATION_SECONDS} seconds)</b>\n\n"
            f"🧾 Order: <code>{escape_html(order.order_number)}</code>\n"
            f"📧 Your Email: <code>{escape_html(parsed.email or '-')}</code>\n\n"
            f"If you haven't entered the email on https://muse.ai/ yet, enter it now (or click Resend). "
            f"Your verification code will be sent here automatically as soon as it arrives!"
        )
    await _safe_edit_or_send(callback, wait_text, reply_markup=kb)
    await callback.answer(
        f"⏱ دریافت خودکار کد ({CODE_WATCH_DURATION_SECONDS}ث) شروع شد!"
        if lang == "fa"
        else f"⏱ Auto code check ({CODE_WATCH_DURATION_SECONDS}s) started!"
    )

    if bot_ref is None or not chat_id:
        return

    async def _watch_loop() -> None:
        try:
            for step in range(CODE_WATCH_MAX_STEPS):  # 10 checks * 5s = 50s max
                res = await fetch_inbox_verification_code(
                    parsed.inbox_url or "",
                    email=parsed.email,
                    attempts=1,
                )
                if res.found:
                    found_text = _format_code_result_message(
                        order_number=order.order_number,
                        email=parsed.email,
                        code=res.code,
                        raw_preview=res.raw_preview,
                        found=True,
                        lang=lang,
                    )
                    try:
                        await bot_ref.send_message(
                            chat_id=chat_id,
                            text=found_text,
                            reply_markup=kb,
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception as exc:
                        logger.warning("Failed sending watched code to chat %s: %s", chat_id, exc)
                    return
                if step < CODE_WATCH_MAX_STEPS - 1:
                    await asyncio.sleep(CODE_WATCH_POLL_INTERVAL_SECONDS)

            timeout_text = (
                f"⌛ <b>مهلت {CODE_WATCH_DURATION_SECONDS} ثانیه‌ای دریافت خودکار به پایان رسید و هنوز کدی دریافت نشد.</b>\n\n"
                f"📧 ایمیل شما: <code>{escape_html(parsed.email or '-')}</code>\n"
                f"ابتدا مطمئن شوید ایمیل را در https://muse.ai/ وارد کرده‌اید (یا دکمه <b>Resend</b> را بزنید)، سپس دوباره دکمه زیر را لمس کنید:"
                if lang == "fa"
                else f"⌛ <b>{CODE_WATCH_DURATION_SECONDS}-second auto code check ended without a code.</b>\n\n"
                f"📧 Your Email: <code>{escape_html(parsed.email or '-')}</code>\n"
                f"Make sure you entered the email on https://muse.ai/ (or tap <b>Resend</b>), then tap below to retry:"
            )
            try:
                await bot_ref.send_message(
                    chat_id=chat_id,
                    text=timeout_text,
                    reply_markup=kb,
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        finally:
            _ACTIVE_CODE_WATCHERS.pop(watch_key, None)
            _ACTIVE_USER_WATCHERS.pop(user.id, None)

    task = asyncio.create_task(_watch_loop(), name=f"muse_code_watch_{order.id}_{item_idx}")
    _ACTIVE_CODE_WATCHERS[watch_key] = task
    _ACTIVE_USER_WATCHERS[user.id] = task


__all__ = ["router"]
