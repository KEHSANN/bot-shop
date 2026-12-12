"""Admin Member Search & User Management handlers."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot.handlers.admin.common import (
    clear_admin_fsm_preserving_nav,
    fmt_dt,
    get_optional_service,
    get_service,
    nav_back_button_args,
    nav_enter,
    nav_reset_to,
    notify_user_dm,
    parse_positive_decimal,
    render_i18n_template,
    resolve_admin_actor_id,
    safe_answer_callback,
    safe_edit_or_send,
)
from app.bot.keyboards.admin_kb import (
    build_admin_back_kb,
    build_admin_cancel_kb,
    build_user_deposits_kb,
    build_user_inspection_kb,
    build_user_list_kb,
    build_user_orders_kb,
    build_user_tickets_kb,
    build_users_menu_kb,
)
from app.bot.keyboards.common_kb import AdmCB
from app.bot.states import AdminStates
from app.core.constants import Currency
from app.core.exceptions import ShopBotError
from app.core.logging import get_logger
from app.core.security import escape_html, sanitize_username
from app.services.dtos import BalanceAdjustmentDTO, UserDTO

logger = get_logger(__name__)
router = Router(name="admin_users")

_PAGE_SIZE = 10


async def _render_user_card(
    target: CallbackQuery | Message,
    user: UserDTO,
    data: dict[str, Any],
    *,
    state: FSMContext | None = None,
) -> None:
    """Format and display the User Profile Inspection & Actions Card."""
    payment_service = get_optional_service(data, "payment_service")
    shop_service = get_optional_service(data, "shop_service")
    support_service = get_optional_service(data, "support_service")

    total_deposits = 0
    total_orders = 0
    total_tickets = 0
    if payment_service is not None:
        try:
            payments = await payment_service.list_payments(user_id=user.id, limit=200)
            total_deposits = len(payments)
        except Exception as exc:
            logger.debug("Could not fetch user deposits count: %s", exc)
    if shop_service is not None:
        try:
            orders = await shop_service.list_user_orders(user.id, limit=200)
            total_orders = len(orders)
        except Exception as exc:
            logger.debug("Could not fetch user orders count: %s", exc)
    if support_service is not None and hasattr(support_service, "list_user_tickets"):
        try:
            tickets = await support_service.list_user_tickets(user.id, limit=200)
            total_tickets = len(tickets)
        except Exception as exc:
            logger.debug("Could not fetch user tickets count: %s", exc)

    full_name = user.full_name or " ".join(part for part in (user.first_name, user.last_name) if part) or "-"
    status_badge = "🚫 <b>Blocked</b>" if user.is_blocked else "🟢 <b>Active</b>"
    admin_badge = " | 🛡 Admin" if user.is_admin else ""
    tg_display = f"<code>{user.telegram_id}</code>" if user.telegram_id else "<i>Not linked</i>"
    email_line = f"📧 Email: <code>{escape_html(user.email)}</code>\n" if user.email else ""

    text = (
        f"👤 <b>User Inspection Card</b>\n\n"
        f"🆔 Internal ID: <code>{user.id}</code>\n"
        f"📲 Telegram ID: {tg_display}\n"
        f"{email_line}"
        f"🔗 Username: {sanitize_username(user.username)}\n"
        f"📛 Name: <b>{escape_html(full_name)}</b>\n"
        f"🌐 Language: <code>{escape_html(user.language_code)}</code>\n"
        f"📅 Registered: <code>{fmt_dt(user.created_at)}</code>\n"
        f"🚦 Status: {status_badge}{admin_badge}\n\n"
        f"💵 USD Balance: <b>${user.balance_usd:,.2f}</b>\n"
        f"💳 IRT Balance: <b>{user.balance_irt:,.0f} تومان</b>\n"
        f"📥 Deposits: <b>{total_deposits}</b> | 🛒 Orders: <b>{total_orders}</b> | 🆘 Tickets: <b>{total_tickets}</b>"
    )
    back_cb, back_label = await nav_back_button_args(
        state,
        default_sec="usr",
        default_act="menu",
        default_label="🔙 Back to Users",
    )
    await safe_edit_or_send(
        target,
        text,
        reply_markup=build_user_inspection_kb(
            user,
            total_deposits=total_deposits,
            total_orders=total_orders,
            total_tickets=total_tickets,
            back_cb=back_cb,
            back_label=back_label,
        ),
    )


async def _render_user_card_by_id(
    target: CallbackQuery | Message,
    user_id: int,
    state: FSMContext | None,
    data: dict[str, Any],
    *,
    is_back: bool = False,
) -> None:
    await clear_admin_fsm_preserving_nav(state)
    await nav_enter(state, sec="usr", act="view", target_id=user_id, page=0, is_back=is_back)
    try:
        user_service = get_service(data, "user_service")
        user = await user_service.get_by_id(user_id)
    except ShopBotError as exc:
        await safe_edit_or_send(
            target,
            f"⚠️ {escape_html(exc.message)}",
            reply_markup=build_admin_back_kb(sec="usr", act="menu"),
        )
        return
    await _render_user_card(target, user, data, state=state)


async def _render_users_list(
    target: CallbackQuery | Message,
    act: str,
    page: int,
    state: FSMContext | None,
    data: dict[str, Any],
    *,
    is_back: bool = False,
) -> None:
    await clear_admin_fsm_preserving_nav(state)
    page = max(0, page)
    await nav_enter(
        state,
        sec="usr",
        act=act,
        target_id=0,
        page=page,
        is_back=is_back,
        replace_sibling_acts={"list", "blocked"},
    )
    blocked_only = act == "blocked"
    try:
        user_service = get_service(data, "user_service")
        users = await user_service.list_users(
            limit=_PAGE_SIZE + 1,
            offset=page * _PAGE_SIZE,
            blocked_only=blocked_only,
        )
    except ShopBotError as exc:
        await safe_edit_or_send(
            target,
            f"⚠️ {escape_html(exc.message)}",
            reply_markup=build_admin_back_kb(sec="usr", act="menu"),
        )
        return

    has_next = len(users) > _PAGE_SIZE
    visible = users[:_PAGE_SIZE]
    title = "🚫 <b>Blocked Users</b>" if blocked_only else "👥 <b>Registered Users</b>"
    back_cb, back_label = await nav_back_button_args(
        state,
        default_sec="usr",
        default_act="menu",
        default_label="🔙 Back to Users Menu",
    )
    if not visible:
        await safe_edit_or_send(
            target,
            f"{title}\n\nNo matching users found.",
            reply_markup=build_admin_back_kb(sec="usr", act="menu"),
        )
        return

    await safe_edit_or_send(
        target,
        f"{title} (Page {page + 1}):",
        reply_markup=build_user_list_kb(
            visible,
            act=act,
            page=page,
            has_next=has_next,
            back_cb=back_cb,
            back_label=back_label,
        ),
    )


@router.callback_query(AdmCB.filter((F.sec == "usr") & (F.act == "menu")))
async def cb_users_menu(callback: CallbackQuery, state: FSMContext) -> None:
    """Display the Member Search & User Management menu."""
    await nav_reset_to(state, sec="usr", act="menu")
    await safe_edit_or_send(
        callback,
        "👥 <b>Member Search &amp; User Management</b>\n\nChoose an action below:",
        reply_markup=build_users_menu_kb(),
    )


@router.callback_query(AdmCB.filter((F.sec == "usr") & (F.act.in_({"list", "blocked"}))))
async def cb_users_list(
    callback: CallbackQuery,
    callback_data: AdmCB,
    state: FSMContext,
    **data: Any,
) -> None:
    """List all users or blocked users with pagination."""
    await _render_users_list(callback, callback_data.act, callback_data.page, state, data)


@router.callback_query(AdmCB.filter((F.sec == "usr") & (F.act == "search")))
async def cb_users_search_prompt(callback: CallbackQuery, state: FSMContext) -> None:
    """Prompt admin for Telegram ID, @username, Email/Gmail, or name query."""
    await state.set_state(AdminStates.waiting_user_search)
    await safe_edit_or_send(
        callback,
        "🔍 <b>Search Member / Email</b>\n\n"
        "Send numeric <code>telegram_id</code>, <code>@username</code>, <b>Email / Gmail</b>, or first/last name:",
        reply_markup=build_admin_cancel_kb(sec="usr", act="menu"),
    )


@router.message(AdminStates.waiting_user_search)
async def msg_users_search_execute(
    message: Message,
    state: FSMContext,
    **data: Any,
) -> None:
    """Execute user search by numeric telegram_id, @username, Email/Gmail, or name."""
    query = (message.text or "").strip()
    if not query:
        await safe_edit_or_send(
            message,
            "❌ Please send a valid search term (Telegram ID, @username, Email/Gmail, or name).",
            reply_markup=build_admin_cancel_kb(sec="usr", act="menu"),
        )
        return

    # If the admin typed an email address (contains '@' and not starting with '@'), show both matching Users & Orders.
    if "@" in query and not query.startswith("@"):
        from app.bot.handlers.admin.catalog import _render_order_email_search_results

        await _render_order_email_search_results(message, query, state, data)
        return

    try:
        user_service = get_service(data, "user_service")
        matches: list[UserDTO] = []
        if query.lstrip("-").isdigit():
            by_tg = await user_service.get_by_telegram_id(int(query))
            if by_tg is not None:
                matches.append(by_tg)
        if not matches:
            matches = await user_service.search_users(query, limit=15)
    except ShopBotError as exc:
        await clear_admin_fsm_preserving_nav(state)
        await safe_edit_or_send(
            message,
            f"⚠️ {escape_html(exc.message)}",
            reply_markup=build_admin_back_kb(sec="usr", act="menu"),
        )
        return

    await clear_admin_fsm_preserving_nav(state)
    if not matches:
        await safe_edit_or_send(
            message,
            f"🔍 No users found matching <code>{escape_html(query)}</code>.",
            reply_markup=build_users_menu_kb(),
        )
        return

    if len(matches) == 1:
        await nav_enter(state, sec="usr", act="view", target_id=matches[0].id, page=0)
        await _render_user_card(message, matches[0], data, state=state)
        return

    await safe_edit_or_send(
        message,
        f"🔍 <b>Search Results for</b> <code>{escape_html(query)}</code> ({len(matches)}):",
        reply_markup=build_user_list_kb(matches, act="list", page=0, has_next=False),
    )


@router.callback_query(AdmCB.filter((F.sec == "usr") & (F.act == "view")))
async def cb_user_view(
    callback: CallbackQuery,
    callback_data: AdmCB,
    state: FSMContext,
    **data: Any,
) -> None:
    """Inspect a specific user's profile card."""
    await _render_user_card_by_id(callback, callback_data.id, state, data)


@router.callback_query(AdmCB.filter((F.sec == "usr") & (F.act == "toggle_ban")))
async def cb_user_toggle_ban(
    callback: CallbackQuery,
    callback_data: AdmCB,
    state: FSMContext,
    **data: Any,
) -> None:
    """Block or unblock the inspected user immediately."""
    try:
        user_service = get_service(data, "user_service")
        current = await user_service.get_by_id(callback_data.id)
        updated = await user_service.set_blocked(
            current.id,
            blocked=not current.is_blocked,
            admin_id=resolve_admin_actor_id(callback),
        )
    except ShopBotError as exc:
        await safe_answer_callback(callback, exc.message, show_alert=True)
        return

    status_txt = "User blocked." if updated.is_blocked else "User unblocked."
    await safe_answer_callback(callback, status_txt, show_alert=False)
    await _render_user_card(callback, updated, data, state=state)


@router.callback_query(AdmCB.filter((F.sec == "usr") & (F.act.in_({"chg_usd", "ded_usd", "chg_irt", "ded_irt"}))))
async def cb_user_balance_prompt(
    callback: CallbackQuery,
    callback_data: AdmCB,
    state: FSMContext,
) -> None:
    """Start balance charge/deduct FSM flow for USD or IRT."""
    is_usd = callback_data.act.endswith("_usd")
    is_charge = callback_data.act.startswith("chg_")
    currency = Currency.USD.value if is_usd else Currency.IRT.value
    action_label = "Charge (+)" if is_charge else "Deduct (-)"

    await state.set_state(AdminStates.waiting_balance_amount)
    await state.update_data(
        bal_user_id=callback_data.id,
        bal_currency=currency,
        bal_sign=1 if is_charge else -1,
    )
    await safe_edit_or_send(
        callback,
        f"💰 <b>{action_label} {currency} Balance</b>\n\n"
        f"Enter the positive {currency} amount:",
        reply_markup=build_admin_cancel_kb(sec="usr", act="view", target_id=callback_data.id),
    )


@router.message(AdminStates.waiting_balance_amount)
async def msg_user_balance_amount(message: Message, state: FSMContext) -> None:
    """Validate Decimal balance adjustment amount and ask for optional note."""
    fsm_data = await state.get_data()
    target_user_id = int(fsm_data.get("bal_user_id", 0))
    amount = parse_positive_decimal(message.text or "")
    if amount is None:
        await safe_edit_or_send(
            message,
            "❌ Invalid amount. Please enter a strictly positive number (e.g. <code>10.50</code>):",
            reply_markup=build_admin_cancel_kb(sec="usr", act="view", target_id=target_user_id),
        )
        return

    await state.update_data(bal_amount=str(amount))
    await state.set_state(AdminStates.waiting_balance_note)
    await safe_edit_or_send(
        message,
        "📝 Send an optional reason note for the ledger & user notification (or send <code>-</code> to skip):",
        reply_markup=build_admin_cancel_kb(sec="usr", act="view", target_id=target_user_id),
    )


@router.message(AdminStates.waiting_balance_note)
async def msg_user_balance_commit(
    message: Message,
    state: FSMContext,
    bot: Bot | None = None,
    **data: Any,
) -> None:
    """Execute atomic wallet adjustment and notify customer."""
    fsm_data = await state.get_data()
    target_user_id = int(fsm_data.get("bal_user_id", 0))
    currency = Currency(str(fsm_data.get("bal_currency", "USD")))
    sign = int(fsm_data.get("bal_sign", 1))
    amount = Decimal(str(fsm_data.get("bal_amount", "0")))
    signed_amount = amount if sign > 0 else -amount

    raw_note = (message.text or "").strip()
    note = None if raw_note in {"", "-"} else raw_note

    try:
        user_service = get_service(data, "user_service")
        updated_user, _ledger = await user_service.adjust_balance(
            BalanceAdjustmentDTO(
                user_id=target_user_id,
                currency=currency,
                amount=signed_amount,
                admin_id=resolve_admin_actor_id(message),
                note=note,
            )
        )
    except ShopBotError as exc:
        await clear_admin_fsm_preserving_nav(state)
        await safe_edit_or_send(
            message,
            f"⚠️ <b>Balance Adjustment Failed:</b> {escape_html(exc.message)}",
            reply_markup=build_admin_back_kb(sec="usr", act="view", target_id=target_user_id),
        )
        return

    await clear_admin_fsm_preserving_nav(state)
    active_bot = bot or message.bot
    if active_bot is not None:
        amt_str = f"${amount:,.2f} USD" if currency == Currency.USD else f"{amount:,.0f} IRT"
        tpl_key = "balance.admin_credited" if sign > 0 else "balance.admin_deducted"
        notify_text = await render_i18n_template(
            data,
            tpl_key,
            updated_user.language_code,
            amount=amt_str,
            note=escape_html(note or "-"),
        )
        await notify_user_dm(active_bot, updated_user.telegram_id, notify_text)

    await _render_user_card(message, updated_user, data, state=state)


@router.callback_query(AdmCB.filter((F.sec == "usr") & (F.act == "dm")))
async def cb_user_dm_prompt(
    callback: CallbackQuery,
    callback_data: AdmCB,
    state: FSMContext,
    **data: Any,
) -> None:
    """Start direct message flow from User Inspection Card."""
    try:
        user_service = get_service(data, "user_service")
        user = await user_service.get_by_id(callback_data.id)
    except ShopBotError as exc:
        await safe_answer_callback(callback, exc.message, show_alert=True)
        return

    if not user.telegram_id:
        await safe_answer_callback(
            callback,
            "This web customer has not linked a Telegram account yet.",
            show_alert=True,
        )
        return

    await state.set_state(AdminStates.waiting_direct_message)
    await state.update_data(dm_user_id=user.id, dm_telegram_id=user.telegram_id)
    await safe_edit_or_send(
        callback,
        f"✉️ <b>Direct Message to</b> <code>{user.telegram_id}</code> ({sanitize_username(user.username)})\n\n"
        f"Send text, photo, video, or document:",
        reply_markup=build_admin_cancel_kb(sec="usr", act="view", target_id=user.id),
    )


@router.message(AdminStates.waiting_direct_message)
async def msg_user_dm_send(
    message: Message,
    state: FSMContext,
    bot: Bot | None = None,
    **data: Any,
) -> None:
    """Deliver admin direct message (text/photo/video/document) to target user."""
    fsm_data = await state.get_data()
    target_user_id = int(fsm_data.get("dm_user_id", 0))
    target_tg_id = int(fsm_data.get("dm_telegram_id", 0))
    active_bot = bot or message.bot

    payload: dict[str, Any] = {}
    if message.photo:
        payload["content_type"] = "photo"
        payload["photo_file_id"] = message.photo[-1].file_id
        payload["caption"] = escape_html(message.caption) if message.caption else ""
    elif message.video:
        payload["content_type"] = "video"
        payload["video_file_id"] = message.video.file_id
        payload["caption"] = escape_html(message.caption) if message.caption else ""
    elif message.document:
        payload["content_type"] = "document"
        payload["document_file_id"] = message.document.file_id
        payload["caption"] = escape_html(message.caption) if message.caption else ""
    elif message.text:
        payload["content_type"] = "text"
        payload["text"] = escape_html(message.text)
    else:
        await safe_edit_or_send(
            message,
            "❌ Unsupported content type. Send text, photo, video, or document.",
            reply_markup=build_admin_cancel_kb(sec="usr", act="menu"),
        )
        return

    try:
        broadcast_service = get_service(data, "broadcast_service", bot=active_bot)
        ok = await broadcast_service.send_direct_message(target_tg_id, payload, bot=active_bot)
    except ShopBotError as exc:
        ok = False
        logger.warning("DM send failed: %s", exc)

    await clear_admin_fsm_preserving_nav(state)
    back_sec = "usr" if target_user_id else "bc"
    back_act = "view" if target_user_id else "menu"
    status_msg = (
        f"✅ Direct message delivered to <code>{target_tg_id}</code>."
        if ok
        else f"❌ Failed to deliver message to <code>{target_tg_id}</code> (user may have blocked the bot)."
    )
    await safe_edit_or_send(
        message,
        status_msg,
        reply_markup=build_admin_back_kb(sec=back_sec, act=back_act, target_id=target_user_id),
    )


async def _render_user_deposits(
    target: CallbackQuery | Message,
    user_id: int,
    page: int,
    state: FSMContext | None,
    data: dict[str, Any],
    *,
    is_back: bool = False,
) -> None:
    await clear_admin_fsm_preserving_nav(state)
    page = max(0, page)
    await nav_enter(state, sec="usr", act="deposits", target_id=user_id, page=page, is_back=is_back)
    back_cb, back_label = await nav_back_button_args(
        state,
        default_sec="usr",
        default_act="view",
        default_id=user_id,
        default_label="🔙 Back to Customer",
    )
    try:
        payment_service = get_service(data, "payment_service")
        payments = await payment_service.list_payments(
            user_id=user_id,
            limit=_PAGE_SIZE + 1,
            offset=page * _PAGE_SIZE,
        )
    except ShopBotError as exc:
        await safe_edit_or_send(
            target,
            f"⚠️ {escape_html(exc.message)}",
            reply_markup=build_user_deposits_kb(user_id, [], back_cb=back_cb, back_label=back_label),
        )
        return

    has_next = len(payments) > _PAGE_SIZE
    visible = payments[:_PAGE_SIZE]
    lines = [f"💳 <b>Customer #{user_id} Deposits</b> (Page {page + 1})\n"]
    if not visible:
        lines.append("No deposits found for this customer.")
    else:
        lines.append("Select a deposit below to inspect, view receipt, approve, or reject:\n")
        for p in visible:
            amt = f"${p.amount_usd:,.2f}" if p.amount_usd > 0 else f"{p.amount_irt:,.0f} IRT"
            ref = p.authority_track_id or p.tx_hash or ""
            ref_part = f" | Ref: <code>{escape_html(ref[:24])}</code>" if ref else ""
            lines.append(
                f"• <b>#{p.id}</b> | {p.payment_category.value} | <b>{amt}</b> | "
                f"<code>{p.status.value}</code>{ref_part} | {fmt_dt(p.created_at)}"
            )

    await safe_edit_or_send(
        target,
        "\n".join(lines)[:3900],
        reply_markup=build_user_deposits_kb(
            user_id,
            visible,
            page=page,
            has_next=has_next,
            back_cb=back_cb,
            back_label=back_label,
        ),
    )


async def _render_user_orders(
    target: CallbackQuery | Message,
    user_id: int,
    page: int,
    state: FSMContext | None,
    data: dict[str, Any],
    *,
    is_back: bool = False,
) -> None:
    await clear_admin_fsm_preserving_nav(state)
    page = max(0, page)
    await nav_enter(state, sec="usr", act="orders", target_id=user_id, page=page, is_back=is_back)
    back_cb, back_label = await nav_back_button_args(
        state,
        default_sec="usr",
        default_act="view",
        default_id=user_id,
        default_label="🔙 Back to Customer",
    )
    try:
        shop_service = get_service(data, "shop_service")
        orders = await shop_service.list_user_orders(
            user_id,
            limit=_PAGE_SIZE + 1,
            offset=page * _PAGE_SIZE,
        )
    except ShopBotError as exc:
        await safe_edit_or_send(
            target,
            f"⚠️ {escape_html(exc.message)}",
            reply_markup=build_user_orders_kb(user_id, [], back_cb=back_cb, back_label=back_label),
        )
        return

    has_next = len(orders) > _PAGE_SIZE
    visible = orders[:_PAGE_SIZE]
    lines = [f"🛒 <b>Customer #{user_id} Orders</b> (Page {page + 1})\n"]
    if not visible:
        lines.append("No orders found for this customer.")
    else:
        lines.append("Select an order below to inspect, fulfill, or cancel &amp; refund:\n")
        for o in visible:
            amt = (
                f"{o.total_amount:,.0f} IRT"
                if o.currency.value == "IRT"
                else f"${o.total_amount:,.2f} {o.currency.value}"
            )
            inp_part = (
                f"\n  ↳ <code>{escape_html(o.fulfillment_input[:60])}</code>"
                if o.fulfillment_input
                else ""
            )
            lines.append(
                f"• <code>{escape_html(o.order_number)}</code> | x{o.quantity} | "
                f"<b>{amt}</b> | <code>{o.status.value}</code> | {fmt_dt(o.created_at)}{inp_part}"
            )

    await safe_edit_or_send(
        target,
        "\n".join(lines)[:3900],
        reply_markup=build_user_orders_kb(
            user_id,
            visible,
            page=page,
            has_next=has_next,
            back_cb=back_cb,
            back_label=back_label,
        ),
    )


async def _render_user_tickets(
    target: CallbackQuery | Message,
    user_id: int,
    page: int,
    state: FSMContext | None,
    data: dict[str, Any],
    *,
    is_back: bool = False,
) -> None:
    await clear_admin_fsm_preserving_nav(state)
    page = max(0, page)
    await nav_enter(state, sec="usr", act="tickets", target_id=user_id, page=page, is_back=is_back)
    back_cb, back_label = await nav_back_button_args(
        state,
        default_sec="usr",
        default_act="view",
        default_id=user_id,
        default_label="🔙 Back to Customer",
    )
    try:
        support_service = get_service(data, "support_service")
        all_tickets = await support_service.list_user_tickets(user_id, limit=(page + 1) * _PAGE_SIZE + 1)
    except ShopBotError as exc:
        await safe_edit_or_send(
            target,
            f"⚠️ {escape_html(exc.message)}",
            reply_markup=build_user_tickets_kb(user_id, [], back_cb=back_cb, back_label=back_label),
        )
        return

    start = page * _PAGE_SIZE
    visible = all_tickets[start : start + _PAGE_SIZE]
    has_next = len(all_tickets) > start + _PAGE_SIZE
    lines = [f"🆘 <b>Customer #{user_id} Support Tickets</b> (Page {page + 1})\n"]
    if not visible:
        lines.append("No support tickets found for this customer.")
    else:
        lines.append("Select a ticket below to read the thread, reply, or close:\n")
        for t in visible:
            subj = f" — {escape_html(t.subject[:40])}" if t.subject else ""
            lines.append(
                f"• <code>{escape_html(t.ticket_number)}</code> | {t.category.value} | "
                f"<b>{t.status.value}</b>{subj} | {fmt_dt(t.created_at)}"
            )

    await safe_edit_or_send(
        target,
        "\n".join(lines)[:3900],
        reply_markup=build_user_tickets_kb(
            user_id,
            visible,
            page=page,
            has_next=has_next,
            back_cb=back_cb,
            back_label=back_label,
        ),
    )


async def _render_user_ledger(
    target: CallbackQuery | Message,
    user_id: int,
    state: FSMContext | None,
    data: dict[str, Any],
    *,
    is_back: bool = False,
) -> None:
    await clear_admin_fsm_preserving_nav(state)
    await nav_enter(state, sec="usr", act="ledger", target_id=user_id, page=0, is_back=is_back)
    back_cb, back_label = await nav_back_button_args(
        state,
        default_sec="usr",
        default_act="view",
        default_id=user_id,
        default_label="🔙 Back to Customer",
    )
    lines: list[str] = []
    try:
        user_service = get_service(data, "user_service")
        entries = await user_service.get_wallet_history(user_id, limit=15)
        lines.append(f"📒 <b>Wallet Ledger (User #{user_id})</b>\n")
        if not entries:
            lines.append("No ledger entries found.")
        for e in entries:
            sign = "+" if e.change_amount > 0 else ""
            lines.append(
                f"• {e.currency.value}: <b>{sign}{e.change_amount:,.2f}</b> "
                f"({e.before_balance:,.2f} → {e.after_balance:,.2f}) | {e.reference_type.value} | {escape_html(e.note or '-')}"
            )
    except ShopBotError as exc:
        lines = [f"⚠️ {escape_html(exc.message)}"]

    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    await safe_edit_or_send(
        target,
        "\n".join(lines)[:3900],
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=back_label, callback_data=back_cb)]]
        ),
    )


@router.callback_query(AdmCB.filter((F.sec == "usr") & (F.act.in_({"deposits", "orders", "tickets", "ledger"}))))
async def cb_user_history(
    callback: CallbackQuery,
    callback_data: AdmCB,
    state: FSMContext,
    **data: Any,
) -> None:
    """View actionable Deposits, Orders, Support Tickets, or Wallet Ledger for an inspected user."""
    user_id = callback_data.id
    kind = callback_data.act
    page = max(0, callback_data.page)
    if kind == "deposits":
        await _render_user_deposits(callback, user_id, page, state, data)
    elif kind == "orders":
        await _render_user_orders(callback, user_id, page, state, data)
    elif kind == "tickets":
        await _render_user_tickets(callback, user_id, page, state, data)
    else:
        await _render_user_ledger(callback, user_id, state, data)
