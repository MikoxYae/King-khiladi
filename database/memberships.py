"""Premium membership storage: activation, extension, and user-stats queries.

Fulfillment idempotency
-----------------------
Every order that successfully activates a membership records its own
``order_id`` in the membership's ``applied_order_ids`` list via ``$addToSet``.
``activate_or_extend`` checks this list *before* extending so that a duplicate
call for the same order (e.g. crash-recovery replay) is a no-op rather than
a double-extension.

Note: the primary idempotency guard is the ``order.fulfilled`` flag combined
with the atomic ``claim_as_paid`` transition. The ``applied_order_ids`` check
here is an additional defence-in-depth layer, not the sole guard.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

from database.db import get_collection
from database.users import get_total_users


def _memberships():
    return get_collection("memberships")


async def get_membership(user_id: int, product_id: ObjectId) -> Optional[dict[str, Any]]:
    try:
        return await _memberships().find_one({"user_id": user_id, "product_id": product_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch membership.") from error


async def list_memberships(user_id: int) -> list[dict[str, Any]]:
    try:
        cursor = _memberships().find({"user_id": user_id})
        return await cursor.to_list(length=200)
    except PyMongoError as error:
        raise RuntimeError("Failed to list memberships.") from error


def is_active(membership: Optional[dict[str, Any]], *, now: Optional[datetime] = None) -> bool:
    """True when a membership document represents a currently active grant."""
    if not membership or membership.get("status") != "active":
        return False
    if membership.get("is_lifetime"):
        return True
    expires_at = membership.get("expires_at")
    now = now or datetime.now(timezone.utc)
    return bool(expires_at and expires_at > now)


async def activate_or_extend(
    *,
    user_id: int,
    product: dict[str, Any],
    plan: dict[str, Any],
    order_id: str,
) -> dict[str, Any]:
    """Idempotently activate or extend a product membership for a user.

    Idempotency: if ``order_id`` is already present in
    ``membership.applied_order_ids`` (i.e. this exact order was already
    applied), the existing membership document is returned unchanged.

    Extension rules:
    - Lifetime plans always result in a lifetime membership.
    - An existing lifetime membership is never downgraded by a later timed plan.
    - A currently active timed membership is extended from its existing
      expiry (stacking); an expired or absent membership starts fresh from now.

    The plan fields used here come from the caller's order snapshot -- callers
    MUST pass the plan dict built from the order's own immutable fields
    (``plan_name``, ``duration_days``, ``is_lifetime``, etc.), NOT a freshly
    loaded catalog document, so that late catalog edits never retroactively
    change what a paid order grants.
    """
    now = datetime.now(timezone.utc)
    existing = await get_membership(user_id, product["_id"])

    # Idempotency check: same order already applied.
    if existing and order_id in existing.get("applied_order_ids", []):
        return existing

    is_lifetime = bool(plan["is_lifetime"])
    if is_lifetime:
        expires_at = None
        started_at = existing["started_at"] if existing else now
    elif existing and existing.get("is_lifetime"):
        # Never downgrade lifetime to timed.
        is_lifetime = True
        expires_at = None
        started_at = existing["started_at"]
    else:
        duration = timedelta(days=int(plan["duration_days"]))
        if is_active(existing, now=now) and existing.get("expires_at"):
            expires_at = existing["expires_at"] + duration
            started_at = existing["started_at"]
        else:
            expires_at = now + duration
            started_at = now

    update = {
        "$set": {
            "user_id": user_id,
            "product_id": product["_id"],
            "product_code": product["code"],
            "product_name": product["name"],
            "plan_id": plan["_id"],
            "plan_code": plan["code"],
            "plan_name": plan["name"],
            "status": "active",
            "started_at": started_at,
            "expires_at": expires_at,
            "is_lifetime": is_lifetime,
            "last_order_id": order_id,
            "updated_at": now,
        },
        "$addToSet": {"applied_order_ids": order_id},
        "$setOnInsert": {"source_order_id": order_id, "created_at": now},
    }

    try:
        result = await _memberships().find_one_and_update(
            {"user_id": user_id, "product_id": product["_id"]},
            update,
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to activate membership.") from error
    return result


async def get_active_membership_user_count() -> int:
    """Distinct users with at least one currently active (lifetime or
    non-expired) membership."""
    now = datetime.now(timezone.utc)
    try:
        pipeline = [
            {"$match": {"status": "active", "$or": [{"is_lifetime": True}, {"expires_at": {"$gt": now}}]}},
            {"$group": {"_id": "$user_id"}},
            {"$count": "count"},
        ]
        result = await _memberships().aggregate(pipeline).to_list(length=1)
    except PyMongoError as error:
        raise RuntimeError("Failed to count premium users.") from error
    return result[0]["count"] if result else 0


async def get_user_stats() -> dict[str, int]:
    """Total / premium / normal user counts shown on Settings > Users."""
    total = await get_total_users()
    premium = await get_active_membership_user_count()
    normal = max(total - premium, 0)
    return {"total": total, "premium": premium, "normal": normal}
