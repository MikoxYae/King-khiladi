"""Channel access records: per-membership snapshots, invite links, and delivery state.

Each record represents one user's entitlement to join a specific channel
through a specific product membership.  The ``channel_id`` is snapshotted at
creation time and never changes even if the product's channel is later
reconfigured.

Status transitions:
  pending_delivery      → access record created; invite link not yet created or
                          delivery message not yet sent
  waiting_join_request  → delivery message sent; user has not yet sent a join
                          request
  join_requested        → user sent a join request through the invite link
  approved              → bot approved the join request
  expired               → membership expired; pending removal
  revocation_pending    → removal process started
  revoked               → user removed, invite link revoked, cleanup complete
  delivery_failed       → access message could not be sent (retryable)
  permission_error      → bot lost required channel permissions (notify admin)

Delivery cycles
----------------
A "cycle" is one paid order's worth of channel entitlement for a given
membership + channel. ``cycle_order_id`` names the order that owns the
*current* cycle; ``cycle_started_at``/``cycle_updated_at`` bound it in time.

- A delivery call for the *same* ``order_id`` as ``cycle_order_id`` resumes
  the current cycle (idempotent retry) — it must never be treated as a
  no-op unless the record is already in a genuinely-delivered, non-terminal
  state (``waiting_join_request``/``join_requested``/``approved``).
- A delivery call for a *different* ``order_id`` (a renewal/re-purchase)
  starts a new cycle via ``start_new_cycle``: the previous record is
  archived, ``access_id`` is rotated (so old "Click Here To Approve"
  buttons naturally 404 via ``get_access_by_id``), and all delivery/
  approval/revocation state resets.
- ``delivery_claim_expires_at`` is a short-lived lease acquired via
  ``acquire_delivery_claim``/``release_delivery_claim`` so two concurrent
  delivery attempts for the same record (e.g. a webhook retry racing a
  sweep retry) cannot both create invite links or send duplicate messages.
"""

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError, PyMongoError

from database.db import get_collection

_ACCESS_ID_BYTES = 4   # 8 lowercase hex chars — short, callback-safe, fits Telegram limits

ACTIVE_STATUSES = frozenset({
    "pending_delivery",
    "waiting_join_request",
    "join_requested",
    "approved",
    "delivery_failed",
})

REVOCABLE_STATUSES = frozenset({
    "waiting_join_request",
    "join_requested",
    "approved",
    "revocation_pending",
})


def _access():
    return get_collection("channel_access")


def _history():
    return get_collection("channel_access_history")


def _new_access_id() -> str:
    return secrets.token_hex(_ACCESS_ID_BYTES)


async def _unique_access_id() -> str:
    for _ in range(10):
        aid = _new_access_id()
        existing = await _access().find_one({"access_id": aid}, {"_id": 1})
        if existing is None:
            return aid
    raise RuntimeError("Could not generate a unique access_id.")


# ------------------------------------------------------------------ create --

async def create_access_record(
    *,
    membership_id: ObjectId,
    user_id: int,
    product_id: ObjectId,
    product_name: str,
    plan_id: ObjectId,
    plan_name: str,
    channel_id: int,
    channel_title: str,
    membership_started_at: datetime,
    membership_expires_at: Optional[datetime],
    is_lifetime: bool,
    channel_role: str = "main",
    order_id: Optional[str] = None,
) -> dict[str, Any]:
    """Create a new channel access record.

    ``order_id`` (when known) seeds ``cycle_order_id`` so this record's very
    first delivery cycle is already associated with the order that paid for
    it — see the module docstring's "Delivery cycles" section.

    Raises ``RuntimeError`` if a record already exists for this
    ``membership_id`` + ``channel_id`` combination (unique constraint).
    """
    now = datetime.now(timezone.utc)
    access_id = await _unique_access_id()

    document: dict[str, Any] = {
        "access_id": access_id,
        "membership_id": membership_id,
        "user_id": user_id,
        "product_id": product_id,
        "product_name": product_name,
        "plan_id": plan_id,
        "plan_name": plan_name,
        "channel_id": channel_id,
        "channel_title": channel_title,
        "channel_role": channel_role if channel_role in {"main", "backup"} else "main",
        "membership_started_at": membership_started_at,
        "membership_expires_at": membership_expires_at,
        "is_lifetime": is_lifetime,
        "status": "pending_delivery",
        # invite-link fields
        "invite_link": None,
        "invite_link_name": None,
        "invite_link_created_at": None,
        "invite_link_expires_at": None,
        "invite_link_revoked_at": None,
        # delivery state
        "access_message_sent": False,
        "access_message_chat_id": None,
        "access_message_id": None,
        "access_message_sent_at": None,
        "delivery_attempts": 0,
        "last_delivery_error": None,
        "next_delivery_retry_at": None,
        # approval state
        "join_requested_at": None,
        "approved_at": None,
        # revocation state
        "revoked_at": None,
        "revocation_completed": False,
        # Delivery cycle identity (see module docstring) and concurrency claim.
        "cycle_order_id": order_id,
        "cycle_started_at": now,
        "cycle_updated_at": now,
        "delivery_claim_expires_at": None,
        "created_at": now,
        "updated_at": now,
    }

    # Pre-check for duplicate (also caught by the unique DB index in prod).
    existing = await _access().find_one(
        {"membership_id": membership_id, "channel_id": channel_id},
        {"_id": 1},
    )
    if existing is not None:
        raise RuntimeError("Duplicate access record for this membership and channel.")

    try:
        result = await _access().insert_one(document)
    except DuplicateKeyError:
        raise RuntimeError(
            "Duplicate access record for this membership and channel."
        ) from None
    except PyMongoError as error:
        raise RuntimeError("Failed to create channel access record.") from error

    document["_id"] = result.inserted_id
    return document


# ------------------------------------------------------------------ lookup --

async def get_access_by_id(access_id: str) -> Optional[dict[str, Any]]:
    try:
        return await _access().find_one({"access_id": access_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch access record.") from error


async def get_access_by_membership_and_channel(
    membership_id: ObjectId, channel_id: int
) -> Optional[dict[str, Any]]:
    try:
        return await _access().find_one(
            {"membership_id": membership_id, "channel_id": channel_id}
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch access record.") from error


async def get_access_by_membership_role_and_order(
    membership_id: ObjectId,
    channel_role: str,
    order_id: str,
) -> Optional[dict[str, Any]]:
    """Return the current access record for one delivery role/order cycle.

    Used by the buyer UI merger so a previous backup entitlement from an old
    order is never accidentally merged into a newer main-only purchase.
    """
    try:
        return await _access().find_one(
            {
                "membership_id": membership_id,
                "channel_role": channel_role,
                "cycle_order_id": order_id,
            }
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch access record by role/order.") from error


async def list_access_by_membership(membership_id: ObjectId) -> list[dict[str, Any]]:
    """List all channel-access records attached to a membership."""
    try:
        cursor = _access().find({"membership_id": membership_id})
        return await cursor.to_list(length=100)
    except PyMongoError as error:
        raise RuntimeError("Failed to list membership access records.") from error


async def get_access_by_invite_link(invite_link: str) -> Optional[dict[str, Any]]:
    try:
        return await _access().find_one({"invite_link": invite_link})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch access record by invite link.") from error


async def list_records_for_expiry_sweep(
    expired_membership_ids: list[ObjectId],
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Records belonging to expired memberships that have not been revoked."""
    if not expired_membership_ids:
        return []
    try:
        cursor = _access().find({
            "membership_id": {"$in": expired_membership_ids},
            "status": {"$in": list(REVOCABLE_STATUSES)},
        }).limit(limit)
        return await cursor.to_list(length=limit)
    except PyMongoError as error:
        raise RuntimeError("Failed to list records for expiry sweep.") from error


async def list_pending_delivery_records(limit: int = 50) -> list[dict[str, Any]]:
    """Records that still need their delivery message sent."""
    now = datetime.now(timezone.utc)
    try:
        cursor = _access().find({
            "status": {"$in": ["pending_delivery", "delivery_failed"]},
            "$or": [
                {"next_delivery_retry_at": None},
                {"next_delivery_retry_at": {"$lte": now}},
            ],
        }).sort("created_at", 1).limit(limit)
        return await cursor.to_list(length=limit)
    except PyMongoError as error:
        raise RuntimeError("Failed to list pending delivery records.") from error


async def count_active_entitlements_for_channel(
    user_id: int,
    channel_id: int,
    *,
    exclude_membership_ids: Optional[list[ObjectId]] = None,
) -> int:
    """Count active access records for a user+channel.

    ``exclude_membership_ids`` lets the sweep exclude the memberships it is
    currently processing so the check reflects genuinely *other* entitlements.
    """
    query: dict[str, Any] = {
        "user_id": user_id,
        "channel_id": channel_id,
        "status": {"$in": ["waiting_join_request", "join_requested", "approved"]},
    }
    if exclude_membership_ids:
        query["membership_id"] = {"$nin": exclude_membership_ids}
    try:
        return await _access().count_documents(query)
    except PyMongoError as error:
        raise RuntimeError("Failed to count active entitlements.") from error


# ------------------------------------------------------------------ update --

async def _update(access_id: str, fields: dict[str, Any]) -> None:
    fields = dict(fields)
    fields["updated_at"] = datetime.now(timezone.utc)
    try:
        await _access().update_one({"access_id": access_id}, {"$set": fields})
    except PyMongoError as error:
        raise RuntimeError("Failed to update access record.") from error


async def mark_invite_link_stored(
    access_id: str,
    *,
    invite_link: str,
    invite_link_name: str,
    invite_link_expires_at: Optional[datetime],
) -> None:
    await _update(access_id, {
        "invite_link": invite_link,
        "invite_link_name": invite_link_name,
        "invite_link_created_at": datetime.now(timezone.utc),
        "invite_link_expires_at": invite_link_expires_at,
    })


async def mark_delivery_sent(
    access_id: str,
    *,
    chat_id: int,
    message_id: int,
) -> None:
    await _update(access_id, {
        "status": "waiting_join_request",
        "access_message_sent": True,
        "access_message_chat_id": chat_id,
        "access_message_id": message_id,
        "access_message_sent_at": datetime.now(timezone.utc),
        "last_delivery_error": None,
        "next_delivery_retry_at": None,
    })


async def mark_delivery_failed(
    access_id: str,
    *,
    error_text: str,
    next_retry_at: datetime,
) -> None:
    now = datetime.now(timezone.utc)
    try:
        await _access().update_one(
            {"access_id": access_id},
            {
                "$set": {
                    "status": "delivery_failed",
                    "last_delivery_error": error_text,
                    "next_delivery_retry_at": next_retry_at,
                    "updated_at": now,
                },
                "$inc": {"delivery_attempts": 1},
            },
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to mark delivery failed.") from error


async def mark_join_requested(
    access_id: str,
    *,
    at: Optional[datetime] = None,
) -> None:
    await _update(access_id, {
        "status": "join_requested",
        "join_requested_at": at or datetime.now(timezone.utc),
    })


async def mark_approved(access_id: str) -> None:
    await _update(access_id, {
        "status": "approved",
        "approved_at": datetime.now(timezone.utc),
    })


async def mark_revoked(access_id: str) -> None:
    now = datetime.now(timezone.utc)
    try:
        await _access().update_one(
            {"access_id": access_id},
            {
                "$set": {
                    "status": "revoked",
                    "revoked_at": now,
                    "revocation_completed": True,
                    # Clear sensitive temporary fields after revocation.
                    "invite_link": None,
                    "last_delivery_error": None,
                    "next_delivery_retry_at": None,
                    "updated_at": now,
                },
            },
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to mark access record revoked.") from error


async def mark_permission_error(access_id: str, *, reason: str) -> None:
    await _update(access_id, {
        "status": "permission_error",
        "last_delivery_error": reason,
    })


# ------------------------------------------------------------- delivery claim --

async def acquire_delivery_claim(access_id: str, *, ttl_seconds: int = 120) -> bool:
    """Atomically acquire a short-lived delivery lease for ``access_id``.

    Returns ``True`` iff no other lease was active (i.e. ``delivery_claim_expires_at``
    was unset or already in the past). Concurrent callers racing this same
    record — e.g. a sweep retry firing while a webhook-triggered delivery is
    still in flight — will have exactly one winner; the loser must skip this
    delivery attempt rather than duplicate invite-link/message creation.
    A crashed holder's lease simply expires after ``ttl_seconds`` and can be
    re-acquired; there is no separate unlock-recovery path needed.
    """
    now = datetime.now(timezone.utc)
    try:
        result = await _access().update_one(
            {
                "access_id": access_id,
                "$or": [
                    {"delivery_claim_expires_at": None},
                    {"delivery_claim_expires_at": {"$lte": now}},
                ],
            },
            {
                "$set": {
                    "delivery_claim_expires_at": now + timedelta(seconds=ttl_seconds),
                    "updated_at": now,
                }
            },
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to acquire delivery claim.") from error
    return result.modified_count == 1


async def release_delivery_claim(access_id: str) -> None:
    """Release the delivery lease for ``access_id``. Best-effort: a failure
    here is not fatal because the lease will expire on its own via the TTL
    comparison in ``acquire_delivery_claim``."""
    try:
        await _access().update_one(
            {"access_id": access_id},
            {"$set": {"delivery_claim_expires_at": None, "updated_at": datetime.now(timezone.utc)}},
        )
    except PyMongoError:
        pass


# ----------------------------------------------------------------- history --

async def start_new_cycle(
    access_id: str,
    *,
    order_id: Optional[str],
    membership_expires_at: Optional[datetime],
    is_lifetime: bool,
    membership_started_at: datetime,
    plan_id: ObjectId,
    plan_name: str,
) -> Optional[dict[str, Any]]:
    """Retire the current cycle and begin a new one for a renewed membership.

    Called when a delivery request's ``order_id`` differs from the record's
    ``cycle_order_id`` — i.e. the user purchased again (whether the previous
    cycle ended in ``revoked``/``expired``/``permission_error`` or, more
    unusually, is still mid-flight). Rotates ``access_id`` so any previously
    issued "Click Here To Approve" button (which encodes the *old*
    access_id) naturally stops resolving via ``get_access_by_id`` — no
    separate invalidation bookkeeping is needed. Clears all delivery/
    approval/revocation state back to ``pending_delivery`` so a fresh invite
    link and message will be generated.

    The caller is responsible for best-effort revoking the *old* invite link
    via the Bot API — do that using the record returned by the caller's own
    prior lookup before calling this, since this function only touches the
    database. Returns the updated record (with the new access_id), or
    ``None`` if the record vanished before the update applied (e.g. deleted
    out-of-band).

    Preserves: membership_id, user_id, product_id, channel_id, channel_title,
    created_at. Updates plan snapshot, membership time fields, and cycle
    identity to reflect the new order.
    """
    now = datetime.now(timezone.utc)
    old_record = await get_access_by_id(access_id)
    if old_record is None:
        return None

    await archive_to_history(old_record)

    new_access_id = await _unique_access_id()
    try:
        result = await _access().update_one(
            {"access_id": access_id},
            {
                "$set": {
                    "access_id": new_access_id,
                    "status": "pending_delivery",
                    # Update plan snapshot to the new order's plan.
                    "plan_id": plan_id,
                    "plan_name": plan_name,
                    # Refresh membership time snapshot.
                    "membership_started_at": membership_started_at,
                    "membership_expires_at": membership_expires_at,
                    "is_lifetime": is_lifetime,
                    # Clear invite link fields — must generate a fresh link.
                    "invite_link": None,
                    "invite_link_name": None,
                    "invite_link_created_at": None,
                    "invite_link_expires_at": None,
                    "invite_link_revoked_at": None,
                    # Reset delivery state.
                    "access_message_sent": False,
                    "access_message_chat_id": None,
                    "access_message_id": None,
                    "access_message_sent_at": None,
                    "delivery_attempts": 0,
                    "last_delivery_error": None,
                    "next_delivery_retry_at": None,
                    # Clear approval/join state.
                    "join_requested_at": None,
                    "approved_at": None,
                    # Clear revocation state.
                    "revoked_at": None,
                    "revocation_completed": False,
                    # New cycle identity.
                    "cycle_order_id": order_id,
                    "cycle_started_at": now,
                    "cycle_updated_at": now,
                    "delivery_claim_expires_at": None,
                    "renewed_at": now,
                    "updated_at": now,
                }
            },
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to start new access cycle.") from error

    if result.matched_count == 0:
        return None
    return await get_access_by_id(new_access_id)


async def touch_cycle(access_id: str) -> None:
    """Bump ``cycle_updated_at`` for a same-order (resume) delivery attempt,
    without altering ``cycle_order_id`` or any other state."""
    await _update(access_id, {"cycle_updated_at": datetime.now(timezone.utc)})


async def archive_to_history(record: dict[str, Any]) -> None:
    """Copy a minimal audit record to ``channel_access_history`` after revocation.

    Never preserves invite links. Best-effort: a failure is logged by the
    caller but does not block revocation.
    """
    audit = {
        "user_id": record.get("user_id"),
        "product_id": record.get("product_id"),
        "product_name": record.get("product_name"),
        "channel_id": record.get("channel_id"),
        "channel_title": record.get("channel_title"),
        "membership_id": record.get("membership_id"),
        "membership_expires_at": record.get("membership_expires_at"),
        "is_lifetime": record.get("is_lifetime"),
        "approved_at": record.get("approved_at"),
        "revoked_at": record.get("revoked_at"),
        "final_status": record.get("status"),
        "archived_at": datetime.now(timezone.utc),
    }
    try:
        await _history().insert_one(audit)
    except PyMongoError:
        pass  # best-effort — do not block revocation on history write failure
