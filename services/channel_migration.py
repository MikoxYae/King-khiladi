"""Premium main/backup channel synchronization for active buyers.

A product may expose a main premium channel plus an optional backup channel.
Both are real paid-user entitlements.  This module reconciles currently-active
memberships against whichever channel is configured now, making channel
replacement and late-added backup channels crash-safe and idempotent.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from pyrogram import Client

from database import channel_access, memberships, settings
from database.db import get_collection
from services.channel_service import deliver_product_channel_access

log = logging.getLogger("miko")


async def _sync_product_channel_field(
    client: Client,
    *,
    product: dict[str, Any],
    field_name: str,
    channel_role: str,
    concurrency: int = 3,
) -> dict[str, int]:
    channel_data = product.get(field_name)
    if not channel_data or not channel_data.get("channel_id"):
        return {"eligible": 0, "missing": 0, "delivered": 0, "failed": 0}

    current_settings = await settings.get_settings()
    semaphore = asyncio.Semaphore(max(1, concurrency))
    stats = {"eligible": 0, "missing": 0, "delivered": 0, "failed": 0}
    stats_lock = asyncio.Lock()

    async def _sync_one(membership: dict[str, Any]) -> None:
        async with semaphore:
            try:
                existing = await channel_access.get_access_by_membership_and_channel(
                    membership["_id"], int(channel_data["channel_id"])
                )
                if (
                    existing is not None
                    and existing.get("access_message_sent")
                    and existing.get("status")
                    in {"waiting_join_request", "join_requested", "approved"}
                ):
                    # Backfill role metadata on older records without forcing a
                    # duplicate delivery message.
                    if existing.get("channel_role") != channel_role:
                        await channel_access._update(
                            existing["access_id"], {"channel_role": channel_role}
                        )
                    return

                async with stats_lock:
                    stats["missing"] += 1

                delivered = await deliver_product_channel_access(
                    client,
                    membership=membership,
                    product_name=product.get("name")
                    or membership.get("product_name")
                    or "Premium",
                    plan_name=membership.get("plan_name") or "Premium",
                    channel_data=channel_data,
                    settings_doc=current_settings,
                    order_id=membership.get("last_order_id"),
                    channel_role=channel_role,
                )
                async with stats_lock:
                    if delivered:
                        stats["delivered"] += 1
            except Exception:  # noqa: BLE001
                async with stats_lock:
                    stats["failed"] += 1
                log.exception(
                    "Premium %s channel sync failed for product %s.",
                    channel_role,
                    product.get("code", "?"),
                )

    batch: list[asyncio.Task] = []
    async for membership in memberships.iter_active_memberships_for_product(product["_id"]):
        stats["eligible"] += 1
        batch.append(asyncio.create_task(_sync_one(membership)))
        if len(batch) >= 50:
            await asyncio.gather(*batch)
            batch.clear()

    if batch:
        await asyncio.gather(*batch)

    return stats


async def sync_product_channel_access(
    client: Client,
    *,
    product: dict[str, Any],
    concurrency: int = 3,
) -> dict[str, int]:
    """Ensure every active buyer has the product's current *main* channel."""
    return await _sync_product_channel_field(
        client,
        product=product,
        field_name="access_channel",
        channel_role="main",
        concurrency=concurrency,
    )


async def sync_product_backup_channel_access(
    client: Client,
    *,
    product: dict[str, Any],
    concurrency: int = 3,
) -> dict[str, int]:
    """Ensure every active buyer has the product's optional backup channel."""
    return await _sync_product_channel_field(
        client,
        product=product,
        field_name="backup_channel",
        channel_role="backup",
        concurrency=concurrency,
    )


async def sync_product_all_channel_access(
    client: Client,
    *,
    product: dict[str, Any],
    concurrency: int = 3,
) -> dict[str, int]:
    """Reconcile both main and backup channels for one product."""
    main_stats = await sync_product_channel_access(
        client, product=product, concurrency=concurrency
    )
    backup_stats = await sync_product_backup_channel_access(
        client, product=product, concurrency=concurrency
    )
    return {
        key: main_stats.get(key, 0) + backup_stats.get(key, 0)
        for key in ("eligible", "missing", "delivered", "failed")
    }


async def sync_all_current_product_channels(client: Client) -> dict[str, int]:
    """Crash-recovery reconciliation for every configured premium product.

    A product is included when either its main or backup channel is configured.
    The routine is safe to run periodically; already-delivered entitlements are
    skipped before Telegram is touched.
    """
    products_col = get_collection("products")
    cursor = products_col.find(
        {
            "deleted": False,
            "$or": [
                {"access_channel.channel_id": {"$exists": True}},
                {"backup_channel.channel_id": {"$exists": True}},
            ],
        }
    ).sort("_id", 1)

    totals = {
        "products": 0,
        "eligible": 0,
        "missing": 0,
        "delivered": 0,
        "failed": 0,
    }
    async for product in cursor:
        totals["products"] += 1
        stats = await sync_product_all_channel_access(client, product=product)
        for key in ("eligible", "missing", "delivered", "failed"):
            totals[key] += stats[key]

    return totals
