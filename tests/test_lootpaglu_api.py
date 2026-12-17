"""Comprehensive tests for LootPaglu API integration (ChatGPT automated delivery & auto-refund)."""

from __future__ import annotations

import json
import secrets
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
from app.core.security import generate_fernet_key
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
    mask_lootpaglu_api_key,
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
                        }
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
    assert len(prods) == 1
    assert prods[0].service_id == "Paglu_9"
    assert prods[0].available_stock == 14
    assert prods[0].crypto_price == Decimal("4.0")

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
                        "products": ["chatgpt_a@demo.net:PassA1", "chatgpt_b@demo.net:PassB2"],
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
        assert outcome.delivered_items == ["chatgpt_a@demo.net:PassA1", "chatgpt_b@demo.net:PassB2"]
        assert "lp_order_id=api_ok_777" in (outcome.order.fulfillment_note or "")
        assert outcome.new_balance == Decimal("100.00")

        stored_order = await shop_svc.get_order_detail(outcome.order.id, decrypt_items=True)
        assert [i.decrypted_payload for i in stored_order.items] == [
            "chatgpt_a@demo.net:PassA1",
            "chatgpt_b@demo.net:PassB2",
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
        assert "chatgpt_a@demo.net:PassA1" in rendered_text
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
