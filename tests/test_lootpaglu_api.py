"""Comprehensive tests for LootPaglu API integration (ChatGPT automated delivery & auto-refund)."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy import delete

from app.bot.handlers.shop import _product_requires_manual_input, cb_purchase_product
from app.bot.keyboards.admin_kb import build_lootpaglu_api_kb, build_lootpaglu_products_kb
from app.bot.keyboards.common_kb import ProdCB
from app.core.constants import Currency, DeliveryType, OrderStatus, SettingKey
from app.core.exceptions import ValidationError
from app.core.security import generate_fernet_key, sanitize_customer_fulfillment_note
from app.database.models import AppSetting, Category, Order, OrderItem, Product, User, WalletLedger
from app.services.dtos import (
    BalanceAdjustmentDTO,
    CategoryCreateDTO,
    ProductCreateDTO,
    ProductDetailDTO,
    UserCreateOrUpdateDTO,
)
from app.services.lootpaglu_service import (
    LootPagluAPIError,
    LootPagluClient,
    LootPagluIntegrationService,
    LootPagluServiceDTO,
    decrypt_lootpaglu_api_key,
    detect_lootpaglu_product_spec,
    encrypt_lootpaglu_api_key,
    format_chatgpt_2fa_delivery_guide_html,
    is_full_warranty_chatgpt_product,
    mask_lootpaglu_api_key,
)
from app.services.muse_service import (
    format_delivered_accounts_html,
    has_2fa_secret_credentials,
    parse_delivered_account_credential,
)
from app.services.shop_service import ShopService
from app.services.user_service import UserService


def test_lootpaglu_key_encryption_spec_detection_and_keyboards() -> None:
    fernet_key = generate_fernet_key()
    raw_key = "LootPaglu_secret_key_987654321"
    enc = encrypt_lootpaglu_api_key(raw_key, fernet_key)
    assert enc.startswith("enc:")
    assert "secret_key" not in enc
    assert decrypt_lootpaglu_api_key(enc, fernet_key) == raw_key
    assert mask_lootpaglu_api_key(raw_key) == "LootP••••••4321"

    class _DummyProd:
        def __init__(self, slug: str, mpk: str | None) -> None:
            self.slug = slug
            self.manual_prompt_key = mpk
            self.delivery_type = DeliveryType.MANUAL
            self.manual_prompts_json = {}

    sp_slot = detect_lootpaglu_product_spec(_DummyProd("chatgpt-api-test", "lootpaglu_api:chatgpt"))  # type: ignore[arg-type]
    assert sp_slot is not None
    assert sp_slot.service_id is None
    assert sp_slot.setting_slot == "chatgpt"
    assert sp_slot.currency_override is None
    assert _product_requires_manual_input(_DummyProd("chatgpt-api-test", "lootpaglu_api:chatgpt")) is False  # type: ignore[arg-type]

    sp_pinned = detect_lootpaglu_product_spec(_DummyProd("chatgpt-plus", "lootpaglu_api:Paglu_12:inr"))  # type: ignore[arg-type]
    assert sp_pinned is not None
    assert sp_pinned.service_id == "Paglu_12"
    assert sp_pinned.setting_slot is None
    assert sp_pinned.currency_override == "inr"

    # Admin keyboard callback_data sizes <= 64 bytes
    kb_main = build_lootpaglu_api_kb(currency="crypto")
    for row in kb_main.inline_keyboard:
        for btn in row:
            if btn.callback_data:
                assert len(btn.callback_data.encode("utf-8")) <= 64

    kb_prods = build_lootpaglu_products_kb(
        [
            LootPagluServiceDTO(
                service_id="Paglu_7",
                name="ChatGPT Plus 1M",
                available_stock=12,
                upi_price=Decimal("400"),
                crypto_price=Decimal("4.5"),
            )
        ],
        selected_service_id="Paglu_7",
    )
    for row in kb_prods.inline_keyboard:
        for btn in row:
            if btn.callback_data:
                assert len(btn.callback_data.encode("utf-8")) <= 64

    # 2FA Secret Key parsing & formatting (Email | Password | Base32 2FA Secret)
    sample_2fa = "demo@googlemail.com|Pass7979|N3FC7SEU726SZCNRSPZOACVBSX7MKIYB"
    parsed = parse_delivered_account_credential(sample_2fa)
    assert parsed.email == "demo@googlemail.com"
    assert parsed.password == "Pass7979"
    assert parsed.totp_secret == "N3FC7SEU726SZCNRSPZOACVBSX7MKIYB"
    assert parsed.pin is None
    assert has_2fa_secret_credentials([sample_2fa]) is True

    fa_html = format_delivered_accounts_html([sample_2fa], lang="fa")
    assert fa_html is not None
    assert "کلید 2FA" in fa_html
    assert "https://2fa.live/" in fa_html
    assert "پین / کد اینباکس" not in fa_html

    guide_fa = format_chatgpt_2fa_delivery_guide_html(lang="fa")
    assert "https://chatgpt.com/" in guide_fa
    assert "https://2fa.live/" in guide_fa
    assert "Continue with Google" in guide_fa
    assert "Log out of all devices" in guide_fa

    # Internal upstream API notes must never be shown to customers, while human admin notes stay visible
    assert (
        sanitize_customer_fulfillment_note(
            "LootPaglu API auto-delivered (1/1) | lp_order_id=api_123 | service=Paglu_20 | cost=1.5 crypto"
        )
        is None
    )
    assert sanitize_customer_fulfillment_note("Muse API auto-delivered (1/1) | redemptions=[501]") is None
    assert sanitize_customer_fulfillment_note("اکانت شما با موفقیت فعال شد") == "اکانت شما با موفقیت فعال شد"


async def test_lootpaglu_client_all_endpoints_and_error_handling() -> None:
    seen_idem_keys: list[str] = []
    timed_out_once = {"done": False}

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-API-Key") == "LootPaglu_test_key_123"
        if request.url.path == "/api/v1/me":
            return httpx.Response(
                200,
                json={
                    "userId": 123456789,
                    "wallet_inr": 1500.50,
                    "wallet_crypto": 25.5,
                    "total_spent": 100.0,
                },
            )
        if request.url.path == "/api/v1/products":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "services": [
                        {
                            "service_id": "Paglu_9",
                            "name": "ChatGPT Plus Account",
                            "available_stock": 14,
                            "requires_shein_verification": False,
                            "prices": {"upiPrice": 350.0, "cryptoPrice": 4.0},
                        },
                        {
                            "service_id": "Paglu_22",
                            "name": "ChatGPT Plus Pix (NW)",
                            "available_stock": 62,
                            "requires_shein_verification": False,
                            "slots": [
                                {"min": 1, "max": 9, "upiPrice": 110, "cryptoPrice": 1.1},
                                {"min": 10, "max": 29, "upiPrice": 100, "cryptoPrice": 1.0},
                                {"min": 30, "max": None, "upiPrice": 90, "cryptoPrice": 0.9},
                            ],
                        },
                    ],
                },
            )
        if request.url.path == "/api/v1/order" and request.method == "POST":
            idem = request.headers.get("Idempotency-Key") or ""
            seen_idem_keys.append(idem)
            if not timed_out_once["done"]:
                timed_out_once["done"] = True
                raise httpx.ReadTimeout("simulated timeout", request=request)
            body = json.loads(request.content.decode())
            assert body == {"service_id": "Paglu_9", "quantity": 2, "currency": "crypto"}
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "message": "Purchase successful",
                    "success": True,
                    "order_id": "api_1784457294493_e9fhz",
                    "service_id": "Paglu_9",
                    "quantity": 2,
                    "currency": "crypto",
                    "total_cost": 8.0,
                    "amountDeducted": 8.0,
                    "new_balance": 17.5,
                    "products": ["gpt1@demo.com:Pass123!", "gpt2@demo.com:Pass456!"],
                },
            )
        if request.url.path == "/api/v1/orders":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "page": 1,
                    "limit": 10,
                    "total_orders": 1,
                    "total_pages": 1,
                    "orders": [
                        {
                            "order_id": "api_1784457294493_e9fhz",
                            "service": "ChatGPT Plus Account",
                            "quantity": 2,
                            "amount": 8.0,
                            "status": "success",
                            "delivered_products": ["gpt1@demo.com:Pass123!"],
                        }
                    ],
                },
            )
        if request.url.path == "/api/v1/order/api_1784457294493_e9fhz":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "order": {
                        "order_id": "api_1784457294493_e9fhz",
                        "service": "ChatGPT Plus Account",
                        "quantity": 2,
                        "amount": 8.0,
                        "status": "success",
                        "delivered_products": ["gpt1@demo.com:Pass123!", "gpt2@demo.com:Pass456!"],
                    },
                },
            )
        if request.url.path == "/api/v1/stats":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "deposits": {"today": 100, "all_time": 1000},
                    "sales": {"today": 50, "all_time": 900},
                    "products_breakdown": [
                        {"service_id": "Paglu_9", "name": "ChatGPT Plus Account", "quantity_sold": 10, "revenue": 40}
                    ],
                },
            )
        return httpx.Response(404, json={"error": "Not found"})

    client = LootPagluClient(
        api_key="LootPaglu_test_key_123",
        base_url="https://lootpaglu.in",
        transport=httpx.MockTransport(_handler),
        enforce_rate_limit=False,
    )

    me = await client.get_me()
    assert me.user_id == 123456789
    assert me.wallet_inr == Decimal("1500.5")
    assert me.wallet_crypto == Decimal("25.5")

    prods = await client.list_products()
    assert len(prods) == 2
    assert prods[0].service_id == "Paglu_9"
    assert prods[0].available_stock == 14
    assert prods[0].crypto_price == Decimal("4.0")
    assert prods[1].service_id == "Paglu_22"
    assert prods[1].crypto_price == Decimal("1.1")
    assert prods[1].upi_price == Decimal("110")
    assert prods[1].resolve_unit_price(1, "crypto") == Decimal("1.1")
    assert prods[1].resolve_unit_price(15, "crypto") == Decimal("1.0")
    assert prods[1].resolve_unit_price(30, "crypto") == Decimal("0.9")

    order_res = await client.place_order(
        service_id="Paglu_9",
        quantity=2,
        currency="crypto",
        idempotency_key="idem-test-001",
    )
    assert seen_idem_keys == ["idem-test-001", "idem-test-001"]
    assert order_res.order_id == "api_1784457294493_e9fhz"
    assert order_res.products == ["gpt1@demo.com:Pass123!", "gpt2@demo.com:Pass456!"]
    assert order_res.new_balance == Decimal("17.5")

    page = await client.list_orders(page=1, limit=10)
    assert page.total_orders == 1
    assert page.orders[0].order_id == "api_1784457294493_e9fhz"

    detail = await client.get_order("api_1784457294493_e9fhz")
    assert len(detail.delivered_products) == 2

    stats = await client.get_stats()
    assert stats.sales["all_time"] == Decimal("900")

    # Error classification checks
    def _err_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/me":
            return httpx.Response(401, json={"error": "Invalid API Key"})
        if request.url.path == "/api/v1/products":
            return httpx.Response(429, json={"error": "Too Many Requests"})
        if request.url.path == "/api/v1/stats":
            return httpx.Response(503, json={"error": "Paused"})
        return httpx.Response(400, json={"error": "Out of stock! Only 0 available"})

    err_client = LootPagluClient(
        api_key="LootPaglu_bad",
        transport=httpx.MockTransport(_err_handler),
        enforce_rate_limit=False,
    )
    with pytest.raises(LootPagluAPIError) as e401:
        await err_client.get_me()
    assert e401.value.error_code == "unauthorized"

    with pytest.raises(LootPagluAPIError) as e429:
        await err_client.list_products()
    assert e429.value.error_code == "rate_limited"

    with pytest.raises(LootPagluAPIError) as e503:
        await err_client.get_stats()
    assert e503.value.error_code == "service_unavailable"

    with pytest.raises(LootPagluAPIError) as e_stk:
        await err_client.place_order(service_id="Paglu_9", quantity=1, currency="inr", idempotency_key="k-1")
    assert e_stk.value.error_code == "out_of_stock"


async def test_lootpaglu_fulfillment_happy_path_precheck_and_auto_refund(
    db_session_factory: Any,
    app_settings: Any,
) -> None:
    suffix = secrets.token_hex(4)
    user_svc = UserService(db_session_factory, settings=app_settings)
    shop_svc = ShopService(db_session_factory, encryption_key=generate_fernet_key())

    tg_id = 910000000 + int(suffix, 16) % 1000000
    user = await user_svc.upsert_telegram_user(
        UserCreateOrUpdateDTO(telegram_id=tg_id, username=f"lp_{suffix}", first_name="LP", language_code="fa")
    )
    await user_svc.adjust_balance(
        BalanceAdjustmentDTO(
            user_id=user.id,
            currency=Currency.USD,
            amount=Decimal("200.00"),
            admin_id=1,
            note="Test USD topup",
        )
    )
    cat = await shop_svc.create_category(
        CategoryCreateDTO(
            slug=f"lp-cat-{suffix}",
            names_json={"en": "LP Test", "fa": "تست LP"},
            descriptions_json={"en": "Test", "fa": "تست"},
        )
    )
    prod = await shop_svc.create_product(
        ProductCreateDTO(
            category_id=cat.id,
            slug=f"chatgpt-lp-{suffix}",
            delivery_type=DeliveryType.MANUAL,
            manual_prompt_key="lootpaglu_api:Paglu_42",
            price_usd=Decimal("50.00"),
            price_irt=Decimal("15000000.00"),
            manual_stock_count=5,
            titles_json={"en": "ChatGPT Test API", "fa": "چت‌جی‌پی‌تی تست API"},
            descriptions_json={"en": "Test", "fa": "تست"},
        )
    )

    try:
        # 1) Happy path: 2 units ordered -> instant delivery & COMPLETED status
        def _ok_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/products":
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "services": [
                            {
                                "service_id": "Paglu_42",
                                "name": "ChatGPT Plus",
                                "available_stock": 10,
                                "prices": {"upiPrice": 400, "cryptoPrice": 5.0},
                            }
                        ],
                    },
                )
            if request.url.path == "/api/v1/me":
                return httpx.Response(
                    200,
                    json={"userId": 1, "wallet_inr": 5000, "wallet_crypto": 50.0, "total_spent": 0},
                )
            if request.url.path == "/api/v1/order":
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "success": True,
                        "order_id": "api_ok_777",
                        "service_id": "Paglu_42",
                        "quantity": 2,
                        "currency": "crypto",
                        "total_cost": 10.0,
                        "amountDeducted": 10.0,
                        "new_balance": 40.0,
                        "products": [
                            "chatgpt_a@demo.net|PassA1|N3FC7SEU726SZCNRSPZOACVBSX7MKIYB",
                            "chatgpt_b@demo.net|PassB2|JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
                        ],
                    },
                )
            return httpx.Response(404, json={"error": "not found"})

        lp_svc = LootPagluIntegrationService(
            session_factory=db_session_factory,
            settings=app_settings,
            client_override=LootPagluClient(
                api_key="LootPaglu_live_key",
                transport=httpx.MockTransport(_ok_handler),
                enforce_rate_limit=False,
            ),
        )
        detail = await shop_svc.get_product_detail(prod.id)
        spec = detect_lootpaglu_product_spec(detail)
        assert spec is not None

        outcome = await lp_svc.fulfill_order(
            shop_service=shop_svc,
            user=await user_svc.get_by_id(user.id),
            product=detail,
            spec=spec,
            quantity=2,
            currency=Currency.USD,
            lang="fa",
        )
        assert outcome.order.status == OrderStatus.COMPLETED
        assert outcome.delivered_items == [
            "chatgpt_a@demo.net|PassA1|N3FC7SEU726SZCNRSPZOACVBSX7MKIYB",
            "chatgpt_b@demo.net|PassB2|JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        ]
        assert "lp_order_id=api_ok_777" in (outcome.order.fulfillment_note or "")
        assert outcome.new_balance == Decimal("100.00")

        stored_order = await shop_svc.get_order_detail(outcome.order.id, decrypt_items=True)
        assert [i.decrypted_payload for i in stored_order.items] == [
            "chatgpt_a@demo.net|PassA1|N3FC7SEU726SZCNRSPZOACVBSX7MKIYB",
            "chatgpt_b@demo.net|PassB2|JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        ]

        # 2) Pre-check insufficient balance aborts BEFORE charging customer wallet
        def _low_bal_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/products":
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "services": [
                            {
                                "service_id": "Paglu_42",
                                "name": "ChatGPT Plus",
                                "available_stock": 10,
                                "prices": {"upiPrice": 400, "cryptoPrice": 5.0},
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={"userId": 1, "wallet_inr": 0, "wallet_crypto": 1.0, "total_spent": 0},
            )

        lp_low = LootPagluIntegrationService(
            session_factory=db_session_factory,
            settings=app_settings,
            client_override=LootPagluClient(
                api_key="LootPaglu_live_key",
                transport=httpx.MockTransport(_low_bal_handler),
                enforce_rate_limit=False,
            ),
        )
        with pytest.raises(ValidationError):
            await lp_low.fulfill_order(
                shop_service=shop_svc,
                user=await user_svc.get_by_id(user.id),
                product=await shop_svc.get_product_detail(prod.id),
                spec=spec,
                quantity=1,
                currency=Currency.USD,
                lang="fa",
            )
        assert (await user_svc.get_by_id(user.id)).balance_usd == Decimal("100.00")

        # 3) Upstream POST /api/v1/order failure triggers automatic atomic refund & stock restore
        stock_before = (await shop_svc.get_product_detail(prod.id)).manual_stock_count

        def _fail_order_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/products":
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "services": [
                            {
                                "service_id": "Paglu_42",
                                "name": "ChatGPT Plus",
                                "available_stock": 10,
                                "prices": {"upiPrice": 400, "cryptoPrice": 5.0},
                            }
                        ],
                    },
                )
            if request.url.path == "/api/v1/me":
                return httpx.Response(
                    200,
                    json={"userId": 1, "wallet_inr": 5000, "wallet_crypto": 50.0, "total_spent": 0},
                )
            return httpx.Response(400, json={"error": "Out of stock! Only 0 available"})

        lp_fail = LootPagluIntegrationService(
            session_factory=db_session_factory,
            settings=app_settings,
            client_override=LootPagluClient(
                api_key="LootPaglu_live_key",
                transport=httpx.MockTransport(_fail_order_handler),
                enforce_rate_limit=False,
            ),
        )
        with pytest.raises(ValidationError):
            await lp_fail.fulfill_order(
                shop_service=shop_svc,
                user=await user_svc.get_by_id(user.id),
                product=await shop_svc.get_product_detail(prod.id),
                spec=spec,
                quantity=1,
                currency=Currency.USD,
                lang="fa",
            )
        assert (await user_svc.get_by_id(user.id)).balance_usd == Decimal("100.00")
        assert (await shop_svc.get_product_detail(prod.id)).manual_stock_count == stock_before

        # 4) Bot callback handler cb_purchase_product end-to-end delivery
        class _FakeI18n:
            async def get_text(self, key: str, lang: str = "fa", **kw: Any) -> str:
                if key == "shop.order_completed_auto":
                    return f"ORDER {kw.get('order_number')} TOTAL {kw.get('total')}\n{kw.get('items')}"
                return key

        storage = MemoryStorage()
        fsm = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=tg_id, user_id=tg_id))
        await fsm.update_data(shop_prod_id=prod.id, shop_qty=1)

        cb = MagicMock()
        cb.bot = MagicMock()
        cb.bot.send_message = AsyncMock()
        cb.answer = AsyncMock()
        cb.message = MagicMock()
        cb.message.photo = None
        cb.message.document = None
        cb.message.video = None
        cb.message.animation = None
        cb.message.edit_text = AsyncMock()
        cb.message.answer = AsyncMock()

        await cb_purchase_product(
            cb,
            ProdCB(id=prod.id, action="buy_usd"),
            fsm,
            await user_svc.get_by_id(user.id),
            "fa",
            _FakeI18n(),  # type: ignore[arg-type]
            shop_svc,
            settings=app_settings,
            lootpaglu_service=lp_svc,
        )
        cb.message.edit_text.assert_awaited_once()
        rendered_text = cb.message.edit_text.call_args.kwargs["text"]
        rendered_kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
        urls = [btn.url for row in rendered_kb.inline_keyboard for btn in row if getattr(btn, "url", None)]
        assert "chatgpt_a@demo.net" in rendered_text
        assert "N3FC7SEU726SZCNRSPZOACVBSX7MKIYB" in rendered_text
        assert "کلید 2FA" in rendered_text
        assert "https://2fa.live/" in rendered_text
        assert "Continue with Google" in rendered_text
        assert "https://2fa.live/" in urls
        assert "https://chatgpt.com/" in urls
        assert (await user_svc.get_by_id(user.id)).balance_usd == Decimal("50.00")
    finally:
        async with db_session_factory() as s:
            await s.execute(delete(OrderItem).where(OrderItem.order_id.in_(select_order_ids_stmt(user.id))))
            await s.execute(delete(Order).where(Order.user_id == user.id))
            await s.execute(delete(WalletLedger).where(WalletLedger.user_id == user.id))
            await s.execute(delete(Product).where(Product.id == prod.id))
            await s.execute(delete(Category).where(Category.id == cat.id))
            await s.execute(delete(User).where(User.id == user.id))
            await s.commit()


def select_order_ids_stmt(user_id: int) -> Any:
    from sqlalchemy import select

    return select(Order.id).where(Order.user_id == user_id)


def test_full_warranty_detection_and_delivery_guide() -> None:
    fw_prod = ProductDetailDTO(
        id=901,
        category_id=1,
        slug="chatgpt-plus-1m-fw",
        delivery_type=DeliveryType.MANUAL,
        manual_prompt_key="lootpaglu_api:Paglu_11",
        price_usd=Decimal("10.00"),
        price_irt=Decimal("3000000"),
        color_emoji="🛡️",
        color_hex="#10b981",
        is_pinned=True,
        is_active=True,
        sort_order=59,
        manual_stock_count=1,
        low_stock_threshold=2,
        sold_count=0,
        titles_json={"fa": "اکانت ChatGPT Plus یک‌ماهه (فول گارانتی)", "en": "ChatGPT Plus 1M (Full Warranty)"},
        descriptions_json={},
        rules_json={},
        manual_prompts_json={},
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    nw_prod = fw_prod.model_copy(
        update={
            "slug": "chatgpt-api-test",
            "manual_prompt_key": "lootpaglu_api:chatgpt",
            "titles_json": {"fa": "اکانت ChatGPT Plus Pix", "en": "ChatGPT Plus Pix (NW)"},
        }
    )
    assert is_full_warranty_chatgpt_product(fw_prod) is True
    assert is_full_warranty_chatgpt_product(nw_prod) is False

    guide_fa_fw = format_chatgpt_2fa_delivery_guide_html(lang="fa", full_warranty=True, include_2fa=True)
    assert "فول گارانتی ۳۰ روزه" in guide_fa_fw
    assert "9Router" in guide_fa_fw
    assert "بدون گارانتی" not in guide_fa_fw
    assert "https://2fa.live/" in guide_fa_fw

    guide_en_fw_no2fa = format_chatgpt_2fa_delivery_guide_html(lang="en", full_warranty=True, include_2fa=False)
    assert "30-Day Full Warranty (FW)" in guide_en_fw_no2fa
    assert "9Router" in guide_en_fw_no2fa
    assert "NO WARRANTY" not in guide_en_fw_no2fa
    assert "2fa.live" not in guide_en_fw_no2fa

    # 4-part ChatGPT 2FA + Webmail (nyxuex.cyou) credential parsing, formatting, and guide
    from app.bot.keyboards.shop_kb import build_inbox_code_rows

    raw_4part = "demo.alias+test@icloud.com|DemoPass@123|FFYRO3XHFD7YEJ7DCPTQG4IWWADRPIVN|https://nyxuex.cyou/"
    parsed4 = parse_delivered_account_credential(raw_4part)
    assert parsed4.email == "demo.alias+test@icloud.com"
    assert parsed4.password == "DemoPass@123"
    assert parsed4.totp_secret == "FFYRO3XHFD7YEJ7DCPTQG4IWWADRPIVN"
    assert parsed4.inbox_url == "https://nyxuex.cyou/"
    assert parsed4.pin is None
    assert has_2fa_secret_credentials([raw_4part]) is True
    # Must NOT produce a Muse auto-code watch button
    assert build_inbox_code_rows(777, [raw_4part], lang_code="fa") == []

    pretty_fa4 = format_delivered_accounts_html([raw_4part], lang="fa")
    assert pretty_fa4 is not None
    assert "demo.alias+test@icloud.com" in pretty_fa4
    assert "DemoPass@123" in pretty_fa4
    assert "FFYRO3XHFD7YEJ7DCPTQG4IWWADRPIVN" in pretty_fa4
    assert "https://2fa.cn/" in pretty_fa4
    assert "https://nyxuex.cyou/" in pretty_fa4
    assert "سایت دسترسی به ایمیل" in pretty_fa4

    guide_fa_nyx = format_chatgpt_2fa_delivery_guide_html(
        lang="fa", full_warranty=True, email_access_url="https://nyxuex.cyou/"
    )
    assert "https://2fa.cn/" in guide_fa_nyx
    assert "https://nyxuex.cyou/" in guide_fa_nyx
    assert "Read OTP" in guide_fa_nyx
    assert "اطلاعات را تغییر ندهید" in guide_fa_nyx

    guide_en_nyx = format_chatgpt_2fa_delivery_guide_html(
        lang="en", full_warranty=True, email_access_url="https://nyxuex.cyou/"
    )
    assert "https://2fa.cn/" in guide_en_nyx
    assert "https://nyxuex.cyou/" in guide_en_nyx
    assert "Read OTP" in guide_en_nyx
    assert "Keep Details Unchanged" in guide_en_nyx


@pytest.mark.asyncio
async def test_lootpaglu_stock_sync_updates_both_auto_heals_id_and_notifies_transitions(
    db_session_factory: Any,
    app_settings: Any,
) -> None:
    enc_key = generate_fernet_key()
    shop_svc = ShopService(db_session_factory, encryption_key=enc_key)
    tag = secrets.token_hex(4)

    cat = await shop_svc.create_category(
        CategoryCreateDTO(slug=f"lp-sync-cat-{tag}", names_json={"en": "LP Sync", "fa": "سینک"})
    )
    prod_nw = await shop_svc.create_product(
        ProductCreateDTO(
            category_id=cat.id,
            slug=f"chatgpt-nw-{tag}",
            delivery_type=DeliveryType.MANUAL,
            manual_prompt_key="lootpaglu_api:Paglu_20",
            price_usd=Decimal("3.50"),
            price_irt=Decimal("1050000"),
            manual_stock_count=6,
            is_active=False,
            titles_json={"en": "ChatGPT Plus Pix (NW)", "fa": "چت‌جی‌پی‌تی NW"},
        )
    )
    prod_fw = await shop_svc.create_product(
        ProductCreateDTO(
            category_id=cat.id,
            slug=f"chatgpt-plus-1m-fw-{tag}",
            delivery_type=DeliveryType.MANUAL,
            manual_prompt_key="lootpaglu_api:Paglu_11",
            price_usd=Decimal("10.00"),
            price_irt=Decimal("3000000"),
            manual_stock_count=0,
            is_active=True,
            titles_json={"en": "ChatGPT Plus 1M (FW)", "fa": "چت‌جی‌پی‌تی فول گارانتی"},
        )
    )

    try:
        # Upstream: NW is 0 (under Paglu_20), FW shifted from Paglu_11 -> Paglu_99 with stock=3
        upstream_payload: dict[str, Any] = {
            "status": "success",
            "services": [
                {
                    "service_id": "Paglu_20",
                    "name": "ChatGPT Plus Pix (NW)",
                    "available_stock": 0,
                    "prices": {"upiPrice": 150, "cryptoPrice": 1.5},
                },
                {
                    "service_id": "Paglu_99",
                    "name": "ChatGPT Plus 1M (FW)",
                    "available_stock": 3,
                    "prices": {"upiPrice": 799, "cryptoPrice": 7.99},
                },
            ],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/v1/products"
            return httpx.Response(200, json=upstream_payload)

        client = LootPagluClient(
            api_key="LootPaglu_sync_key",
            base_url="https://lootpaglu.in",
            transport=httpx.MockTransport(handler),
        )
        lp_svc = LootPagluIntegrationService(
            session_factory=db_session_factory,
            settings=app_settings,
            client_override=client,
        )
        bot = MagicMock()
        bot.send_message = AsyncMock()
        hints = {
            prod_nw.id: "ChatGPT Plus Pix (NW)",
            prod_fw.id: "ChatGPT Plus 1M (FW)",
        }

        # Run 1: NW 6 -> 0 (sold out), FW 0 -> 3 AND auto-relinked Paglu_11 -> Paglu_99
        res1 = await lp_svc.sync_products_stock(
            product_ids=[prod_nw.id, prod_fw.id],
            service_name_hints=hints,
            bot=bot,
            settings=app_settings,
        )
        assert res1["action"] == "updated"
        p_nw_after = await shop_svc.get_product_detail(prod_nw.id)
        p_fw_after = await shop_svc.get_product_detail(prod_fw.id)
        assert p_nw_after.manual_stock_count == 0
        assert p_nw_after.is_active is False  # Preserves admin manual toggle
        assert p_fw_after.manual_stock_count == 3
        assert p_fw_after.is_active is True
        assert p_fw_after.manual_prompt_key == "lootpaglu_api:Paglu_99"
        if app_settings.admin_ids:
            assert bot.send_message.await_count == len(app_settings.admin_ids)

        # Run 2: Same stock -> no changes, NO duplicate notifications
        bot.send_message.reset_mock()
        res2 = await lp_svc.sync_products_stock(
            product_ids=[prod_nw.id, prod_fw.id],
            service_name_hints=hints,
            bot=bot,
            settings=app_settings,
        )
        assert res2["action"] == "unchanged"
        assert bot.send_message.await_count == 0
    finally:
        async with db_session_factory() as s:
            await s.execute(delete(Product).where(Product.id.in_([prod_nw.id, prod_fw.id])))
            await s.execute(delete(Category).where(Category.id == cat.id))
            await s.commit()
