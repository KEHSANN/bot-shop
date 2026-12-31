"""MusePromote Partner API async client and automated fulfillment service (Redeem + Boost)."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import quote, urlparse

import httpx
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.core.constants import Currency, OrderStatus, SettingKey
from app.core.exceptions import ShopBotError, ValidationError
from app.core.logging import get_logger
from app.core.security import decrypt_secret, encrypt_secret, escape_html
from app.database.models import AppSetting
from app.services.dtos import OrderDTO, ProductDetailDTO, ProductDTO, PurchaseRequestDTO, UserDTO

logger = get_logger(__name__)

DEFAULT_MUSE_BASE_URL = "https://mwhrnueow.click"
_ENC_PREFIX = "enc:"
_INVITE_CODE_RE = re.compile(r"^[A-Z0-9]{6}$")
_BOOST_ID_RE = re.compile(r"muse_boost_id=(\d+)")
_EMAIL_TOKEN_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_TOKEN_RE = re.compile(r"https?://[^\s<>\"'`|]+", re.IGNORECASE)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LABELED_OTP_RE = re.compile(
    r"(?:verification\s*code|verify\s*code|login\s*code|passcode|otp|pin|code|کد\s*تأیید|کد\s*تایید|کد)\s*[:：#\-]?\s*([0-9]{4,8})\b",
    re.IGNORECASE,
)
_SIX_DIGIT_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_GENERIC_OTP_RE = re.compile(r"(?<!\d)(\d{4,8})(?!\d)")
_DIRECT_SHORT_CODE_RE = re.compile(r"^[A-Za-z0-9]{4,8}$")
_TOTP_SECRET_RE = re.compile(r"^[A-Z2-7]{16,64}=*$")
_HTML_CODE_ELEMENT_RE = re.compile(
    r"<(div|span|p|strong|code)\b[^>]*\bid\s*=\s*['\"](?:code|otp)['\"][^>]*>(.*?)</\1>",
    re.IGNORECASE | re.DOTALL,
)
_SPA_API_MAIL_RE = re.compile(r"fetch\(\s*['\"]/api/mail/['\"]", re.IGNORECASE)
_EMAIL_CHANGE_NOISE_RE = re.compile(
    r"(?:"
    r"email\s+change|add\s+this\s+email|confirm\s+your\s+new\s+email"
    r"|cambio\s+de\s+direcci[oó]n|a[nñ]adir\s+esta\s+direcci[oó]n|nueva\s+direcci[oó]n"
    r"|schimbarea\s+adresei|noua\s+adres[aă]"
    r"|s[aä]hk[oö]postiosoitteen\s+vaihdon|uusi\s+s[aä]hk[oö]postiosoite|lis[aä]t[aä]\s+t[aä]m[aä]\s+s[aä]hk[oö]postiosoite"
    r"|changement\s+d['’]?adresse|nouvelle\s+adresse"
    r"|e-?mail-?adresse\s+[aä]ndern|neue\s+e-?mail-?adresse"
    r"|altera[cç][aã]o\s+de\s+e-?mail|novo\s+endere[cç]o"
    r"|modificare\s+l['’]?indirizzo|nuovo\s+indirizzo"
    r"|wijzigen\s+van\s+je\s+e-?mail|zmiana\s+adresu\s+e-?mail"
    r"|e-?posta\s+de[gğ]i[sş]ikli[gğ]i|изменени[ею]\s+адреса|تغيير\s+البريد|更改邮箱"
    r")",
    re.IGNORECASE,
)

_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()
_ACTIVE_CODE_WATCHERS: dict[tuple[int, int], asyncio.Task[Any]] = {}
_ACTIVE_USER_WATCHERS: dict[int, asyncio.Task[Any]] = {}
_CODE_WATCH_USER_COOLDOWNS: dict[int, float] = {}

CODE_WATCH_DURATION_SECONDS = 50
CODE_WATCH_POLL_INTERVAL_SECONDS = 5.0
CODE_WATCH_MAX_STEPS = 10
CODE_WATCH_COOLDOWN_SECONDS = 50
CODE_WATCH_MAX_CONCURRENT = 40


@dataclass(frozen=True, slots=True)
class ParsedAccountCredential:
    """Structured components extracted from a delivered account payload."""

    email: str | None
    password: str | None
    inbox_url: str | None
    pin: str | None
    raw: str
    totp_secret: str | None = None


@dataclass(frozen=True, slots=True)
class MuseInboxCodeResult:
    """Result returned by fetching a Muse verification-code inbox link."""

    found: bool
    code: str | None
    raw_preview: str
    status_code: int
    email: str | None
    inbox_url: str
    error: str | None = None


def is_safe_public_inbox_url(url: str | None) -> bool:
    """Ensure inbox URL is public HTTP(S) and never targets local/private networks (SSRF guard)."""
    if not url:
        return False
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 1000 or any(ch.isspace() for ch in cleaned):
        return False
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
        return False
    if host.endswith((".local", ".internal", ".localhost", ".lan")):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    except ValueError:
        if "." not in host:
            return False
    return True


def parse_delivered_account_credential(payload: str) -> ParsedAccountCredential:
    """Parse delivered Muse credential lines like `email|https://...` or `email|pass|https://...`."""
    raw = (payload or "").strip()
    first_line = raw.splitlines()[0].strip() if raw else ""
    # Strip optional leading `#1 ` numbering added on multi-account deliveries
    first_line = re.sub(r"^#\d+\s+", "", first_line).strip()

    if "|" in first_line:
        tokens = [t.strip() for t in first_line.split("|") if t.strip()]
    elif "----" in first_line:
        tokens = [t.strip() for t in first_line.split("----") if t.strip()]
    else:
        tokens = [first_line] if first_line else []

    email: str | None = None
    inbox_url: str | None = None
    remaining: list[str] = []

    for tok in tokens:
        url_m = _URL_TOKEN_RE.search(tok)
        if url_m and inbox_url is None:
            candidate = url_m.group(0).rstrip(").,;]")
            if is_safe_public_inbox_url(candidate):
                inbox_url = candidate
                continue
        if email is None and _EMAIL_TOKEN_RE.fullmatch(tok):
            email = tok
            continue
        remaining.append(tok)

    # Fallback scan across full payload (e.g. if URL or email wrapped onto line 2)
    if inbox_url is None:
        url_m = _URL_TOKEN_RE.search(raw)
        if url_m:
            candidate = url_m.group(0).rstrip(").,;]")
            if is_safe_public_inbox_url(candidate):
                inbox_url = candidate
    if email is None:
        em_m = _EMAIL_TOKEN_RE.search(first_line or raw)
        if em_m:
            email = em_m.group(0)

    password: str | None = None
    pin: str | None = None
    totp_secret: str | None = None
    if remaining:
        last_candidate = remaining[-1].replace(" ", "").upper()
        if _TOTP_SECRET_RE.fullmatch(last_candidate):
            totp_secret = last_candidate
            if len(remaining) >= 2:
                password = remaining[0]
        elif inbox_url is not None:
            password = remaining[0]
        else:
            pin = remaining[-1]
            if len(remaining) >= 2:
                password = remaining[0]

    return ParsedAccountCredential(
        email=email,
        password=password,
        inbox_url=inbox_url,
        pin=pin,
        raw=raw,
        totp_secret=totp_secret,
    )


def has_2fa_secret_credentials(delivered_payloads: list[str] | tuple[str, ...]) -> bool:
    """Return True if any delivered item contains a Base32 TOTP 2FA secret key."""
    return any(
        parse_delivered_account_credential(p).totp_secret is not None
        for p in delivered_payloads
        if (p or "").strip()
    )


def _extract_code_from_messages_list(messages: list[Any]) -> tuple[str | None, str]:
    """Extract the newest login OTP from a structured mailbox ``messages`` list (e.g. musecdk.help).

    Skips supplier's old Meta email-change setup confirmation emails (e.g. "email change" /
    "sähköpostiosoitteen vaihdon") so buyers never receive a stale setup code before requesting login.
    """
    candidates: list[tuple[bool, str, str]] = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        subject = str(item.get("subject") or "").strip()
        text = str(item.get("text") or item.get("body") or item.get("content") or "").strip()
        received_at = str(item.get("received_at") or item.get("date") or "").strip()

        raw_otp = item.get("otp_code") or item.get("code") or item.get("otp")
        code: str | None = None
        if raw_otp is not None and str(raw_otp).strip():
            s = str(raw_otp).strip()
            if _DIRECT_SHORT_CODE_RE.fullmatch(s) and any(ch.isdigit() for ch in s):
                code = s
        if not code and subject:
            c_sub, _ = extract_verification_code_from_body(subject, content_type="text/plain")
            if c_sub:
                code = c_sub
        if not code and text:
            c_txt, _ = extract_verification_code_from_body(text, content_type="text/plain")
            if c_txt:
                code = c_txt
        if not code:
            continue

        code_in_subject = bool(subject and code in subject)
        is_email_change_noise = bool(
            _EMAIL_CHANGE_NOISE_RE.search(subject) or _EMAIL_CHANGE_NOISE_RE.search(text[:350])
        )
        if is_email_change_noise and not code_in_subject:
            continue

        preview = f"{subject} ({received_at})" if (subject and received_at) else (subject or code)
        candidates.append((code_in_subject, code, preview[:300]))

    # Prefer messages whose subject directly carries the login OTP (standard Meta login email across all locales)
    for in_subj, code, preview in candidates:
        if in_subj:
            return code, preview
    if candidates:
        _, code, preview = candidates[0]
        return code, preview
    return None, ""


def _extract_code_from_json_obj(obj: Any) -> tuple[str | None, str]:
    if isinstance(obj, dict):
        if isinstance(obj.get("messages"), list):
            return _extract_code_from_messages_list(obj["messages"])
        for key in ("otp_code", "code", "otp", "verification_code", "verify_code", "pin", "token"):
            val = obj.get(key)
            if val is not None and str(val).strip():
                s = str(val).strip()
                return s, s
        for key in ("data", "result", "email", "mail"):
            if key in obj and isinstance(obj[key], (dict, list)):
                c, p = _extract_code_from_json_obj(obj[key])
                if c or p:
                    return c, p
        for key in ("message", "text", "body", "content", "html"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return extract_verification_code_from_body(val, content_type="text/html" if key == "html" else "text/plain")
    elif isinstance(obj, list):
        for item in obj:
            c, p = _extract_code_from_json_obj(item)
            if c or p:
                return c, p
    return None, ""


def _resolve_musecdk_api_url(inbox_url: str) -> str | None:
    """Convert ``https://musecdk.help/mail/<token>`` directly to ``/api/mail/<token>``."""
    try:
        parsed = urlparse(inbox_url.strip())
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host not in {"musecdk.help", "www.musecdk.help"}:
        return None
    segs = [s for s in parsed.path.split("/") if s]
    if len(segs) >= 2 and segs[0].lower() == "mail" and segs[-1]:
        return f"{parsed.scheme}://{parsed.netloc}/api/mail/{quote(segs[-1], safe='')}"
    return None


def _derive_spa_mail_api_url(page_url: str, html_body: str) -> str | None:
    """If an HTML inbox page uses ``fetch('/api/mail/' + code)``, derive its same-origin JSON API URL."""
    if not _SPA_API_MAIL_RE.search(html_body):
        return None
    try:
        parsed = urlparse(page_url.strip())
    except ValueError:
        return None
    segs = [s for s in parsed.path.split("/") if s]
    if not segs:
        return None
    return f"{parsed.scheme}://{parsed.netloc}/api/mail/{quote(segs[-1], safe='')}"


def extract_verification_code_from_body(
    body: str,
    *,
    content_type: str = "",
) -> tuple[str | None, str]:
    """Extract an OTP/verification code and clean short text preview from text, JSON, or HTML."""
    raw = (body or "").strip()
    if not raw:
        return None, ""

    ct = (content_type or "").lower()
    if "json" in ct or (raw.startswith("{") and raw.endswith("}")) or (raw.startswith("[") and raw.endswith("]")):
        try:
            import json as _json

            parsed = _json.loads(raw)
            code, preview = _extract_code_from_json_obj(parsed)
            if code or preview:
                return code, preview[:300]
            # Structured mailbox API responses (e.g. {"ok": true, "messages": []}) must NOT leak raw JSON as preview
            if isinstance(parsed, dict) and ("messages" in parsed or parsed.get("ok") is False):
                return None, ""
        except Exception:
            pass

    if "html" in ct or ("<" in raw and ">" in raw):
        # Dedicated HTML inbox widgets (e.g. xiaofeng-ai) place the live OTP inside <div id="code">...</div>
        # while listing older archived emails below in <ul id="list">. Respect id="code" exclusively so
        # stale archived codes are never returned when id="code" still shows "——" / empty.
        code_el = _HTML_CODE_ELEMENT_RE.search(raw)
        if code_el is not None:
            raw_inner = code_el.group(2)
            # Join adjacent digit spans (e.g. <span>8</span><span>8</span>...) without inserting spaces
            inner_joined = re.sub(r"\s+", " ", html.unescape(_HTML_TAG_RE.sub("", raw_inner))).strip()
            if _DIRECT_SHORT_CODE_RE.fullmatch(inner_joined) and any(ch.isdigit() for ch in inner_joined):
                return inner_joined, inner_joined
            if re.fullmatch(r"(?:\d\s*){4,8}", inner_joined):
                compact_digits = re.sub(r"\s+", "", inner_joined)
                return compact_digits, compact_digits
            inner_spaced = re.sub(r"\s+", " ", html.unescape(_HTML_TAG_RE.sub(" ", raw_inner))).strip()
            m_inner = _GENERIC_OTP_RE.search(inner_spaced)
            if m_inner:
                return m_inner.group(1), inner_spaced[:300]
            return None, ""
        no_script = _SCRIPT_STYLE_RE.sub(" ", raw)
        stripped = html.unescape(_HTML_TAG_RE.sub(" ", no_script))
    else:
        stripped = html.unescape(raw)

    cleaned = re.sub(r"\s+", " ", stripped).strip()
    if not cleaned:
        return None, ""

    # 1. Exact short code body (e.g. "482913")
    if _DIRECT_SHORT_CODE_RE.fullmatch(cleaned) and any(ch.isdigit() for ch in cleaned):
        return cleaned, cleaned

    # 2. Labeled OTP (e.g. "Your verification code is: 482913")
    m = _LABELED_OTP_RE.search(cleaned)
    if m:
        return m.group(1), cleaned[:300]

    # 3. Standalone 6-digit code (most common OTP format, e.g. Muse/Meta)
    cleaned_no_urls = _URL_TOKEN_RE.sub(" ", cleaned)
    cleaned_no_emails = _EMAIL_TOKEN_RE.sub(" ", cleaned_no_urls)
    m6 = _SIX_DIGIT_RE.search(cleaned_no_emails)
    if m6:
        return m6.group(1), cleaned[:300]

    # 4. Generic 4-8 digit code (skipping calendar years 1900-2099)
    for m_gen in _GENERIC_OTP_RE.finditer(cleaned_no_emails):
        candidate = m_gen.group(1)
        if len(candidate) == 4 and candidate.startswith(("19", "20")):
            continue
        return candidate, cleaned[:300]

    return None, cleaned[:300]


async def fetch_inbox_verification_code(
    inbox_url: str,
    *,
    email: str | None = None,
    attempts: int = 2,
    retry_delay: float = 2.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MuseInboxCodeResult:
    """Fetch a Muse account's verification code directly from its delivered inbox URL."""
    if not is_safe_public_inbox_url(inbox_url):
        return MuseInboxCodeResult(
            found=False,
            code=None,
            raw_preview="",
            status_code=0,
            email=email,
            inbox_url=inbox_url,
            error="invalid_url",
        )

    target_url = _resolve_musecdk_api_url(inbox_url) or inbox_url
    if not is_safe_public_inbox_url(target_url):
        target_url = inbox_url

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, text/html;q=0.9, */*;q=0.8",
        "Cache-Control": "no-cache",
    }
    last_status = 0
    safe_attempts = max(1, min(attempts, 5))

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(connect=6.0, read=10.0, write=6.0, pool=6.0),
        transport=transport,
        follow_redirects=True,
    ) as client:
        for idx in range(safe_attempts):
            try:
                resp = await client.get(target_url, headers=headers)
            except httpx.HTTPError as exc:
                logger.debug("Muse inbox fetch error for %s: %s", target_url, exc)
                if idx + 1 < safe_attempts:
                    await asyncio.sleep(retry_delay)
                    continue
                return MuseInboxCodeResult(
                    found=False,
                    code=None,
                    raw_preview="",
                    status_code=0,
                    email=email,
                    inbox_url=inbox_url,
                    error="network_error",
                )

            last_status = resp.status_code
            ct = resp.headers.get("content-type", "")
            body = (resp.text or "").strip()

            # Follow SPA mail widgets (e.g. mirror domains using fetch('/api/mail/' + code))
            if 200 <= resp.status_code < 300 and body and ("html" in ct.lower() or "<script" in body.lower()):
                derived_api = _derive_spa_mail_api_url(str(resp.url), body)
                if derived_api and derived_api != target_url and is_safe_public_inbox_url(derived_api):
                    try:
                        api_resp = await client.get(derived_api, headers=headers)
                        last_status = api_resp.status_code
                        ct = api_resp.headers.get("content-type", "")
                        body = (api_resp.text or "").strip()
                        resp = api_resp
                    except httpx.HTTPError as exc:
                        logger.debug("Muse SPA inbox API fetch error for %s: %s", derived_api, exc)
                        body = ""

            if 200 <= resp.status_code < 300 and body:
                code, preview = extract_verification_code_from_body(body, content_type=ct)
                if code or preview:
                    return MuseInboxCodeResult(
                        found=True,
                        code=code,
                        raw_preview=preview,
                        status_code=resp.status_code,
                        email=email,
                        inbox_url=inbox_url,
                    )

            if idx + 1 < safe_attempts and resp.status_code in {200, 204, 404, 429, 502, 503}:
                await asyncio.sleep(retry_delay)

    return MuseInboxCodeResult(
        found=False,
        code=None,
        raw_preview="",
        status_code=last_status,
        email=email,
        inbox_url=inbox_url,
    )


class MuseAPIError(ShopBotError):
    """Structured error raised by the MusePromote Partner API."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        error_code: str = "api_error",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.status_code = status_code
        self.error_code = error_code


class MuseBalanceDTO(BaseModel):
    user_id: int | str = 0
    username: str = ""
    chances: int = 0


class MuseShopProductDTO(BaseModel):
    product_id: int = 0
    type: str = "finished_account"
    product_name: str = ""
    tokens: str = ""
    chances: int = 1
    stock: int = 0
    available: bool = False


class MuseRedeemResultDTO(BaseModel):
    redemption_id: int = 0
    chances_spent: int = 0
    product_id: int = 0
    product_name: str = ""
    tokens: str = ""
    credential: str | None = ""
    credential_kind: str | None = "link"
    credential_note: str | None = ""
    remaining_chances: int | None = None
    status: str = "done"
    deduped: bool = False


class MuseBoostResultDTO(BaseModel):
    boost_id: int = 0
    invite_code: str = ""
    uses: int = 0
    status: str = "queued"
    remaining_chances: int | None = None
    queue_total_uses: int | None = None
    deduped: bool = False


class MuseBoostStatusDTO(BaseModel):
    boost_id: int = 0
    invite_code: str = ""
    uses: int = 0
    status: str = "queued"
    completed_uses: int = 0
    created_at: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True, slots=True)
class MuseProductSpec:
    """Fulfillment specification for a Muse Partner API product."""

    mode: Literal["redeem", "boost"]
    chances_per_unit: int
    api_product_id: int | None = None
    max_qty: int = 30
    label: str = "Muse"


@dataclass(slots=True)
class MuseFulfillmentOutcome:
    """Result returned to Telegram Bot or Web Storefront after executing a Muse order."""

    order: OrderDTO
    delivered_items: list[str]
    new_balance: Decimal
    mode: Literal["redeem", "boost"]
    refunded_units: int = 0
    refunded_amount: Decimal = Decimal("0")
    boost_result: MuseBoostResultDTO | None = None
    redemption_results: list[MuseRedeemResultDTO] | None = None


def detect_muse_product_spec(product: ProductDTO | ProductDetailDTO) -> MuseProductSpec | None:
    """Return MuseProductSpec if the product is fulfilled via MusePromote Partner API."""
    prompt_key = (getattr(product, "manual_prompt_key", None) or "").strip().lower()
    slug = (getattr(product, "slug", None) or "").strip().lower()

    if prompt_key == "muse_api:boost" or slug in {"muse-boost", "muse_boost"}:
        return MuseProductSpec(
            mode="boost",
            chances_per_unit=1,
            api_product_id=None,
            max_qty=30,
            label="Muse Boost (1B)",
        )
    if prompt_key == "muse_api:redeem_31b" or slug in {"muse-account-31b", "muse-31b"}:
        return MuseProductSpec(
            mode="redeem",
            chances_per_unit=20,
            api_product_id=98,
            max_qty=10,
            label="Muse 31B Account",
        )
    if prompt_key in {"muse_api:redeem_1b", "muse_api:redeem"} or slug in {
        "muse-account",
        "muse-account-1b",
        "muse-1b",
    }:
        return MuseProductSpec(
            mode="redeem",
            chances_per_unit=2,
            api_product_id=120,
            max_qty=20,
            label="Muse 1B Account",
        )
    return None


def validate_muse_invite_code(
    raw_input: str,
    *,
    lang: str = "fa",
) -> tuple[bool, str | None, str | None, str | None]:
    """Validate a 6-character A-Z0-9 Muse invite code before placing a boost order.

    Returns ``(is_valid, normalized_code, html_error, plain_error)``.
    """
    cleaned = (raw_input or "").strip().upper()
    if _INVITE_CODE_RE.fullmatch(cleaned):
        return True, cleaned, None, None

    if lang == "fa":
        html_err = (
            "❌ <b>سفارش ثبت نشد!</b>\n\n"
            "کد دعوت (<code>invite_code</code>) باید دقیقاً <b>۶ کاراکتر</b> و فقط شامل حروف انگلیسی و عدد (<code>A-Z</code> و <code>0-9</code>) باشد.\n\n"
            "مثال صحیح:\n<code>ABC123</code>\n\n"
            "<i>موجودی کیف پول شما کسر نشده است. لطفاً کد دعوت صحیح را ارسال کنید.</i>"
        )
        plain_err = "کد دعوت (invite_code) باید دقیقاً ۶ کاراکتر شامل حروف انگلیسی و عدد باشد (مثال: ABC123)."
    else:
        html_err = (
            "❌ <b>Order was NOT placed!</b>\n\n"
            "Your Muse <code>invite_code</code> must be exactly <b>6 alphanumeric characters</b> (<code>A-Z</code>, <code>0-9</code>).\n\n"
            "Example:\n<code>ABC123</code>\n\n"
            "<i>Your wallet was not charged. Please send a valid invite code.</i>"
        )
        plain_err = "Invite code must be exactly 6 characters (A-Z, 0-9), e.g. ABC123."
    return False, None, html_err, plain_err


def encrypt_muse_api_key(raw_key: str, encryption_key: str) -> str:
    cleaned = (raw_key or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(_ENC_PREFIX):
        return cleaned
    if encryption_key:
        return f"{_ENC_PREFIX}{encrypt_secret(cleaned, encryption_key)}"
    return cleaned


def decrypt_muse_api_key(stored_value: str, encryption_key: str) -> str:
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
            logger.warning("Failed to decrypt stored muse_api_key: %s", exc)
            return ""
    return cleaned


def mask_muse_api_key(raw_key: str) -> str:
    cleaned = (raw_key or "").strip()
    if not cleaned:
        return "Not configured"
    if len(cleaned) <= 6:
        return "•" * len(cleaned)
    return f"{cleaned[:3]}••••••{cleaned[-4:]}"


def extract_muse_boost_id(fulfillment_note: str | None) -> int | None:
    if not fulfillment_note:
        return None
    m = _BOOST_ID_RE.search(fulfillment_note)
    if not m:
        return None
    return int(m.group(1))


def format_redeem_credential_item(res: MuseRedeemResultDTO, *, index: int | None = None) -> str:
    """Format a redeemed Muse account cleanly for storage and delivery."""
    prefix = f"#{index} " if index is not None else ""
    cred = (res.credential or "").strip()
    parts = [f"{prefix}{cred}"]
    if res.credential_kind == "pin" and res.credential_note:
        parts.append(f"  ℹ️ {res.credential_note.strip()}")
    return "\n".join(parts)


def format_delivered_accounts_html(
    delivered_payloads: list[str] | tuple[str, ...],
    *,
    lang: str = "fa",
) -> str | None:
    """Format delivered account credentials cleanly with labeled Email / Password / Code Site lines.

    Returns formatted Telegram HTML if at least one item parses as a structured account
    (email + inbox_url/password/pin), or ``None`` for generic raw stock keys.
    """
    parsed_items = [parse_delivered_account_credential(p) for p in delivered_payloads if (p or "").strip()]
    if not parsed_items:
        return None
    has_structured = any(
        item.email and (item.inbox_url or item.password or item.pin or item.totp_secret)
        for item in parsed_items
    )
    if not has_structured:
        return None

    is_fa = lang == "fa"
    blocks: list[str] = []
    multi = len(parsed_items) > 1
    for idx, item in enumerate(parsed_items, start=1):
        lines: list[str] = []
        if multi:
            lines.append(f"📦 <b>{'اکانت' if is_fa else 'Account'} #{idx}</b>")
        if item.email:
            lines.append(f"📧 <b>{'ایمیل شما' if is_fa else 'Your Email'}:</b>\n<code>{escape_html(item.email)}</code>")
        if item.password:
            lines.append(f"🔑 <b>{'رمز عبور' if is_fa else 'Password'}:</b>\n<code>{escape_html(item.password)}</code>")
        if item.totp_secret:
            lines.append(
                f"🔐 <b>{'کلید 2FA (کد ۳۲ رقمی)' if is_fa else '2FA Secret Key'}:</b>\n"
                f"<code>{escape_html(item.totp_secret)}</code>"
            )
            twofa_site = "https://2fa.cn/" if item.inbox_url else "https://2fa.live/"
            lines.append(
                f"🌐 <b>{'سایت دریافت کد ۲ مرحله‌ای' if is_fa else '2FA Code Generator'}:</b>\n{twofa_site}"
            )
        if item.pin:
            lines.append(f"🔢 <b>{'پین / کد اینباکس' if is_fa else 'Inbox PIN'}:</b>\n<code>{escape_html(item.pin)}</code>")
        if item.inbox_url:
            if item.totp_secret:
                lines.append(
                    f"📬 <b>{'سایت دسترسی به ایمیل' if is_fa else 'Email Access Site'}:</b>\n{escape_html(item.inbox_url)}"
                )
            else:
                lines.append(
                    f"🌐 <b>{'سایت برای دریافت کد' if is_fa else 'Verification Code Site'}:</b>\n{escape_html(item.inbox_url)}"
                )
        # Preserve any extra info line (such as PIN inbox instructions)
        extra_lines = [ln.strip() for ln in item.raw.splitlines()[1:] if ln.strip()]
        for extra in extra_lines:
            lines.append(escape_html(extra))
        if not (item.email or item.inbox_url or item.password or item.pin or item.totp_secret):
            lines.append(f"<code>{escape_html(item.raw)}</code>")
        blocks.append("\n".join(lines))

    sep = "\n\n━━━━━━━━━━━━━━\n\n"
    return sep.join(blocks)


def localize_muse_error(error_code: str, *, lang: str = "fa", fallback: str = "") -> str:
    """Return a customer-friendly localized message for Muse Partner API errors."""
    code = (error_code or "").strip().lower()
    if lang == "fa":
        fa_map = {
            "not_configured": "سرویس تحویل خودکار Muse هنوز پیکربندی نشده است. لطفاً با پشتیبانی تماس بگیرید. (موجودی شما کسر نشده است)",
            "unauthorized": "اتصال به سرویس Muse با خطای احراز هویت مواجه شد. مبلغی از حساب شما کسر نشده است؛ لطفاً به پشتیبانی اطلاع دهید.",
            "insufficient_chances": "موجودی فعلی سرویس Muse برای تعداد درخواستی کافی نیست. مبلغی از حساب شما کسر نشده است؛ لطفاً بعداً تلاش کنید یا به پشتیبانی اطلاع دهید.",
            "sold_out": "موجودی اکانت‌های آماده Muse در حال حاضر به اتمام رسیده است. مبلغ شما به کیف پول برگشت داده شد؛ لطفاً کمی بعد دوباره تلاش کنید.",
            "redeem_failed": "دریافت اکانت از سرویس Muse ناموفق بود. مبلغ شما به‌صورت کامل به کیف پول برگشت داده شد؛ لطفاً مجدداً تلاش کنید.",
            "redeem_blocked": "سرویس تحویل اکانت Muse موقتاً مسدود است. مبلغی کسر نشد.",
            "shop_unavailable": "فروشگاه سرویس Muse موقتاً در دسترس نیست. مبلغ شما به کیف پول برگشت داده شد.",
            "invalid_invite_code": "کد دعوت (invite_code) معتبر نیست. باید دقیقاً ۶ کاراکتر انگلیسی/عددی باشد. مبلغ شما به کیف پول برگشت داده شد.",
            "invalid_uses": "تعداد بوست باید بین ۱ تا ۳۰ باشد. مبلغ شما به کیف پول برگشت داده شد.",
            "code_booster_limit": "این کد دعوت قبلاً به سقف مجاز ۲ بوستر رسیده است و امکان بوست بیشتر روی آن نیست. مبلغ شما به‌صورت کامل به کیف پول برگشت داده شد.",
            "rate_limited": "ترافیک درخواست‌ها موقتاً بالاست. لطفاً یک دقیقه دیگر مجدداً تلاش کنید (مبلغ شما برگشت داده شد).",
            "maintenance_mode": "سرویس Muse Boost موقتاً در حال بروزرسانی است. لطفاً بعداً تلاش کنید (مبلغ شما برگشت داده شد).",
        }
        return fa_map.get(
            code,
            fallback or "ارتباط با سرویس Muse موقتاً ناموفق بود و مبلغ شما به کیف پول برگشت داده شد. لطفاً کمی بعد دوباره تلاش کنید.",
        )

    en_map = {
        "not_configured": "Muse automated delivery is not configured yet. Please contact support (your balance was not charged).",
        "unauthorized": "Muse upstream API authentication failed. Your wallet was not charged; please contact support.",
        "insufficient_chances": "Muse upstream capacity is temporarily insufficient for this quantity. Your wallet was not charged.",
        "sold_out": "Muse ready accounts are currently sold out upstream. Your payment was refunded to your wallet.",
        "redeem_failed": "Muse account redemption failed upstream. Your payment was refunded to your wallet; please retry.",
        "redeem_blocked": "Muse account redemption is temporarily disabled. Your wallet was not charged.",
        "shop_unavailable": "Muse account shop is temporarily unavailable. Your payment was refunded to your wallet.",
        "invalid_invite_code": "Invalid invite code (must be 6 characters A-Z0-9). Your payment was refunded.",
        "invalid_uses": "Boost quantity must be between 1 and 30. Your payment was refunded.",
        "code_booster_limit": "This invite code has already reached the maximum limit of 2 distinct boosters. Your payment was refunded.",
        "rate_limited": "Muse API rate limit reached. Please retry in a minute (your payment was refunded).",
        "maintenance_mode": "Muse Boost is temporarily in maintenance mode. Please try again later (your payment was refunded).",
    }
    return en_map.get(
        code,
        fallback or "Muse API request failed and your wallet payment was refunded. Please try again shortly.",
    )


class MusePartnerClient:
    """Async httpx client for the MusePromote Partner API (https://mwhrnueow.click)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_MUSE_BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.base_url = (base_url or DEFAULT_MUSE_BASE_URL).strip().rstrip("/")
        self._transport = transport
        self._timeout = httpx.Timeout(
            connect=10.0,
            read=timeout_seconds,
            write=15.0,
            pool=10.0,
        )

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": "ShopBot-MusePartner/1.0",
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    @staticmethod
    def _extract_error(response: httpx.Response) -> tuple[str, str]:
        code = f"http_{response.status_code}"
        msg = response.text[:240] if response.text else f"HTTP {response.status_code}"
        try:
            payload = response.json()
            if isinstance(payload, dict):
                raw_code = payload.get("error") or payload.get("code") or payload.get("detail")
                if isinstance(raw_code, str) and raw_code.strip():
                    code = raw_code.strip()
                raw_msg = payload.get("message") or payload.get("detail") or payload.get("error")
                if isinstance(raw_msg, str) and raw_msg.strip():
                    msg = raw_msg.strip()
        except Exception:
            pass
        return code, msg

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        require_auth: bool = True,
        retry_on_timeout: bool = False,
    ) -> dict[str, Any] | list[Any]:
        if require_auth and not self.api_key:
            raise MuseAPIError(
                "Muse Partner API key is not configured",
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
                try:
                    resp = await client.request(
                        method,
                        url,
                        headers=self._headers(idempotency_key if require_auth else None),
                        json=json_body,
                        params=params,
                    )
                except httpx.TimeoutException as exc:
                    last_exc = exc
                    if attempt + 1 < attempts:
                        logger.warning("Muse API timeout on %s %s (attempt %s), retrying with same idempotency_key", method, path, attempt + 1)
                        await asyncio.sleep(1.5)
                        continue
                    raise MuseAPIError(
                        f"Muse API request timed out: {exc}",
                        status_code=504,
                        error_code="timeout",
                    ) from exc
                except httpx.HTTPError as exc:
                    last_exc = exc
                    raise MuseAPIError(
                        f"Muse API network error: {exc}",
                        status_code=503,
                        error_code="network_error",
                    ) from exc

                if 200 <= resp.status_code < 300:
                    try:
                        return resp.json()
                    except Exception as exc:
                        raise MuseAPIError(
                            "Invalid JSON returned by Muse API",
                            status_code=resp.status_code,
                            error_code="invalid_json",
                        ) from exc

                err_code, err_msg = self._extract_error(resp)
                raise MuseAPIError(
                    err_msg,
                    status_code=resp.status_code,
                    error_code=err_code,
                )

        raise MuseAPIError(f"Muse API request failed: {last_exc}", status_code=503, error_code="network_error")

    async def health(self) -> bool:
        """GET /health (no auth required)."""
        data = await self._request("GET", "/health", require_auth=False)
        return isinstance(data, dict) and bool(data.get("ok"))

    async def get_balance(self) -> MuseBalanceDTO:
        """GET /v1/balance."""
        data = await self._request("GET", "/v1/balance")
        if not isinstance(data, dict):
            raise MuseAPIError("Unexpected balance response format", error_code="invalid_response")
        return MuseBalanceDTO.model_validate(data)

    async def list_products(self) -> list[MuseShopProductDTO]:
        """GET /v1/products — inspect live finished-account stock and pricing without spending chances."""
        data = await self._request("GET", "/v1/products")
        items = data.get("products", []) if isinstance(data, dict) else []
        if not isinstance(items, list):
            return []
        return [MuseShopProductDTO.model_validate(x) for x in items if isinstance(x, dict)]

    async def redeem_account(
        self,
        *,
        chances: int | None = 2,
        product_id: int | None = None,
        idempotency_key: str,
        already_processing_retries: int = 3,
    ) -> MuseRedeemResultDTO:
        """POST /v1/redeem — exchange chances for 1 finished Muse account."""
        body: dict[str, Any] = {"idempotency_key": idempotency_key}
        if product_id is not None:
            body["product_id"] = int(product_id)
        elif chances is not None:
            body["chances"] = int(chances)
        else:
            body["chances"] = 2

        for attempt in range(already_processing_retries + 1):
            try:
                data = await self._request(
                    "POST",
                    "/v1/redeem",
                    json_body=body,
                    idempotency_key=idempotency_key,
                    retry_on_timeout=True,
                )
                if not isinstance(data, dict):
                    raise MuseAPIError("Unexpected redeem response format", error_code="invalid_response")
                return MuseRedeemResultDTO.model_validate(data)
            except MuseAPIError as exc:
                if exc.status_code == 409 and exc.error_code == "already_processing" and attempt < already_processing_retries:
                    await asyncio.sleep(2.0)
                    continue
                raise

        raise MuseAPIError("Redeem still processing", status_code=409, error_code="already_processing")

    async def get_redemption(self, redemption_id: int) -> MuseRedeemResultDTO:
        """GET /v1/redemptions/<redemption_id>."""
        data = await self._request("GET", f"/v1/redemptions/{int(redemption_id)}")
        if not isinstance(data, dict):
            raise MuseAPIError("Unexpected redemption response format", error_code="invalid_response")
        return MuseRedeemResultDTO.model_validate(data)

    async def list_redemptions(self, *, limit: int = 20) -> list[MuseRedeemResultDTO]:
        """GET /v1/redemptions?limit=..."""
        safe_limit = max(1, min(int(limit), 50))
        data = await self._request("GET", "/v1/redemptions", params={"limit": safe_limit})
        items = data.get("redemptions", data.get("items", [])) if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []
        return [MuseRedeemResultDTO.model_validate(x) for x in items if isinstance(x, dict)]

    async def create_boost(
        self,
        *,
        invite_code: str,
        uses: int,
        idempotency_key: str,
    ) -> MuseBoostResultDTO:
        """POST /v1/boost — queue boost uses (1..30) on a 6-char A-Z0-9 invite code."""
        code = (invite_code or "").strip().upper()
        if not _INVITE_CODE_RE.fullmatch(code):
            raise MuseAPIError("Invalid invite_code", status_code=400, error_code="invalid_invite_code")
        if uses < 1 or uses > 30:
            raise MuseAPIError("uses must be between 1 and 30", status_code=400, error_code="invalid_uses")

        data = await self._request(
            "POST",
            "/v1/boost",
            json_body={
                "invite_code": code,
                "uses": int(uses),
                "idempotency_key": idempotency_key,
            },
            idempotency_key=idempotency_key,
            retry_on_timeout=True,
        )
        if not isinstance(data, dict):
            raise MuseAPIError("Unexpected boost response format", error_code="invalid_response")
        return MuseBoostResultDTO.model_validate(data)

    async def get_boost(self, boost_id: int) -> MuseBoostStatusDTO:
        """GET /v1/boosts/<boost_id>."""
        data = await self._request("GET", f"/v1/boosts/{int(boost_id)}")
        if not isinstance(data, dict):
            raise MuseAPIError("Unexpected boost status format", error_code="invalid_response")
        return MuseBoostStatusDTO.model_validate(data)

    async def list_boosts(self, *, limit: int = 20) -> list[MuseBoostStatusDTO]:
        """GET /v1/boosts?limit=..."""
        safe_limit = max(1, min(int(limit), 50))
        data = await self._request("GET", "/v1/boosts", params={"limit": safe_limit})
        items = data.get("boosts", data.get("items", [])) if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []
        return [MuseBoostStatusDTO.model_validate(x) for x in items if isinstance(x, dict)]


class MuseIntegrationService:
    """High-level runtime service wiring MusePartnerClient with ShopService, AppSettings, and Bot alerts."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        *,
        settings: Settings | None = None,
        client_override: MusePartnerClient | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._client_override = client_override

    async def resolve_config(self) -> tuple[str, str]:
        """Resolve active (base_url, plaintext_api_key) from DB app_settings with .env fallback."""
        base_url = (self._settings.MUSE_API_BASE_URL or DEFAULT_MUSE_BASE_URL).strip()
        api_key = (self._settings.MUSE_API_KEY or "").strip()

        if self._session_factory is not None:
            try:
                async with self._session_factory() as session:
                    rows = (
                        await session.execute(
                            select(AppSetting.key, AppSetting.value).where(
                                AppSetting.key.in_(
                                    [SettingKey.MUSE_API_BASE_URL.value, SettingKey.MUSE_API_KEY.value]
                                )
                            )
                        )
                    ).all()
                    db_map = {str(k): str(v or "") for k, v in rows}
                    if db_map.get(SettingKey.MUSE_API_BASE_URL.value, "").strip():
                        base_url = db_map[SettingKey.MUSE_API_BASE_URL.value].strip()
                    db_key = db_map.get(SettingKey.MUSE_API_KEY.value, "").strip()
                    if db_key:
                        decrypted = decrypt_muse_api_key(db_key, self._settings.ENCRYPTION_KEY)
                        if decrypted:
                            api_key = decrypted
            except Exception as exc:
                logger.warning("Could not load Muse API settings from DB: %s", exc)

        return base_url.rstrip("/"), api_key

    async def get_client(self) -> MusePartnerClient:
        if self._client_override is not None:
            return self._client_override
        base_url, api_key = await self.resolve_config()
        return MusePartnerClient(api_key=api_key, base_url=base_url)

    async def get_status_summary(self) -> dict[str, Any]:
        """Return health, masked key, base URL, and live chances balance for /admin."""
        base_url, api_key = await self.resolve_config()
        client = await self.get_client()
        summary: dict[str, Any] = {
            "base_url": client.base_url if self._client_override else base_url,
            "configured": bool(client.api_key),
            "masked_key": mask_muse_api_key(client.api_key),
            "health_ok": False,
            "balance": None,
            "error": None,
        }
        try:
            summary["health_ok"] = await client.health()
        except Exception as exc:
            summary["error"] = str(exc)

        if client.api_key:
            try:
                summary["balance"] = await client.get_balance()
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
                logger.warning("Failed sending Muse admin alert to %s: %s", admin_id, exc)

    async def fulfill_order(
        self,
        *,
        shop_service: Any,
        user: UserDTO,
        product: ProductDetailDTO,
        spec: MuseProductSpec,
        quantity: int,
        currency: Currency,
        lang: str,
        invite_code: str | None = None,
        bot: Any | None = None,
        settings: Settings | None = None,
    ) -> MuseFulfillmentOutcome:
        """Pre-check API balance, atomically charge wallet, execute Muse API redeem/boost, and refund on failure."""
        if quantity < 1 or quantity > spec.max_qty:
            if lang == "fa":
                raise ValidationError(f"تعداد مجاز برای این محصول بین ۱ تا {spec.max_qty} است.")
            raise ValidationError(f"Quantity must be between 1 and {spec.max_qty}.")

        normalized_code: str | None = None
        if spec.mode == "boost":
            ok, norm, _html_err, plain_err = validate_muse_invite_code(invite_code or "", lang=lang)
            if not ok or not norm:
                raise ValidationError(plain_err or "Invalid invite code")
            normalized_code = norm

        local_available = 0
        if spec.mode == "redeem":
            count_fn = getattr(shop_service, "count_available_local_stock", None)
            if callable(count_fn):
                try:
                    local_available = max(0, int(await count_fn(product.id)))
                except Exception:
                    local_available = 0

        api_needed = max(0, quantity - local_available) if spec.mode == "redeem" else quantity
        client: MusePartnerClient | None = None
        if api_needed > 0:
            client = await self.get_client()
            if not client.api_key:
                raise ValidationError(localize_muse_error("not_configured", lang=lang))

            required_chances = api_needed * spec.chances_per_unit
            try:
                balance = await client.get_balance()
            except MuseAPIError as exc:
                await self._notify_admins(
                    bot,
                    settings,
                    f"⚠️ <b>Muse API Balance Check Failed</b>\nCode: <code>{escape_html(exc.error_code)}</code>\nDetail: {escape_html(exc.message)}",
                )
                raise ValidationError(localize_muse_error(exc.error_code, lang=lang)) from exc

            if balance.chances < required_chances:
                await self._notify_admins(
                    bot,
                    settings,
                    f"⚠️ <b>Low Muse API Chances!</b>\n"
                    f"Required: <b>{required_chances}</b> | Remaining: <b>{balance.chances}</b>\n"
                    f"Customer User #{user.id} attempted to buy {quantity}× <code>{escape_html(product.slug)}</code>.",
                )
                raise ValidationError(localize_muse_error("insufficient_chances", lang=lang))

        # Step 1: Atomic wallet debit & order creation
        purchase_res = await shop_service.purchase_product(
            PurchaseRequestDTO(
                user_id=user.id,
                product_id=product.id,
                quantity=quantity,
                currency=currency,
                fulfillment_input=normalized_code,
            )
        )
        order = purchase_res.order

        # Step 2A: Deliver preloaded local ProductStock first, then redeem any remaining units via Muse API
        if spec.mode == "redeem":
            local_payloads: list[str] = []
            pop_fn = getattr(shop_service, "pop_preloaded_stock_items", None)
            if local_available > 0 and callable(pop_fn):
                try:
                    local_payloads = list(await pop_fn(product.id, quantity, order.id))
                except Exception as exc:
                    logger.warning("Failed popping local preloaded stock for order %s: %s", order.id, exc)
                    local_payloads = []

            remaining_for_api = max(0, quantity - len(local_payloads))
            succeeded: list[MuseRedeemResultDTO] = []
            last_error: MuseAPIError | None = None

            if remaining_for_api > 0:
                if client is None:
                    client = await self.get_client()
                for idx in range(1, remaining_for_api + 1):
                    idem_key = f"ord-{order.id}-item-{len(local_payloads) + idx}"
                    try:
                        redeem_res = await client.redeem_account(
                            chances=spec.chances_per_unit,
                            product_id=spec.api_product_id,
                            idempotency_key=idem_key,
                        )
                        succeeded.append(redeem_res)
                    except MuseAPIError as exc:
                        last_error = exc
                        logger.warning(
                            "Muse redeem failed on order %s item %s/%s: code=%s msg=%s",
                            order.order_number,
                            len(local_payloads) + idx,
                            quantity,
                            exc.error_code,
                            exc.message,
                        )
                        break

            total_delivered = len(local_payloads) + len(succeeded)
            if total_delivered == 0:
                err_code = last_error.error_code if last_error else "redeem_failed"
                try:
                    await shop_service.cancel_and_refund_order(
                        order.id,
                        admin_id=0,
                        reason=f"Auto-refund: Muse API {err_code}",
                    )
                except Exception as ref_exc:
                    logger.exception("CRITICAL: Failed auto-refund for order %s: %s", order.id, ref_exc)
                await self._notify_admins(
                    bot,
                    settings,
                    f"⚠️ <b>Muse Account Redeem Failed (Auto-Refunded)</b>\n"
                    f"Order: <code>{escape_html(order.order_number)}</code> (User #{user.id})\n"
                    f"Error: <code>{escape_html(err_code)}</code> — {escape_html(last_error.message if last_error else '')}",
                )
                raise ValidationError(localize_muse_error(err_code, lang=lang))

            delivered_payloads: list[str] = []
            for idx_loc, raw_loc in enumerate(local_payloads, start=1):
                delivered_payloads.append(f"#{idx_loc} {raw_loc}" if quantity > 1 else raw_loc)
            for idx_api, item in enumerate(succeeded, start=len(local_payloads) + 1):
                delivered_payloads.append(
                    format_redeem_credential_item(item, index=idx_api if quantity > 1 else None)
                )

            redemption_ids = ",".join(str(r.redemption_id) for r in succeeded if r.redemption_id)
            rem_chances = succeeded[-1].remaining_chances if succeeded else None

            if total_delivered == quantity:
                if succeeded and local_payloads:
                    note = f"Local+Muse API auto-delivered ({total_delivered}/{quantity}) | local={len(local_payloads)} | redemptions=[{redemption_ids}]"
                elif local_payloads:
                    note = f"Local stock auto-delivered ({total_delivered}/{quantity})"
                else:
                    note = f"Muse API auto-delivered ({len(succeeded)}/{quantity}) | redemptions=[{redemption_ids}]"
                completed_order = await shop_service.complete_api_order(
                    order.id,
                    delivered_payloads,
                    fulfillment_note=note,
                )
                if rem_chances is not None and rem_chances <= 6:
                    await self._notify_admins(
                        bot,
                        settings,
                        f"🔔 <b>Muse Chances Running Low</b>\nRemaining chances: <b>{rem_chances}</b>",
                    )
                return MuseFulfillmentOutcome(
                    order=completed_order,
                    delivered_items=delivered_payloads,
                    new_balance=purchase_res.new_balance,
                    mode="redeem",
                    redemption_results=succeeded or None,
                )

            # Partial fulfillment: deliver what succeeded and atomically refund the remaining units
            undelivered = quantity - total_delivered
            err_code = last_error.error_code if last_error else "redeem_failed"
            note = (
                f"Muse API partial delivery ({total_delivered}/{quantity}); "
                f"{undelivered} refunded ({err_code}) | local={len(local_payloads)} | redemptions=[{redemption_ids}]"
            )
            completed_order, refunded_amount = await shop_service.complete_partial_api_order(
                order.id,
                delivered_payloads,
                undelivered_qty=undelivered,
                fulfillment_note=note,
            )
            await self._notify_admins(
                bot,
                settings,
                f"⚠️ <b>Muse Partial Redeem ({total_delivered}/{quantity})</b>\n"
                f"Order: <code>{escape_html(order.order_number)}</code> (User #{user.id})\n"
                f"Refunded {undelivered} unit(s): <b>{refunded_amount} {currency.value}</b>\n"
                f"Error: <code>{escape_html(err_code)}</code>",
            )
            return MuseFulfillmentOutcome(
                order=completed_order,
                delivered_items=delivered_payloads,
                new_balance=purchase_res.new_balance + refunded_amount,
                mode="redeem",
                refunded_units=undelivered,
                refunded_amount=refunded_amount,
                redemption_results=succeeded or None,
            )

        # Step 2B: Queue Muse Boost on customer's 6-char invite_code
        if client is None:
            client = await self.get_client()
        idem_key = f"boost-ord-{order.id}"
        try:
            boost_res = await client.create_boost(
                invite_code=normalized_code or "",
                uses=quantity,
                idempotency_key=idem_key,
            )
        except MuseAPIError as exc:
            try:
                await shop_service.cancel_and_refund_order(
                    order.id,
                    admin_id=0,
                    reason=f"Auto-refund: Muse Boost API {exc.error_code}",
                )
            except Exception as ref_exc:
                logger.exception("CRITICAL: Failed auto-refund for boost order %s: %s", order.id, ref_exc)
            if exc.error_code not in {"invalid_invite_code", "code_booster_limit"}:
                await self._notify_admins(
                    bot,
                    settings,
                    f"⚠️ <b>Muse Boost API Error (Auto-Refunded)</b>\n"
                    f"Order: <code>{escape_html(order.order_number)}</code> | Code: <code>{escape_html(normalized_code or '')}</code> × {quantity}\n"
                    f"Error: <code>{escape_html(exc.error_code)}</code> — {escape_html(exc.message)}",
                )
            raise ValidationError(localize_muse_error(exc.error_code, lang=lang)) from exc

        is_done = boost_res.status.lower() == "completed"
        summary_line = (
            f"Boost #{boost_res.boost_id} | Invite Code: {boost_res.invite_code} | "
            f"Uses: {boost_res.uses} | Status: {boost_res.status}"
        )
        note = (
            f"muse_boost_id={boost_res.boost_id} | code={boost_res.invite_code} | "
            f"uses={boost_res.uses} | status={boost_res.status}"
        )
        updated_order = await shop_service.record_api_order_progress(
            order.id,
            fulfillment_note=note,
            delivered_payloads=[summary_line],
            mark_completed=is_done,
        )

        if boost_res.remaining_chances is not None and boost_res.remaining_chances <= 6:
            await self._notify_admins(
                bot,
                settings,
                f"🔔 <b>Muse Chances Running Low</b>\nRemaining chances: <b>{boost_res.remaining_chances}</b>",
            )

        if not is_done and boost_res.boost_id > 0:
            self.schedule_boost_polling(
                order_id=updated_order.id,
                order_number=updated_order.order_number,
                boost_id=boost_res.boost_id,
                user=user,
                lang=lang,
                shop_service=shop_service,
                bot=bot,
                settings=settings,
            )

        return MuseFulfillmentOutcome(
            order=updated_order,
            delivered_items=[summary_line],
            new_balance=purchase_res.new_balance,
            mode="boost",
            boost_result=boost_res,
        )

    def schedule_boost_polling(
        self,
        *,
        order_id: int,
        order_number: str,
        boost_id: int,
        user: UserDTO,
        lang: str,
        shop_service: Any,
        bot: Any | None,
        settings: Settings | None,
    ) -> None:
        """Spawn a safe background task polling GET /v1/boosts/<boost_id> until completed/failed."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _poll() -> None:
            client = await self.get_client()
            for _ in range(45):  # up to ~15 minutes (every 20s)
                await asyncio.sleep(20)
                try:
                    st = await client.get_boost(boost_id)
                except Exception as exc:
                    logger.debug("Muse boost #%s poll error: %s", boost_id, exc)
                    continue

                status_low = (st.status or "").lower()
                if status_low == "completed":
                    note = (
                        f"muse_boost_id={st.boost_id} | code={st.invite_code} | "
                        f"uses={st.completed_uses}/{st.uses} | status=completed"
                    )
                    try:
                        await shop_service.record_api_order_progress(
                            order_id,
                            fulfillment_note=note,
                            mark_completed=True,
                        )
                    except Exception as exc:
                        logger.warning("Failed marking boost order %s completed: %s", order_id, exc)
                    if bot is not None and user.telegram_id:
                        if lang == "fa":
                            dm = (
                                f"✅ <b>سفارش Muse Boost تکمیل شد!</b>\n\n"
                                f"🧾 سفارش: <code>{escape_html(order_number)}</code>\n"
                                f"⚡ کد دعوت: <code>{escape_html(st.invite_code)}</code>\n"
                                f"📊 انجام‌شده: <b>{st.completed_uses}/{st.uses}</b> (Boost #{st.boost_id})"
                            )
                        else:
                            dm = (
                                f"✅ <b>Muse Boost Completed!</b>\n\n"
                                f"🧾 Order: <code>{escape_html(order_number)}</code>\n"
                                f"⚡ Invite Code: <code>{escape_html(st.invite_code)}</code>\n"
                                f"📊 Completed: <b>{st.completed_uses}/{st.uses}</b> (Boost #{st.boost_id})"
                            )
                        try:
                            await bot.send_message(chat_id=user.telegram_id, text=dm, parse_mode="HTML")
                        except Exception:
                            pass
                    return

                if status_low == "failed":
                    note = (
                        f"muse_boost_id={st.boost_id} | code={st.invite_code} | "
                        f"uses={st.completed_uses}/{st.uses} | status=failed"
                    )
                    try:
                        await shop_service.record_api_order_progress(
                            order_id,
                            fulfillment_note=note,
                            mark_completed=False,
                        )
                    except Exception as exc:
                        logger.warning("Failed recording failed boost order %s: %s", order_id, exc)
                    await self._notify_admins(
                        bot,
                        settings,
                        f"🚨 <b>Muse Boost FAILED — Manual Review Needed</b>\n\n"
                        f"🧾 Order: <code>{escape_html(order_number)}</code> (User #{user.id})\n"
                        f"⚡ Boost ID: <code>{st.boost_id}</code> | Code: <code>{escape_html(st.invite_code)}</code>\n"
                        f"📊 Progress: <b>{st.completed_uses}/{st.uses}</b>\n"
                        f"<i>Note: Failed boosts are not auto-refunded by the Muse API; contact the Muse admin with boost_id={st.boost_id}.</i>",
                    )
                    return

        task = loop.create_task(_poll(), name=f"muse_boost_poll_{boost_id}")
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)

    async def sync_boost_order_status(self, order: OrderDTO, shop_service: Any) -> OrderDTO:
        """Refresh a queued Muse Boost order directly via GET /v1/boosts/<boost_id> when viewed."""
        if order.status != OrderStatus.PENDING_FULFILLMENT:
            return order
        boost_id = extract_muse_boost_id(order.fulfillment_note)
        if not boost_id:
            return order
        client = await self.get_client()
        if not client.api_key:
            return order
        try:
            st = await client.get_boost(boost_id)
        except Exception:
            return order

        status_low = (st.status or "").lower()
        note = (
            f"muse_boost_id={st.boost_id} | code={st.invite_code} | "
            f"uses={st.completed_uses}/{st.uses} | status={status_low}"
        )
        if note == (order.fulfillment_note or "") and status_low != "completed":
            return order
        try:
            return await shop_service.record_api_order_progress(
                order.id,
                fulfillment_note=note,
                mark_completed=(status_low == "completed"),
            )
        except Exception:
            return order

    async def _sync_product_manual_stock(
        self,
        product_id: int,
        new_stock: int,
        *,
        activate_if_positive: bool = False,
    ) -> int:
        """Atomically align Product.manual_stock_count with local warehouse inventory."""
        if self._session_factory is None:
            return new_stock
        from app.database.models import Product

        async with self._session_factory() as session:
            async with session.begin():
                prod = (
                    await session.execute(
                        select(Product).where(Product.id == product_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if prod is None:
                    return 0
                prod.manual_stock_count = max(0, int(new_stock))
                if activate_if_positive and prod.manual_stock_count > 0:
                    prod.is_active = True
                await session.flush()
                return int(prod.manual_stock_count)

    async def auto_restock_local_warehouse(
        self,
        *,
        shop_service: Any,
        product_id: int = 163,
        target_stock: int = 2,
        api_product_id: int = 120,
        dry_run: bool = False,
        bot: Any | None = None,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        """Check MusePromote GET /v1/products, keep shop stock synced to local warehouse, and top up to ``target_stock``."""
        import secrets as _secrets
        import time as _time

        safe_target = max(1, int(target_stock))
        local_before = await shop_service.count_available_local_stock(product_id)

        if local_before >= safe_target:
            synced = await self._sync_product_manual_stock(product_id, local_before)
            return {
                "action": "already_stocked",
                "product_id": product_id,
                "local_before": local_before,
                "bought": 0,
                "local_after": local_before,
                "manual_stock": synced,
                "upstream_stock": None,
                "remaining_chances": None,
            }

        client = await self.get_client()
        if not client.api_key:
            synced = await self._sync_product_manual_stock(product_id, local_before)
            return {
                "action": "not_configured",
                "product_id": product_id,
                "local_before": local_before,
                "bought": 0,
                "local_after": local_before,
                "manual_stock": synced,
                "upstream_stock": None,
                "remaining_chances": None,
            }

        products = await client.list_products()
        api_prod = next((p for p in products if p.product_id == api_product_id), None)
        upstream_stock = int(api_prod.stock) if (api_prod and api_prod.available) else 0

        if upstream_stock <= 0 or api_prod is None or not api_prod.available:
            synced = await self._sync_product_manual_stock(product_id, local_before)
            return {
                "action": "upstream_empty",
                "product_id": product_id,
                "local_before": local_before,
                "bought": 0,
                "local_after": local_before,
                "manual_stock": synced,
                "upstream_stock": 0,
                "remaining_chances": None,
            }

        balance = await client.get_balance()
        unit_chances = max(1, int(api_prod.chances or 1))
        needed = safe_target - local_before
        max_affordable = balance.chances // unit_chances
        to_buy = min(needed, upstream_stock, max_affordable)

        if to_buy <= 0:
            synced = await self._sync_product_manual_stock(product_id, local_before)
            await self._notify_admins(
                bot,
                settings,
                f"⚠️ <b>موجودی MusePromote شارژ شد ولی چنس شما کافی نیست!</b>\n"
                f"📦 موجودی فروشگاه MusePromote (1B): <b>{upstream_stock}</b>\n"
                f"💎 چنس باقی‌مانده شما: <b>{balance.chances}</b> (نیاز هر اکانت: {unit_chances})\n"
                f"🏪 موجودی فعلی انبار داخلی: <b>{local_before}</b>",
            )
            return {
                "action": "insufficient_chances",
                "product_id": product_id,
                "local_before": local_before,
                "bought": 0,
                "local_after": local_before,
                "manual_stock": synced,
                "upstream_stock": upstream_stock,
                "remaining_chances": balance.chances,
            }

        if dry_run:
            return {
                "action": "dry_run_would_buy",
                "product_id": product_id,
                "local_before": local_before,
                "would_buy": to_buy,
                "upstream_stock": upstream_stock,
                "remaining_chances": balance.chances,
            }

        run_tag = f"{int(_time.time())}-{_secrets.token_hex(3)}"
        bought_ids: list[int] = []
        last_rem_chances: int | None = balance.chances
        last_error: str | None = None

        for idx in range(1, to_buy + 1):
            idem_key = f"restock-{product_id}-{run_tag}-{idx}"
            try:
                res = await client.redeem_account(
                    chances=unit_chances,
                    product_id=api_product_id,
                    idempotency_key=idem_key,
                )
            except MuseAPIError as exc:
                last_error = f"{exc.error_code}: {exc.message}"
                logger.warning("Muse auto-restock redeem %s/%s failed: %s", idx, to_buy, last_error)
                break

            cred_text = format_redeem_credential_item(res)
            await shop_service.add_auto_stock(product_id, [cred_text], deduplicate=True)
            if res.redemption_id:
                bought_ids.append(res.redemption_id)
            if res.remaining_chances is not None:
                last_rem_chances = res.remaining_chances

        local_after = await shop_service.count_available_local_stock(product_id)
        synced = await self._sync_product_manual_stock(
            product_id,
            local_after,
            activate_if_positive=True,
        )

        if bought_ids or local_after > local_before:
            bought_cnt = local_after - local_before if not bought_ids else len(bought_ids)
            ids_str = ", ".join(f"#{rid}" for rid in bought_ids) or "-"
            await self._notify_admins(
                bot,
                settings,
                f"✅ <b>شارژ خودکار انبار Muse انجام شد!</b>\n\n"
                f"🛒 خریداری‌شده از API: <b>{bought_cnt}</b> عدد (<code>{escape_html(ids_str)}</code>)\n"
                f"🏪 موجودی انبار داخلی و فروشگاه (محصول #{product_id}): <b>{synced}</b> عدد\n"
                f"💎 چنس باقی‌مانده MusePromote: <b>{last_rem_chances}</b>",
            )

        return {
            "action": "restocked" if bought_ids else "redeem_failed",
            "product_id": product_id,
            "local_before": local_before,
            "bought": len(bought_ids),
            "redemption_ids": bought_ids,
            "local_after": local_after,
            "manual_stock": synced,
            "upstream_stock": upstream_stock,
            "remaining_chances": last_rem_chances,
            "error": last_error,
        }
