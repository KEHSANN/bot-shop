"""Periodic auto-restock worker for Muse local warehouse inventory.

Checks MusePromote GET /v1/products every 3 hours (via cron):
- While upstream has no stock, keeps Product(#163).manual_stock_count synced to local stock (0 if empty).
- As soon as upstream has stock and local warehouse has fewer than ``--target`` (default 2) accounts,
  buys up to ``target - local_stock`` accounts via POST /v1/redeem, stores them Fernet-encrypted in
  ``product_stock``, updates Product(#163).manual_stock_count to match the warehouse, and notifies admins.
- Customer purchases consume from ``product_stock`` FIRST before ever touching upstream API.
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
from app.services.muse_service import MuseIntegrationService
from app.services.shop_service import ShopService


async def _run(product_id: int, target_stock: int, api_product_id: int, dry_run: bool) -> int:
    cfg = get_settings()
    init_db()
    sf = get_session_factory()
    shop_svc = ShopService(sf, encryption_key=cfg.ENCRYPTION_KEY)
    muse_svc = MuseIntegrationService(session_factory=sf, settings=cfg)

    bot: Bot | None = None
    if cfg.BOT_TOKEN and not dry_run:
        bot = Bot(token=cfg.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    try:
        result = await muse_svc.auto_restock_local_warehouse(
            shop_service=shop_svc,
            product_id=product_id,
            target_stock=target_stock,
            api_product_id=api_product_id,
            dry_run=dry_run,
            bot=bot,
            settings=cfg,
        )
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"[{ts}] {json.dumps(result, ensure_ascii=False)}")
        return 0
    except Exception as exc:
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"[{ts}] ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        if bot is not None:
            await bot.session.close()
        await close_db()


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto-restock Muse local warehouse from MusePromote API.")
    parser.add_argument("--product-id", type=int, default=163, help="Local shop Product ID (default: 163)")
    parser.add_argument("--target", type=int, default=2, help="Target local warehouse count (default: 2)")
    parser.add_argument("--api-product-id", type=int, default=120, help="MusePromote product_id (default: 120)")
    parser.add_argument("--dry-run", action="store_true", help="Check stock without redeeming or editing DB")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args.product_id, args.target, args.api_product_id, args.dry_run)))


if __name__ == "__main__":
    main()
