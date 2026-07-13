"""Orders repository -- immutable checkout snapshots + status transitions.

An order snapshots the product/plan/amount at creation time, so later
catalog edits (renaming a plan, changing its price) never retroactively
change an in-flight or historical order.

Status values:
  pending        -- awaiting payment
  paid           -- provider confirmed paid; pending membership activation
  fulfilled      -- membership activated (terminal OK state)
  expired        -- payment window closed without payment (terminal)
  failed         -- provider confirmed permanent failure (terminal)
  review         -- needs staff attention (ambiguous provider state at expiry)
  order_mismatch -- provider returned a different order ID (terminal)
  amount_mismatch -- provider amount did not match the order amount (terminal)
"""

import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

import config
from database.db import get_collection

_ORDER_ID_ATTEMPTS = 5
_LOOKUP_CODE_ATTEMPTS = 5

# Minimum interval (seconds) between any two provider checks for the same order
# -- enforced for manual Check Payment presses.
MANUAL_CHECK_RATE_LIMIT_SECONDS = 15


def _orders():
    return get_collection("orders")


def _new_order_id(amount: int, user_id: int) -> str:
    timestamp = int(time.time())
    rand = secrets.token_hex(2).upper()
    return f"{config.ORDER_PREFIX}-{amount}-{user_id}-{timestamp}-{rand}"


def _new_lookup_code() -> str:
    """Short random token embedded in callback_data (never the raw ObjectId)."""
    return secrets.token_hex(4)


async def get_active_pending_order(
    user_id: int, product_id: ObjectId, plan_id: ObjectId
) -> Optional[dict[str, Any]]:
    """Reuse an existing non-expired pending order for the same user/product/plan
    instead of spawning duplicate QR codes for the same purchase intent."""
    now = datetime.now(timezone.utc)
    try:
        return await _orders().find_one(
            {
                "user_id": user_id,
                "product_id": product_id,
                "plan_id": plan_id,
                "status": "pending",
                "expires_at": {"$gt": now},
            }
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to check for an existing order.") from error


async def create_order(*, user_id: int, product: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """Create a new pending order.

    The amount always comes from the server-side plan document loaded fresh
    from the database, never from a callback payload -- callers must never
    pass a client-influenced amount here.
    """
    now = datetime.now(timezone.utc)
    amount = int(plan["price"])
    expires_at = now + timedelta(minutes=config.PAYMENT_ORDER_TTL_MINUTES)

    for _ in range(_ORDER_ID_ATTEMPTS):
        order_id = _new_order_id(amount, user_id)

        lookup_code = None
        for _ in range(_LOOKUP_CODE_ATTEMPTS):
            candidate = _new_lookup_code()
            existing = await _orders().find_one({"lookup_code": candidate}, {"_id": 1})
            if existing is None:
                lookup_code = candidate
                break
        if lookup_code is None:
            raise RuntimeError("Could not generate a unique lookup code.")

        document = {
            "lookup_code": lookup_code,
            "order_id": order_id,
            "user_id": user_id,
            "product_id": product["_id"],
            "product_code": product["code"],
            "product_name": product["name"],
            "plan_id": plan["_id"],
            "plan_code": plan["code"],
            "plan_name": plan["name"],
            "duration_days": plan["duration_days"],
            "is_lifetime": plan["is_lifetime"],
            "amount": amount,
            "currency": "INR",
            "status": "pending",
            "provider_status": None,
            # payment_reference is intentionally omitted (not set to None) --
            # the unique index on this field is sparse, which only excludes
            # documents where the field is entirely absent. Explicitly
            # setting it to null on every pending order would make every
            # such order collide on that same null value.
            "created_at": now,
            "updated_at": now,
            "expires_at": expires_at,
            "paid_at": None,
            "next_check_at": now + timedelta(seconds=15),
            "check_attempts": 0,
            # consecutive_errors tracks only transport/API errors (not valid
            # provider responses). Reset to 0 after any valid response
            # (including pending). Used for capped exponential backoff so that
            # many ordinary pending checks don't accumulate maximum backoff
            # from a single transient error.
            "consecutive_errors": 0,
            "last_checked_at": None,
            "last_error_type": None,
            "chat_id": None,
            "message_id": None,
            "fulfilled": False,
            "fulfilled_at": None,
        }
        try:
            result = await _orders().insert_one(document)
        except DuplicateKeyError:
            continue
        except PyMongoError as error:
            raise RuntimeError("Failed to create order.") from error

        document["_id"] = result.inserted_id
        return document

    raise RuntimeError("Could not generate a unique order ID after multiple attempts.")


async def get_order_by_lookup_code(lookup_code: str) -> Optional[dict[str, Any]]:
    try:
        return await _orders().find_one({"lookup_code": lookup_code})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch order.") from error


async def get_order_by_order_id(order_id: str) -> Optional[dict[str, Any]]:
    try:
        return await _orders().find_one({"order_id": order_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch order.") from error


async def set_qr_message(order_object_id: ObjectId, *, chat_id: int, message_id: int) -> None:
    try:
        await _orders().update_one(
            {"_id": order_object_id},
            {"$set": {"chat_id": chat_id, "message_id": message_id, "updated_at": datetime.now(timezone.utc)}},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to store payment message reference.") from error


async def list_due_pending_orders(limit: int = 50) -> list[dict[str, Any]]:
    """Pending, non-expired orders whose next scheduled check is due now."""
    now = datetime.now(timezone.utc)
    try:
        cursor = _orders().find(
            {"status": "pending", "next_check_at": {"$lte": now}, "expires_at": {"$gt": now}}
        ).limit(limit)
        return await cursor.to_list(length=limit)
    except PyMongoError as error:
        raise RuntimeError("Failed to list due orders.") from error


async def list_expired_pending_orders(limit: int = 100) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    try:
        cursor = _orders().find({"status": "pending", "expires_at": {"$lte": now}}).limit(limit)
        return await cursor.to_list(length=limit)
    except PyMongoError as error:
        raise RuntimeError("Failed to list expired orders.") from error


async def list_unfulfilled_paid_orders(limit: int = 50) -> list[dict[str, Any]]:
    """Paid orders whose membership activation has not been confirmed yet --
    used for crash-recovery reconciliation on startup."""
    try:
        cursor = _orders().find({"status": "paid", "fulfilled": False}).limit(limit)
        return await cursor.to_list(length=limit)
    except PyMongoError as error:
        raise RuntimeError("Failed to list unfulfilled paid orders.") from error


async def mark_expired(order_object_id: ObjectId) -> bool:
    """Atomically move a still-pending order to expired. Returns False if it
    was already claimed (paid) by a concurrent check -- callers must treat
    that as 'do nothing further', not as an error."""
    try:
        result = await _orders().update_one(
            {"_id": order_object_id, "status": "pending"},
            {"$set": {"status": "expired", "updated_at": datetime.now(timezone.utc)}},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to mark order expired.") from error
    return result.modified_count > 0


async def mark_as_review(order_object_id: ObjectId, *, reason: str) -> bool:
    """Move a pending order to 'review' when the provider is temporarily
    unavailable at expiry -- neither confirmed paid nor confirmed unpaid."""
    try:
        result = await _orders().update_one(
            {"_id": order_object_id, "status": "pending"},
            {"$set": {
                "status": "review",
                "last_error_type": reason,
                "updated_at": datetime.now(timezone.utc),
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to mark order for review.") from error
    return result.modified_count > 0


async def mark_as_failed(order_object_id: ObjectId, *, provider_status: Optional[str] = None) -> bool:
    """Mark an order as permanently failed (provider confirmed failure).
    Stop all further polling."""
    try:
        result = await _orders().update_one(
            {"_id": order_object_id, "status": "pending"},
            {"$set": {
                "status": "failed",
                "provider_status": provider_status,
                "updated_at": datetime.now(timezone.utc),
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to mark order failed.") from error
    return result.modified_count > 0


async def mark_as_order_mismatch(order_object_id: ObjectId) -> bool:
    """Mark an order where the provider returned a different order ID.
    Stop polling -- this order requires staff review."""
    try:
        result = await _orders().update_one(
            {"_id": order_object_id, "status": "pending"},
            {"$set": {
                "status": "order_mismatch",
                "last_error_type": "order_id_mismatch",
                "updated_at": datetime.now(timezone.utc),
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to mark order mismatch.") from error
    return result.modified_count > 0


async def mark_as_amount_mismatch(order_object_id: ObjectId) -> bool:
    """Mark an order where the provider amount did not match. Stop polling."""
    try:
        result = await _orders().update_one(
            {"_id": order_object_id, "status": "pending"},
            {"$set": {
                "status": "amount_mismatch",
                "last_error_type": "amount_mismatch",
                "updated_at": datetime.now(timezone.utc),
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to mark order amount mismatch.") from error
    return result.modified_count > 0


async def schedule_next_check(
    order_object_id: ObjectId,
    *,
    next_check_at: datetime,
    provider_status: Optional[str] = None,
    last_error_type: Optional[str] = None,
    reset_consecutive_errors: bool = False,
    increment_consecutive_errors: bool = False,
) -> None:
    """Reschedule an order for its next provider check.

    ``reset_consecutive_errors`` -- set True after any valid provider response
        (including pending) to reset the backoff counter to 0.
    ``increment_consecutive_errors`` -- set True after a transport/API error
        (not a valid provider response) to advance the backoff counter.

    Only one of reset/increment should be True at a time.
    """
    now = datetime.now(timezone.utc)
    update: dict[str, Any] = {
        "next_check_at": next_check_at,
        "last_checked_at": now,
        "updated_at": now,
        "provider_status": provider_status,
        "last_error_type": last_error_type,
    }
    inc: dict[str, Any] = {"check_attempts": 1}

    if reset_consecutive_errors:
        update["consecutive_errors"] = 0
    elif increment_consecutive_errors:
        inc["consecutive_errors"] = 1

    try:
        await _orders().update_one(
            {"_id": order_object_id, "status": "pending"},
            {"$set": update, "$inc": inc},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to schedule next payment check.") from error


async def claim_as_paid(
    order_object_id: ObjectId,
    *,
    payment_reference: Optional[str],
    provider_status: Optional[str],
) -> Optional[dict[str, Any]]:
    """Atomically transition a pending order to paid.

    Returns the updated document, or ``None`` if it was no longer pending
    (already paid/expired by a concurrent check) -- callers must treat
    ``None`` as 'someone else already handled this order', never retry
    fulfillment in that case.
    """
    now = datetime.now(timezone.utc)
    fields: dict[str, Any] = {
        "status": "paid",
        "paid_at": now,
        "updated_at": now,
        "provider_status": provider_status,
    }
    # payment_reference has a sparse unique index -- only set the field when
    # there is an actual value. Explicitly writing null on every claim (some
    # providers/paths may not return a reference) would make unrelated
    # orders collide on that same null value under the sparse unique index.
    if payment_reference:
        fields["payment_reference"] = payment_reference

    try:
        return await _orders().find_one_and_update(
            {"_id": order_object_id, "status": "pending"},
            {"$set": fields},
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to claim order as paid.") from error


async def mark_fulfilled(order_object_id: ObjectId) -> None:
    try:
        await _orders().update_one(
            {"_id": order_object_id},
            {"$set": {"fulfilled": True, "fulfilled_at": datetime.now(timezone.utc)}},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to mark order fulfilled.") from error


async def is_payment_reference_used(payment_reference: Optional[str], *, exclude_order_id: ObjectId) -> bool:
    """True when another order already claimed this payment reference.

    Used to reject reuse of the same UTR/transaction ID across two orders.
    """
    if not payment_reference:
        return False
    try:
        existing = await _orders().find_one(
            {"payment_reference": payment_reference, "_id": {"$ne": exclude_order_id}}, {"_id": 1}
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to check payment reference uniqueness.") from error
    return existing is not None


async def try_acquire_check_lease(order_object_id: ObjectId) -> bool:
    """Atomically try to acquire a short-lived check lease for an order.

    Returns True if the lease was acquired (caller should proceed with the
    provider check).  Returns False if the order was recently checked and
    the rate limit window has not elapsed.

    This prevents a manual button press and the background monitor from
    running two provider checks on the same order concurrently.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=MANUAL_CHECK_RATE_LIMIT_SECONDS)
    try:
        result = await _orders().update_one(
            {
                "_id": order_object_id,
                "status": "pending",
                "$or": [
                    {"last_checked_at": None},
                    {"last_checked_at": {"$lte": cutoff}},
                ],
            },
            {"$set": {"last_checked_at": now, "updated_at": now}},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to acquire check lease.") from error
    return result.modified_count > 0
