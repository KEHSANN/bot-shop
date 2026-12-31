"""LootPaglu API async client and automated fulfillment service (ChatGPT & digital accounts)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import time
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.core.constants import Currency, SettingKey
from app.core.exceptions import ShopBotError, ValidationError
from app.core.logging import get_logger
from app.core.security import decrypt_secret, encrypt_secret, escape_html
from app.database.models import AppSetting, Product
from app.services.dtos import OrderDTO, ProductDetailDTO, ProductDTO, PurchaseRequestDTO, UserDTO

logger = get_logger(__name__)

DEFAULT_LOOTPAGLU_BASE_URL = "https://lootpaglu.in"
DEFAULT_LOOTPAGLU_CURRENCY: Literal["crypto", "inr"] = "crypto"
_ENC_PREFIX = "enc:"
_LOOTPAGLU_RATE_LIMIT_SECONDS = 0.36  # Docs: 3 requests/second per IP
_RATE_LOCK: asyncio.Lock | None = None
_LAST_REQUEST_MONO: float = 0.0


def _get_rate_lock() -> asyncio.Lock:
    global _RATE_LOCK
    if _RATE_LOCK is None:
        _RATE_LOCK = asyncio.Lock()
    return _RATE_LOCK


def _to_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    if value is None or value == "":
        return default
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default


def _to_optional_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def normalize_lootpaglu_currency(raw: str | None) -> Literal["crypto", "inr"]:
    val = (raw or "").strip().lower()
    if val in {"inr", "upi"}:
        return "inr"
    return "crypto"


class LootPagluAPIError(ShopBotError):
    """Raised when the LootPaglu API rejects a request or is unreachable."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        error_code: str = "upstream_error",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=error_code, details=details)
        self.status_code = status_code
        self.upstream_status = status_code
        self.error_code = error_code


class LootPagluProfileDTO(BaseModel):
    """Response DTO for GET /api/v1/me."""

    user_id: int = 0
    wallet_inr: Decimal = Decimal("0")
    wallet_crypto: Decimal = Decimal("0")
    total_spent: Decimal = Decimal("0")


class LootPagluPriceSlotDTO(BaseModel):
    """Quantity-based price tier returned by LootPaglu in ``slots``."""

    min_qty: int = 1
    max_qty: int | None = None
    upi_price: Decimal | None = None
    crypto_price: Decimal | None = None


class LootPagluServiceDTO(BaseModel):
    """Single service entry from GET /api/v1/products."""

    service_id: str
    name: str
    available_stock: int = 0
    requires_shein_verification: bool = False
    upi_price: Decimal | None = None
    crypto_price: Decimal | None = None
    slots: list[LootPagluPriceSlotDTO] = Field(default_factory=list)

    def resolve_unit_price(self, quantity: int, currency: Literal["crypto", "inr"]) -> Decimal | None:
        """Resolve effective per-unit upstream price for a quantity using ``slots`` or flat ``prices``."""
        qty = max(1, int(quantity))
        for slot in self.slots:
            if qty >= slot.min_qty and (slot.max_qty is None or qty <= slot.max_qty):
                val = slot.upi_price if currency == "inr" else slot.crypto_price
                if val is not None:
                    return val
        if self.slots:
            val = self.slots[0].upi_price if currency == "inr" else self.slots[0].crypto_price
            if val is not None:
                return val
        return self.upi_price if currency == "inr" else self.crypto_price


def is_full_warranty_chatgpt_product(product: ProductDTO | ProductDetailDTO | Product | None) -> bool:
    """Return True when a ChatGPT product represents a Full Warranty (FW) plan rather than No Warranty (NW)."""
    if product is None:
        return False
    slug = (getattr(product, "slug", None) or "").strip().lower()
    if any(tok in slug for tok in ("-fw", "_fw", "full-warranty", "full_warranty")):
        return True
    titles = getattr(product, "titles_json", None)
    if isinstance(titles, dict):
        combined = " ".join(str(v).lower() for v in titles.values() if v)
        if any(tok in combined for tok in ("(fw)", "full warranty", "فول گارانتی", "فول وارانتی")):
            if not any(tok in combined for tok in ("(nw)", "no warranty", "بدون گارانتی")):
                return True
    return False


def format_chatgpt_2fa_delivery_guide_html(
    *,
    lang: str = "fa",
    full_warranty: bool = False,
    include_2fa: bool = True,
    email_access_url: str | None = None,
) -> str:
    """Return the step-by-step ChatGPT Plus login guide (NW, GPay FW, or 2FA + Webmail FW) in HTML."""
    clean_mail_url = (email_access_url or "").strip()
    is_nyxuex = "nyxuex.cyou" in clean_mail_url.lower()

    if lang == "fa":
        if clean_mail_url:
            mail_guide = (
                "📬 <b>راهنمای دسترسی به ایمیل (سایت nyxuex.cyou):</b>\n"
                "۱. اگر هنگام ورود به کد ایمیلی نیاز داشتید، وارد سایت https://nyxuex.cyou/ شوید "
                "(برای انگلیسی کردن صفحه، بالا سمت راست روی <b>VI</b> بزنید تا به <b>EN</b> تغییر کند).\n"
                "۲. ایمیل بالا را در کادر اصلی وسط صفحه قرار دهید "
                "(برای این ایمیل نیازی به وارد کردن رمز ایمیل نیست — سایت خودکار صندوق ایمیل را پیدا می‌کند).\n"
                "۳. روی دکمه <b>Read OTP</b> (یا <b>Đọc OTP</b>) بزنید تا ایمیل‌ها و کد تأیید نمایش داده و خودکار کپی شوند.\n\n"
                if is_nyxuex
                else (
                    f"📬 <b>دسترسی به ایمیل:</b>\n"
                    f"در صورت نیاز به کد ایمیلی، وارد {escape_html(clean_mail_url)} شوید و با ایمیل بالا کد را دریافت کنید.\n\n"
                )
            )
            return (
                "📌 <b>راهنمای مرحله‌به‌مرحله ورود به اکانت چت‌جی‌پی‌تی پلاس:</b>\n"
                "۱. وارد سایت https://chatgpt.com/ شوید و روی دکمه ورود (<b>Log in</b>) بزنید.\n"
                "۲. گزینه ادامه با ایمیل (<b>Continue with email</b>) را انتخاب کنید و اصلاً روی ورود با گوگل کلیک نکنید.\n"
                "۳. <b>ایمیل و رمز عبور</b> بالا را وارد کنید.\n"
                "۴. در مرحله درخواست کد ۶ رقمی تأیید دو مرحله‌ای:\n"
                "   • وارد سایت https://2fa.cn/ (یا https://2fa.live/) شوید.\n"
                "   • <b>کد ۳۲ رقمی بالا</b> را کپی کرده و در کادر تولید کد قرار دهید.\n"
                "   • کد ۶ رقمی نمایش‌داده‌شده را در چت‌جی‌پی‌تی وارد کنید (کد به‌صورت خودکار تغییر می‌کند؛ اگر منقضی شد، جدیدترین کد را وارد کنید).\n\n"
                f"{mail_guide}"
                "⚠️ <b>قوانین و شرایط فول گارانتی (اشتراک یک‌ماهه):</b>\n"
                "• 🔒 <b>اطلاعات را تغییر ندهید:</b> ایمیل، رمز عبور و تنظیمات تأیید دو مرحله‌ای قبل از تحویل تست شده‌اند؛ دقیقاً به همان شکل تحویلی نگه دارید (هر مشکلی که بر اثر تغییر اطلاعات یا تأیید دو مرحله‌ای پیش بیاید شامل گارانتی نیست).\n"
                "• 🚫 <b>موارد خارج از گارانتی:</b> روش ورود اشتباه، استفاده از ابزارهای شخص ثالث غیرمجاز یا نقض قوانین Codex و قوانین رسمی OpenAI.\n"
                "• 💻 <b>نکته بخش Codex:</b> در صورت نیاز به تأیید شماره موبایل در بخش Codex، طبق راهنمای صفحه تأیید اقدام کنید (می‌توانید از <b>نامبرلند</b> شماره مجازی چت‌جی‌پی‌تی بگیرید — کشور <b>شیلی</b> تست شده و اوکی است).\n"
                "• 🚨 <b>بسیار مهم — پشتیبان‌گیری از اطلاعات: حتماً همیشه از چت‌ها و فایل‌های مهم خود نسخه پشتیبان تهیه کنید!</b>"
            )

        step5 = (
            "۵. در مرحله کد ۶ رقمی <b>2FA / Authenticator</b>:\n"
            "   • وارد سایت https://2fa.live/ شوید، <b>کلید 2FA بالا</b> را در کادر وارد کرده و <b>Submit</b> را بزنید؛ کد ۶ رقمی (هر ۳۰ ثانیه تغییر می‌کند) نمایش داده می‌شود؛ آن را در ChatGPT وارد کنید.\n"
            "   • پیشنهاد می‌شود کلید 2FA را در Google Authenticator / 2FAS / Bitwarden ذخیره کنید.\n\n"
            if include_2fa
            else "\n"
        )
        header = (
            "📌 <b>راهنمای مرحله‌به‌مرحله ورود به اکانت ChatGPT Plus:</b>\n"
            "۱. وارد سایت https://chatgpt.com/ (یا اپلیکیشن رسمی ChatGPT) شوید و روی <b>Log in</b> بزنید.\n"
            "۲. <b>ایمیل بالا را به‌صورت دستی</b> تایپ کرده و <b>Continue</b> را بزنید.\n"
            "   ⚠️ <b>اصلاً روی «Continue with Google» کلیک نکنید!</b> همیشه فقط با ایمیل و رمز عبور وارد شوید.\n"
            "۳. اگر OpenAI به‌جای رمز عبور پیشنهاد ارسال کد به ایمیل داد، روی <b>«Continue with password»</b> (یا Use password / Try another way) بزنید.\n"
            "۴. <b>رمز عبور بالا</b> را وارد کنید.\n"
            f"{step5}"
        )
        if full_warranty:
            return header + (
                "⚠️ <b>قوانین و شرایط گارانتی (ChatGPT Plus 1M — GPay FW):</b>\n"
                "• 🛡️ <b>فول گارانتی ۳۰ روزه (Full Warranty):</b> پرداخت رسمی با Google Pay (GPay) — شامل پوشش <b>از کار افتادن اکانت (Dead)</b> یا <b>پریدن اشتراک (Package Drop)</b> با تعویض یا رفع مشکل.\n"
                "• 🚫 <b>استفاده از 9Router اکیداً ممنوع:</b> استفاده از 9Router بلافاصله گارانتی را باطل می‌کند.\n"
                "• 🔄 <b>تغییر 2FA مجاز است (با احتیاط):</b> تغییر دادن 2FA مجاز است، اما اگر به‌دلیل تغییر اشتباه، اکانت قفل (Lockout) شود شامل گارانتی نخواهد بود.\n"
                "• 💻 <b>استفاده از Codex:</b> دسترسی آزاد به Codex — در صورت نیاز به تأیید پیامکی، شماره خودتان را لینک کنید (از <b>نامبرلند</b> شماره مجازی ChatGPT بگیرید — کشور <b>شیلی</b> تست شده و اوکی است).\n"
                "• 🚨 <b>بسیار مهم — بکاپ اطلاعات: حتماً همیشه از چت‌ها و فایل‌های مهم خود نسخه پشتیبان (Backup) داشته باشید!</b>"
            )
        return header + (
            "⚠️ <b>قوانین و نکات مهم (ChatGPT Plus Pix — NW):</b>\n"
            "• <b>بدون گارانتی (Strictly NW):</b> اکانت اختصاصی (Private / Non-SMS) بدون دسترسی به ایمیل اصلی است و پس از تحویل امکان تعویض یا عودت وجه ندارد.\n"
            "• <b>تنظیمات را تغییر ندهید:</b> به هیچ وجه ایمیل، رمز عبور یا 2FA را تغییر ندهید/غیرفعال نکنید (باعث قفل شدن اکانت یا درخواست تأیید ایمیل می‌شود).\n"
            "• <b>خروج از سایر دستگاه‌ها:</b> بلافاصله پس از ورود، گزینه <b>Log out of all devices</b> را بزنید و فقط روی <b>یک دستگاه</b> استفاده کنید.\n"
            "• 💻 <b>نکته Codex:</b> اکانت بدون شماره (Non-SMS) است؛ اگر Codex تأیید پیامکی خواست، می‌توانید شماره خودتان را لینک کنید (از <b>نامبرلند</b> شماره مجازی ChatGPT بگیرید — کشور <b>شیلی</b> تست شده و اوکی است).\n"
            "• 🚨 <b>بسیار مهم — بکاپ اطلاعات: حتماً همیشه از چت‌ها و فایل‌های مهم خود نسخه پشتیبان (Backup) داشته باشید!</b>"
        )

    if clean_mail_url:
        mail_guide_en = (
            "📬 <b>How to Access the Email Inbox (nyxuex.cyou):</b>\n"
            "1. If you ever need an email verification code, open https://nyxuex.cyou/ "
            "(optional: click <b>VI</b> at the top-right to switch to <b>EN</b>).\n"
            "2. Paste your delivered email above into the main <b>Mailbox credentials</b> box "
            "(no email password is required for iCloud aliases — it locates the mailbox automatically).\n"
            "3. Click <b>Read OTP</b> (<b>Đọc OTP</b>) to view inbox messages and auto-copy the verification code.\n\n"
            if is_nyxuex
            else (
                f"📬 <b>Email Inbox Access:</b>\n"
                f"If an email code is needed, open {escape_html(clean_mail_url)} and check the delivered email.\n\n"
            )
        )
        return (
            "📌 <b>How to Log In (Step-by-Step — ChatGPT Plus):</b>\n"
            "1. Go to https://chatgpt.com/ and select <b>Log in</b>.\n"
            "2. Choose to <b>Continue with email</b> (do NOT click «Continue with Google»).\n"
            "3. Enter the delivered <b>Email</b> and <b>Password</b> above.\n"
            "4. When prompted for a 6-digit <b>2FA</b> verification code:\n"
            "   • Open https://2fa.cn/ (or https://2fa.live/).\n"
            "   • Copy the <b>32-character 2FA Secret</b> above and paste it into the code generator.\n"
            "   • Enter the displayed 6-digit code in ChatGPT (the code refreshes automatically; if it expires, use the latest code).\n\n"
            f"{mail_guide_en}"
            "⚠️ <b>Warranty &amp; Product Notes (ChatGPT Plus — 1M FW):</b>\n"
            "• 🔒 <b>Keep Details Unchanged:</b> Login details are tested before delivery. Keep email, password, and 2FA settings exactly as delivered.\n"
            "• 🚫 <b>Warranty Exclusions:</b> Excludes issues from changing login/2FA settings, incorrect login methods, or violating Codex rules (including unauthorized third-party tools) and OpenAI Terms of Use.\n"
            "• 💻 <b>Codex Note:</b> If Codex asks for phone verification, follow the instructions shown on screen.\n"
            "• 🚨 <b>IMPORTANT — BACK UP YOUR DATA: Always keep an external backup of all important chats and files!</b>"
        )

    step5_en = (
        "5. When asked for the 6-digit <b>2FA / Authenticator</b> code:\n"
        "   • Open https://2fa.live/, paste your <b>2FA Secret Key</b> above, click <b>Submit</b> &amp; enter the 6-digit code (changes every 30s).\n"
        "   • Save the 2FA Secret Key in Google Authenticator / 2FAS / Bitwarden for future logins.\n\n"
        if include_2fa
        else "\n"
    )
    header_en = (
        "📌 <b>How to Log In (Step-by-Step — ChatGPT Plus):</b>\n"
        "1. Go to https://chatgpt.com/ (or official ChatGPT app) &amp; click <b>Log in</b>.\n"
        "2. Type your delivered <b>Email</b> manually &amp; click <b>Continue</b>.\n"
        "   ⚠️ <b>Do NOT click «Continue with Google»</b> — always use standard email + password login.\n"
        "3. If OpenAI offers an email one-time code instead of a password, click <b>«Continue with password»</b> (or Use password / Try another way).\n"
        "4. Enter your delivered <b>Password</b>.\n"
        f"{step5_en}"
    )
    if full_warranty:
        return header_en + (
            "⚠️ <b>Important Guidelines &amp; Full Warranty (30 Days — GPay FW):</b>\n"
            "• 🛡️ <b>30-Day Full Warranty (FW):</b> Paid via Official Google Pay (GPay) — covers <b>DEAD accounts</b> or <b>PACKAGE DROPS</b> with replacement or fix.\n"
            "• 🚫 <b>9Router Strictly Prohibited:</b> Using 9Router voids warranty instantly.\n"
            "• 🔄 <b>2FA Changes Permitted:</b> You may change 2FA carefully, but user-induced lockout is not covered under warranty.\n"
            "• 💻 <b>Codex Access:</b> Freely use Codex (phone verification by customer if requested).\n"
            "• 🚨 <b>IMPORTANT — BACK UP YOUR DATA: Always keep an external backup of all important chats and files!</b>"
        )
    return header_en + (
        "⚠️ <b>Important Rules &amp; No Warranty (NW) Policy:</b>\n"
        "• <b>Strictly NO WARRANTY (NW):</b> 100% Private (Non-SMS), original webmail not included; no replacement or refund after delivery.\n"
        "• <b>Do NOT Change Settings:</b> Never change email, password, or disable 2FA (can lock the account or trigger email verification).\n"
        "• <b>Single Device Only:</b> Immediately click <b>Log out of all devices</b> after login and use on one device only.\n"
        "• 💻 <b>Codex Note:</b> Non-SMS account — if Codex ever asks for SMS verification, simply link your own phone number.\n"
        "• 🚨 <b>IMPORTANT — BACK UP YOUR DATA: Always keep an external backup of all important chats and files!</b>"
    )


class LootPagluOrderResultDTO(BaseModel):
    """Response DTO for POST /api/v1/order."""

    status: str = "success"
    message: str = ""
    success: bool = True
    order_id: str = ""
    service_id: str = ""
    quantity: int = 1
    currency: str = "crypto"
    total_cost: Decimal = Decimal("0")
    amount_deducted: Decimal = Decimal("0")
    new_balance: Decimal | None = None
    products: list[str] = Field(default_factory=list)


class LootPagluOrderHistoryItemDTO(BaseModel):
    """Single order record from GET /api/v1/orders or GET /api/v1/order/{id}."""

    order_id: str
    service: str = ""
    quantity: int = 1
    amount: Decimal = Decimal("0")
    status: str = ""
    delivered_products: list[str] = Field(default_factory=list)


class LootPagluOrdersPageDTO(BaseModel):
    """Paginated response DTO for GET /api/v1/orders."""

    page: int = 1
    limit: int = 50
    total_orders: int = 0
    total_pages: int = 1
    orders: list[LootPagluOrderHistoryItemDTO] = Field(default_factory=list)


class LootPagluStatsDTO(BaseModel):
    """Response DTO for GET /api/v1/stats."""

    deposits: dict[str, Decimal] = Field(default_factory=dict)
    sales: dict[str, Decimal] = Field(default_factory=dict)
    products_breakdown: list[dict[str, Any]] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class LootPagluProductSpec:
    """Fulfillment specification binding a shop product to a LootPaglu service."""

    service_id: str | None  # Explicit service_id like "Paglu_1", or None to read from app_settings
    setting_slot: str | None  # e.g. "chatgpt" -> SettingKey.LOOTPAGLU_CHATGPT_SERVICE_ID
    currency_override: Literal["crypto", "inr"] | None = None
    max_qty: int = 20
    label: str = "LootPaglu Auto Product"


@dataclass(frozen=True, slots=True)
class LootPagluFulfillmentOutcome:
    """Result returned after atomic wallet deduction and instant LootPaglu order fulfillment."""

    order: OrderDTO
    delivered_items: list[str]
    new_balance: Decimal
    upstream_order: LootPagluOrderResultDTO


def detect_lootpaglu_product_spec(product: ProductDTO | ProductDetailDTO) -> LootPagluProductSpec | None:
    """Return LootPagluProductSpec if the product is fulfilled via LootPaglu API.

    Supported ``manual_prompt_key`` values:
    - ``lootpaglu_api:chatgpt`` (or ``lootpaglu_api:chatgpt:crypto`` / ``lootpaglu_api:chatgpt:inr``)
      -> resolves ``service_id`` from ``app_settings.lootpaglu_chatgpt_service_id``
    - ``lootpaglu_api:<service_id>`` (or ``lootpaglu_api:<service_id>:crypto|inr``)
      -> pins an exact LootPaglu ``service_id`` (e.g. ``lootpaglu_api:Paglu_1``)
    """
    prompt_key_raw = (getattr(product, "manual_prompt_key", None) or "").strip()
    prompt_key_low = prompt_key_raw.lower()
    slug = (getattr(product, "slug", None) or "").strip().lower()

    if prompt_key_low.startswith("lootpaglu_api:"):
        rest = prompt_key_raw[len("lootpaglu_api:") :].strip()
        if not rest:
            return LootPagluProductSpec(
                service_id=None,
                setting_slot="chatgpt",
                label="LootPaglu ChatGPT API",
            )
        parts = [p.strip() for p in rest.split(":") if p.strip()]
        target = parts[0]
        currency_override: Literal["crypto", "inr"] | None = None
        if len(parts) >= 2 and parts[1].lower() in {"crypto", "inr"}:
            currency_override = normalize_lootpaglu_currency(parts[1])

        if target.lower() == "chatgpt":
            return LootPagluProductSpec(
                service_id=None,
                setting_slot="chatgpt",
                currency_override=currency_override,
                label="LootPaglu ChatGPT API",
            )
        return LootPagluProductSpec(
            service_id=target,
            setting_slot=None,
            currency_override=currency_override,
            label=f"LootPaglu ({target})",
        )

    if slug in {"chatgpt-api-test", "chatgpt-lootpaglu", "chatgpt-api"}:
        return LootPagluProductSpec(
            service_id=None,
            setting_slot="chatgpt",
            label="LootPaglu ChatGPT API",
        )
    return None


def encrypt_lootpaglu_api_key(raw_key: str, encryption_key: str) -> str:
    cleaned = (raw_key or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(_ENC_PREFIX):
        return cleaned
    if encryption_key:
        return f"{_ENC_PREFIX}{encrypt_secret(cleaned, encryption_key)}"
    return cleaned


def decrypt_lootpaglu_api_key(stored_value: str, encryption_key: str) -> str:
    cleaned = (stored_value or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(_ENC_PREFIX):
        token = cleaned[len(_ENC_PREFIX) :]
        if not encryption_key:
            return ""
        try:
            return decrypt_secret(token, encryption_key).strip()
        except Exception as exc:
            logger.warning("Failed to decrypt stored lootpaglu_api_key: %s", exc)
            return ""
    return cleaned


def mask_lootpaglu_api_key(raw_key: str) -> str:
    cleaned = (raw_key or "").strip()
    if not cleaned:
        return "Not configured"
    if len(cleaned) <= 8:
        return "•" * len(cleaned)
    return f"{cleaned[:5]}••••••{cleaned[-4:]}"


def localize_lootpaglu_error(error_code: str, *, lang: str = "fa", fallback: str = "") -> str:
    """Return a customer-friendly localized message for LootPaglu API errors."""
    code = (error_code or "").strip().lower()
    if lang == "fa":
        fa_map = {
            "not_configured": "سرویس تحویل خودکار ChatGPT (LootPaglu) هنوز پیکربندی نشده است. مبلغی از کیف پول شما کسر نشده است؛ لطفاً با پشتیبانی تماس بگیرید.",
            "service_not_configured": "شناسه سرویس ChatGPT در پنل ادمین هنوز انتخاب نشده است. مبلغی از کیف پول شما کسر نشده است؛ لطفاً به پشتیبانی اطلاع دهید.",
            "unauthorized": "کلید API سرویس تأمین‌کننده معتبر نیست. مبلغی از حساب شما کسر نشده است؛ لطفاً به پشتیبانی اطلاع دهید.",
            "insufficient_balance": "موجودی فعلی تأمین‌کننده برای این تعداد کافی نیست. مبلغی از حساب شما کسر نشده است؛ لطفاً بعداً تلاش کنید یا به پشتیبانی اطلاع دهید.",
            "out_of_stock": "موجودی این اکانت در تأمین‌کننده موقتاً به اتمام رسیده است. مبلغی از حساب شما کسر نشده (یا به‌صورت کامل برگشت داده شد).",
            "service_not_found": "سرویس متصل‌شده در تأمین‌کننده یافت نشد یا غیرفعال است. مبلغی از حساب شما کسر نشده است.",
            "rate_limited": "ترافیک درخواست‌ها موقتاً بالاست. لطفاً چند ثانیه دیگر مجدداً تلاش کنید (مبلغ شما برگشت داده شد).",
            "service_unavailable": "سرویس تأمین‌کننده موقتاً متوقف است. لطفاً کمی بعد دوباره تلاش کنید (مبلغی کسر نشد).",
            "timeout": "پاسخ تأمین‌کننده با تأخیر مواجه شد و سفارش لغو گردید. مبلغ شما به‌صورت کامل به کیف پول برگشت داده شد.",
        }
        return fa_map.get(
            code,
            fallback
            or "تحویل خودکار سفارش از تأمین‌کننده ناموفق بود و مبلغ شما به‌صورت کامل به کیف پول برگشت داده شد. لطفاً کمی بعد دوباره تلاش کنید.",
        )

    en_map = {
        "not_configured": "Automated ChatGPT API delivery (LootPaglu) is not configured yet. Your balance was not charged.",
        "service_not_configured": "ChatGPT upstream service ID is not linked in admin settings yet. Your balance was not charged.",
        "unauthorized": "Upstream API authentication failed. Your wallet was not charged; please contact support.",
        "insufficient_balance": "Upstream supplier balance is temporarily insufficient. Your wallet was not charged.",
        "out_of_stock": "This product is temporarily out of stock upstream. Your payment was not charged or has been refunded.",
        "service_not_found": "Linked upstream service was not found or is disabled. Your balance was not charged.",
        "rate_limited": "Upstream rate limit reached. Please retry in a few seconds (your payment was refunded).",
        "service_unavailable": "Upstream API is temporarily paused. Please try again shortly (your payment was refunded).",
        "timeout": "Upstream supplier timed out. Your payment was automatically refunded to your wallet.",
    }
    return en_map.get(
        code,
        fallback
        or "Automated order fulfillment failed upstream and your wallet payment was refunded. Please retry shortly.",
    )


class LootPagluClient:
    """Async httpx client for the LootPaglu API (https://lootpaglu.in)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_LOOTPAGLU_BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 45.0,
        enforce_rate_limit: bool = True,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.base_url = (base_url or DEFAULT_LOOTPAGLU_BASE_URL).strip().rstrip("/")
        self._transport = transport
        self._timeout = httpx.Timeout(
            connect=10.0,
            read=timeout_seconds,
            write=15.0,
            pool=10.0,
        )
        self._enforce_rate_limit = enforce_rate_limit and transport is None

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "ShopBot-LootPaglu/1.0",
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    @staticmethod
    def _classify_error(status_code: int, message: str, *, path: str = "") -> str:
        msg_low = (message or "").lower()
        if status_code == 401:
            return "unauthorized"
        if status_code == 429:
            return "rate_limited"
        if status_code == 503:
            return "service_unavailable"
        if status_code == 404:
            if "/order/" in path:
                return "order_not_found"
            return "service_not_found"
        if "insufficient" in msg_low and ("balance" in msg_low or "wallet" in msg_low or "fund" in msg_low):
            return "insufficient_balance"
        if "out of stock" in msg_low or "available" in msg_low and "stock" in msg_low:
            return "out_of_stock"
        if "not found" in msg_low and "service" in msg_low:
            return "service_not_found"
        if "not found" in msg_low and "order" in msg_low:
            return "order_not_found"
        return f"http_{status_code}" if status_code else "order_failed"

    @classmethod
    def _extract_error(cls, response: httpx.Response, *, path: str = "") -> tuple[str, str]:
        msg = response.text[:240] if response.text else f"HTTP {response.status_code}"
        try:
            payload = response.json()
            if isinstance(payload, dict):
                raw_msg = payload.get("error") or payload.get("message") or payload.get("detail")
                if isinstance(raw_msg, str) and raw_msg.strip():
                    msg = raw_msg.strip()
        except Exception:
            pass
        code = cls._classify_error(response.status_code, msg, path=path)
        return code, msg

    async def _throttle(self) -> None:
        if not self._enforce_rate_limit:
            return
        global _LAST_REQUEST_MONO
        async with _get_rate_lock():
            now = time.monotonic()
            wait_sec = (_LAST_REQUEST_MONO + _LOOTPAGLU_RATE_LIMIT_SECONDS) - now
            if wait_sec > 0:
                await asyncio.sleep(wait_sec)
            _LAST_REQUEST_MONO = time.monotonic()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        retry_on_timeout: bool = False,
    ) -> dict[str, Any]:
        if not self.api_key:
            raise LootPagluAPIError(
                "LootPaglu API key is not configured",
                status_code=0,
                error_code="not_configured",
            )

        url = f"{self.base_url}{path}"
        attempts = 2 if retry_on_timeout else 1
        last_exc: Exception | None = None

        async with httpx.AsyncClient(
            timeout=self._timeout,
            transport=self._transport,
            follow_redirects=True,
        ) as client:
            for attempt in range(attempts):
                await self._throttle()
                try:
                    resp = await client.request(
                        method,
                        url,
                        headers=self._headers(idempotency_key=idempotency_key),
                        json=json_body,
                        params=params,
                    )
                except httpx.TimeoutException as exc:
                    last_exc = exc
                    if attempt + 1 < attempts:
                        logger.warning(
                            "LootPaglu %s %s timed out; retrying once with same Idempotency-Key",
                            method,
                            path,
                        )
                        await asyncio.sleep(1.0)
                        continue
                    raise LootPagluAPIError(
                        "LootPaglu API request timed out",
                        status_code=504,
                        error_code="timeout",
                    ) from exc
                except httpx.HTTPError as exc:
                    raise LootPagluAPIError(
                        f"LootPaglu API network error: {exc}",
                        status_code=502,
                        error_code="network_error",
                    ) from exc

                if resp.status_code >= 400:
                    err_code, err_msg = self._extract_error(resp, path=path)
                    raise LootPagluAPIError(err_msg, status_code=resp.status_code, error_code=err_code)

                try:
                    data = resp.json()
                except Exception as exc:
                    raise LootPagluAPIError(
                        f"Invalid JSON response from LootPaglu API (HTTP {resp.status_code})",
                        status_code=resp.status_code,
                        error_code="invalid_response",
                    ) from exc

                if not isinstance(data, dict):
                    raise LootPagluAPIError(
                        "Unexpected response format from LootPaglu API",
                        status_code=resp.status_code,
                        error_code="invalid_response",
                    )

                if data.get("success") is False or (data.get("error") and not data.get("products")):
                    err_msg = str(data.get("error") or data.get("message") or "Order failed")
                    err_code = self._classify_error(resp.status_code, err_msg, path=path)
                    raise LootPagluAPIError(err_msg, status_code=resp.status_code, error_code=err_code)

                return data

        raise LootPagluAPIError(
            f"LootPaglu request failed: {last_exc}",
            status_code=504,
            error_code="timeout",
        )

    async def get_me(self) -> LootPagluProfileDTO:
        """GET /api/v1/me — fetch profile & wallet balances (INR + Crypto)."""
        data = await self._request("GET", "/api/v1/me")
        return LootPagluProfileDTO(
            user_id=int(data.get("userId") or data.get("user_id") or 0),
            wallet_inr=_to_decimal(data.get("wallet_inr")),
            wallet_crypto=_to_decimal(data.get("wallet_crypto")),
            total_spent=_to_decimal(data.get("total_spent")),
        )

    async def list_products(self) -> list[LootPagluServiceDTO]:
        """GET /api/v1/products — list all API-enabled products with stock & prices."""
        data = await self._request("GET", "/api/v1/products")
        raw_services = data.get("services") or data.get("products") or []
        if not isinstance(raw_services, list):
            return []
        result: list[LootPagluServiceDTO] = []
        for item in raw_services:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("service_id") or "").strip()
            if not sid:
                continue
            prices = item.get("prices") if isinstance(item.get("prices"), dict) else {}
            parsed_slots: list[LootPagluPriceSlotDTO] = []
            raw_slots = item.get("slots")
            if isinstance(raw_slots, list):
                for s_item in raw_slots:
                    if not isinstance(s_item, dict):
                        continue
                    parsed_slots.append(
                        LootPagluPriceSlotDTO(
                            min_qty=int(s_item.get("min") or 1),
                            max_qty=(int(s_item["max"]) if s_item.get("max") is not None else None),
                            upi_price=_to_optional_decimal(s_item.get("upiPrice")),
                            crypto_price=_to_optional_decimal(s_item.get("cryptoPrice")),
                        )
                    )
            upi_price = _to_optional_decimal(prices.get("upiPrice") if prices else item.get("upiPrice"))
            crypto_price = _to_optional_decimal(prices.get("cryptoPrice") if prices else item.get("cryptoPrice"))
            if upi_price is None and parsed_slots:
                upi_price = parsed_slots[0].upi_price
            if crypto_price is None and parsed_slots:
                crypto_price = parsed_slots[0].crypto_price
            result.append(
                LootPagluServiceDTO(
                    service_id=sid,
                    name=str(item.get("name") or sid).strip(),
                    available_stock=int(item.get("available_stock") or 0),
                    requires_shein_verification=bool(item.get("requires_shein_verification", False)),
                    upi_price=upi_price,
                    crypto_price=crypto_price,
                    slots=parsed_slots,
                )
            )
        return result

    async def place_order(
        self,
        *,
        service_id: str,
        quantity: int,
        currency: Literal["crypto", "inr"] = "crypto",
        idempotency_key: str,
    ) -> LootPagluOrderResultDTO:
        """POST /api/v1/order — place an automated order with Idempotency-Key."""
        sid = (service_id or "").strip()
        if not sid:
            raise LootPagluAPIError("Missing service_id", status_code=400, error_code="service_not_configured")
        qty = int(quantity)
        if qty < 1:
            raise LootPagluAPIError("quantity must be >= 1", status_code=400, error_code="invalid_quantity")
        cur = normalize_lootpaglu_currency(currency)

        data = await self._request(
            "POST",
            "/api/v1/order",
            json_body={
                "service_id": sid,
                "quantity": qty,
                "currency": cur,
            },
            idempotency_key=idempotency_key,
            retry_on_timeout=True,
        )

        raw_products = data.get("products") or data.get("delivered_products") or []
        items: list[str] = []
        if isinstance(raw_products, list):
            for entry in raw_products:
                text = str(entry).strip() if not isinstance(entry, dict) else str(entry)
                if text:
                    items.append(text)
        elif isinstance(raw_products, str) and raw_products.strip():
            items.append(raw_products.strip())

        return LootPagluOrderResultDTO(
            status=str(data.get("status") or "success"),
            message=str(data.get("message") or ""),
            success=bool(data.get("success", True)),
            order_id=str(data.get("order_id") or ""),
            service_id=str(data.get("service_id") or sid),
            quantity=int(data.get("quantity") or qty),
            currency=str(data.get("currency") or cur),
            total_cost=_to_decimal(data.get("total_cost")),
            amount_deducted=_to_decimal(data.get("amountDeducted") or data.get("total_cost")),
            new_balance=_to_optional_decimal(data.get("new_balance")),
            products=items,
        )

    async def list_orders(self, *, page: int = 1, limit: int = 20) -> LootPagluOrdersPageDTO:
        """GET /api/v1/orders?page=...&limit=... (max limit=200)."""
        safe_page = max(1, int(page))
        safe_limit = max(1, min(int(limit), 200))
        data = await self._request("GET", "/api/v1/orders", params={"page": safe_page, "limit": safe_limit})
        raw_orders = data.get("orders") or []
        orders: list[LootPagluOrderHistoryItemDTO] = []
        if isinstance(raw_orders, list):
            for item in raw_orders:
                if not isinstance(item, dict):
                    continue
                delivered_raw = item.get("delivered_products") or item.get("products") or []
                delivered = (
                    [str(x).strip() for x in delivered_raw if str(x).strip()]
                    if isinstance(delivered_raw, list)
                    else []
                )
                orders.append(
                    LootPagluOrderHistoryItemDTO(
                        order_id=str(item.get("order_id") or ""),
                        service=str(item.get("service") or ""),
                        quantity=int(item.get("quantity") or 1),
                        amount=_to_decimal(item.get("amount")),
                        status=str(item.get("status") or ""),
                        delivered_products=delivered,
                    )
                )
        return LootPagluOrdersPageDTO(
            page=int(data.get("page") or safe_page),
            limit=int(data.get("limit") or safe_limit),
            total_orders=int(data.get("total_orders") or len(orders)),
            total_pages=int(data.get("total_pages") or 1),
            orders=orders,
        )

    async def get_order(self, order_id: str) -> LootPagluOrderHistoryItemDTO:
        """GET /api/v1/order/{id} — fetch details & delivered products for a specific order."""
        oid = (order_id or "").strip()
        if not oid:
            raise LootPagluAPIError("Order ID is required", status_code=400, error_code="order_not_found")
        data = await self._request("GET", f"/api/v1/order/{quote(oid, safe='')}")
        raw_order = data.get("order") if isinstance(data.get("order"), dict) else data
        if not isinstance(raw_order, dict) or not raw_order.get("order_id"):
            raise LootPagluAPIError("Order not found", status_code=404, error_code="order_not_found")
        delivered_raw = raw_order.get("delivered_products") or raw_order.get("products") or []
        delivered = (
            [str(x).strip() for x in delivered_raw if str(x).strip()]
            if isinstance(delivered_raw, list)
            else []
        )
        return LootPagluOrderHistoryItemDTO(
            order_id=str(raw_order.get("order_id") or oid),
            service=str(raw_order.get("service") or ""),
            quantity=int(raw_order.get("quantity") or 1),
            amount=_to_decimal(raw_order.get("amount")),
            status=str(raw_order.get("status") or ""),
            delivered_products=delivered,
        )

    async def get_stats(self) -> LootPagluStatsDTO:
        """GET /api/v1/stats — account deposits, sales, and per-product breakdown."""
        data = await self._request("GET", "/api/v1/stats")
        deposits = {
            str(k): _to_decimal(v)
            for k, v in (data.get("deposits") or {}).items()
            if isinstance(data.get("deposits"), dict)
        }
        sales = {
            str(k): _to_decimal(v)
            for k, v in (data.get("sales") or {}).items()
            if isinstance(data.get("sales"), dict)
        }
        breakdown = data.get("products_breakdown") if isinstance(data.get("products_breakdown"), list) else []
        return LootPagluStatsDTO(
            deposits=deposits,
            sales=sales,
            products_breakdown=[x for x in breakdown if isinstance(x, dict)],
        )


class LootPagluIntegrationService:
    """High-level runtime service wiring LootPagluClient with ShopService, AppSettings, and Bot alerts."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        *,
        settings: Settings | None = None,
        client_override: LootPagluClient | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._client_override = client_override

    async def resolve_config(self) -> tuple[str, str, Literal["crypto", "inr"], str]:
        """Resolve active (base_url, plaintext_api_key, default_currency, chatgpt_service_id)."""
        base_url = (self._settings.LOOTPAGLU_API_BASE_URL or DEFAULT_LOOTPAGLU_BASE_URL).strip()
        api_key = (self._settings.LOOTPAGLU_API_KEY or "").strip()
        currency = normalize_lootpaglu_currency(self._settings.LOOTPAGLU_DEFAULT_CURRENCY)
        chatgpt_service_id = (self._settings.LOOTPAGLU_CHATGPT_SERVICE_ID or "").strip()

        if self._session_factory is not None:
            try:
                async with self._session_factory() as session:
                    rows = (
                        await session.execute(
                            select(AppSetting.key, AppSetting.value).where(
                                AppSetting.key.in_(
                                    [
                                        SettingKey.LOOTPAGLU_API_BASE_URL.value,
                                        SettingKey.LOOTPAGLU_API_KEY.value,
                                        SettingKey.LOOTPAGLU_DEFAULT_CURRENCY.value,
                                        SettingKey.LOOTPAGLU_CHATGPT_SERVICE_ID.value,
                                    ]
                                )
                            )
                        )
                    ).all()
                    db_map = {str(k): str(v or "") for k, v in rows}
                    if db_map.get(SettingKey.LOOTPAGLU_API_BASE_URL.value, "").strip():
                        base_url = db_map[SettingKey.LOOTPAGLU_API_BASE_URL.value].strip()
                    db_key = db_map.get(SettingKey.LOOTPAGLU_API_KEY.value, "").strip()
                    if db_key:
                        decrypted = decrypt_lootpaglu_api_key(db_key, self._settings.ENCRYPTION_KEY)
                        if decrypted:
                            api_key = decrypted
                    if db_map.get(SettingKey.LOOTPAGLU_DEFAULT_CURRENCY.value, "").strip():
                        currency = normalize_lootpaglu_currency(
                            db_map[SettingKey.LOOTPAGLU_DEFAULT_CURRENCY.value]
                        )
                    if db_map.get(SettingKey.LOOTPAGLU_CHATGPT_SERVICE_ID.value, "").strip():
                        chatgpt_service_id = db_map[SettingKey.LOOTPAGLU_CHATGPT_SERVICE_ID.value].strip()
            except Exception as exc:
                logger.warning("Could not load LootPaglu API settings from DB: %s", exc)

        return base_url.rstrip("/"), api_key, currency, chatgpt_service_id

    async def get_client(self) -> LootPagluClient:
        if self._client_override is not None:
            return self._client_override
        base_url, api_key, _cur, _sid = await self.resolve_config()
        return LootPagluClient(api_key=api_key, base_url=base_url)

    async def get_status_summary(self) -> dict[str, Any]:
        """Return config status, live /api/v1/me balances, and linked ChatGPT service info."""
        base_url, _api_key, default_currency, chatgpt_service_id = await self.resolve_config()
        client = await self.get_client()
        summary: dict[str, Any] = {
            "base_url": client.base_url if self._client_override else base_url,
            "configured": bool(client.api_key),
            "masked_key": mask_lootpaglu_api_key(client.api_key),
            "default_currency": default_currency,
            "chatgpt_service_id": chatgpt_service_id,
            "profile": None,
            "linked_service": None,
            "services_count": None,
            "error": None,
        }
        if not client.api_key:
            return summary

        try:
            summary["profile"] = await client.get_me()
        except Exception as exc:
            summary["error"] = str(exc)
            return summary

        try:
            services = await client.list_products()
            summary["services_count"] = len(services)
            if chatgpt_service_id:
                summary["linked_service"] = next(
                    (s for s in services if s.service_id == chatgpt_service_id),
                    None,
                )
        except Exception as exc:
            summary["error"] = str(exc)

        return summary

    @staticmethod
    async def _notify_admins(bot: Any | None, settings: Settings | None, html_text: str) -> None:
        if bot is None:
            return
        cfg = settings or get_settings()
        for admin_id in cfg.admin_ids:
            try:
                await bot.send_message(chat_id=admin_id, text=html_text, parse_mode="HTML")
            except Exception as exc:
                logger.warning("Failed sending LootPaglu admin alert to %s: %s", admin_id, exc)

    async def fulfill_order(
        self,
        *,
        shop_service: Any,
        user: UserDTO,
        product: ProductDetailDTO,
        spec: LootPagluProductSpec,
        quantity: int,
        currency: Currency,
        lang: str,
        bot: Any | None = None,
        settings: Settings | None = None,
    ) -> LootPagluFulfillmentOutcome:
        """Pre-check live stock/balance, atomically debit wallet, order via LootPaglu, and refund on failure."""
        if quantity < 1 or quantity > spec.max_qty:
            if lang == "fa":
                raise ValidationError(f"تعداد مجاز برای این محصول بین ۱ تا {spec.max_qty} است.")
            raise ValidationError(f"Quantity must be between 1 and {spec.max_qty}.")

        _base_url, _api_key, default_currency, chatgpt_service_id = await self.resolve_config()
        client = await self.get_client()
        if not client.api_key:
            raise ValidationError(localize_lootpaglu_error("not_configured", lang=lang))

        service_id = (spec.service_id or (chatgpt_service_id if spec.setting_slot == "chatgpt" else "")).strip()
        if not service_id:
            await self._notify_admins(
                bot,
                settings,
                f"⚠️ <b>LootPaglu Service ID Not Linked</b>\n"
                f"Customer User #{user.id} tried to buy <code>{escape_html(product.slug)}</code>.\n"
                f"Open <code>/admin</code> → Settings → LootPaglu API → Browse Products to link a service.",
            )
            raise ValidationError(localize_lootpaglu_error("service_not_configured", lang=lang))

        upstream_currency: Literal["crypto", "inr"] = spec.currency_override or default_currency

        # Pre-check live stock & wallet balance BEFORE touching customer's wallet
        try:
            services = await client.list_products()
        except LootPagluAPIError as exc:
            await self._notify_admins(
                bot,
                settings,
                f"⚠️ <b>LootPaglu Product Check Failed</b>\n"
                f"Code: <code>{escape_html(exc.error_code)}</code>\nDetail: {escape_html(exc.message)}",
            )
            raise ValidationError(localize_lootpaglu_error(exc.error_code, lang=lang)) from exc

        matched_service = next((s for s in services if s.service_id == service_id), None)
        if matched_service is None:
            await self._notify_admins(
                bot,
                settings,
                f"⚠️ <b>LootPaglu Service Not Found</b>\n"
                f"Configured service_id <code>{escape_html(service_id)}</code> is missing or disabled on LootPaglu.",
            )
            raise ValidationError(localize_lootpaglu_error("service_not_found", lang=lang))

        if matched_service.available_stock < quantity:
            await self._notify_admins(
                bot,
                settings,
                f"⚠️ <b>LootPaglu Out of Stock</b>\n"
                f"Service: <b>{escape_html(matched_service.name)}</b> (<code>{escape_html(service_id)}</code>)\n"
                f"Requested: <b>{quantity}</b> | Upstream stock: <b>{matched_service.available_stock}</b>",
            )
            raise ValidationError(localize_lootpaglu_error("out_of_stock", lang=lang))

        try:
            profile = await client.get_me()
        except LootPagluAPIError as exc:
            await self._notify_admins(
                bot,
                settings,
                f"⚠️ <b>LootPaglu Balance Check Failed</b>\n"
                f"Code: <code>{escape_html(exc.error_code)}</code>\nDetail: {escape_html(exc.message)}",
            )
            raise ValidationError(localize_lootpaglu_error(exc.error_code, lang=lang)) from exc

        unit_upstream_price = matched_service.resolve_unit_price(quantity, upstream_currency)
        available_upstream_bal = profile.wallet_inr if upstream_currency == "inr" else profile.wallet_crypto
        if unit_upstream_price is not None and unit_upstream_price > 0:
            required_upstream = unit_upstream_price * Decimal(quantity)
            if available_upstream_bal < required_upstream:
                await self._notify_admins(
                    bot,
                    settings,
                    f"⚠️ <b>Low LootPaglu Wallet Balance ({upstream_currency.upper()})!</b>\n"
                    f"Service: <b>{escape_html(matched_service.name)}</b> × {quantity}\n"
                    f"Required: <b>{required_upstream} {upstream_currency.upper()}</b> | "
                    f"Available: <b>{available_upstream_bal} {upstream_currency.upper()}</b>",
                )
                raise ValidationError(localize_lootpaglu_error("insufficient_balance", lang=lang))

        # Step 1: Atomic customer wallet debit & order creation
        purchase_res = await shop_service.purchase_product(
            PurchaseRequestDTO(
                user_id=user.id,
                product_id=product.id,
                quantity=quantity,
                currency=currency,
            )
        )
        order = purchase_res.order

        # Step 2: Place order via POST /api/v1/order with deterministic Idempotency-Key
        idem_key = f"shopbot-lp-{order.id}"
        try:
            lp_order = await client.place_order(
                service_id=service_id,
                quantity=quantity,
                currency=upstream_currency,
                idempotency_key=idem_key,
            )
        except LootPagluAPIError as exc:
            try:
                await shop_service.cancel_and_refund_order(
                    order.id,
                    admin_id=0,
                    reason=f"Auto-refund: LootPaglu API {exc.error_code}",
                )
            except Exception as ref_exc:
                logger.exception("CRITICAL: Failed auto-refund for LootPaglu order %s: %s", order.id, ref_exc)
            await self._notify_admins(
                bot,
                settings,
                f"⚠️ <b>LootPaglu Order Failed (Auto-Refunded)</b>\n"
                f"Order: <code>{escape_html(order.order_number)}</code> (User #{user.id})\n"
                f"Service: <code>{escape_html(service_id)}</code> × {quantity} ({upstream_currency.upper()})\n"
                f"Error: <code>{escape_html(exc.error_code)}</code> — {escape_html(exc.message)}",
            )
            raise ValidationError(localize_lootpaglu_error(exc.error_code, lang=lang)) from exc

        if not lp_order.products:
            try:
                await shop_service.cancel_and_refund_order(
                    order.id,
                    admin_id=0,
                    reason="Auto-refund: LootPaglu API returned empty products list",
                )
            except Exception as ref_exc:
                logger.exception("CRITICAL: Failed auto-refund for empty LootPaglu order %s: %s", order.id, ref_exc)
            await self._notify_admins(
                bot,
                settings,
                f"⚠️ <b>LootPaglu Returned Empty Delivery (Auto-Refunded)</b>\n"
                f"Order: <code>{escape_html(order.order_number)}</code> | Upstream ID: <code>{escape_html(lp_order.order_id or '-')}</code>",
            )
            raise ValidationError(localize_lootpaglu_error("order_failed", lang=lang))

        delivered_payloads = [item.strip() for item in lp_order.products if item.strip()]
        note = (
            f"LootPaglu API auto-delivered ({len(delivered_payloads)}/{quantity}) | "
            f"lp_order_id={lp_order.order_id} | service={lp_order.service_id} | "
            f"cost={lp_order.total_cost} {lp_order.currency}"
        )
        completed_order = await shop_service.complete_api_order(
            order.id,
            delivered_payloads,
            fulfillment_note=note,
        )

        # Low upstream balance heads-up for admins
        if lp_order.new_balance is not None:
            low_threshold = (
                unit_upstream_price * Decimal(2)
                if unit_upstream_price is not None and unit_upstream_price > 0
                else (Decimal("200") if upstream_currency == "inr" else Decimal("5"))
            )
            if lp_order.new_balance < low_threshold:
                await self._notify_admins(
                    bot,
                    settings,
                    f"🔔 <b>LootPaglu Balance Running Low</b>\n"
                    f"Remaining ({upstream_currency.upper()}): <b>{lp_order.new_balance}</b>",
                )

        return LootPagluFulfillmentOutcome(
            order=completed_order,
            delivered_items=delivered_payloads,
            new_balance=purchase_res.new_balance,
            upstream_order=lp_order,
        )

    @staticmethod
    def _normalize_service_name(name: str) -> str:
        return " ".join((name or "").strip().lower().split())

    async def sync_products_stock(
        self,
        *,
        product_ids: list[int] | None = None,
        service_name_hints: dict[int, str] | None = None,
        dry_run: bool = False,
        notify: bool = True,
        bot: Any | None = None,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        """Sync LootPaglu-linked products' manual_stock_count with live GET /api/v1/products.

        - Uses a single upstream GET /api/v1/products request per run.
        - Auto-heals shifted LootPaglu ``service_id`` values when ``service_name_hints`` is supplied
          (e.g. ``{272: "ChatGPT Plus Pix (NW)", 273: "ChatGPT Plus 1M (FW)"}``).
        - Never overrides ``is_active`` (respects manual admin toggles).
        - Sends a concise admin Telegram alert ONLY on 0 <-> >0 stock transitions or auto-relinks.
        """
        if self._session_factory is None:
            raise ValidationError("Session factory is required for LootPaglu stock sync.")

        _base_url, _api_key, default_currency, chatgpt_service_id = await self.resolve_config()
        client = await self.get_client()
        if not client.api_key:
            return {"action": "not_configured", "upstream_services": 0, "synced": []}

        services = await client.list_products()
        by_id = {s.service_id: s for s in services}
        by_norm_name = {self._normalize_service_name(s.name): s for s in services}

        hints = service_name_hints or {}
        synced_rows: list[dict[str, Any]] = []
        alert_lines: list[str] = []
        dirty = False

        async with self._session_factory() as session:
            stmt = select(Product).order_by(Product.id.asc())
            if product_ids:
                stmt = stmt.where(Product.id.in_(product_ids))
            db_products = list((await session.execute(stmt)).scalars().all())

            for prod in db_products:
                spec = detect_lootpaglu_product_spec(prod)  # type: ignore[arg-type]
                if spec is None:
                    continue

                configured_sid = (
                    spec.service_id or (chatgpt_service_id if spec.setting_slot == "chatgpt" else "")
                ).strip()
                matched = by_id.get(configured_sid) if configured_sid else None
                relinked_from: str | None = None
                relinked_to: str | None = None

                hint_name = (hints.get(prod.id) or "").strip()
                if hint_name:
                    norm_hint = self._normalize_service_name(hint_name)
                    if matched is None or self._normalize_service_name(matched.name) != norm_hint:
                        hint_match = by_norm_name.get(norm_hint)
                        if hint_match is not None:
                            if configured_sid != hint_match.service_id:
                                relinked_from = configured_sid
                                relinked_to = hint_match.service_id
                                if not dry_run:
                                    if spec.setting_slot == "chatgpt":
                                        setting_row = await session.get(
                                            AppSetting, SettingKey.LOOTPAGLU_CHATGPT_SERVICE_ID.value
                                        )
                                        if setting_row is None:
                                            session.add(
                                                AppSetting(
                                                    key=SettingKey.LOOTPAGLU_CHATGPT_SERVICE_ID.value,
                                                    value=hint_match.service_id,
                                                )
                                            )
                                        else:
                                            setting_row.value = hint_match.service_id
                                        chatgpt_service_id = hint_match.service_id
                                    else:
                                        suffix = f":{spec.currency_override}" if spec.currency_override else ""
                                        prod.manual_prompt_key = f"lootpaglu_api:{hint_match.service_id}{suffix}"
                                    dirty = True
                            matched = hint_match

                old_stock = int(prod.manual_stock_count)
                new_stock = max(0, int(matched.available_stock)) if matched is not None else 0
                changed = old_stock != new_stock

                if changed and not dry_run:
                    prod.manual_stock_count = new_stock
                    dirty = True

                effective_sid = matched.service_id if matched is not None else configured_sid
                eff_currency = spec.currency_override or default_currency
                unit_price = matched.resolve_unit_price(1, eff_currency) if matched is not None else None

                row_info: dict[str, Any] = {
                    "product_id": prod.id,
                    "slug": prod.slug,
                    "is_active": bool(prod.is_active),
                    "service_id": effective_sid,
                    "service_name": matched.name if matched is not None else None,
                    "old_stock": old_stock,
                    "new_stock": new_stock,
                    "changed": changed,
                    "upstream_price": str(unit_price) if unit_price is not None else None,
                    "relinked_from": relinked_from,
                    "relinked_to": relinked_to,
                }
                synced_rows.append(row_info)

                if relinked_to:
                    alert_lines.append(
                        f"🔁 <b>#{prod.id}</b> ({escape_html(matched.name if matched else prod.slug)}): "
                        f"شناسه سرویس از <code>{escape_html(relinked_from or '-')}</code> به "
                        f"<code>{escape_html(relinked_to)}</code> به‌روز شد."
                    )
                if old_stock == 0 and new_stock > 0:
                    price_tag = f" | قیمت API: <b>${unit_price}</b>" if unit_price is not None and eff_currency == "crypto" else ""
                    active_tag = "" if prod.is_active else " (⚠️ محصول غیرفعال است)"
                    alert_lines.append(
                        f"🟢 <b>موجود شد — #{prod.id}</b> ({escape_html(matched.name if matched else prod.slug)}): "
                        f"موجودی <b>0 ← {new_stock}</b>{price_tag}{active_tag}"
                    )
                elif old_stock > 0 and new_stock == 0:
                    alert_lines.append(
                        f"🔴 <b>ناموجود شد — #{prod.id}</b> ({escape_html(matched.name if matched else prod.slug)}): "
                        f"موجودی <b>{old_stock} ← 0</b>"
                    )

            if dirty and not dry_run:
                await session.commit()

        if alert_lines and not dry_run and notify and bot is not None:
            await self._notify_admins(
                bot,
                settings,
                "🔄 <b>به‌روزرسانی موجودی LootPaglu API</b>\n\n" + "\n".join(alert_lines),
            )

        return {
            "action": "dry_run" if dry_run else ("updated" if dirty else "unchanged"),
            "upstream_services": len(services),
            "synced": synced_rows,
        }
