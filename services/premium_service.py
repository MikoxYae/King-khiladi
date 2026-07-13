"""Premium membership fulfillment -- turns a paid order into an active
membership, exactly once per order.

Used by both the live payment monitor (right after a payment is detected)
and startup crash-recovery (for orders that were marked "paid" but never
got to "fulfilled" because the process died in between).

Snapshot fields
---------------
``fulfill_paid_order`` deliberately reads plan/product data from the order's
own immutable snapshot fields (``plan_name``, ``duration_days``,
``is_lifetime``, ``product_name``, ``product_code``, etc.) rather than
reloading from the catalog. This guarantees that:
  - Renaming/deleting a plan after payment does not break membership activation.
  - Historical records match what the buyer actually paid for.

Idempotency
-----------
Primary guard: ``order.fulfilled`` flag checked by callers (only orders with
``fulfilled=False`` are ever passed here).
Secondary guard: ``memberships.activate_or_extend`` checks
``applied_order_ids`` and returns early if this ``order_id`` was already
applied -- safe to replay on crash recovery without double-extension.
"""

import logging
from typing import Any, Optional

from bson import ObjectId
from pyrogram import Client
from pyrogram.errors import RPCError

from database import memberships, orders
from utils import safe_text

log = logging.getLogger("miko")


def _plan_from_order_snapshot(order: dict[str, Any]) -> dict[str, Any]:
    """Build a minimal plan dict from the order's own immutable snapshot fields.

    This is the canonical source for fulfillment -- never the live catalog.
    """
    return {
        "_id": order["plan_id"],
        "code": order["plan_code"],
        "name": order["plan_name"],
        "duration_days": order["duration_days"],
        "is_lifetime": order["is_lifetime"],
        "price": order["amount"],
    }


def _product_from_order_snapshot(order: dict[str, Any]) -> dict[str, Any]:
    """Build a minimal product dict from the order's own immutable snapshot fields."""
    return {
        "_id": order["product_id"],
        "code": order["product_code"],
        "name": order["product_name"],
    }


async def fulfill_paid_order(client: Optional[Client], order: dict[str, Any]) -> bool:
    """Activate/extend membership for a single paid, unfulfilled order.

    Uses the order's own snapshot fields -- never reloads from catalog.
    Idempotent at the order level via the ``fulfilled`` flag and the
    ``applied_order_ids`` membership guard.

    Returns True on success. Never raises for expected error conditions --
    returns False and logs, so a single bad order never blocks the monitor loop.
    """
    order_object_id: ObjectId = order["_id"]

    product = _product_from_order_snapshot(order)
    plan = _plan_from_order_snapshot(order)

    try:
        await memberships.activate_or_extend(
            user_id=order["user_id"],
            product=product,
            plan=plan,
            order_id=order["order_id"],
        )
    except RuntimeError as error:
        log.error("Failed to activate membership for order %s: %s", order.get("order_id"), error)
        return False

    await orders.mark_fulfilled(order_object_id)

    if client is not None:
        await _notify_user(client, order, product, plan)

    return True


async def _notify_user(
    client: Client, order: dict[str, Any], product: dict[str, Any], plan: dict[str, Any]
) -> None:
    """Best-effort DM to the buyer confirming activation. Never raises --
    a failed notification must not affect fulfillment, which already
    happened by the time this runs."""
    duration_line = (
        "<b>ᴅᴜʀᴀᴛɪᴏɴ: ʟɪғᴇᴛɪᴍᴇ</b>"
        if plan["is_lifetime"]
        else f"<b>ᴅᴜʀᴀᴛɪᴏɴ: {plan['duration_days']} ᴅᴀʏs</b>"
    )
    text = (
        "<b>ᴘᴀʏᴍᴇɴᴛ ᴠᴇʀɪғɪᴇᴅ</b>\n\n"
        f"<b>ᴏʀᴅᴇʀ ɪᴅ: {safe_text(order['order_id'])}</b>\n"
        f"<b>ᴘʀᴏᴅᴜᴄᴛ: {safe_text(product['name'])}</b>\n"
        f"<b>ᴘʟᴀɴ: {safe_text(plan['name'])}</b>\n"
        f"{duration_line}\n\n"
        "<b>ʏᴏᴜʀ ᴘʀᴇᴍɪᴜᴍ ʜᴀs ʙᴇᴇɴ ᴀᴄᴛɪᴠᴀᴛᴇᴅ.</b>"
    )
    try:
        await client.send_message(order["user_id"], text)
    except RPCError as error:
        log.warning("Could not notify user %s of activation (%s).", order["user_id"], type(error).__name__)
    except (ValueError, TypeError, OSError) as error:
        log.warning("Could not notify user %s of activation (%s).", order["user_id"], type(error).__name__)
