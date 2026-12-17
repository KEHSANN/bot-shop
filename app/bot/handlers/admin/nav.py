"""Contextual Back-navigation dispatcher for the in-bot /admin console."""

from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from app.bot.handlers.admin.common import clear_admin_fsm_preserving_nav, nav_pop
from app.bot.keyboards.common_kb import AdmCB

router = Router(name="admin_nav")


@router.callback_query(AdmCB.filter((F.sec == "nav") & (F.act == "back")))
async def cb_admin_nav_back(
    callback: CallbackQuery,
    state: FSMContext,
    **data: Any,
) -> None:
    """Pop the exact previous admin screen from FSM navigation history and render it."""
    prev = await nav_pop(state)
    if not prev:
        from app.bot.handlers.admin.analytics import cb_admin_home

        await cb_admin_home(callback, state)
        return

    sec = str(prev.get("sec") or "")
    act = str(prev.get("act") or "")
    tid = int(prev.get("id") or 0)
    page = int(prev.get("page") or 0)

    if sec == "home":
        from app.bot.handlers.admin.analytics import cb_admin_home

        await cb_admin_home(callback, state)
        return

    if sec == "dash":
        from app.bot.handlers.admin.analytics import cb_admin_dashboard

        await cb_admin_dashboard(callback, state, **data)
        return

    if sec == "usr":
        from app.bot.handlers.admin.users import (
            _render_user_card_by_id,
            _render_user_deposits,
            _render_user_ledger,
            _render_user_orders,
            _render_user_tickets,
            _render_users_list,
            cb_users_menu,
        )

        if act == "menu":
            await cb_users_menu(callback, state)
            return
        if act in {"list", "blocked"}:
            await _render_users_list(callback, act, page, state, data, is_back=True)
            return
        if act == "view":
            await _render_user_card_by_id(callback, tid, state, data, is_back=True)
            return
        if act == "orders":
            await _render_user_orders(callback, tid, page, state, data, is_back=True)
            return
        if act == "deposits":
            await _render_user_deposits(callback, tid, page, state, data, is_back=True)
            return
        if act == "tickets":
            await _render_user_tickets(callback, tid, page, state, data, is_back=True)
            return
        if act == "ledger":
            await _render_user_ledger(callback, tid, state, data, is_back=True)
            return

    if sec == "ord":
        from app.bot.handlers.admin.catalog import (
            _render_order_card,
            _render_order_email_search_results,
            _render_orders_list,
        )
        from app.bot.handlers.admin.common import ADMIN_LAST_SEARCH_KEY

        if act in {"list", "pending"}:
            await _render_orders_list(
                callback,
                act,
                state,
                data,
                product_id=tid,
                page=page,
                is_back=True,
            )
            return
        if act == "search_res":
            fsm_data = await state.get_data()
            last_q = str(fsm_data.get(ADMIN_LAST_SEARCH_KEY) or "").strip()
            if last_q:
                await _render_order_email_search_results(callback, last_q, state, data, is_back=True)
                return
            await _render_orders_list(callback, "list", state, data, is_back=True)
            return
        if act == "view":
            await clear_admin_fsm_preserving_nav(state)
            await _render_order_card(callback, tid, data, state=state)
            return

    if sec == "pay":
        from app.bot.handlers.admin.payments import (
            _render_payment_card,
            _render_payments_queue,
            cb_payments_menu,
        )

        if act == "menu":
            await cb_payments_menu(callback, state)
            return
        if act in {"q_pending", "q_approved", "q_rejected"}:
            await _render_payments_queue(callback, act, state, data, is_back=True)
            return
        if act == "view":
            await clear_admin_fsm_preserving_nav(state)
            await _render_payment_card(callback, tid, data, state=state)
            return

    if sec == "sup":
        from app.bot.handlers.admin.support import (
            _render_support_list,
            _render_ticket_detail,
            cb_support_menu,
        )

        if act == "menu":
            await cb_support_menu(callback, state)
            return
        if act in {"open", "answered", "closed", "all"}:
            await _render_support_list(callback, act, state, data, is_back=True)
            return
        if act == "view":
            await clear_admin_fsm_preserving_nav(state)
            await _render_ticket_detail(callback, tid, data, state=state)
            return

    if sec == "cat" and act == "menu":
        from app.bot.handlers.admin.catalog import cb_catalog_menu

        await cb_catalog_menu(callback, state)
        return

    from app.bot.handlers.admin.analytics import cb_admin_home

    await cb_admin_home(callback, state)
