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

Provider failure tracking (pending orders only)
-----------------------------------------------
  provider_failure_streak    -- consecutive txn_failure responses from provider
  first_provider_failure_at  -- when the first txn_failure was recorded
  last_provider_failure_at   -- when the most recent txn_failure was recorded

A single txn_failure does not mark the order as failed; the streak is
incremented and the order stays pending, retrying until expiry. At expiry,
any order with a non-zero streak (or a fresh failure) moves to "review"
rather than "expired" so staff can investigate.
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
    """Generate the same payment reference format used by the working
    Shortner-Limit bot so VC Gateway sees the exact value that is also sent
    in the UPI ``tn``/``tr`` fields.
    """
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


async def create_order(*, user_id: int, product: dict[str, Any], plan: dict[str, Any], payment_mode: str = "automatic") -> dict[str, Any]:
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
            # Per-plan backup entitlement is snapshotted at checkout so a
            # later catalog edit cannot retroactively change what this order
            # purchased.  The live product main channel is still resolved at
            # fulfillment time so main-channel replacement remains useful.
            "backup_enabled": bool(
                plan.get("backup_enabled")
                and (plan.get("backup_channel") or {}).get("channel_id")
            ),
            "backup_channel": dict(plan.get("backup_channel") or {}) or None,
            "amount": amount,
            "currency": "INR",
            "status": "pending",
            "payment_mode": payment_mode,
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
            # IMPORTANT: do not query VC Gateway before the buyer has paid.
            # VC Gateway's dashboard records a lookup as a FAILED ₹0 transaction
            # when an order is checked before the UPI credit exists.  That can
            # poison the provider-side order record and make a later real payment
            # look permanently failed.  New orders therefore stay "unarmed" for
            # background verification.  The first automatic provider check is
            # the final check at QR expiry; pressing Check Payment after paying
            # arms normal 15-second background retries immediately.
            "verification_started": False,
            "next_check_at": expires_at,
            "check_attempts": 0,
            # consecutive_errors tracks only transport/API errors (not valid
            # provider responses). Reset to 0 after any valid response
            # (including pending). Used for capped exponential backoff so that
            # many ordinary pending checks don't accumulate maximum backoff
            # from a single transient error.
            "consecutive_errors": 0,
            "last_checked_at": None,
            "last_error_type": None,
            # Provider failure streak: counts consecutive txn_failure responses.
            # Incremented by record_provider_failure; reset to 0 on any
            # non-failure provider response. A non-zero streak at expiry moves
            # the order to "review" instead of "expired".
            "provider_failure_streak": 0,
            "first_provider_failure_at": None,
            "last_provider_failure_at": None,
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


async def arm_verification_after_payment(
    order_object_id: ObjectId,
    *,
    next_check_at: datetime,
) -> bool:
    """Arm provider verification after the buyer says payment is complete.

    This intentionally does *not* contact VC Gateway.  It only persists a
    not-before timestamp so the background monitor performs the first lookup
    after a short settlement/indexing buffer.  Repeated button taps cannot
    pull that timestamp earlier.
    """
    now = datetime.now(timezone.utc)
    try:
        result = await _orders().update_one(
            {
                "_id": order_object_id,
                "status": "pending",
                "verification_started": {"$ne": True},
            },
            {
                "$set": {
                    "verification_started": True,
                    "buyer_confirmed_paid_at": now,
                    "next_check_at": next_check_at,
                    "last_checked_at": None,
                    "updated_at": now,
                }
            },
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to arm payment verification.") from error
    return result.modified_count > 0


async def list_due_pending_orders(limit: int = 50) -> list[dict[str, Any]]:
    """Armed pending orders whose next provider check is due now.

    A freshly-created order is deliberately *not* armed.  VC Gateway must not
    be queried before the buyer pays; the order becomes armed only after the
    buyer presses Check Payment (``try_acquire_check_lease``), after which the
    monitor can retry automatically.  Orders that are never manually checked
    still receive one automatic provider check at QR expiry.
    """
    now = datetime.now(timezone.utc)
    try:
        cursor = _orders().find(
            {
                "status": "pending",
                "verification_started": True,
                "next_check_at": {"$lte": now},
                "expires_at": {"$gt": now},
            }
        ).limit(limit)
        return await cursor.to_list(length=limit)
    except PyMongoError as error:
        raise RuntimeError("Failed to list due orders.") from error


async def list_due_review_orders(limit: int = 50) -> list[dict[str, Any]]:
    """Review orders whose next scheduled check is due now.

    These are orders that were unresolved at expiry (provider unavailable or
    txn_failure streak) and need a fresh provider check. Background rechecking
    continues within the review grace period.

    ``next_check_at`` is explicitly excluded when ``None`` (rather than
    relying on ``$lte`` alone) so that a review order whose polling was
    stopped via ``clear_review_polling`` (grace deadline passed) is never
    re-selected here -- ``None`` must never accidentally compare as "due".
    """
    now = datetime.now(timezone.utc)
    try:
        cursor = _orders().find(
            {"status": "review", "next_check_at": {"$ne": None, "$lte": now}}
        ).limit(limit)
        return await cursor.to_list(length=limit)
    except PyMongoError as error:
        raise RuntimeError("Failed to list due review orders.") from error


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


async def record_provider_failure(
    order_object_id: ObjectId,
    *,
    provider_status: Optional[str] = None,
    next_check_at: datetime,
) -> None:
    """Record a provider-confirmed failure without marking the order as failed.

    Increments ``provider_failure_streak`` and updates the failure timestamps.
    The order remains ``pending`` so polling continues until expiry, at which
    point the streak is used to decide whether to expire or move to review.

    This must only be called for ``pending`` orders.
    """
    now = datetime.now(timezone.utc)
    try:
        # Step 1: set first_provider_failure_at only if it hasn't been set yet.
        await _orders().update_one(
            {"_id": order_object_id, "status": "pending", "first_provider_failure_at": None},
            {"$set": {"first_provider_failure_at": now}},
        )
        # Step 2: update the streak and other failure fields unconditionally.
        await _orders().update_one(
            {"_id": order_object_id, "status": "pending"},
            {
                "$set": {
                    "provider_status": provider_status,
                    "last_provider_failure_at": now,
                    "last_checked_at": now,
                    "next_check_at": next_check_at,
                    "updated_at": now,
                },
                "$inc": {
                    "provider_failure_streak": 1,
                    "check_attempts": 1,
                },
            },
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to record provider failure.") from error


async def schedule_review_recheck(
    order_object_id: ObjectId,
    *,
    next_check_at: datetime,
) -> None:
    """Update the next check time for a review order.

    Called by the background monitor after a non-paid provider response
    so the order is retried at the configured review retry interval.
    """
    now = datetime.now(timezone.utc)
    try:
        await _orders().update_one(
            {"_id": order_object_id, "status": "review"},
            {"$set": {
                "next_check_at": next_check_at,
                "last_checked_at": now,
                "updated_at": now,
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to schedule review recheck.") from error


async def requeue_recent_expired_orders(*, max_age_hours: int, limit: int = 20) -> int:
    """Requeue recently expired orders once for delayed VC Gateway recovery.

    Older President2 builds stopped checking an order immediately after its
    short QR timer elapsed. VC Gateway can report a successful payment a little
    later, so a real payment could be left as ``expired`` forever.  On startup/
    monitor ticks we move each *recent* expired order to ``review`` exactly once
    and let the normal authenticated gateway verification decide whether it was
    actually paid.  No order is marked paid by this function.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max(1, int(max_age_hours)))
    try:
        docs = await (
            _orders()
            .find(
                {
                    "status": "expired",
                    "created_at": {"$gte": cutoff},
                    "auto_recovery_attempted": {"$ne": True},
                },
                {"_id": 1},
            )
            .sort("created_at", -1)
            .limit(max(1, int(limit)))
            .to_list(length=max(1, int(limit)))
        )
        ids = [doc["_id"] for doc in docs]
        if not ids:
            return 0
        result = await _orders().update_many(
            {"_id": {"$in": ids}, "status": "expired"},
            {
                "$set": {
                    "status": "review",
                    "last_error_type": "auto_recovery_after_expiry",
                    "next_check_at": now,
                    "last_checked_at": None,
                    "updated_at": now,
                    "review_started_at": now,
                    "review_deadline_at": now + timedelta(minutes=config.PAYMENT_REVIEW_GRACE_MINUTES),
                    "auto_recovery_attempted": True,
                }
            },
        )
        return int(result.modified_count)
    except PyMongoError as error:
        raise RuntimeError("Failed to requeue recent expired payment orders.") from error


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


async def mark_as_review(
    order_object_id: ObjectId,
    *,
    reason: str,
    next_check_at: Optional[datetime] = None,
) -> bool:
    """Move a pending order to 'review' when the provider result is unresolved.

    Used at expiry when the provider is temporarily unavailable, or when the
    provider returned a failure status -- staff must verify and activate or
    refund manually. The order is scheduled for background rechecking at
    ``next_check_at`` (defaults to now so the first recheck runs immediately).

    ``review_started_at``/``review_deadline_at`` are set exactly once here,
    on the sole "pending -> review" transition, and are immutable afterwards:
    no other function (``schedule_review_recheck`` included) may ever touch
    them. This guarantees the review grace window never slides forward on
    repeated rechecks -- see ``services.payment_monitor._check_one_review_order``.
    """
    now = datetime.now(timezone.utc)
    fields: dict[str, Any] = {
        "status": "review",
        "last_error_type": reason,
        "updated_at": now,
        "next_check_at": next_check_at if next_check_at is not None else now,
        "review_started_at": now,
        "review_deadline_at": now + timedelta(minutes=config.PAYMENT_REVIEW_GRACE_MINUTES),
    }
    try:
        result = await _orders().update_one(
            {"_id": order_object_id, "status": "pending"},
            {"$set": fields},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to mark order for review.") from error
    return result.modified_count > 0


async def clear_review_polling(order_object_id: ObjectId) -> bool:
    """Stop all polling for a review order whose immutable ``review_deadline_at``
    has passed.

    Clears ``next_check_at`` (so ``list_due_review_orders`` never re-selects
    the order -- excludes ``None`` explicitly) and releases the rate-limit
    check lease (``last_checked_at``) so a future owner-initiated recovery via
    ``move_failed_to_review_for_recheck`` is never blocked by a stale lease.
    Status and every other field are left untouched -- the order remains
    recorded as ``review`` for manual/staff resolution.
    """
    try:
        result = await _orders().update_one(
            {"_id": order_object_id, "status": "review"},
            {"$set": {
                "next_check_at": None,
                "last_checked_at": None,
                "updated_at": datetime.now(timezone.utc),
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to clear review polling.") from error
    return result.modified_count > 0


async def move_failed_to_review_for_recheck(
    order_object_id: ObjectId,
    *,
    reason: str = "owner_recovery",
) -> bool:
    """Owner-only recovery: move a failed order back to review for a fresh check.

    Only eligible when ``status == "failed"`` and ``provider_status == "txn_failure"``.
    The order is immediately queued for background rechecking (``next_check_at = now``).
    The caller must verify eligibility and owner identity before calling this.

    Grants a fresh ``review_started_at``/``review_deadline_at`` window (this is
    a new review period, not a continuation of a prior expired one) so the
    owner's recovery action is never immediately re-expired by a stale deadline.
    """
    now = datetime.now(timezone.utc)
    try:
        result = await _orders().update_one(
            {
                "_id": order_object_id,
                "$or": [
                    {"status": "expired"},
                    {"status": "failed", "provider_status": "txn_failure"},
                ],
            },
            {"$set": {
                "status": "review",
                "last_error_type": reason,
                "next_check_at": now,
                "updated_at": now,
                "review_started_at": now,
                "review_deadline_at": now + timedelta(minutes=config.PAYMENT_REVIEW_GRACE_MINUTES),
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to move order to review for recheck.") from error
    return result.modified_count > 0


async def mark_as_failed(order_object_id: ObjectId, *, provider_status: Optional[str] = None) -> bool:
    """Mark an order as permanently failed (provider confirmed failure).
    Stop all further polling.

    Only transitions from ``pending`` -- never from ``review`` or other states,
    as those are handled separately.
    """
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
            {"_id": order_object_id, "status": {"$in": ["pending", "review", "expired"]}},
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
            {"_id": order_object_id, "status": {"$in": ["pending", "review", "expired"]}},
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
    """Atomically transition a pending or review order to paid.

    Returns the updated document, or ``None`` if it was no longer in an
    active state (already paid/expired/failed by a concurrent check) --
    callers must treat ``None`` as 'someone else already handled this order',
    never retry fulfillment in that case.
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
            {"_id": order_object_id, "status": {"$in": ["pending", "review", "expired"]}},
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

    Works for ``pending``, ``review`` and recoverable ``expired`` orders.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=MANUAL_CHECK_RATE_LIMIT_SECONDS)
    try:
        result = await _orders().update_one(
            {
                "_id": order_object_id,
                "status": {"$in": ["pending", "review", "expired"]},
                "$or": [
                    {"last_checked_at": None},
                    {"last_checked_at": {"$lte": cutoff}},
                ],
            },
            {"$set": {
                "last_checked_at": now,
                "verification_started": True,
                "updated_at": now,
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to acquire check lease.") from error
    return result.modified_count > 0


# ---------------------------------------------------------------------------
# Admin order reporting queries (PART 1 — /id, /amount, /ord)
# ---------------------------------------------------------------------------

def _order_date_range_query(start_dt: datetime, end_dt: datetime) -> dict[str, Any]:
    """Build a MongoDB $match filter for *paid* orders whose ``paid_at`` falls
    within the given UTC half-open range ``[start_dt, end_dt)``.

    Reports must reflect revenue that actually landed on a given local day,
    not merely orders that were *created* that day (a QR can be created one
    day and paid the next) -- so this filters and ranges on ``paid_at``, and
    restricts to ``status == "paid"`` so pending/expired/failed/review/
    mismatched orders never inflate order counts or totals. ``end_dt`` is the
    start of the day *after* the report's last day (exclusive), so callers
    must pass a half-open boundary rather than an inclusive 23:59:59 cutoff --
    that avoids both a doubled last second and any DST-related ambiguity.
    """
    return {
        "status": "paid",
        "paid_at": {"$gte": start_dt, "$lt": end_dt},
    }


# Deterministic newest-first order: paid_at DESC, then _id DESC as a
# tiebreaker for orders with an identical paid_at (multiple orders claimed
# within the same second) so pagination never skips or repeats a row.
_REPORT_SORT = [("paid_at", -1), ("_id", -1)]


async def list_orders_in_range(
    start_dt: datetime,
    end_dt: datetime,
    *,
    skip: int = 0,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Return paid orders whose paid_at falls within [start_dt, end_dt),
    ordered newest-first (paid_at, then _id as a tiebreaker). Used for the
    paginated /id report."""
    try:
        cursor = (
            _orders()
            .find(_order_date_range_query(start_dt, end_dt))
            .sort(_REPORT_SORT)
            .skip(skip)
            .limit(limit)
        )
        return await cursor.to_list(length=limit)
    except PyMongoError as error:
        raise RuntimeError("Failed to list orders for report.") from error


async def count_orders_in_range(start_dt: datetime, end_dt: datetime) -> int:
    """Count all paid orders whose paid_at falls within the given UTC range."""
    try:
        return await _orders().count_documents(_order_date_range_query(start_dt, end_dt))
    except PyMongoError as error:
        raise RuntimeError("Failed to count orders for report.") from error


async def total_amount_in_range(start_dt: datetime, end_dt: datetime) -> int:
    """Sum the ``amount`` field for paid orders in the range.

    Uses integer arithmetic only — amounts are stored as plain integers (₹).
    Returns 0 when there are no paid orders. Deliberately filters on
    ``status == "paid"`` (not ``fulfilled``) so this always agrees with
    ``count_orders_in_range``/``list_orders_in_range`` for the same range --
    a payment that was verified but whose channel/membership fulfillment step
    is still pending or retrying must still count as revenue.
    """
    try:
        pipeline = [
            {"$match": _order_date_range_query(start_dt, end_dt)},
            {"$group": {"_id": None, "total": {"$sum": "$amount"}}},
        ]
        result = await _orders().aggregate(pipeline).to_list(length=1)
    except PyMongoError as error:
        raise RuntimeError("Failed to sum order amounts.") from error
    return int(result[0]["total"]) if result else 0


async def amount_breakdown_in_range(
    start_dt: datetime, end_dt: datetime
) -> list[dict[str, Any]]:
    """Product/plan/duration/price breakdown for paid orders in the range.

    Groups by stable stored values (product_id, plan_id, duration_days, amount)
    so old and new pricing versions -- or two products/plans that happen to
    share a display name -- are never merged. ``product_id``/``plan_id`` are
    included in the returned rows so the presentation layer can group by ID
    rather than by display name.

    Returns a list of dicts, each with keys:
        product_id, product_name, plan_id, plan_name, duration_days, amount,
        count, subtotal
    Sorted by product_name ASC, plan_name ASC, amount ASC.
    """
    try:
        pipeline = [
            {"$match": _order_date_range_query(start_dt, end_dt)},
            {
                "$group": {
                    "_id": {
                        "product_id": "$product_id",
                        "product_name": "$product_name",
                        "plan_id": "$plan_id",
                        "plan_name": "$plan_name",
                        "duration_days": "$duration_days",
                        "amount": "$amount",
                    },
                    "count": {"$sum": 1},
                    "subtotal": {"$sum": "$amount"},
                }
            },
            {
                "$sort": {
                    "_id.product_name": 1,
                    "_id.plan_name": 1,
                    "_id.amount": 1,
                }
            },
        ]
        rows = await _orders().aggregate(pipeline).to_list(length=5000)
    except PyMongoError as error:
        raise RuntimeError("Failed to aggregate amount breakdown.") from error

    return [
        {
            "product_id": r["_id"]["product_id"],
            "product_name": r["_id"]["product_name"],
            "plan_id": r["_id"]["plan_id"],
            "plan_name": r["_id"]["plan_name"],
            "duration_days": r["_id"]["duration_days"],
            "amount": r["_id"]["amount"],
            "count": r["count"],
            "subtotal": r["subtotal"],
        }
        for r in rows
    ]


# Batch size used when streaming a large /ord export via a server-side
# cursor, instead of materializing an unbounded list in memory.
_ORDER_ID_EXPORT_BATCH_SIZE = 2000


async def list_order_ids_in_range(
    start_dt: datetime, end_dt: datetime
) -> list[str]:
    """Return all paid order_id strings in [start_dt, end_dt), newest-first.

    Used for /ord export. Streams results via a server-side cursor in
    batches rather than capping ``to_list(length=...)`` at a fixed ceiling --
    a range with more orders than any fixed cap must never be silently
    truncated.
    """
    order_ids: list[str] = []
    try:
        cursor = (
            _orders()
            .find(_order_date_range_query(start_dt, end_dt), {"order_id": 1})
            .sort(_REPORT_SORT)
            .batch_size(_ORDER_ID_EXPORT_BATCH_SIZE)
        )
        async for doc in cursor:
            order_id = doc.get("order_id")
            if order_id:
                order_ids.append(order_id)
        return order_ids
    except PyMongoError as error:
        raise RuntimeError("Failed to list order IDs.") from error
