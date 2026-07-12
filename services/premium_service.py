"""Premium membership fulfillment -- turns a paid order into an active
membership, exactly once per order.

Used by both the live payment monitor (right after a payment is detected)
and startup crash-recovery (for orders that were marked "paid" but never
got to "fulfilled" because the process died in between).
"""

import logging
from typing import Any, Optional

from bson import ObjectId
from pyrogram import Client
from pyrogram.errors import RPCError

from database import catalog, memberships, orders
from utils import safe_text

log = logging.getLogger("miko")


async def fulfill_paid_order(client: Optional[Client], order: dict[str, Any]) -> bool:
    """Activate/extend membership for a single paid, unfulfilled order.

    Idempotent at the order level: the ``fulfilled`` flag is only set to
    True after membership activation succeeds, and every caller only looks
    up orders with ``fulfilled: False`` -- so a crash between "paid" and
    "fulfilled" is safely retried on next startup without double-extending
    membership for orders that already went all the way through.

    Returns True if membership was (re)confirmed active, False if the
    order's product/plan could no longer be resolved (logged, not raised,
    so a single bad order never blocks the monitor loop).
    """
    order_object_id: ObjectId = order["_id"]

    product = await catalog.get_product_by_id(order["product_id"])
    plan = await catalog.get_plan_by_id(order["plan_id"])
    if product is None or plan is None:
        log.error(
            "Cannot fulfill order %s: its product or plan no longer exists.",
            order.get("order_id"),
        )
        return False

    await memberships.activate_or_extend(
        user_id=order["user_id"],
        product=product,
        plan=plan,
        order_id=order["order_id"],
    )
    await orders.mark_fulfilled(order_object_id)

    if client is not None:
        await _notify_user(client, order, product, plan)

    return True


async def _notify_user(client: Client, order: dict[str, Any], product: dict[str, Any], plan: dict[str, Any]) -> None:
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
