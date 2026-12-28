"""Comprehensive tests for MusePromote Partner API integration (Redeem + Boost + Auto-Refund)."""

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

from app.bot.handlers.shop import (
    cb_order_fetch_code,
    cb_order_watch_code,
    cb_purchase_product,
    msg_manual_fulfillment_input,
)
from app.bot.keyboards.common_kb import OrderCB, ProdCB
from app.bot.keyboards.shop_kb import build_inbox_code_rows, build_product_detail_kb
from app.bot.states import ShopStates
from app.core.constants import Currency, DeliveryType, OrderStatus
from app.core.exceptions import ValidationError
from app.core.security import generate_fernet_key
from app.database.models import Category, Order, OrderItem, Product, User, WalletLedger
from app.services.dtos import (
    BalanceAdjustmentDTO,
    CategoryCreateDTO,
    ProductCreateDTO,
    UserCreateOrUpdateDTO,
)
from app.services.muse_service import (
    MuseIntegrationService,
    MusePartnerClient,
    decrypt_muse_api_key,
    detect_muse_product_spec,
    encrypt_muse_api_key,
    extract_verification_code_from_body,
    fetch_inbox_verification_code,
    format_delivered_accounts_html,
    is_safe_public_inbox_url,
    mask_muse_api_key,
    parse_delivered_account_credential,
    validate_muse_invite_code,
)
from app.services.shop_service import ShopService
from app.services.user_service import UserService


def test_muse_invite_code_key_encryption_and_spec_detection() -> None:
    ok, norm, html_err, plain_err = validate_muse_invite_code("ab12cd", lang="fa")
    assert ok is True and norm == "AB12CD" and html_err is None and plain_err is None

    ok_bad, _, html_bad, plain_bad = validate_muse_invite_code("AB-12", lang="fa")
    assert ok_bad is False and html_bad is not None and "۶ کاراکتر" in html_bad and plain_bad is not None

    fernet_key = generate_fernet_key()
    enc = encrypt_muse_api_key("mp_live_secret_123456789", fernet_key)
    assert enc.startswith("enc:")
    assert "mp_live_secret" not in enc
    assert decrypt_muse_api_key(enc, fernet_key) == "mp_live_secret_123456789"
    assert mask_muse_api_key("mp_live_secret_123456789") == "mp_••••••6789"


async def test_muse_partner_client_http_endpoints_and_retries() -> None:
    seen_redeem_keys: list[str] = []
    processing_once = {"done": False}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"ok": True})
        assert request.headers.get("X-API-Key") == "test-key-xyz"
        if request.url.path == "/v1/balance":
            return httpx.Response(200, json={"user_id": 7, "username": "partner_shop", "chances": 40})
        if request.url.path == "/v1/redeem":
            body = json.loads(request.content.decode())
            seen_redeem_keys.append(body["idempotency_key"])
            if not processing_once["done"]:
                processing_once["done"] = True
                return httpx.Response(409, json={"error": "already_processing"})
            return httpx.Response(
                201,
                json={
                    "redemption_id": 501,
                    "chances_spent": 2,
                    "product_id": 120,
                    "product_name": "MUSE AI 1B TOKEN (NW)",
                    "tokens": "10亿",
                    "credential": "u1@musemail.cc | https://inbox.example/1",
                    "credential_kind": "link",
                    "credential_note": "Use email to sign in",
                    "remaining_chances": 38,
                    "status": "done",
                },
            )
        if request.url.path == "/v1/boost":
            body = json.loads(request.content.decode())
            return httpx.Response(
                201,
                json={
                    "boost_id": 88,
                    "invite_code": body["invite_code"],
                    "uses": body["uses"],
                    "status": "queued",
                    "remaining_chances": 33,
                    "queue_total_uses": 10,
                },
            )
        if request.url.path == "/v1/boosts/88":
            return httpx.Response(
                200,
                json={
                    "boost_id": 88,
                    "invite_code": "ABC123",
                    "uses": 5,
                    "status": "completed",
                    "completed_uses": 5,
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    client = MusePartnerClient(
        api_key="test-key-xyz",
        base_url="https://mwhrnueow.click",
        transport=httpx.MockTransport(_handler),
    )

    assert await client.health() is True
    bal = await client.get_balance()
    assert bal.chances == 40 and bal.username == "partner_shop"

    redeemed = await client.redeem_account(chances=2, product_id=120, idempotency_key="ord-1-item-1")
    assert redeemed.redemption_id == 501
    assert redeemed.credential == "u1@musemail.cc | https://inbox.example/1"
    # Retried with the EXACT same idempotency_key on 409 already_processing!
    assert seen_redeem_keys == ["ord-1-item-1", "ord-1-item-1"]

    boosted = await client.create_boost(invite_code="abc123", uses=5, idempotency_key="boost-1")
    assert boosted.boost_id == 88 and boosted.invite_code == "ABC123" and boosted.status == "queued"

    st = await client.get_boost(88)
    assert st.status == "completed" and st.completed_uses == 5


async def test_muse_redeem_3_accounts_partial_refund_and_boost_usd_only_e2e(
    db_session_factory: Any,
    app_settings: Any,
) -> None:
    """End-to-end PostgreSQL verification of Muse Account redeem (qty=3 + partial refund) and Muse Boost."""
    user_svc = UserService(db_session_factory, settings=app_settings)
    shop_svc = ShopService(db_session_factory, encryption_key=generate_fernet_key())

    tg_id = 7_600_000_000 + secrets.randbelow(900_000)
    cat_id: int | None = None
    prod_ids: list[int] = []
    user_id: int | None = None
    try:
        user = await user_svc.upsert_telegram_user(
            UserCreateOrUpdateDTO(telegram_id=tg_id, username="muse_buyer", first_name="Muse", language_code="fa")
        )
        user_id = user.id
        await user_svc.adjust_balance(
            BalanceAdjustmentDTO(
                user_id=user.id,
                currency=Currency.IRT,
                amount=Decimal("500000"),
                admin_id=1,
                note="IRT fund",
            )
        )
        await user_svc.adjust_balance(
            BalanceAdjustmentDTO(
                user_id=user.id,
                currency=Currency.USD,
                amount=Decimal("10.00"),
                admin_id=1,
                note="USD fund",
            )
        )

        cat = await shop_svc.create_category(
            CategoryCreateDTO(slug=f"muse-cat-{secrets.token_hex(3)}", names_json={"fa": "Muse", "en": "Muse"})
        )
        cat_id = cat.id

        # 1. Muse 1B Account product (50,000 IRT / $0.40, stock=5)
        muse_acc_prod = await shop_svc.create_product(
            ProductCreateDTO(
                category_id=cat.id,
                slug=f"muse-acc-{secrets.token_hex(3)}",
                delivery_type=DeliveryType.MANUAL,
                manual_prompt_key="muse_api:redeem_1b",
                price_usd=Decimal("0.40"),
                price_irt=Decimal("50000"),
                manual_stock_count=5,
                titles_json={"fa": "🎵 اکانت Muse", "en": "🎵 Muse 1B Account"},
            )
        )
        prod_ids.append(muse_acc_prod.id)

        # 2. Muse Boost product ($0.50 USD-only, price_irt=None, stock=3)
        muse_boost_prod = await shop_svc.create_product(
            ProductCreateDTO(
                category_id=cat.id,
                slug=f"muse-bst-{secrets.token_hex(3)}",
                delivery_type=DeliveryType.MANUAL,
                manual_prompt_key="muse_api:boost",
                price_usd=Decimal("0.50"),
                price_irt=None,
                manual_stock_count=3,
                titles_json={"fa": "⚡ بوست Muse", "en": "⚡ Muse Boost"},
            )
        )
        prod_ids.append(muse_boost_prod.id)

        # Verify USD-only protection on Muse Boost
        with pytest.raises(ValidationError):
            await shop_svc.calculate_unit_price(muse_boost_prod.id, 1, Currency.IRT)
        boost_kb_fa = build_product_detail_kb(muse_boost_prod, lang_code="fa")
        boost_cbs = [btn.callback_data for row in boost_kb_fa.inline_keyboard for btn in row if btn.callback_data]
        assert any("buy_usd" in cb for cb in boost_cbs)
        assert not any("buy_irt" in cb for cb in boost_cbs)

        # --- Scenario A: Redeem 3 Muse 1B accounts -> 3 distinct idempotency keys ---
        redeem_keys: list[str] = []
        counter = {"n": 0}

        def _redeem_3_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/balance":
                return httpx.Response(200, json={"user_id": 1, "username": "shop", "chances": 20})
            if request.url.path == "/v1/redeem":
                body = json.loads(request.content.decode())
                redeem_keys.append(body["idempotency_key"])
                counter["n"] += 1
                n = counter["n"]
                return httpx.Response(
                    201,
                    json={
                        "redemption_id": 1000 + n,
                        "chances_spent": 2,
                        "product_id": 120,
                        "product_name": "MUSE AI 1B TOKEN (NW)",
                        "tokens": "10亿",
                        "credential": f"acc{n}@muse.cc | https://mail.muse.cc/{n}",
                        "credential_kind": "link",
                        "credential_note": "",
                        "remaining_chances": 20 - (2 * n),
                        "status": "done",
                    },
                )
            return httpx.Response(404)

        muse_svc_3 = MuseIntegrationService(
            db_session_factory,
            settings=app_settings,
            client_override=MusePartnerClient(
                api_key="live-key-123",
                transport=httpx.MockTransport(_redeem_3_handler),
            ),
        )
        refreshed_user = await user_svc.get_by_id(user.id)
        spec_acc = detect_muse_product_spec(muse_acc_prod)
        assert spec_acc is not None and spec_acc.mode == "redeem" and spec_acc.chances_per_unit == 2

        outcome_3 = await muse_svc_3.fulfill_order(
            shop_service=shop_svc,
            user=refreshed_user,
            product=muse_acc_prod,
            spec=spec_acc,
            quantity=3,
            currency=Currency.IRT,
            lang="fa",
        )
        assert outcome_3.order.status == OrderStatus.COMPLETED
        assert len(outcome_3.delivered_items) == 3
        assert len(redeem_keys) == 3 and len(set(redeem_keys)) == 3
        assert outcome_3.new_balance == Decimal("350000.00")

        # Verify persisted encrypted items are decryptable in Order History
        detail_3 = await shop_svc.get_order_detail(outcome_3.order.id, decrypt_items=True)
        assert len(detail_3.items) == 3
        assert all("acc" in (i.decrypted_payload or "") for i in detail_3.items)

        # --- Scenario B: Partial failure (qty=2, item 1 succeeds, item 2 gets 409 sold_out -> 1 refunded!) ---
        p_count = {"n": 0}

        def _partial_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/balance":
                return httpx.Response(200, json={"user_id": 1, "username": "shop", "chances": 10})
            if request.url.path == "/v1/redeem":
                p_count["n"] += 1
                if p_count["n"] == 1:
                    return httpx.Response(
                        201,
                        json={
                            "redemption_id": 2001,
                            "chances_spent": 2,
                            "product_id": 120,
                            "credential": "pinuser@muse.cc | 884422",
                            "credential_kind": "pin",
                            "credential_note": "Open mail.example.com and enter email + PIN",
                            "remaining_chances": 8,
                            "status": "done",
                        },
                    )
                return httpx.Response(409, json={"error": "sold_out"})
            return httpx.Response(404)

        muse_svc_partial = MuseIntegrationService(
            db_session_factory,
            settings=app_settings,
            client_override=MusePartnerClient(
                api_key="live-key-123",
                transport=httpx.MockTransport(_partial_handler),
            ),
        )
        refreshed_user = await user_svc.get_by_id(user.id)
        outcome_partial = await muse_svc_partial.fulfill_order(
            shop_service=shop_svc,
            user=refreshed_user,
            product=await shop_svc.get_product_detail(muse_acc_prod.id),
            spec=spec_acc,
            quantity=2,
            currency=Currency.IRT,
            lang="fa",
        )
        assert outcome_partial.order.status == OrderStatus.COMPLETED
        assert len(outcome_partial.delivered_items) == 1
        assert "pinuser@muse.cc" in outcome_partial.delivered_items[0]
        assert "Open mail.example.com" in outcome_partial.delivered_items[0]
        assert outcome_partial.refunded_units == 1
        assert outcome_partial.refunded_amount == Decimal("50000.00")
        after_partial_user = await user_svc.get_by_id(user.id)
        assert after_partial_user.balance_irt == Decimal("300000.00")  # 350k - 100k + 50k refund
        after_partial_prod = await shop_svc.get_product_detail(muse_acc_prod.id)
        assert after_partial_prod.manual_stock_count == 1  # started at 5, -3 = 2, -2 + 1 refund = 1

        # --- Scenario C: Muse Boost via Telegram Bot Handlers (invalid code blocked -> valid code queued -> status synced) ---
        boost_calls: list[dict[str, Any]] = []
        boost_status_phase = {"status": "completed"}

        def _boost_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/balance":
                return httpx.Response(200, json={"user_id": 1, "username": "shop", "chances": 15})
            if request.url.path == "/v1/boost":
                body = json.loads(request.content.decode())
                boost_calls.append(body)
                if body["invite_code"] == "FULL99":
                    return httpx.Response(409, json={"error": "code_booster_limit"})
                return httpx.Response(
                    201,
                    json={
                        "boost_id": 777,
                        "invite_code": body["invite_code"],
                        "uses": body["uses"],
                        "status": "queued",
                        "remaining_chances": 13,
                        "queue_total_uses": 5,
                    },
                )
            if request.url.path == "/v1/boosts/777":
                return httpx.Response(
                    200,
                    json={
                        "boost_id": 777,
                        "invite_code": "XYZ789",
                        "uses": 2,
                        "status": boost_status_phase["status"],
                        "completed_uses": 2,
                    },
                )
            return httpx.Response(404)

        muse_svc_boost = MuseIntegrationService(
            db_session_factory,
            settings=app_settings,
            client_override=MusePartnerClient(
                api_key="live-key-123",
                transport=httpx.MockTransport(_boost_handler),
            ),
        )

        class FakeI18n:
            async def get_text(self, key: str, lang: str, **kwargs: Any) -> str:
                return key

        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=tg_id, user_id=tg_id))
        await state.update_data(shop_prod_id=muse_boost_prod.id, shop_qty=2)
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

        try:
            refreshed_user = await user_svc.get_by_id(user.id)
            await cb_purchase_product(
                cb,
                ProdCB(id=muse_boost_prod.id, action="buy_usd"),
                state,
                refreshed_user,
                "fa",
                FakeI18n(),  # type: ignore[arg-type]
                shop_svc,
                muse_service=muse_svc_boost,
            )
            assert await state.get_state() == ShopStates.waiting_manual_input.state
            assert len(boost_calls) == 0  # No charge yet!

            # Invalid invite code -> rejected without charge
            bad_msg = MagicMock()
            bad_msg.bot = bot_mock
            bad_msg.text = "invalid-code"
            bad_msg.caption = None
            bad_msg.answer = AsyncMock()
            await msg_manual_fulfillment_input(
                bad_msg, state, refreshed_user, "fa", FakeI18n(), shop_svc, muse_service=muse_svc_boost  # type: ignore[arg-type]
            )
            assert len(boost_calls) == 0
            assert await state.get_state() == ShopStates.waiting_manual_input.state
            assert (await user_svc.get_by_id(user.id)).balance_usd == Decimal("10.00000000")

            # Valid invite code -> charges $1.00 (2 x $0.50), calls POST /v1/boost with uses=2
            good_msg = MagicMock()
            good_msg.bot = bot_mock
            good_msg.text = "xyz789"
            good_msg.caption = None
            good_msg.answer = AsyncMock()
            await msg_manual_fulfillment_input(
                good_msg, state, refreshed_user, "fa", FakeI18n(), shop_svc, muse_service=muse_svc_boost  # type: ignore[arg-type]
            )
            assert len(boost_calls) == 1
            assert boost_calls[0]["invite_code"] == "XYZ789"
            assert boost_calls[0]["uses"] == 2
            assert await state.get_state() is None
            assert "#777" in good_msg.answer.call_args.args[0]
            assert (await user_svc.get_by_id(user.id)).balance_usd == Decimal("9.00000000")

            # Sync status transitions queued order -> COMPLETED
            u_orders = await shop_svc.list_user_orders(user.id)
            boost_order = next(o for o in u_orders if o.product_id == muse_boost_prod.id)
            assert boost_order.status == OrderStatus.PENDING_FULFILLMENT
            synced = await muse_svc_boost.sync_boost_order_status(boost_order, shop_svc)
            assert synced.status == OrderStatus.COMPLETED

            # Booster limit error (409 code_booster_limit) auto-refunds USD balance cleanly!
            with pytest.raises(ValidationError) as exc_info:
                await muse_svc_boost.fulfill_order(
                    shop_service=shop_svc,
                    user=await user_svc.get_by_id(user.id),
                    product=await shop_svc.get_product_detail(muse_boost_prod.id),
                    spec=detect_muse_product_spec(muse_boost_prod),  # type: ignore[arg-type]
                    quantity=1,
                    currency=Currency.USD,
                    lang="fa",
                    invite_code="FULL99",
                )
            assert "سقف مجاز ۲ بوستر" in exc_info.value.message
            assert (await user_svc.get_by_id(user.id)).balance_usd == Decimal("9.00000000")
            assert (await shop_svc.get_product_detail(muse_boost_prod.id)).manual_stock_count == 1
        finally:
            await storage.close()
    finally:
        async with db_session_factory() as session:
            async with session.begin():
                if user_id is not None:
                    ord_ids = (
                        await session.execute(
                            Order.__table__.select().where(Order.user_id == user_id)
                        )
                    ).scalars().all()
                    if ord_ids:
                        await session.execute(delete(OrderItem).where(OrderItem.order_id.in_(ord_ids)))
                    await session.execute(delete(Order).where(Order.user_id == user_id))
                    await session.execute(delete(WalletLedger).where(WalletLedger.user_id == user_id))
                    await session.execute(delete(User).where(User.id == user_id))
                for pid in prod_ids:
                    await session.execute(delete(Product).where(Product.id == pid))
                if cat_id is not None:
                    await session.execute(delete(Category).where(Category.id == cat_id))


def test_inbox_credential_parser_ssrf_guard_and_otp_extraction() -> None:
    p2 = parse_delivered_account_credential(
        "example987@ab12cd34.mail-demo.net|https://inbox.example-site.co/code?email=example987%40ab12cd34.mail-demo.net"
    )
    assert p2.email == "example987@ab12cd34.mail-demo.net"
    assert p2.password is None
    assert p2.inbox_url == "https://inbox.example-site.co/code?email=example987%40ab12cd34.mail-demo.net"

    p3 = parse_delivered_account_credential(
        "#2 alice@mail.demo.net | SecretPass99 | https://inbox.example-site.co/code?email=alice%40mail.demo.net"
    )
    assert p3.email == "alice@mail.demo.net"
    assert p3.password == "SecretPass99"
    assert p3.inbox_url == "https://inbox.example-site.co/code?email=alice%40mail.demo.net"

    p_pin = parse_delivered_account_credential("bob@mail.demo.net | 884422")
    assert p_pin.email == "bob@mail.demo.net"
    assert p_pin.inbox_url is None
    assert p_pin.pin == "884422"

    # SSRF guard blocks local/private endpoints and allows public HTTPS
    assert is_safe_public_inbox_url("https://domain.small5.co/code?email=a%40b.com") is True
    assert is_safe_public_inbox_url("http://127.0.0.1:8000/code") is False
    assert is_safe_public_inbox_url("http://localhost/admin") is False
    assert is_safe_public_inbox_url("http://169.254.169.254/latest/meta-data/") is False
    assert is_safe_public_inbox_url("http://10.0.0.5/internal") is False

    # OTP extractors: plain text, JSON, HTML, Persian
    assert extract_verification_code_from_body("482913")[0] == "482913"
    assert extract_verification_code_from_body('{"code": "774129"}', content_type="application/json")[0] == "774129"
    assert (
        extract_verification_code_from_body(
            "<html><script>var x=123456;</script><body>Your verification code is <b>918273</b></body></html>",
            content_type="text/html",
        )[0]
        == "918273"
    )
    assert extract_verification_code_from_body("کد تأیید شما: 654321")[0] == "654321"

    # Dedicated HTML inbox widget with <div id="code">——</div> must NOT return stale archived email codes
    stale_html = (
        '<html><body><div class="code" id="code">——</div>'
        '<div class="msg">暂无新验证码</div>'
        '<ul id="list"><li>Confirm your email: Confirmation code 629345</li></ul></body></html>'
    )
    assert extract_verification_code_from_body(stale_html, content_type="text/html") == (None, "")
    fresh_html = (
        '<html><body><div class="code" id="code">884219</div>'
        '<ul id="list"><li>Old code 629345</li></ul></body></html>'
    )
    assert extract_verification_code_from_body(fresh_html, content_type="text/html")[0] == "884219"
    spanned_html = (
        '<html><body><div class="code" id="code">'
        "<span>7</span><span>3</span><span>9</span><span>1</span><span>0</span><span>4</span>"
        "</div>"
        '<ul id="list"><li>Old code 629345</li></ul></body></html>'
    )
    assert extract_verification_code_from_body(spanned_html, content_type="text/html")[0] == "739104"
    spaced_spanned_html = (
        '<html><body><div class="code" id="code">'
        "<span>7</span> <span>3</span> <span>9</span> <span>1</span> <span>0</span> <span>4</span>"
        "</div></body></html>"
    )
    assert extract_verification_code_from_body(spaced_spanned_html, content_type="text/html")[0] == "739104"

    # musecdk.help SPA HTML shell (<div class="otp" id="otp">—</div>) must NOT leak Chinese boilerplate
    musecdk_shell_html = (
        '<html><body><h1>邮箱验证码接收</h1><div id="email">加载中…</div>'
        '<div class="otp" id="otp">—</div><script>fetch("/api/mail/"+code)</script></body></html>'
    )
    assert extract_verification_code_from_body(musecdk_shell_html, content_type="text/html") == (None, "")

    # musecdk.help /api/mail/<token> JSON: ignores old email-change confirmation and returns fresh login OTP
    only_setup_json = json.dumps(
        {
            "ok": True,
            "email": "leoqgw2236@riskearn.com",
            "messages": [
                {
                    "from": "notification@email.meta.com",
                    "subject": "Meta-tilin sähköpostiosoitteen vaihdon vahvistuskoodisi",
                    "received_at": "2026-12-28 03:13:15",
                    "otp_code": "876665",
                    "text": "Vahvista uusi sähköpostiosoitteesi. Vahvistuskoodi 876665",
                }
            ],
        }
    )
    assert extract_verification_code_from_body(only_setup_json, content_type="application/json") == (None, "")

    empty_msgs_json = json.dumps({"ok": True, "email": "leoqgw2236@riskearn.com", "messages": []})
    assert extract_verification_code_from_body(empty_msgs_json, content_type="application/json") == (None, "")

    with_login_json = json.dumps(
        {
            "ok": True,
            "email": "leoqgw2236@riskearn.com",
            "messages": [
                {
                    "from": "notification@email.meta.com",
                    "subject": "Kirjaudu sisään antamalla koodi 898610",
                    "received_at": "2026-12-28 20:38:55",
                    "otp_code": "898610",
                    "text": "Sisäänkirjautumiskoodi 898610",
                },
                {
                    "from": "notification@email.meta.com",
                    "subject": "Meta-tilin sähköpostiosoitteen vaihdon vahvistuskoodisi",
                    "received_at": "2026-12-28 03:13:15",
                    "otp_code": "876665",
                    "text": "Vahvista uusi sähköpostiosoitteesi. Vahvistuskoodi 876665",
                },
            ],
        }
    )
    login_code, login_preview = extract_verification_code_from_body(with_login_json, content_type="application/json")
    assert login_code == "898610"
    assert "898610" in login_preview
    assert "2026-12-28 20:38:55" in login_preview

    # Button payload size <= 64 bytes and auto-watch-only button (no manual code_ button)
    rows = build_inbox_code_rows(123456, [p2.raw], lang_code="fa")
    assert len(rows) == 2
    cbs = [btn.callback_data for row in rows for btn in row if btn.callback_data]
    assert cbs == [OrderCB(id=123456, action="watch_0").pack()]
    for cb_str in cbs:
        assert len(cb_str.encode("utf-8")) <= 64

    # Pretty delivery formatting for Persian & English + None for generic raw keys
    pretty_fa = format_delivered_accounts_html([p2.raw], lang="fa")
    assert pretty_fa is not None
    assert "ایمیل شما" in pretty_fa
    assert "سایت برای دریافت کد" in pretty_fa
    assert f"<code>{p2.email}</code>" in pretty_fa
    assert format_delivered_accounts_html(["RAW-KEY-12345"], lang="fa") is None


async def test_fetch_inbox_verification_code_and_bot_handler_idor(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timezone
    from app.services.dtos import OrderDTO, OrderItemDTO, UserDTO

    def _mock_inbox(request: httpx.Request) -> httpx.Response:
        if "ready" in str(request.url):
            return httpx.Response(200, text="482913", headers={"content-type": "text/plain; charset=utf-8"})
        return httpx.Response(404, text="", headers={"content-type": "text/plain; charset=utf-8"})

    transport = httpx.MockTransport(_mock_inbox)
    res_ok = await fetch_inbox_verification_code(
        "https://inbox.example-site.co/code?email=ready%40demo.net",
        email="ready@demo.net",
        attempts=1,
        transport=transport,
    )
    assert res_ok.found is True and res_ok.code == "482913"

    res_404 = await fetch_inbox_verification_code(
        "https://inbox.example-site.co/code?email=empty%40demo.net",
        email="empty@demo.net",
        attempts=1,
        transport=transport,
    )
    assert res_404.found is False and res_404.status_code == 404

    # Bot handler cb_order_fetch_code: owner receives code; non-owner blocked (IDOR)
    now = datetime.now(timezone.utc)
    owner = UserDTO(id=10, telegram_id=10010, username="owner", language_code="fa", created_at=now, updated_at=now)
    intruder = UserDTO(id=99, telegram_id=10099, username="other", language_code="fa", created_at=now, updated_at=now)
    order_dto = OrderDTO(
        id=555,
        order_number="ORD-MUSE-555",
        user_id=10,
        product_id=163,
        quantity=1,
        currency=Currency.IRT,
        unit_price=Decimal("50000"),
        total_amount=Decimal("50000"),
        status=OrderStatus.COMPLETED,
        created_at=now,
        updated_at=now,
        items=[
            OrderItemDTO(
                id=1,
                order_id=555,
                product_id=163,
                decrypted_payload="ready@demo.net|https://inbox.example-site.co/code?email=ready%40demo.net",
                unit_price=Decimal("50000"),
                created_at=now,
            )
        ],
    )

    class FakeShop:
        async def get_order_detail(self, order_id: int, *, decrypt_items: bool = False) -> OrderDTO:
            assert order_id == 555 and decrypt_items is True
            return order_dto

    class FakeI18n:
        async def get_text(self, key: str, lang: str, **kwargs: Any) -> str:
            return key

    import app.bot.handlers.shop as shop_mod

    async def _fake_fetch(url: str, *, email: str | None = None, attempts: int = 2, retry_delay: float = 1.5) -> Any:
        return await fetch_inbox_verification_code(url, email=email, attempts=1, transport=transport)

    monkeypatch.setattr(shop_mod, "fetch_inbox_verification_code", _fake_fetch)

    def _make_cb() -> MagicMock:
        cb = MagicMock()
        cb.answer = AsyncMock()
        cb.message = MagicMock()
        cb.message.photo = None
        cb.message.document = None
        cb.message.video = None
        cb.message.edit_text = AsyncMock()
        cb.message.answer = AsyncMock()
        return cb

    # Intruder rejected
    cb_bad = _make_cb()
    await cb_order_fetch_code(
        cb_bad, OrderCB(id=555, action="code_0"), intruder, "fa", FakeI18n(), FakeShop()  # type: ignore[arg-type]
    )
    cb_bad.answer.assert_awaited_once()
    assert cb_bad.answer.call_args.kwargs.get("show_alert") is True
    cb_bad.message.edit_text.assert_not_awaited()

    # Owner gets 482913 directly in Telegram message
    cb_ok = _make_cb()
    await cb_order_fetch_code(
        cb_ok, OrderCB(id=555, action="code_0"), owner, "fa", FakeI18n(), FakeShop()  # type: ignore[arg-type]
    )
    rendered = cb_ok.message.edit_text.call_args.kwargs["text"]
    assert "<code>482913</code>" in rendered
    assert "ready@demo.net" in rendered

    # Auto-watch delivers code automatically AND enforces 50s cooldown on immediate retry
    import asyncio as _asyncio
    from app.services.muse_service import (
        _ACTIVE_CODE_WATCHERS,
        _ACTIVE_USER_WATCHERS,
        _CODE_WATCH_USER_COOLDOWNS,
    )

    _ACTIVE_CODE_WATCHERS.clear()
    _ACTIVE_USER_WATCHERS.clear()
    _CODE_WATCH_USER_COOLDOWNS.clear()

    bot_watch = MagicMock()
    bot_watch.send_message = AsyncMock()
    cb_w1 = _make_cb()
    cb_w1.bot = bot_watch
    cb_w1.message.chat = MagicMock(id=10010)

    await cb_order_watch_code(
        cb_w1, OrderCB(id=555, action="watch_0"), owner, "fa", FakeI18n(), FakeShop()  # type: ignore[arg-type]
    )
    # Wait briefly for the immediate first poll in background task to deliver the code
    task = _ACTIVE_CODE_WATCHERS.get((555, 0))
    if task is not None:
        await _asyncio.wait_for(task, timeout=3.0)
    bot_watch.send_message.assert_awaited_once()
    assert "<code>482913</code>" in bot_watch.send_message.call_args.kwargs["text"]

    # Immediate second click within 50s cooldown is blocked with show_alert=True
    cb_w2 = _make_cb()
    cb_w2.bot = bot_watch
    cb_w2.message.chat = MagicMock(id=10010)
    await cb_order_watch_code(
        cb_w2, OrderCB(id=555, action="watch_0"), owner, "fa", FakeI18n(), FakeShop()  # type: ignore[arg-type]
    )
    cb_w2.answer.assert_awaited_once()
    assert cb_w2.answer.call_args.kwargs.get("show_alert") is True
    cb_w2.message.edit_text.assert_not_awaited()


async def test_muse_preloaded_local_stock_delivers_without_calling_sold_out_api(
    db_session_factory: Any,
    app_settings: Any,
) -> None:
    """Preloaded local ProductStock on a muse_api:redeem_1b product delivers cleanly even if upstream is sold_out."""
    from app.database.models import ProductStock

    user_svc = UserService(db_session_factory, settings=app_settings)
    shop_svc = ShopService(db_session_factory, encryption_key=generate_fernet_key())
    tg_id = 7_700_000_000 + secrets.randbelow(900_000)

    cat_id: int | None = None
    prod_id: int | None = None
    user_id: int | None = None
    try:
        user = await user_svc.upsert_telegram_user(
            UserCreateOrUpdateDTO(telegram_id=tg_id, username="local_muse", first_name="Local", language_code="fa")
        )
        user_id = user.id
        await user_svc.adjust_balance(
            BalanceAdjustmentDTO(
                user_id=user.id,
                currency=Currency.USD,
                amount=Decimal("2.00"),
                admin_id=1,
                note="Test fund",
            )
        )
        cat = await shop_svc.create_category(
            CategoryCreateDTO(slug=f"mloc-cat-{secrets.token_hex(3)}", names_json={"fa": "Muse", "en": "Muse"})
        )
        cat_id = cat.id
        prod = await shop_svc.create_product(
            ProductCreateDTO(
                category_id=cat.id,
                slug=f"mloc-acc-{secrets.token_hex(3)}",
                delivery_type=DeliveryType.MANUAL,
                manual_prompt_key="muse_api:redeem_1b",
                price_usd=Decimal("0.40"),
                price_irt=Decimal("50000"),
                manual_stock_count=1,
                titles_json={"fa": "🎵 اکانت Muse", "en": "🎵 Muse"},
            )
        )
        prod_id = prod.id
        preloaded_cred = "preloaded@demo.top|https://inbox.example-site.co/code?email=preloaded%40demo.top"
        imp = await shop_svc.add_auto_stock(prod.id, [preloaded_cred], deduplicate=True)
        assert imp.added_count == 1
        assert await shop_svc.count_available_local_stock(prod.id) == 1

        # Upstream MusePromote API always returns 409 sold_out and MUST NOT be called when local stock satisfies qty
        api_calls = {"count": 0}

        def _sold_out_handler(request: httpx.Request) -> httpx.Response:
            api_calls["count"] += 1
            return httpx.Response(409, json={"error": "sold_out"})

        muse_svc = MuseIntegrationService(
            session_factory=db_session_factory,
            settings=app_settings,
            client_override=MusePartnerClient(
                api_key="test-key",
                transport=httpx.MockTransport(_sold_out_handler),
            ),
        )
        detail = await shop_svc.get_product_detail(prod.id)
        spec = detect_muse_product_spec(detail)
        assert spec is not None

        outcome = await muse_svc.fulfill_order(
            shop_service=shop_svc,
            user=await user_svc.get_by_id(user.id),
            product=detail,
            spec=spec,
            quantity=1,
            currency=Currency.USD,
            lang="fa",
        )
        assert api_calls["count"] == 0
        assert outcome.order.status == OrderStatus.COMPLETED
        assert outcome.delivered_items == [preloaded_cred]
        assert await shop_svc.count_available_local_stock(prod.id) == 0
        assert (await shop_svc.get_product_detail(prod.id)).manual_stock_count == 0
        # Delivered credential produces auto-watch code button cleanly
        code_rows = build_inbox_code_rows(outcome.order.id, outcome.delivered_items, lang_code="fa")
        assert any(
            btn.callback_data == OrderCB(id=outcome.order.id, action="watch_0").pack()
            for row in code_rows
            for btn in row
        )
    finally:
        async with db_session_factory() as s:
            if user_id is not None:
                from sqlalchemy import select as _select

                await s.execute(delete(OrderItem).where(OrderItem.order_id.in_(_select(Order.id).where(Order.user_id == user_id))))
                await s.execute(delete(Order).where(Order.user_id == user_id))
                await s.execute(delete(WalletLedger).where(WalletLedger.user_id == user_id))
            if prod_id is not None:
                await s.execute(delete(ProductStock).where(ProductStock.product_id == prod_id))
                await s.execute(delete(Product).where(Product.id == prod_id))
            if cat_id is not None:
                await s.execute(delete(Category).where(Category.id == cat_id))
            if user_id is not None:
                await s.execute(delete(User).where(User.id == user_id))
            await s.commit()


async def test_muse_auto_restock_local_warehouse_cycle(
    db_session_factory: Any,
    app_settings: Any,
) -> None:
    """Verify full auto-restock lifecycle: 0 when empty -> buy 2 when stocked -> no overbuy -> top-up 1 after sale."""
    from app.database.models import ProductStock

    user_svc = UserService(db_session_factory, settings=app_settings)
    shop_svc = ShopService(db_session_factory, encryption_key=generate_fernet_key())
    tg_id = 7_800_000_000 + secrets.randbelow(900_000)

    cat_id: int | None = None
    prod_id: int | None = None
    user_id: int | None = None
    try:
        user = await user_svc.upsert_telegram_user(
            UserCreateOrUpdateDTO(telegram_id=tg_id, username="restock_buyer", first_name="Buyer", language_code="fa")
        )
        user_id = user.id
        await user_svc.adjust_balance(
            BalanceAdjustmentDTO(
                user_id=user.id,
                currency=Currency.USD,
                amount=Decimal("5.00"),
                admin_id=1,
                note="Fund",
            )
        )
        cat = await shop_svc.create_category(
            CategoryCreateDTO(slug=f"rstk-cat-{secrets.token_hex(3)}", names_json={"fa": "Muse", "en": "Muse"})
        )
        cat_id = cat.id
        prod = await shop_svc.create_product(
            ProductCreateDTO(
                category_id=cat.id,
                slug=f"rstk-acc-{secrets.token_hex(3)}",
                delivery_type=DeliveryType.MANUAL,
                manual_prompt_key="muse_api:redeem_1b",
                price_usd=Decimal("0.40"),
                price_irt=Decimal("50000"),
                manual_stock_count=5,
                titles_json={"fa": "🎵 اکانت Muse", "en": "🎵 Muse"},
            )
        )
        prod_id = prod.id

        state_box: dict[str, Any] = {
            "upstream_stock": 0,
            "chances": 10,
            "redeem_keys": [],
            "seq": 100,
        }

        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/products":
                st = state_box["upstream_stock"]
                return httpx.Response(
                    200,
                    json={
                        "products": [
                            {
                                "product_id": 120,
                                "type": "finished_account",
                                "product_name": "MUSE AI 1B TOKEN (NW)",
                                "tokens": "10亿",
                                "chances": 1,
                                "stock": st,
                                "available": st > 0,
                            }
                        ]
                    },
                )
            if request.url.path == "/v1/balance":
                return httpx.Response(200, json={"user_id": 1, "username": "shop", "chances": state_box["chances"]})
            if request.url.path == "/v1/redeem":
                body = json.loads(request.content.decode())
                state_box["redeem_keys"].append(body["idempotency_key"])
                state_box["seq"] += 1
                state_box["upstream_stock"] -= 1
                state_box["chances"] -= 1
                seq = state_box["seq"]
                return httpx.Response(
                    201,
                    json={
                        "redemption_id": seq,
                        "chances_spent": 1,
                        "product_id": 120,
                        "product_name": "MUSE AI 1B TOKEN (NW)",
                        "credential": f"auto{seq}@muse2.top|https://inbox.example-site.co/code?email=auto{seq}%40muse2.top",
                        "credential_kind": "link",
                        "remaining_chances": state_box["chances"],
                        "status": "done",
                        "deduped": False,
                    },
                )
            return httpx.Response(404, json={"error": "not_found"})

        muse_svc = MuseIntegrationService(
            session_factory=db_session_factory,
            settings=app_settings,
            client_override=MusePartnerClient(
                api_key="test-key",
                transport=httpx.MockTransport(_handler),
            ),
        )
        bot_mock = MagicMock()
        bot_mock.send_message = AsyncMock()

        # 1) Upstream empty -> sets manual_stock_count to 0 and buys nothing
        res1 = await muse_svc.auto_restock_local_warehouse(
            shop_service=shop_svc,
            product_id=prod.id,
            target_stock=2,
            bot=bot_mock,
            settings=app_settings,
        )
        assert res1["action"] == "upstream_empty"
        assert res1["bought"] == 0
        assert (await shop_svc.get_product_detail(prod.id)).manual_stock_count == 0

        # 2) Upstream restocks (5 available) -> buys exactly 2 into ProductStock & sets manual_stock_count=2
        state_box["upstream_stock"] = 5
        res2 = await muse_svc.auto_restock_local_warehouse(
            shop_service=shop_svc,
            product_id=prod.id,
            target_stock=2,
            bot=bot_mock,
            settings=app_settings,
        )
        assert res2["action"] == "restocked"
        assert res2["bought"] == 2
        assert len(set(state_box["redeem_keys"])) == 2
        assert await shop_svc.count_available_local_stock(prod.id) == 2
        assert (await shop_svc.get_product_detail(prod.id)).manual_stock_count == 2

        # 3) Running again while warehouse already has 2 -> buys 0 (no overspend!)
        res3 = await muse_svc.auto_restock_local_warehouse(
            shop_service=shop_svc,
            product_id=prod.id,
            target_stock=2,
            bot=bot_mock,
            settings=app_settings,
        )
        assert res3["action"] == "already_stocked"
        assert res3["bought"] == 0
        assert len(state_box["redeem_keys"]) == 2

        # 4) Customer buys 1 -> consumes from local warehouse FIRST (no new redeem API call!)
        detail = await shop_svc.get_product_detail(prod.id)
        spec = detect_muse_product_spec(detail)
        assert spec is not None
        outcome = await muse_svc.fulfill_order(
            shop_service=shop_svc,
            user=await user_svc.get_by_id(user.id),
            product=detail,
            spec=spec,
            quantity=1,
            currency=Currency.USD,
            lang="fa",
        )
        assert outcome.order.status == OrderStatus.COMPLETED
        assert len(state_box["redeem_keys"]) == 2  # Zero upstream API calls!
        assert await shop_svc.count_available_local_stock(prod.id) == 1
        assert (await shop_svc.get_product_detail(prod.id)).manual_stock_count == 1

        # 5) Next 3h restock run sees local=1 -> buys only 1 more to bring warehouse back to 2
        res4 = await muse_svc.auto_restock_local_warehouse(
            shop_service=shop_svc,
            product_id=prod.id,
            target_stock=2,
            bot=bot_mock,
            settings=app_settings,
        )
        assert res4["action"] == "restocked"
        assert res4["bought"] == 1
        assert await shop_svc.count_available_local_stock(prod.id) == 2
        assert (await shop_svc.get_product_detail(prod.id)).manual_stock_count == 2
    finally:
        async with db_session_factory() as s:
            if user_id is not None:
                from sqlalchemy import select as _select

                await s.execute(delete(OrderItem).where(OrderItem.order_id.in_(_select(Order.id).where(Order.user_id == user_id))))
                await s.execute(delete(Order).where(Order.user_id == user_id))
                await s.execute(delete(WalletLedger).where(WalletLedger.user_id == user_id))
            if prod_id is not None:
                await s.execute(delete(ProductStock).where(ProductStock.product_id == prod_id))
                await s.execute(delete(Product).where(Product.id == prod_id))
            if cat_id is not None:
                await s.execute(delete(Category).where(Category.id == cat_id))
            if user_id is not None:
                await s.execute(delete(User).where(User.id == user_id))
            await s.commit()


@pytest.mark.asyncio
async def test_fetch_inbox_verification_code_musecdk_and_spa_mirror() -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "musecdk.help" and request.url.path == "/api/mail/TokenOne":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "email": "leoqgw2236@riskearn.com",
                    "messages": [
                        {
                            "from": "notification@email.meta.com",
                            "subject": "Kirjaudu sisään antamalla koodi 898610",
                            "received_at": "2026-12-28 20:38:55",
                            "otp_code": "898610",
                            "text": "Sisäänkirjautumiskoodi 898610",
                        },
                        {
                            "from": "notification@email.meta.com",
                            "subject": "Meta-tilin sähköpostiosoitteen vaihdon vahvistuskoodisi",
                            "received_at": "2026-12-28 03:13:15",
                            "otp_code": "876665",
                            "text": "Vahvista uusi sähköpostiosoitteesi. Vahvistuskoodi 876665",
                        },
                    ],
                },
            )
        if request.url.host == "mirror-inbox.example" and request.url.path == "/mail/TokenTwo":
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                text='<html><body><div class="otp" id="otp">—</div><script>fetch(\'/api/mail/\'+code)</script></body></html>',
            )
        if request.url.host == "mirror-inbox.example" and request.url.path == "/api/mail/TokenTwo":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "email": "user@riskearn.com",
                    "messages": [
                        {
                            "from": "notification@email.meta.com",
                            "subject": "Use code 445566 to log in",
                            "received_at": "2026-12-28 21:00:00",
                            "otp_code": "445566",
                            "text": "Login code 445566",
                        }
                    ],
                },
            )
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(handler)
    res1 = await fetch_inbox_verification_code(
        "https://musecdk.help/mail/TokenOne",
        email="leoqgw2236@riskearn.com",
        attempts=1,
        transport=transport,
    )
    assert res1.found is True
    assert res1.code == "898610"
    assert "musecdk.help/api/mail/TokenOne" in requested_paths

    res2 = await fetch_inbox_verification_code(
        "https://mirror-inbox.example/mail/TokenTwo",
        email="user@riskearn.com",
        attempts=1,
        transport=transport,
    )
    assert res2.found is True
    assert res2.code == "445566"
    assert "mirror-inbox.example/mail/TokenTwo" in requested_paths
    assert "mirror-inbox.example/api/mail/TokenTwo" in requested_paths
