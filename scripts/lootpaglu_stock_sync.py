"""Periodic stock synchronizer for LootPaglu-linked products (runs every 5 minutes via cron).

Calls GET /api/v1/products once per run, updates ``manual_stock_count`` for all
LootPaglu-linked products (e.g. ChatGPT Plus Pix NW and ChatGPT Plus 1M Full Warranty),
auto-heals shifted LootPaglu ``service_id`` bindings using optional ``--hint PRODUCT_ID=SERVICE_NAME``
mappings, and notifies admins on 0 <-> >0 stock transitions or auto-relinks.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import sys

_PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.config import get_settings
from app.database.session import close_db, get_session_factory, init_db
from app.services.lootpaglu_service import LootPagluIntegrationService


def _parse_hints(raw_hints: list[str]) -> dict[int, str]:
    hints: dict[int, str] = {}
    for item in raw_hints:
        if "=" not in item:
            continue
        pid_str, name = item.split("=", 1)
        pid_str = pid_str.strip()
        name = name.strip()
        if pid_str.isdigit() and name:
            hints[int(pid_str)] = name
    return hints


async def _run(
    product_ids: list[int] | None,
    hints: dict[int, str],
    dry_run: bool,
    no_notify: bool,
) -> int:
    cfg = get_settings()
    init_db()
    sf = get_session_factory()
    lp_svc = LootPagluIntegrationService(session_factory=sf, settings=cfg)

    bot: Bot | None = None
    if cfg.BOT_TOKEN and not dry_run and not no_notify:
        bot = Bot(token=cfg.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    try:
        result = await lp_svc.sync_products_stock(
            product_ids=product_ids or None,
            service_name_hints=hints or None,
            dry_run=dry_run,
            notify=not no_notify,
            bot=bot,
            settings=cfg,
        )
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"[{ts}] {json.dumps(result, ensure_ascii=False)}")
        return 0
    except Exception as exc:
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(
            f"[{ts}] {json.dumps({'action': 'error', 'error': str(exc)}, ensure_ascii=False)}",
            file=sys.stderr,
        )
        return 1
    finally:
        if bot is not None:
            await bot.session.close()
        await close_db()


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync LootPaglu product stock every 5 minutes.")
    parser.add_argument(
        "--product-id",
        type=int,
        action="append",
        dest="product_ids",
        default=[],
        help="Optional product ID(s) to sync (default: all LootPaglu-linked products).",
    )
    parser.add_argument(
        "--hint",
        action="append",
        dest="hints",
        default=[],
        help='Optional PRODUCT_ID=UPSTREAM_SERVICE_NAME hint for auto-healing shifted service_ids (e.g. 272="ChatGPT Plus Pix (NW)").',
    )
    parser.add_argument("--dry-run", action="store_true", help="Report changes without updating DB or notifying.")
    parser.add_argument("--no-notify", action="store_true", help="Suppress Telegram admin alerts.")
    args = parser.parse_args()
    return asyncio.run(
        _run(
            product_ids=args.product_ids or None,
            hints=_parse_hints(args.hints),
            dry_run=args.dry_run,
            no_notify=args.no_notify,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
