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

Notification
------------
``fulfill_paid_order`` does NOT send a user notification. The payment monitor
edits the QR-code message (or sends one fallback DM) as the single success
notification. This prevents the double-message problem where the monitor
edits the QR *and* premium_service sends a separate DM.
"""

import logging
from typing import Any

from bson import ObjectId

from database import memberships, orders
from utils import mask_order_id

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


async def fulfill_paid_order(client: Any, order: dict[str, Any]) -> bool:
    """Activate/extend membership for a single paid, unfulfilled order.

    Uses the order's own snapshot fields -- never reloads from catalog.
    Idempotent at the order level via the ``fulfilled`` flag and the
    ``applied_order_ids`` membership guard.

    Returns True on success. Never raises for expected error conditions --
    returns False and logs, so a single bad order never blocks the monitor loop.

    The ``client`` parameter is accepted for API compatibility but is not
    used for notification: the payment monitor is responsible for sending
    the single success notification via ``_edit_or_send``.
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
        log.error(
            "Failed to activate membership for order %s: %s",
            mask_order_id(order.get("order_id")),
            error,
        )
        return False

    await orders.mark_fulfilled(order_object_id)

    # Attempt channel access delivery.  Any failure is caught here so that
    # premium activation is never rolled back due to a delivery problem.
    try:
        await _try_deliver_channel_access(client, order)
    except Exception:  # noqa: BLE001
        log.exception(
            "Channel access delivery failed for order %s; premium remains active.",
            mask_order_id(order.get("order_id")),
        )

    return True


async def _try_deliver_channel_access(client: Any, order: dict[str, Any]) -> None:
    """Fetch the product's current access_channel and deliver if configured.

    Uses ``deliver_product_channel_access`` (the central helper) which handles
    the pre-delivery unban, stale access-record reset for repeat purchases,
    fresh invite-link generation, and message delivery in one place.
    """
    from database import catalog as _catalog
    from database import settings as _settings_db
    from services.channel_service import deliver_product_channel_access

    product_id = order.get("product_id")
    if not product_id:
        return

    from bson import ObjectId
    product_doc = await _catalog.get_product_by_id(ObjectId(str(product_id)))
    if product_doc is None:
        return

    channel_data = product_doc.get("access_channel")
    if not channel_data:
        return

    # Need the live membership for its ObjectId.
    from database import memberships as _memberships
    user_id = order.get("user_id")
    if not user_id:
        return
    membership = await _memberships.get_membership(user_id, product_doc["_id"])
    if membership is None:
        return

    settings_doc = await _settings_db.get_settings()

    # product_name and plan_name come from the order's immutable snapshots.
    product_name: str = order.get("product_name") or product_doc.get("name", "")
    plan_name: str = order.get("plan_name") or ""

    # Use the central helper: handles unban-before-link and stale record reset
    # for repeat purchases, in addition to the standard delivery flow.
    await deliver_product_channel_access(
        client,
        membership=membership,
        product_name=product_name,
        plan_name=plan_name,
        channel_data=channel_data,
        settings_doc=settings_doc,
        order_id=order.get("order_id"),
    )
