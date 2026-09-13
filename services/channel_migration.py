"""Premium channel replacement / backup synchronization.

A product has one *current* premium channel. If that channel is banned or
otherwise replaced, every still-active buyer of the product is entitled to
the new channel automatically. This module reuses the normal channel-access
delivery path, so invite creation, join-request approval, expiry, retries and
idempotency all remain identical to a fresh paid purchase.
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


async def sync_product_channel_access(
    client: Client,
    *,
    product: dict[str, Any],
    concurrency: int = 3,
) -> dict[str, int]:
    """Ensure every active membership for ``product`` has its current channel.

    Safe to call repeatedly: memberships that already have an access record
    for the current channel are skipped before touching Telegram.
    """
    channel_data = product.get("access_channel")
    if not channel_data or not channel_data.get("channel_id"):
        return {"eligible": 0, "missing": 0, "delivered": 0, "failed": 0}

    current_settings = await settings.get_settings()
    semaphore = asyncio.Semaphore(max(1, concurrency))
    stats = {"eligible": 0, "missing": 0, "delivered": 0, "failed": 0}
    stats_lock = asyncio.Lock()

    async def _sync_one(membership: dict[str, Any]) -> None:
        # Bound both MongoDB lookups and Telegram delivery work. A replacement
        # may need to touch thousands of buyers and must not create an
        # unbounded burst of concurrent database queries.
        async with semaphore:
            try:
                existing = await channel_access.get_access_by_membership_and_channel(
                    membership["_id"], int(channel_data["channel_id"])
                )
                # Skip only a channel cycle that is already genuinely delivered.
                # A stale record may be delivery_failed, expired, revoked or a
                # permission_error (for example when a previously-used channel
                # becomes the replacement again). Those records must go through
                # the canonical delivery helper so it can safely resume/reset.
                if (
                    existing is not None
                    and existing.get("access_message_sent")
                    and existing.get("status") in {
                        "waiting_join_request",
                        "join_requested",
                        "approved",
                    }
                ):
                    return

                async with stats_lock:
                    stats["missing"] += 1

                delivered = await deliver_product_channel_access(
                    client,
                    membership=membership,
                    product_name=product.get("name") or membership.get("product_name") or "Premium",
                    plan_name=membership.get("plan_name") or "Premium",
                    channel_data=channel_data,
                    settings_doc=current_settings,
                    order_id=membership.get("last_order_id"),
                )
                async with stats_lock:
                    if delivered:
                        stats["delivered"] += 1
            except Exception:  # noqa: BLE001
                async with stats_lock:
                    stats["failed"] += 1
                log.exception(
                    "Premium channel replacement sync failed for product %s.",
                    product.get("code", "?"),
                )

    # Stream every active membership and process in bounded batches so there
    # is no arbitrary user cap and no huge in-memory task list.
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


async def sync_all_current_product_channels(client: Client) -> dict[str, int]:
    """Crash-recovery reconciliation for every configured premium product.

    Run periodically at a low cadence. If the bot restarted while a channel
    replacement was being propagated, this finds every missing active buyer
    and resumes delivery automatically.
    """
    products_col = get_collection("products")
    cursor = products_col.find(
        {
            "deleted": False,
            "access_channel.channel_id": {"$exists": True},
        }
    ).sort("_id", 1)

    totals = {"products": 0, "eligible": 0, "missing": 0, "delivered": 0, "failed": 0}
    async for product in cursor:
        totals["products"] += 1
        try:
            stats = await sync_product_channel_access(client, product=product)
        except Exception:  # noqa: BLE001
            totals["failed"] += 1
            log.exception("Premium channel reconciliation failed for product %s.", product.get("code", "?"))
            continue
        for key in ("eligible", "missing", "delivered", "failed"):
            totals[key] += stats[key]
    return totals
