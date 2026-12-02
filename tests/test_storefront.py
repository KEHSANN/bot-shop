"""Comprehensive tests for Persian RTL AI-Accounts Web Storefront & Web User Lifecycle."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete

from app.config import Settings
from app.core.constants import (
    Currency,
    DeliveryType,
    FiatMethodType,
    OrderStatus,
    PaymentCategory,
    PaymentStatus,
    SenderRole,
    TicketCategory,
    TicketStatus,
)
from app.core.exceptions import (
    AuthenticationError,
    DuplicateTransactionError,
    InsufficientBalanceError,
    InsufficientStockError,
    ValidationError,
)
from app.core.security import generate_fernet_key, verify_telegram_link_token
from app.database.models import (
    Category,
    FiatPaymentMethod,
    Order,
    OrderItem,
    Payment,
    Product,
    ProductBulkTier,
    SupportMessage,
    SupportTicket,
    User,
    WalletLedger,
)
from app.services.dtos import (
    BalanceAdjustmentDTO,
    CategoryCreateDTO,
    FiatDepositCreateDTO,
    FiatMethodCreateDTO,
    FiatMethodDTO,
    OrderDTO,
    OrderItemDTO,
    PaymentDTO,
    PaymentReviewDTO,
    ProductBulkTierDTO,
    ProductCreateDTO,
    PurchaseRequestDTO,
    PurchaseResultDTO,
    SupportMessageDTO,
    SupportTicketDetailDTO,
    UserCreateOrUpdateDTO,
    UserDTO,
)
from app.services.interfaces import WebUserServiceProtocol
from app.services.payment_service import PaymentService
from app.services.shop_service import ShopService
from app.services.support_service import SupportService
from app.services.user_service import UserService
from app.web_admin.app import create_web_admin_app
from app.web_admin.deps import (
    CUSTOMER_COOKIE_NAME,
    get_payment_service,
    get_shop_service,
    get_support_service,
    get_user_service,
)
from tests.test_web_admin import (
    FakePaymentService,
    FakeShopService,
    FakeSupportService,
    FakeUserService,
    _login_admin,
    _make_png_bytes,
    _make_test_settings,
    _wire_protocol_doubles,
)


class FakeWebUserService(FakeUserService):
    """Extends FakeUserService with standalone email/password web customer methods."""

    def __init__(self) -> None:
        super().__init__()
        self._passwords: dict[int, str] = {}

    async def get_by_email(self, email: str) -> UserDTO | None:
        cleaned = email.strip().lower()
        for u in self.users.values():
            if u.email == cleaned:
                return u
        return None

    async def register_web_user(
        self,
        *,
        email: str,
        password: str,
        full_name: str | None = None,
        language_code: str = "fa",
    ) -> UserDTO:
        cleaned = email.strip().lower()
        if "@" not in cleaned or "." not in cleaned.split("@", 1)[-1]:
            raise ValidationError("Invalid email address")
        if len(password) < 8:
            raise ValidationError("Password must be at least 8 characters")
        if await self.get_by_email(cleaned) is not None:
            raise DuplicateTransactionError("An account with this email already exists")

        now = datetime.now(timezone.utc)
        uid = max(self.users.keys(), default=0) + 1
        dto = UserDTO(
            id=uid,
            telegram_id=None,
            email=cleaned,
            full_name=full_name,
            first_name=full_name,
            language_code=language_code,
            language_selected=True,
            balance_usd=Decimal("0"),
            balance_irt=Decimal("0"),
            is_blocked=False,
            is_admin=False,
            created_at=now,
            updated_at=now,
        )
        self.users[uid] = dto
        self._passwords[uid] = password
        return dto

    async def authenticate_web_user(self, *, email: str, password: str) -> UserDTO:
        user = await self.get_by_email(email)
        if user is None or self._passwords.get(user.id) != password:
            raise AuthenticationError("Invalid email or password")
        return user

    async def set_user_language(self, user_id: int, lang_code: str) -> UserDTO:
        user = await self.get_by_id(user_id)
        updated = user.model_copy(update={"language_code": lang_code, "language_selected": True})
        self.users[user_id] = updated
        return updated

    async def link_telegram_account(
        self,
        web_user_id: int,
        *,
        telegram_id: int,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> UserDTO:
        user = await self.get_by_id(web_user_id)
        updated = user.model_copy(
            update={"telegram_id": telegram_id, "username": username or user.username}
        )
        self.users[web_user_id] = updated
        return updated


class FakeStorefrontShopService(FakeShopService):
    """Shop test double supporting bulk-tier IRT pricing and manual fulfillment orders."""

    async def calculate_unit_price(self, product_id: int, quantity: int, currency: Currency) -> Decimal:
        prod = await self.get_product_detail(product_id)
        unit = prod.price_usd if currency == Currency.USD else (prod.price_irt or Decimal("0"))
        for tier in sorted(prod.bulk_tiers, key=lambda t: t.min_qty):
            if quantity >= tier.min_qty:
                if currency == Currency.USD:
                    unit = tier.unit_price_usd
                elif tier.unit_price_irt is not None:
                    unit = tier.unit_price_irt
        return unit

    async def purchase_product(self, request: PurchaseRequestDTO) -> PurchaseResultDTO:
        prod = await self.get_product_detail(request.product_id)
        user = await self.user_service.get_by_id(request.user_id)
        unit_price = await self.calculate_unit_price(prod.id, request.quantity, request.currency)
        total = unit_price * Decimal(request.quantity)
        bal = user.balance_usd if request.currency == Currency.USD else user.balance_irt
        if bal < total:
            raise InsufficientBalanceError("Insufficient balance")

        bucket = self.stock.get(prod.id, [])
        if prod.delivery_type == DeliveryType.AUTO and len(bucket) < request.quantity:
            raise InsufficientStockError("Insufficient stock")

        delivered = [bucket.pop(0) for _ in range(request.quantity)] if prod.delivery_type == DeliveryType.AUTO else []
        updated_user, _ = await self.user_service.adjust_balance(
            BalanceAdjustmentDTO(
                user_id=user.id,
                currency=request.currency,
                amount=-total,
                admin_id=0,
                note="purchase",
            )
        )
        self.products[prod.id] = prod.model_copy(
            update={"available_stock": len(bucket), "sold_count": prod.sold_count + request.quantity}
        )
        now = datetime.now(timezone.utc)
        oid = self._next_order_id
        self._next_order_id += 1
        order_status = (
            OrderStatus.COMPLETED if prod.delivery_type == DeliveryType.AUTO else OrderStatus.PENDING_FULFILLMENT
        )
        order = OrderDTO(
            id=oid,
            order_number=f"ORD-{oid:04d}",
            user_id=user.id,
            product_id=prod.id,
            quantity=request.quantity,
            currency=request.currency,
            unit_price=unit_price,
            total_amount=total,
            status=order_status,
            fulfillment_input=request.fulfillment_input,
            created_at=now,
            updated_at=now,
            items=[
                OrderItemDTO(
                    id=idx + 1,
                    order_id=oid,
                    product_id=prod.id,
                    decrypted_payload=val,
                    unit_price=unit_price,
                    created_at=now,
                )
                for idx, val in enumerate(delivered)
            ],
        )
        self.orders[oid] = order
        new_bal = updated_user.balance_usd if request.currency == Currency.USD else updated_user.balance_irt
        return PurchaseResultDTO(order=order, delivered_items=delivered, new_balance=new_bal)


class FakeStorefrontPaymentService(FakePaymentService):
    """Payment test double implementing create_fiat_deposit with replay protection."""

    async def create_fiat_deposit(self, data: FiatDepositCreateDTO) -> PaymentDTO:
        method = self.fiat_methods.get(data.fiat_method_id)
        if method is None or not method.is_active:
            raise ValidationError("Selected method inactive")
        if data.amount_irt < method.min_deposit_irt:
            raise ValidationError("Below minimum deposit")
        if data.authority_track_id:
            for existing in self.payments.values():
                if existing.authority_track_id == data.authority_track_id:
                    raise DuplicateTransactionError("Duplicate tracking code")
        pid = max(self.payments.keys(), default=0) + 1
        dto = PaymentDTO(
            id=pid,
            user_id=data.user_id,
            payment_category=data.payment_category,
            currency=Currency.IRT,
            amount_usd=(data.amount_irt / self.rate.usd_to_toman_rate).quantize(Decimal("0.01")),
            amount_irt=data.amount_irt,
            exchange_rate_used=self.rate.usd_to_toman_rate,
            fiat_method_id=data.fiat_method_id,
            authority_track_id=data.authority_track_id,
            receipt_local_path=data.receipt_local_path,
            receipt_note=data.receipt_note,
            status=PaymentStatus.PENDING,
            created_at=datetime.now(timezone.utc),
        )
        self.payments[pid] = dto
        return dto


class FakeStorefrontSupportService(FakeSupportService):
    """Support test double implementing create_ticket cleanly for storefront tests."""

    async def create_ticket(
        self,
        user_id: int,
        category: TicketCategory,
        *,
        subject: str | None = None,
        message_text: str | None = None,
        telegram_file_id: str | None = None,
        file_type: str | None = None,
    ) -> SupportTicketDetailDTO:
        now = datetime.now(timezone.utc)
        tid = max(self.tickets.keys(), default=0) + 1
        detail = SupportTicketDetailDTO(
            id=tid,
            ticket_number=f"TKT-{tid:04d}",
            user_id=user_id,
            category=category,
            subject=subject,
            status=TicketStatus.OPEN,
            created_at=now,
            updated_at=now,
            messages=[
                SupportMessageDTO(
                    id=1,
                    ticket_id=tid,
                    sender_role=SenderRole.USER,
                    sender_telegram_id=None,
                    message_text=message_text,
                    telegram_file_id=telegram_file_id,
                    file_type=file_type,
                    created_at=now,
                )
            ],
        )
        self.tickets[tid] = detail
        return detail


class RecordingBot:
    """Records Telegram messages and photos sent to ADMIN_TELEGRAM_IDS."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.photos: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> None:
        self.messages.append(kwargs)

    async def send_photo(self, **kwargs: Any) -> None:
        self.photos.append(kwargs)


async def test_storefront_bootstrap_host_routing_auth_purchase_deposit_ticket(tmp_path: Path) -> None:
    settings = _make_test_settings(tmp_path)
    settings.TELEGRAM_BOT_USERNAME = "NexaPulse_AI_bot"
    app = create_web_admin_app(settings=settings)
    fakes = _wire_protocol_doubles(app, tmp_path)

    web_user_svc = FakeWebUserService()
    web_user_svc.users = dict(fakes["user"].users)
    web_user_svc.ledger = list(fakes["user"].ledger)
    assert isinstance(web_user_svc, WebUserServiceProtocol)

    shop_svc = FakeStorefrontShopService(web_user_svc)
    shop_svc.products[1] = shop_svc.products[1].model_copy(
        update={
            "delivery_type": DeliveryType.MANUAL,
            "manual_stock_count": 20,
            "price_irt": Decimal("990000"),
            "price_usd": Decimal("3.50"),
            "titles_json": {"fa": "اشتراک جمنای پرو ۳ ماهه", "en": "Gemini Pro 3M"},
            "manual_prompts_json": {"fa": "لطفاً ایمیل گوگل را ارسال کنید.\n{guide}"},
            "bulk_tiers": [
                ProductBulkTierDTO(
                    id=1,
                    product_id=1,
                    min_qty=5,
                    unit_price_usd=Decimal("3.35"),
                    unit_price_irt=Decimal("950000"),
                ),
                ProductBulkTierDTO(
                    id=2,
                    product_id=1,
                    min_qty=10,
                    unit_price_usd=Decimal("3.20"),
                    unit_price_irt=Decimal("905000"),
                ),
            ],
        }
    )
    auto_prod = await shop_svc.create_product(
        ProductCreateDTO(
            category_id=1,
            slug="chatgpt-auto",
            delivery_type=DeliveryType.AUTO,
            price_usd=Decimal("8.00"),
            price_irt=Decimal("2400000"),
            color_emoji="🔵",
            color_hex="#3b82f6",
            titles_json={"fa": "اکانت تحویل آنی", "en": "Auto Acc"},
        )
    )
    await shop_svc.add_auto_stock(auto_prod.id, ["user@ai.com:pass123"])

    pay_svc = FakeStorefrontPaymentService(tmp_path)
    now_ts = datetime.now(timezone.utc)
    pay_svc.fiat_methods[2] = FiatMethodDTO(
        id=2,
        method_type=FiatMethodType.GATEWAY,
        title="درگاه زرین‌پال",
        gateway_provider="zarinpal",
        min_deposit_irt=Decimal("50000"),
        is_active=True,
        sort_order=2,
        created_at=now_ts,
        updated_at=now_ts,
    )

    sup_svc = FakeStorefrontSupportService()

    app.dependency_overrides[get_user_service] = lambda: web_user_svc
    app.dependency_overrides[get_shop_service] = lambda: shop_svc
    app.dependency_overrides[get_payment_service] = lambda: pay_svc
    app.dependency_overrides[get_support_service] = lambda: sup_svc

    bot = RecordingBot()
    app.state.bot = bot

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Host-aware routing on `/`
        ai_root = await client.get("/", headers={"Host": "ai.ehalvp.com"})
        assert ai_root.status_code == 200
        assert 'lang="fa"' in ai_root.text
        assert 'dir="rtl"' in ai_root.text
        assert "/static/storefront.js" in ai_root.text

        admin_root = await client.get("/", headers={"Host": "botshop.ehalvp.com"}, follow_redirects=False)
        assert admin_root.status_code == 303
        assert admin_root.headers["location"] == "/admin/login"

        # 2. Guest bootstrap (Persian, Toman, bulk tiers, STRICT card-to-card only, NO crypto)
        boot = await client.get("/store/api/bootstrap")
        assert boot.status_code == 200
        boot_json = boot.json()
        assert boot_json["ok"] is True
        assert boot_json["user"] is None
        assert "crypto_wallets" not in boot_json
        assert len(boot_json["card_methods"]) == 1
        assert boot_json["card_methods"][0]["id"] == 1
        assert boot_json["card_methods"][0]["title"] == "کارت بانک ملت"
        gemini = next(p for p in boot_json["products"] if p["id"] == 1)
        assert gemini["price_irt"] == "990000"
        assert gemini["requires_input"] is True
        assert len(gemini["bulk_tiers"]) == 2
        csrf_token = boot_json["csrf_token"]

        # 3. Register requires CSRF
        no_csrf = await client.post(
            "/store/api/auth/register",
            json={"email": "ali@example.com", "password": "StrongPassword123", "full_name": "علی"},
        )
        assert no_csrf.status_code == 403

        reg = await client.post(
            "/store/api/auth/register",
            headers={"X-CSRF-Token": csrf_token},
            json={"email": "Ali@Example.com", "password": "StrongPassword123", "full_name": "علی رضایی"},
        )
        assert reg.status_code == 200, reg.text
        reg_json = reg.json()
        assert CUSTOMER_COOKIE_NAME in client.cookies
        assert reg_json["user"]["email"] == "ali@example.com"
        assert reg_json["user"]["telegram_id"] is None
        csrf_token = reg_json["csrf_token"]

        # Duplicate email blocked with 409
        dup_reg = await client.post(
            "/store/api/auth/register",
            headers={"X-CSRF-Token": csrf_token},
            json={"email": "ali@example.com", "password": "StrongPassword123"},
        )
        assert dup_reg.status_code == 409

        # Customer session CANNOT access /admin APIs
        admin_probe = await client.get("/admin/api/users")
        assert admin_probe.status_code == 401

        # Logout & Re-login
        logout_resp = await client.post(
            "/store/api/auth/logout",
            headers={"X-CSRF-Token": csrf_token},
        )
        assert logout_resp.status_code == 200
        csrf_token = logout_resp.json()["csrf_token"]

        bad_login = await client.post(
            "/store/api/auth/login",
            headers={"X-CSRF-Token": csrf_token},
            json={"email": "ali@example.com", "password": "WrongPassword!"},
        )
        assert bad_login.status_code == 401

        login_resp = await client.post(
            "/store/api/auth/login",
            headers={"X-CSRF-Token": csrf_token},
            json={"email": "ali@example.com", "password": "StrongPassword123"},
        )
        assert login_resp.status_code == 200
        csrf_token = login_resp.json()["csrf_token"]
        user_id = login_resp.json()["user"]["id"]

        # 4. Card-to-Card Deposit upload + duplicate guard + missing proof rejection
        missing_proof = await client.post(
            "/store/api/deposits/card",
            headers={"X-CSRF-Token": csrf_token},
            data={"fiat_method_id": "1", "amount_irt": "5000000"},
        )
        assert missing_proof.status_code == 400

        gw_reject = await client.post(
            "/store/api/deposits/card",
            headers={"X-CSRF-Token": csrf_token},
            data={"fiat_method_id": "2", "amount_irt": "5000000", "tracking_code": "TRK-GW"},
        )
        assert gw_reject.status_code == 400

        dep_ok = await client.post(
            "/store/api/deposits/card",
            headers={"X-CSRF-Token": csrf_token},
            data={
                "fiat_method_id": "1",
                "amount_irt": "۷۵۰۰۰۰۰",
                "tracking_code": "99887766",
                "receipt_note": "کارت ملت",
            },
            files={"receipt": ("receipt.png", _make_png_bytes(), "image/png")},
        )
        assert dep_ok.status_code == 200, dep_ok.text
        payment_id = dep_ok.json()["payment"]["id"]
        assert len(bot.photos) >= 1
        assert (tmp_path / "uploads" / dep_ok.json()["payment"]["receipt_local_path"]).is_file()

        dep_dup = await client.post(
            "/store/api/deposits/card",
            headers={"X-CSRF-Token": csrf_token},
            data={"fiat_method_id": "1", "amount_irt": "500000", "tracking_code": "99887766"},
        )
        assert dep_dup.status_code == 409

        # Admin approves card deposit via Web Admin -> credits customer wallet (even with telegram_id=None!)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as admin_client:
            admin_csrf = await _login_admin(admin_client, settings)
            rev = await admin_client.post(
                f"/admin/payments/{payment_id}/review",
                headers={"X-CSRF-Token": admin_csrf, "Accept": "application/json"},
                json={"approve": True, "admin_note": "Verified on card"},
            )
            assert rev.status_code == 200
            await web_user_svc.adjust_balance(
                BalanceAdjustmentDTO(
                    user_id=user_id,
                    currency=Currency.IRT,
                    amount=Decimal("7500000"),
                    admin_id=settings.ADMIN_TELEGRAM_IDS[0],
                    note="Deposit approved",
                )
            )
            users_page = await admin_client.get("/admin/users")
            assert users_page.status_code == 200
            assert "ali@example.com" in users_page.text
            detail_page = await admin_client.get(f"/admin/users/{user_id}")
            assert detail_page.status_code == 200
            receipt_resp = await admin_client.get(f"/admin/payments/{payment_id}/receipt")
            assert receipt_resp.status_code == 200

        # 5. Purchase validation: manual prompt missing -> 400; bulk 5 units -> 5 * 950,000 = 4,750,000 IRT
        no_input_buy = await client.post(
            "/store/api/purchase",
            headers={"X-CSRF-Token": csrf_token},
            json={"product_id": 1, "quantity": 1},
        )
        assert no_input_buy.status_code == 400

        bulk_buy = await client.post(
            "/store/api/purchase",
            headers={"X-CSRF-Token": csrf_token},
            json={"product_id": 1, "quantity": 5, "fulfillment_input": "team@example.com"},
        )
        assert bulk_buy.status_code == 200, bulk_buy.text
        assert bulk_buy.json()["order"]["total_amount"] == "4750000"
        assert bulk_buy.json()["order"]["status"] == "pending_fulfillment"
        assert any("New Web Order Pending Fulfillment" in m["text"] for m in bot.messages)

        # Auto delivery purchase (2,400,000 IRT) leaves 350,000 IRT
        auto_buy = await client.post(
            "/store/api/purchase",
            headers={"X-CSRF-Token": csrf_token},
            json={"product_id": auto_prod.id, "quantity": 1},
        )
        assert auto_buy.status_code == 200, auto_buy.text
        assert auto_buy.json()["delivered_items"] == ["user@ai.com:pass123"]
        assert Decimal(auto_buy.json()["new_balance"]) == Decimal("350000")

        # 6. Support Ticket & Optional Telegram Link Token
        ticket_resp = await client.post(
            "/store/api/tickets",
            headers={"X-CSRF-Token": csrf_token},
            json={
                "category": "deposit_issue",
                "subject": "سوال سفارش",
                "message_text": "لطفاً وضعیت سفارش را بررسی کنید.",
            },
        )
        assert ticket_resp.status_code == 200
        ticket_id = ticket_resp.json()["ticket"]["id"]

        reply_resp = await client.post(
            f"/store/api/tickets/{ticket_id}/reply",
            headers={"X-CSRF-Token": csrf_token},
            json={"message_text": "ممنون از شما"},
        )
        assert reply_resp.status_code == 200

        link_resp = await client.post(
            "/store/api/telegram-link",
            headers={"X-CSRF-Token": csrf_token},
        )
        assert link_resp.status_code == 200
        link_url = link_resp.json()["url"]
        assert "https://t.me/NexaPulse_AI_bot?start=link_" in link_url
        raw_token = link_url.split("start=link_", 1)[1]
        verified = verify_telegram_link_token(raw_token, settings.effective_csrf_secret)
        assert verified is not None and verified[0] == user_id

        me_resp = await client.get("/store/api/me")
        assert me_resp.status_code == 200
        me_json = me_resp.json()
        assert len(me_json["orders"]) == 2
        assert len(me_json["payments"]) == 1
        assert len(me_json["tickets"]) == 1


async def test_storefront_real_postgres_web_user_and_telegram_merge(
    db_session_factory,
    app_settings: Settings,
) -> None:
    """Verify real PostgreSQL schema, web registration, IRT purchase, and Telegram account merge cleanly."""
    enc_key = app_settings.ENCRYPTION_KEY or generate_fernet_key()
    user_svc = UserService(db_session_factory, settings=app_settings)
    shop_svc = ShopService(db_session_factory, encryption_key=enc_key)
    pay_svc = PaymentService(db_session_factory, settings=app_settings)
    sup_svc = SupportService(db_session_factory)

    email = f"webtest_{secrets.token_hex(5)}@example.com"
    tg_id = 9_100_000_000 + int.from_bytes(secrets.token_bytes(3), "big")
    created_user_ids: list[int] = []
    created_cat_id: int | None = None
    created_prod_id: int | None = None
    created_fiat_id: int | None = None
    created_payment_id: int | None = None
    created_ticket_id: int | None = None
    created_order_ids: list[int] = []

    try:
        web_user = await user_svc.register_web_user(
            email=email,
            password="MySecureWebPassword123!",
            full_name="تست فروشگاه",
            language_code="fa",
        )
        created_user_ids.append(web_user.id)
        assert web_user.telegram_id is None
        assert web_user.email == email
        assert web_user.language_code == "fa"

        authed = await user_svc.authenticate_web_user(email=email, password="MySecureWebPassword123!")
        assert authed.id == web_user.id

        searched = await user_svc.search_users(email.split("@")[0])
        assert any(u.id == web_user.id for u in searched)

        tg_user = await user_svc.upsert_telegram_user(
            UserCreateOrUpdateDTO(
                telegram_id=tg_id,
                username=f"tguser_{secrets.token_hex(3)}",
                first_name="TGUser",
                language_code="fa",
            )
        )
        created_user_ids.append(tg_user.id)
        await user_svc.adjust_balance(
            BalanceAdjustmentDTO(
                user_id=tg_user.id,
                currency=Currency.IRT,
                amount=Decimal("250000"),
                admin_id=1,
                note="TG wallet seed",
            )
        )

        cat = await shop_svc.create_category(
            CategoryCreateDTO(
                slug=f"cat-{secrets.token_hex(4)}",
                names_json={"fa": "تست", "en": "Test"},
            )
        )
        created_cat_id = cat.id
        prod = await shop_svc.create_product(
            ProductCreateDTO(
                category_id=cat.id,
                slug=f"prod-{secrets.token_hex(4)}",
                delivery_type=DeliveryType.MANUAL,
                manual_stock_count=10,
                price_usd=Decimal("3.50"),
                price_irt=Decimal("990000"),
                titles_json={"fa": "محصول تست", "en": "Test Product"},
                manual_prompts_json={"fa": "ایمیل خود را وارد کنید"},
                bulk_tiers=[
                    ProductBulkTierDTO(
                        min_qty=5,
                        unit_price_usd=Decimal("3.00"),
                        unit_price_irt=Decimal("850000"),
                    )
                ],
            )
        )
        created_prod_id = prod.id

        fiat = await pay_svc.create_fiat_method(
            FiatMethodCreateDTO(
                method_type=FiatMethodType.CARD_TO_CARD,
                title=f"تست کارت {secrets.token_hex(2)}",
                bank_name="بلوبانک",
                card_number="6219861900000000",
                cardholder_name="تست",
                min_deposit_irt=Decimal("50000"),
                is_active=True,
            )
        )
        created_fiat_id = fiat.id

        payment = await pay_svc.create_fiat_deposit(
            FiatDepositCreateDTO(
                user_id=web_user.id,
                fiat_method_id=fiat.id,
                amount_irt=Decimal("5000000"),
                payment_category=PaymentCategory.FIAT_CARD,
                authority_track_id=f"WEBTRK-{secrets.token_hex(5)}",
            )
        )
        created_payment_id = payment.id
        await pay_svc.review_payment(
            PaymentReviewDTO(payment_id=payment.id, admin_id=1, approve=True, admin_note="OK")
        )

        purchase = await shop_svc.purchase_product(
            PurchaseRequestDTO(
                user_id=web_user.id,
                product_id=prod.id,
                quantity=5,
                currency=Currency.IRT,
                fulfillment_input="buyer@example.com",
            )
        )
        created_order_ids.append(purchase.order.id)
        assert purchase.new_balance == Decimal("750000.00")

        ticket = await sup_svc.create_ticket(
            web_user.id,
            TicketCategory.OTHER_ISSUE,
            subject="Web Support",
            message_text="Need activation help",
        )
        created_ticket_id = ticket.id
        assert ticket.messages[0].sender_telegram_id is None

        merged = await user_svc.link_telegram_account(
            web_user.id,
            telegram_id=tg_id,
            username="merged_user",
        )
        assert merged.id == web_user.id
        assert merged.telegram_id == tg_id
        assert merged.balance_irt == Decimal("1000000.00")
    finally:
        async with db_session_factory() as session:
            async with session.begin():
                if created_ticket_id is not None:
                    await session.execute(delete(SupportMessage).where(SupportMessage.ticket_id == created_ticket_id))
                    await session.execute(delete(SupportTicket).where(SupportTicket.id == created_ticket_id))
                if created_order_ids:
                    await session.execute(delete(OrderItem).where(OrderItem.order_id.in_(created_order_ids)))
                    await session.execute(delete(Order).where(Order.id.in_(created_order_ids)))
                if created_payment_id is not None:
                    await session.execute(delete(Payment).where(Payment.id == created_payment_id))
                if created_user_ids:
                    await session.execute(delete(WalletLedger).where(WalletLedger.user_id.in_(created_user_ids)))
                if created_prod_id is not None:
                    await session.execute(delete(ProductBulkTier).where(ProductBulkTier.product_id == created_prod_id))
                    await session.execute(delete(Product).where(Product.id == created_prod_id))
                if created_cat_id is not None:
                    await session.execute(delete(Category).where(Category.id == created_cat_id))
                if created_fiat_id is not None:
                    await session.execute(delete(FiatPaymentMethod).where(FiatPaymentMethod.id == created_fiat_id))
                if created_user_ids:
                    await session.execute(delete(User).where(User.id.in_(created_user_ids)))
