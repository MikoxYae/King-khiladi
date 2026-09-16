"""Crash-safe premium channel reconciliation.

Main access remains PRODUCT-level.
Backup access is PLAN-level: only active memberships whose current ``plan_id``
matches a plan with backup enabled are reconciled to that plan's backup
channel.  The old product-level ``backup_channel`` field is intentionally
ignored.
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


async def _deliver_if_missing(
    client: Client,
    *,
    membership: dict[str, Any],
    product: dict[str, Any],
    channel_data: dict[str, Any],
    channel_role: str,
    plan_name: str,
    settings_doc: dict[str, Any],
) -> bool:
    existing = await channel_access.get_access_by_membership_and_channel(
        membership["_id"], int(channel_data["channel_id"])
    )
    if (
        existing is not None
        and existing.get("access_message_sent")
        and existing.get("status") in {"waiting_join_request", "join_requested", "approved"}
    ):
        if existing.get("channel_role") != channel_role:
            await channel_access._update(existing["access_id"], {"channel_role": channel_role})
        return False

    return bool(
        await deliver_product_channel_access(
            client,
            membership=membership,
            product_name=product.get("name") or membership.get("product_name") or "Premium",
            plan_name=plan_name,
            channel_data=channel_data,
            settings_doc=settings_doc,
            order_id=membership.get("last_order_id"),
            channel_role=channel_role,
        )
    )


async def sync_product_channel_access(
    client: Client,
    *,
    product: dict[str, Any],
    concurrency: int = 3,
) -> dict[str, int]:
    """Ensure every active buyer of a product has its current MAIN channel."""
    channel_data = product.get("access_channel") or {}
    if not channel_data.get("channel_id"):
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
                    and existing.get("status") in {"waiting_join_request", "join_requested", "approved"}
                ):
                    if existing.get("channel_role") != "main":
                        await channel_access._update(existing["access_id"], {"channel_role": "main"})
                    return

                async with stats_lock:
                    stats["missing"] += 1
                delivered = await _deliver_if_missing(
                    client,
                    membership=membership,
                    product=product,
                    channel_data=channel_data,
                    channel_role="main",
                    plan_name=membership.get("plan_name") or "Premium",
                    settings_doc=current_settings,
                )
                async with stats_lock:
                    stats["delivered"] += int(delivered)
            except Exception:  # noqa: BLE001
                async with stats_lock:
                    stats["failed"] += 1
                log.exception("Premium main-channel sync failed for product %s.", product.get("code", "?"))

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


async def sync_product_backup_channel_access(
    client: Client,
    *,
    product: dict[str, Any],
    concurrency: int = 3,
) -> dict[str, int]:
    """Compatibility shim for the retired PRODUCT-level backup system.

    Product-level backup is no longer an entitlement source.  Kept only so a
    stale in-memory/admin session from an older deployment cannot crash during
    the transition.
    """
    del client, product, concurrency
    return {"eligible": 0, "missing": 0, "delivered": 0, "failed": 0}


async def sync_plan_backup_channel_access(
    client: Client,
    *,
    product: dict[str, Any],
    plan: dict[str, Any],
    concurrency: int = 3,
) -> dict[str, int]:
    """Ensure eligible active buyers of ONE plan have its backup channel."""
    channel_data = plan.get("backup_channel") or {}
    if not plan.get("backup_enabled") or not channel_data.get("channel_id"):
        return {"eligible": 0, "missing": 0, "delivered": 0, "failed": 0}

    main_channel = product.get("access_channel") or {}
    if main_channel.get("channel_id") and int(main_channel["channel_id"]) == int(channel_data["channel_id"]):
        log.warning("Skipping duplicate main/backup channel for plan %s.", plan.get("code", "?"))
        return {"eligible": 0, "missing": 0, "delivered": 0, "failed": 1}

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
                    and existing.get("status") in {"waiting_join_request", "join_requested", "approved"}
                ):
                    if existing.get("channel_role") != "backup":
                        await channel_access._update(existing["access_id"], {"channel_role": "backup"})
                    return

                async with stats_lock:
                    stats["missing"] += 1
                delivered = await _deliver_if_missing(
                    client,
                    membership=membership,
                    product=product,
                    channel_data=channel_data,
                    channel_role="backup",
                    plan_name=plan.get("name") or membership.get("plan_name") or "Premium",
                    settings_doc=current_settings,
                )
                async with stats_lock:
                    stats["delivered"] += int(delivered)
            except Exception:  # noqa: BLE001
                async with stats_lock:
                    stats["failed"] += 1
                log.exception("Premium plan-backup sync failed for plan %s.", plan.get("code", "?"))

    batch: list[asyncio.Task] = []
    async for membership in memberships.iter_active_memberships_for_product(product["_id"]):
        if membership.get("plan_id") != plan.get("_id"):
            continue
        stats["eligible"] += 1
        batch.append(asyncio.create_task(_sync_one(membership)))
        if len(batch) >= 50:
            await asyncio.gather(*batch)
            batch.clear()
    if batch:
        await asyncio.gather(*batch)
    return stats


async def sync_all_current_product_channels(client: Client) -> dict[str, int]:
    """Reconcile all product main channels and all enabled PLAN backups."""
    products_col = get_collection("products")
    plans_col = get_collection("plans")

    totals = {
        "products": 0,
        "plans": 0,
        "eligible": 0,
        "missing": 0,
        "delivered": 0,
        "failed": 0,
    }

    product_cache: dict[Any, dict[str, Any]] = {}

    cursor = products_col.find(
        {"deleted": False, "access_channel.channel_id": {"$exists": True}}
    ).sort("_id", 1)
    async for product in cursor:
        product_cache[product["_id"]] = product
        totals["products"] += 1
        stats = await sync_product_channel_access(client, product=product)
        for key in ("eligible", "missing", "delivered", "failed"):
            totals[key] += stats[key]

    plan_cursor = plans_col.find(
        {
            "deleted": False,
            "enabled": True,
            "backup_enabled": True,
            "backup_channel.channel_id": {"$exists": True},
        }
    ).sort("_id", 1)
    async for plan in plan_cursor:
        product = product_cache.get(plan["product_id"])
        if product is None:
            product = await products_col.find_one({"_id": plan["product_id"], "deleted": False})
            if product is None:
                continue
            product_cache[product["_id"]] = product
        totals["plans"] += 1
        stats = await sync_plan_backup_channel_access(client, product=product, plan=plan)
        for key in ("eligible", "missing", "delivered", "failed"):
            totals[key] += stats[key]

    return totals
