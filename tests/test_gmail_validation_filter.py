"""Tests for customer manual-order Gmail/format validation filter (Bot + Web Storefront)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from app.bot.handlers.shop import cb_purchase_product, msg_manual_fulfillment_input
from app.bot.keyboards.common_kb import ProdCB
from app.bot.states import ShopStates
from app.core.constants import Currency, DeliveryType, OrderStatus
from app.core.security import validate_manual_fulfillment_input
from app.services.dtos import (
    OrderDTO,
    ProductDetailDTO,
    PurchaseRequestDTO,
    PurchaseResultDTO,
    UserDTO,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def test_validate_manual_fulfillment_input_gmail_pipe_and_plain() -> None:
    pipe_prompts = {
        "fa": "لطفاً اطلاعات جیمیل را به این فرمت ارسال کنید:\nemail@gmail.com|password|2FA_32_character",
        "en": "Send your Gmail info in this format:\nemail@gmail.com|password|2FA_32_character",
    }

    # Missing Gmail -> rejected with format hint
    ok, html_err, plain_err = validate_manual_fulfillment_input(
        "سلام سفارش دارم", manual_prompts_json=pipe_prompts, lang="fa"
    )
    assert ok is False
    assert html_err is not None and "email@gmail.com|password|2FA_32_character" in html_err
    assert "ثبت نشد" in html_err
    assert plain_err is not None and "email@gmail.com|password|2FA_32_character" in plain_err

    # Non-Gmail domain -> rejected
    ok2, html_err2, _ = validate_manual_fulfillment_input(
        "ali@yahoo.com|Pass123|ABCDEF123456", manual_prompts_json=pipe_prompts, lang="fa"
    )
    assert ok2 is False
    assert html_err2 is not None and "email@gmail.com|password|2FA_32_character" in html_err2

    # Missing password segment -> rejected
    ok3, _, _ = validate_manual_fulfillment_input(
        "ali@gmail.com", manual_prompts_json=pipe_prompts, lang="fa"
    )
    assert ok3 is False

    # Valid Gmail + password + 2FA -> accepted (including spaces around | and multi-line bulk)
    ok4, html_err4, plain_err4 = validate_manual_fulfillment_input(
        "ali.test+1@gmail.com | MyPass123 | JBSWY3DPEHPK3PXP",
        manual_prompts_json=pipe_prompts,
        lang="fa",
    )
    assert ok4 is True and html_err4 is None and plain_err4 is None

    # 8-digit backup code (inline, spaced, multi-line, or 2-part without strict last segment) -> accepted
    assert validate_manual_fulfillment_input(
        "ali@gmail.com|MyPass123|12345678", manual_prompts_json=pipe_prompts, lang="fa"
    )[0] is True
    assert validate_manual_fulfillment_input(
        "ali@gmail.com|MyPass123|1234 5678", manual_prompts_json=pipe_prompts, lang="fa"
    )[0] is True
    assert validate_manual_fulfillment_input(
        "ali@gmail.com|MyPass123\n12345678\n87654321", manual_prompts_json=pipe_prompts, lang="fa"
    )[0] is True
    assert validate_manual_fulfillment_input(
        "ali@gmail.com|MyPass123", manual_prompts_json=pipe_prompts, lang="fa"
    )[0] is True
    # Multi-line bulk with invalid second email -> rejected
    assert validate_manual_fulfillment_input(
        "a@gmail.com|p1|12345678\nb@yahoo.com|p2|87654321", manual_prompts_json=pipe_prompts, lang="fa"
    )[0] is False

    ok5, _, _ = validate_manual_fulfillment_input(
        "a@gmail.com|p1|2fa1\nb@gmail.com|p2|2fa2",
        manual_prompts_json=pipe_prompts,
        lang="fa",
    )
    assert ok5 is True

    # Gmail-only prompt (no pipe template)
    gmail_only = {"fa": "لطفاً آدرس جیمیل خود را ارسال کنید"}
    ok6, err6, _ = validate_manual_fulfillment_input("not-an-email", manual_prompts_json=gmail_only, lang="fa")
    assert ok6 is False and err6 is not None and "@gmail.com" in err6
    ok7, _, _ = validate_manual_fulfillment_input("ali@yahoo.com", manual_prompts_json=gmail_only, lang="fa")
    assert ok7 is False
    ok8, _, _ = validate_manual_fulfillment_input("ali@gmail.com", manual_prompts_json=gmail_only, lang="fa")
    assert ok8 is True

    # Generic email prompt (no gmail mention)
    generic_email = {"en": "Enter email", "fa": "ایمیل خود را وارد کنید"}
    ok9, _, _ = validate_manual_fulfillment_input("just text", manual_prompts_json=generic_email, lang="en")
    assert ok9 is False
    ok10, _, _ = validate_manual_fulfillment_input("buyer@example.com", manual_prompts_json=generic_email, lang="en")
    assert ok10 is True

    # Non-email custom prompt (e.g. SheerID URL) even when manual_prompt_key is default
    url_prompt = {"fa": "لطفاً لینک SheerID ارسال کنید:\nhttps://services.sheerid.com/verify/..."}
    ok11, _, _ = validate_manual_fulfillment_input(
        "https://services.sheerid.com/verify/abc123",
        manual_prompts_json=url_prompt,
        manual_prompt_key="shop.manual_input_prompt",
        lang="fa",
    )
    assert ok11 is True


async def test_bot_manual_order_blocks_purchase_until_valid_gmail_submitted() -> None:
    """Invalid input must NOT call purchase_product or deduct wallet; valid input creates order once."""
    now = _now()
    user = UserDTO(
        id=11,
        telegram_id=555001,
        username="buyer_fa",
        first_name="Reza",
        language_code="fa",
        balance_usd=Decimal("20.00"),
        balance_irt=Decimal("5000000"),
        created_at=now,
        updated_at=now,
    )
    product = ProductDetailDTO(
        id=1,
        category_id=1,
        slug="gemini-pro-6m",
        delivery_type=DeliveryType.MANUAL,
        manual_prompt_key="shop.manual_input_prompt",
        price_usd=Decimal("4.20"),
        price_irt=Decimal("1260000"),
        color_emoji="🟢",
        color_hex="#22c55e",
        is_pinned=True,
        is_active=True,
        sort_order=1,
        manual_stock_count=10,
        low_stock_threshold=5,
        sold_count=0,
        titles_json={"fa": "جمنای ۳ ماهه", "en": "Gemini 3M"},
        descriptions_json={},
        rules_json={},
        manual_prompts_json={
            "fa": "لطفاً اطلاعات جیمیل را به فرمت زیر ارسال کنید:\nemail@gmail.com|password|2FA_32_character"
        },
        available_stock=10,
        created_at=now,
        updated_at=now,
        bulk_tiers=[],
    )

    purchase_calls: list[PurchaseRequestDTO] = []

    class FakeShopSvc:
        async def get_product_detail(self, product_id: int) -> ProductDetailDTO:
            assert product_id == 1
            return product

        async def calculate_unit_price(self, product_id: int, qty: int, currency: Currency) -> Decimal:
            return Decimal("1260000") if currency == Currency.IRT else Decimal("4.20")

        async def purchase_product(self, req: PurchaseRequestDTO) -> PurchaseResultDTO:
            purchase_calls.append(req)
            order = OrderDTO(
                id=99,
                order_number="ORD-GMAIL-99",
                user_id=req.user_id,
                product_id=req.product_id,
                quantity=req.quantity,
                currency=req.currency,
                unit_price=Decimal("1260000"),
                total_amount=Decimal("1260000"),
                status=OrderStatus.PENDING_FULFILLMENT,
                fulfillment_input=req.fulfillment_input,
                created_at=now,
                updated_at=now,
            )
            return PurchaseResultDTO(
                order=order,
                delivered_items=[],
                new_balance=Decimal("3740000"),
            )

    class FakeI18n:
        async def get_text(self, key: str, lang: str, **kwargs: Any) -> str:
            if key == "shop.order_pending_fulfillment":
                return f"Order registered: {kwargs.get('order_number')}"
            return key

    storage = MemoryStorage()
    state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=555001, user_id=555001))
    bot_mock = MagicMock()
    bot_mock.send_message = AsyncMock()

    cb = MagicMock()
    cb.bot = bot_mock
    cb.answer = AsyncMock()
    cb.message = MagicMock()
    cb.message.photo = None
    cb.message.document = None
    cb.message.video = None
    cb.message.edit_text = AsyncMock()
    cb.message.answer = AsyncMock()

    shop_svc = FakeShopSvc()
    i18n = FakeI18n()

    try:
        # Step 1: Click Buy IRT -> prompts for Gmail, does NOT call purchase_product yet!
        await cb_purchase_product(
            cb, ProdCB(id=1, action="buy_irt"), state, user, "fa", i18n, shop_svc  # type: ignore[arg-type]
        )
        assert len(purchase_calls) == 0
        assert await state.get_state() == ShopStates.waiting_manual_input.state

        # Step 2: Send invalid message without Gmail -> rejected, still 0 purchase_calls, stays in FSM
        bad_msg = MagicMock()
        bad_msg.bot = bot_mock
        bad_msg.text = "سلام بدون جیمیل"
        bad_msg.caption = None
        bad_msg.answer = AsyncMock()
        await msg_manual_fulfillment_input(
            bad_msg, state, user, "fa", i18n, shop_svc  # type: ignore[arg-type]
        )
        assert len(purchase_calls) == 0
        assert await state.get_state() == ShopStates.waiting_manual_input.state
        err_sent = bad_msg.answer.call_args.args[0]
        assert "ثبت نشد" in err_sent
        assert "email@gmail.com|password|2FA_32_character" in err_sent

        # Step 3: Send valid Gmail|password|2FA -> commits purchase_product exactly once!
        good_msg = MagicMock()
        good_msg.bot = bot_mock
        good_msg.text = "customer@gmail.com|MyPass123|ABCDEF1234567890"
        good_msg.caption = None
        good_msg.answer = AsyncMock()
        await msg_manual_fulfillment_input(
            good_msg, state, user, "fa", i18n, shop_svc  # type: ignore[arg-type]
        )
        assert len(purchase_calls) == 1
        assert purchase_calls[0].fulfillment_input == "customer@gmail.com|MyPass123|ABCDEF1234567890"
        assert await state.get_state() is None
        assert "ORD-GMAIL-99" in good_msg.answer.call_args.args[0]
    finally:
        await storage.close()


async def test_db_email_search_finds_user_and_orders_from_fulfillment_input(
    db_session_factory: Any,
    app_settings: Any,
) -> None:
    """Searching a Gmail submitted on an order finds BOTH the Telegram user and the order in PostgreSQL."""
    import secrets
    from sqlalchemy import delete
    from app.core.security import generate_fernet_key
    from app.database.models import Category, Order, Product, User, WalletLedger
    from app.services.dtos import (
        BalanceAdjustmentDTO,
        CategoryCreateDTO,
        ProductCreateDTO,
        UserCreateOrUpdateDTO,
    )
    from app.services.shop_service import ShopService
    from app.services.user_service import UserService

    user_svc = UserService(db_session_factory, settings=app_settings)
    shop_svc = ShopService(db_session_factory, encryption_key=generate_fernet_key())

    tg_id = 7_500_000_000 + secrets.randbelow(900_000)
    unique_email = f"lookup.{secrets.token_hex(4)}@gmail.com"
    cat_id: int | None = None
    prod_id: int | None = None
    user_id: int | None = None
    try:
        u = await user_svc.upsert_telegram_user(
            UserCreateOrUpdateDTO(telegram_id=tg_id, username="email_finder", first_name="Finder")
        )
        user_id = u.id
        await user_svc.adjust_balance(
            BalanceAdjustmentDTO(
                user_id=u.id,
                currency=Currency.USD,
                amount=Decimal("20.00"),
                admin_id=1,
                note="Test fund",
            )
        )
        cat = await shop_svc.create_category(
            CategoryCreateDTO(slug=f"cat-em-{secrets.token_hex(3)}", names_json={"en": "EmailSearchCat"})
        )
        cat_id = cat.id
        prod = await shop_svc.create_product(
            ProductCreateDTO(
                category_id=cat.id,
                slug=f"prod-em-{secrets.token_hex(3)}",
                delivery_type=DeliveryType.MANUAL,
                manual_prompt_key="shop.manual_input_prompt",
                manual_prompts_json={"en": "email@gmail.com|password|2FA_32_character"},
                price_usd=Decimal("4.20"),
                price_irt=Decimal("1260000"),
                manual_stock_count=5,
                titles_json={"en": "Gemini Test"},
            )
        )
        prod_id = prod.id
        res = await shop_svc.purchase_product(
            PurchaseRequestDTO(
                user_id=u.id,
                product_id=prod.id,
                quantity=1,
                currency=Currency.USD,
                fulfillment_input=f"{unique_email}|MyPass123|12345678",
            )
        )

        # 1. UserService.search_users finds Telegram user by order fulfillment_input email!
        found_users = await user_svc.search_users(unique_email)
        assert any(item.id == u.id for item in found_users)

        # 2. ShopService.list_orders(search=...) finds the exact order!
        found_orders = await shop_svc.list_orders(search=unique_email)
        assert any(o.id == res.order.id for o in found_orders)
    finally:
        async with db_session_factory() as session:
            async with session.begin():
                if user_id is not None:
                    await session.execute(delete(Order).where(Order.user_id == user_id))
                    await session.execute(delete(WalletLedger).where(WalletLedger.user_id == user_id))
                    await session.execute(delete(User).where(User.id == user_id))
                if prod_id is not None:
                    await session.execute(delete(Product).where(Product.id == prod_id))
                if cat_id is not None:
                    await session.execute(delete(Category).where(Category.id == cat_id))
