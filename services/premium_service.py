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
(and the manual pay_check_callback) decide whether to delete the QR message
(when channel access was delivered -- the Premium Access message is the single
confirmation) or edit it with an activation card (no channel, or delivery
failed). This prevents any duplicate-message problem.

Fulfillment result
------------------
:class:`FulfillmentResult` is a lightweight dataclass callers use to decide
the UI path: see its docstring for details.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from bson import ObjectId

from database import memberships, orders
from utils import mask_order_id

log = logging.getLogger("miko")


# ---------------------------------------------------------------------------
# Fulfillment result
# ---------------------------------------------------------------------------

@dataclass
class FulfillmentResult:
    """Structured result from :func:`fulfill_paid_order`.

    Callers use this to decide the post-payment UI:

    * ``success=False`` → membership could not be activated; the order is
      still at ``status=paid, fulfilled=False`` and will be retried
      automatically. Never show a success UI.
    * ``success=True, has_channel=True, channel_delivered=True`` → the
      Premium Access message was just sent to the buyer -- that message is the
      single confirmation. **Delete the QR message** (best-effort) so the
      buyer does not see both.
    * ``success=True`` and anything else (no channel, or channel delivery
      failed/was a no-op) → **edit the QR message** in place with a thank-you
      activation card. If ``has_channel=True, channel_delivered=False`` the
      channel sweep will retry delivery; premium is already active.
    """

    success: bool
    """Membership activated (idempotent) and order marked fulfilled."""

    has_channel: bool = field(default=False)
    """The product had a configured access channel at fulfillment time."""

    channel_delivered: bool = field(default=False)
    """``deliver_product_channel_access`` sent a new delivery message in this
    specific call.  False for no-ops, failures, or when there is no channel."""


# ---------------------------------------------------------------------------
# Order snapshot helpers
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Core fulfillment
# ---------------------------------------------------------------------------

async def fulfill_paid_order(client: Any, order: dict[str, Any]) -> FulfillmentResult:
    """Activate/extend membership for a single paid, unfulfilled order.

    Uses the order's own snapshot fields -- never reloads from catalog.
    Idempotent at the order level via the ``fulfilled`` flag and the
    ``applied_order_ids`` membership guard.

    Returns a :class:`FulfillmentResult`. Never raises for expected error
    conditions -- logs and returns a failure result, so a single bad order
    never blocks the monitor loop.

    The ``client`` parameter is used only for channel access delivery (sending
    the Premium Access message). Notification of activation is the caller's
    responsibility; this function does NOT edit the QR message itself.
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
        return FulfillmentResult(success=False)

    await orders.mark_fulfilled(order_object_id)

    # Attempt channel access delivery.  Failures are caught here so that
    # premium activation is never rolled back due to a delivery problem.
    has_channel = False
    channel_delivered = False
    try:
        has_channel, channel_delivered = await _try_deliver_channel_access(client, order)
    except Exception:  # noqa: BLE001
        log.exception(
            "Channel access delivery setup failed for order %s; premium remains active.",
            mask_order_id(order.get("order_id")),
        )

    return FulfillmentResult(
        success=True,
        has_channel=has_channel,
        channel_delivered=channel_delivered,
    )


async def _try_deliver_channel_access(client: Any, order: dict[str, Any]) -> tuple[bool, bool]:
    """Deliver every currently configured premium channel for the product.

    A product can have a main ``access_channel`` and an optional
    ``backup_channel``.  New paid users receive both entitlements immediately.
    The channel service merges the two final buttons into one access card once
    both links are ready; if one delivery fails, the working channel remains
    available and the background sweep retries the other independently.
    """
    from bson import ObjectId as _ObjectId

    from database import catalog as _catalog
    from database import memberships as _memberships
    from database import settings as _settings_db
    from services.channel_service import deliver_product_channel_access

    product_id = order.get("product_id")
    if not product_id:
        return False, False

    product_doc = await _catalog.get_product_by_id(_ObjectId(str(product_id)))
    if product_doc is None:
        return False, False

    channel_specs: list[tuple[str, dict[str, Any]]] = []
    main_channel = product_doc.get("access_channel") or {}
    backup_channel = product_doc.get("backup_channel") or {}

    if main_channel.get("channel_id"):
        channel_specs.append(("main", main_channel))

    if backup_channel.get("channel_id"):
        # Defensive duplicate guard for old/manual DB edits. Settings prevents
        # this at save time, but fulfillment must never send the same channel
        # twice if Mongo was edited outside the bot.
        main_id = main_channel.get("channel_id")
        if not main_id or int(main_id) != int(backup_channel["channel_id"]):
            channel_specs.append(("backup", backup_channel))

    if not channel_specs:
        return False, False

    user_id = order.get("user_id")
    if not user_id:
        return True, False

    membership = await _memberships.get_membership(user_id, product_doc["_id"])
    if membership is None:
        return True, False

    settings_doc = await _settings_db.get_settings()
    product_name: str = order.get("product_name") or product_doc.get("name", "")
    plan_name: str = order.get("plan_name") or ""

    delivered_any = False
    for channel_role, channel_data in channel_specs:
        try:
            delivered = await deliver_product_channel_access(
                client,
                membership=membership,
                product_name=product_name,
                plan_name=plan_name,
                channel_data=channel_data,
                settings_doc=settings_doc,
                order_id=order.get("order_id"),
                channel_role=channel_role,
            )
            delivered_any = delivered_any or bool(delivered)
        except Exception:  # noqa: BLE001
            log.exception(
                "%s channel delivery raised for order %s; premium remains active.",
                channel_role,
                mask_order_id(order.get("order_id")),
            )

    return True, delivered_any

