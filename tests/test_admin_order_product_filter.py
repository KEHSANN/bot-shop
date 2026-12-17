"""Tests for dynamic per-product order filtering in ShopService, Telegram /admin, and Web Admin."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from sqlalchemy import delete, select

from app.bot.handlers.admin.catalog import cb_order_view, cb_orders_list
from app.bot.handlers.admin.nav import cb_admin_nav_back
from app.bot.keyboards.admin_kb import build_order_product_filter_kb, build_orders_list_kb
from app.bot.keyboards.common_kb import AdmCB
from app.core.constants import Currency, DeliveryType, OrderStatus
from app.core.security import generate_fernet_key
from app.database.models import Category, Order, OrderItem, Product, User, WalletLedger
from app.services.dtos import (
    BalanceAdjustmentDTO,
    CategoryCreateDTO,
    ProductCreateDTO,
    ProductDTO,
    PurchaseRequestDTO,
    UserCreateOrUpdateDTO,
)
from app.services.shop_service import ShopService
from app.services.user_service import UserService


def test_orders_list_kb_dynamic_product_tabs_and_overflow_picker() -> None:
    now = datetime.now(UTC)

    def _mk_prod(pid: int, title: str, emoji: str, active: bool = True) -> ProductDTO:
        return ProductDTO(
            id=pid,
            category_id=1,
            slug=f"prod-{pid}",
            delivery_type=DeliveryType.MANUAL,
            price_usd=Decimal("5.00"),
            price_irt=Decimal("100000"),
            color_emoji=emoji,
            color_hex="#22c55e",
            is_pinned=False,
            is_active=active,
            sort_order=pid,
            manual_stock_count=10,
            low_stock_threshold=2,
            sold_count=0,
            available_stock=10,
            titles_json={"fa": title, "en": title},
            descriptions_json={},
            rules_json={},
            manual_prompts_json={},
            created_at=now,
            updated_at=now,
        )

    prods = [
        _mk_prod(1, "جمینای پرو", "🚀"),
        _mk_prod(2, "چت‌جی‌پی‌تی پلاس", "💬"),
        _mk_prod(3, "محصول جدید آینده", "✨"),
    ]
    counts = {1: 4, 2: 2, 3: 1}
    kb = build_orders_list_kb(
        [],
        filter_act="list",
        products=prods,
        product_counts=counts,
        selected_product_id=1,
    )
    texts = [btn.text for row in kb.inline_keyboard for btn in row]
    cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row if btn.callback_data]
    assert any("کل سفارشات (7)" in t for t in texts)
    assert any("✅ " in t and "جمینای پرو" in t and "(4)" in t for t in texts)
    assert any("چت‌جی‌پی‌تی پلاس" in t and "(2)" in t for t in texts)
    assert any("محصول جدید آینده" in t and "(1)" in t for t in texts)
    assert AdmCB(sec="ord", act="list", id=3, page=0).pack() in cbs
    for cb_str in cbs:
        assert len(cb_str.encode("utf-8")) <= 64

    # Overflow (> 7 products) exposes the full product picker button
    many_prods = [_mk_prod(i, f"Product {i}", "📦") for i in range(1, 11)]
    kb_many = build_orders_list_kb(
        [],
        filter_act="list",
        products=many_prods,
        product_counts={i: i for i in range(1, 11)},
        selected_product_id=0,
    )
    cbs_many = [btn.callback_data for row in kb_many.inline_keyboard for btn in row if btn.callback_data]
    assert AdmCB(sec="ord", act="pfilter", id=0, page=0).pack() in cbs_many

    kb_picker = build_order_product_filter_kb(many_prods, {i: i for i in range(1, 11)}, filter_act="list")
    picker_cbs = [btn.callback_data for row in kb_picker.inline_keyboard for btn in row if btn.callback_data]
    assert AdmCB(sec="ord", act="list", id=10, page=0).pack() in picker_cbs
    for cb_str in picker_cbs:
        assert len(cb_str.encode("utf-8")) <= 64


async def test_per_product_order_filtering_db_and_telegram_contextual_back(
    db_session_factory: Any,
    app_settings: Any,
) -> None:
    suffix = secrets.token_hex(4)
    user_svc = UserService(db_session_factory, settings=app_settings)
    shop_svc = ShopService(db_session_factory, encryption_key=generate_fernet_key())

    tg_id = 920_000_000 + int(suffix, 16) % 1_000_000
    user = await user_svc.upsert_telegram_user(
        UserCreateOrUpdateDTO(telegram_id=tg_id, username=f"flt_{suffix}", first_name="Filter", language_code="fa")
    )
    await user_svc.adjust_balance(
        BalanceAdjustmentDTO(
            user_id=user.id,
            currency=Currency.USD,
            amount=Decimal("200.00"),
            admin_id=1,
            note="Test balance",
        )
    )
    cat = await shop_svc.create_category(
        CategoryCreateDTO(slug=f"flt-cat-{suffix}", names_json={"fa": "تست", "en": "Test"})
    )
    p_gem = await shop_svc.create_product(
        ProductCreateDTO(
            category_id=cat.id,
            slug=f"gem-{suffix}",
            delivery_type=DeliveryType.MANUAL,
            price_usd=Decimal("4.00"),
            price_irt=Decimal("100000"),
            manual_stock_count=10,
            color_emoji="🚀",
            titles_json={"fa": f"جمینای {suffix}", "en": f"Gemini {suffix}"},
        )
    )
    p_gpt = await shop_svc.create_product(
        ProductCreateDTO(
            category_id=cat.id,
            slug=f"gpt-{suffix}",
            delivery_type=DeliveryType.MANUAL,
            price_usd=Decimal("8.00"),
            price_irt=Decimal("200000"),
            manual_stock_count=10,
            color_emoji="💬",
            titles_json={"fa": f"چت‌جی‌پی‌تی {suffix}", "en": f"ChatGPT {suffix}"},
        )
    )
    p_new = await shop_svc.create_product(
        ProductCreateDTO(
            category_id=cat.id,
            slug=f"claude-{suffix}",
            delivery_type=DeliveryType.MANUAL,
            price_usd=Decimal("10.00"),
            price_irt=Decimal("300000"),
            manual_stock_count=10,
            color_emoji="✨",
            titles_json={"fa": f"کلود {suffix}", "en": f"Claude {suffix}"},
        )
    )

    try:
        o_gem_1 = (
            await shop_svc.purchase_product(
                PurchaseRequestDTO(user_id=user.id, product_id=p_gem.id, quantity=1, currency=Currency.USD)
            )
        ).order
        o_gem_2 = (
            await shop_svc.purchase_product(
                PurchaseRequestDTO(user_id=user.id, product_id=p_gem.id, quantity=1, currency=Currency.USD)
            )
        ).order
        o_gpt_1 = (
            await shop_svc.purchase_product(
                PurchaseRequestDTO(user_id=user.id, product_id=p_gpt.id, quantity=1, currency=Currency.USD)
            )
        ).order
        o_new_1 = (
            await shop_svc.purchase_product(
                PurchaseRequestDTO(user_id=user.id, product_id=p_new.id, quantity=1, currency=Currency.USD)
            )
        ).order

        # 1) DB-level product_id filter and grouped counts
        gem_orders = await shop_svc.list_orders(product_id=p_gem.id, limit=20)
        assert {o.id for o in gem_orders} == {o_gem_1.id, o_gem_2.id}

        gpt_orders = await shop_svc.list_orders(product_id=p_gpt.id, limit=20)
        assert {o.id for o in gpt_orders} == {o_gpt_1.id}

        new_orders = await shop_svc.list_orders(product_id=p_new.id, limit=20)
        assert {o.id for o in new_orders} == {o_new_1.id}

        counts = await shop_svc.get_order_counts_by_product()
        assert counts[p_gem.id] == 2
        assert counts[p_gpt.id] == 1
        assert counts[p_new.id] == 1

        # 2) Telegram /admin product filter + contextual Back stack
        storage = MemoryStorage()
        fsm = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=tg_id, user_id=tg_id))

        def _make_cb() -> MagicMock:
            cb = MagicMock(spec=CallbackQuery)
            cb.answer = AsyncMock()
            cb.message = MagicMock(spec=Message)
            cb.message.photo = None
            cb.message.document = None
            cb.message.video = None
            cb.message.animation = None
            cb.message.edit_text = AsyncMock()
            cb.message.answer = AsyncMock()
            return cb

        def _extract_edit(cb_mock: MagicMock) -> tuple[str, Any]:
            ca = cb_mock.message.edit_text.call_args
            txt = ca.kwargs["text"] if "text" in ca.kwargs else ca.args[0]
            return txt, ca.kwargs.get("reply_markup")

        # Filter orders to Gemini product
        cb_list = _make_cb()
        await cb_orders_list(
            cb_list,
            AdmCB(sec="ord", act="list", id=p_gem.id, page=0),
            fsm,
            shop_service=shop_svc,
        )
        cb_list.message.edit_text.assert_awaited_once()
        gem_text, gem_kb = _extract_edit(cb_list)
        gem_btn_cbs = [btn.callback_data for row in gem_kb.inline_keyboard for btn in row if btn.callback_data]
        assert f"جمینای {suffix}" in gem_text
        assert AdmCB(sec="ord", act="view", id=o_gem_1.id).pack() in gem_btn_cbs
        assert AdmCB(sec="ord", act="view", id=o_gpt_1.id).pack() not in gem_btn_cbs

        # Open a Gemini order, then tap Back -> returns straight to Gemini-filtered orders!
        cb_view = _make_cb()
        await cb_order_view(
            cb_view,
            AdmCB(sec="ord", act="view", id=o_gem_1.id),
            fsm,
            shop_service=shop_svc,
        )
        view_text, _ = _extract_edit(cb_view)
        assert f"جمینای {suffix}" in view_text

        cb_back = _make_cb()
        await cb_admin_nav_back(cb_back, fsm, shop_service=shop_svc)
        back_text, back_kb = _extract_edit(cb_back)
        back_cbs = [btn.callback_data for row in back_kb.inline_keyboard for btn in row if btn.callback_data]
        assert f"جمینای {suffix}" in back_text
        assert AdmCB(sec="ord", act="view", id=o_gem_1.id).pack() in back_cbs
        assert AdmCB(sec="ord", act="view", id=o_gpt_1.id).pack() not in back_cbs
    finally:
        async with db_session_factory() as s:
            await s.execute(delete(OrderItem).where(OrderItem.order_id.in_(select(Order.id).where(Order.user_id == user.id))))
            await s.execute(delete(Order).where(Order.user_id == user.id))
            await s.execute(delete(WalletLedger).where(WalletLedger.user_id == user.id))
            await s.execute(delete(Product).where(Product.id.in_([p_gem.id, p_gpt.id, p_new.id])))
            await s.execute(delete(Category).where(Category.id == cat.id))
            await s.execute(delete(User).where(User.id == user.id))
            await s.commit()
