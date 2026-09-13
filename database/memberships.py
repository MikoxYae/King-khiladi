"""Premium membership storage: activation, extension, and user-stats queries.

Atomic fulfillment
------------------
``activate_or_extend`` uses a single MongoDB aggregation-pipeline
``findOneAndUpdate`` (with ``upsert=True``) to both check idempotency and
compute the new ``expires_at`` in one atomic server-side operation.

This eliminates the read-before-write race that could lose an extension when
two distinct paid orders for the same user/product arrive concurrently: both
concurrent writes derive ``expires_at`` from the *current* value of
``expires_at`` in the document at the time of each write, not from a
pre-read stale value.

Idempotency is enforced via ``applied_order_ids``:

* If ``order_id`` is already present in the array the pipeline sets leave
  every field untouched (the update is a no-op for that order).
* Otherwise the new extension is applied atomically and ``order_id`` is
  appended to the array.

The primary idempotency guard remains the ``order.fulfilled`` flag combined
with ``claim_as_paid``; ``applied_order_ids`` is an additional defence-in-depth
layer.
"""

from datetime import datetime, timezone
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
    """Atomically activate or extend a product membership for a user.

    Uses a MongoDB aggregation-pipeline update so that both the idempotency
    check and the ``expires_at`` computation happen in a single atomic
    server-side operation, eliminating the read-before-write race that
    would lose an extension when two distinct paid orders arrive concurrently.

    Idempotency: if ``order_id`` is already in ``applied_order_ids`` the
    pipeline is a complete no-op (every field expression returns the stored
    value unchanged).

    Extension rules (all enforced server-side):
    - Lifetime plans result in a lifetime membership.
    - An existing lifetime membership is never downgraded by a later timed plan.
    - A currently-active timed membership is extended from its stored ``expires_at``
      (stacking); an expired or absent membership starts fresh from *now*.

    The plan fields come from the caller's order snapshot -- callers MUST pass
    the plan dict built from the order's own immutable fields, NOT a freshly
    loaded catalog document.
    """
    now = datetime.now(timezone.utc)
    is_lifetime_plan = bool(plan["is_lifetime"])
    # Duration expressed in milliseconds for the MongoDB $add operator.
    # ``duration_days`` may be fractional for manual hour-based grants.
    # Paid catalog plans still use whole integer days, so this is fully
    # backwards compatible while allowing exact 1h/6h/12h manual expiries.
    duration_ms: int = int(round(float(plan["duration_days"]) * 24 * 3600 * 1000))

    # Reusable sub-expressions -----------------------------------------------

    # True when this exact order has already been applied (replay guard).
    _already_applied = {
        "$in": [order_id, {"$ifNull": ["$applied_order_ids", []]}]
    }

    # True when the resulting membership should be lifetime:
    # either the incoming plan is lifetime, or the existing doc already is.
    _make_lifetime = {
        "$or": [
            {"$literal": is_lifetime_plan},
            {"$ifNull": ["$is_lifetime", False]},
        ]
    }

    # The base date from which to extend a timed membership:
    # use the stored expires_at when it is still in the future, otherwise now.
    _extend_base = {
        "$cond": {
            "if": {
                "$and": [
                    {"$ne": [{"$ifNull": ["$expires_at", None]}, None]},
                    {"$gt": ["$expires_at", {"$literal": now}]},
                ]
            },
            "then": "$expires_at",
            "else": {"$literal": now},
        }
    }

    # Aggregation pipeline update --------------------------------------------
    update_pipeline = [
        {
            "$set": {
                # Fields that are always safe to (re-)set regardless of replay.
                "user_id": user_id,
                "product_id": product["_id"],
                "product_code": product["code"],
                "product_name": product["name"],
                "plan_id": plan["_id"],
                "plan_code": plan["code"],
                "plan_name": plan["name"],
                "status": "active",
                # On-insert-only equivalents (preserved if already present).
                "created_at": {"$ifNull": ["$created_at", {"$literal": now}]},
                "source_order_id": {"$ifNull": ["$source_order_id", order_id]},
                "started_at": {"$ifNull": ["$started_at", {"$literal": now}]},

                # Fields that must NOT change on replay (order already applied).
                "last_order_id": {
                    "$cond": {
                        "if": _already_applied,
                        "then": "$last_order_id",
                        "else": order_id,
                    }
                },
                "updated_at": {
                    "$cond": {
                        "if": _already_applied,
                        "then": "$updated_at",
                        "else": {"$literal": now},
                    }
                },
                "applied_order_ids": {
                    "$cond": {
                        "if": _already_applied,
                        "then": "$applied_order_ids",
                        "else": {
                            "$concatArrays": [
                                {"$ifNull": ["$applied_order_ids", []]},
                                [order_id],
                            ]
                        },
                    }
                },
                "is_lifetime": {
                    "$cond": {
                        "if": _already_applied,
                        "then": "$is_lifetime",
                        "else": {
                            "$cond": {
                                "if": _make_lifetime,
                                "then": True,
                                "else": False,
                            }
                        },
                    }
                },
                "expires_at": {
                    "$cond": {
                        "if": _already_applied,
                        "then": "$expires_at",  # replay: no change
                        "else": {
                            "$cond": {
                                "if": _make_lifetime,
                                "then": None,  # lifetime: no expiry
                                "else": {
                                    # Atomic stacking: add duration to
                                    # max(current_expires_at, now).
                                    "$add": [_extend_base, {"$literal": duration_ms}]
                                },
                            }
                        },
                    }
                },
            }
        }
    ]

    try:
        result = await _memberships().find_one_and_update(
            {"user_id": user_id, "product_id": product["_id"]},
            update_pipeline,
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to activate membership.") from error
    return result


# ---------------------------------------------------------------------------
# Manual staff grants/removals (PART 2 — /addpremium, /removepremium)
# ---------------------------------------------------------------------------
#
# These reuse ``activate_or_extend``'s atomic pipeline (never downgrading an
# existing lifetime membership, stacking timed extensions from the current
# expiry) by passing a synthetic ``manual:<action_id>`` order_id -- no
# document is ever written to the `orders` collection for a manual grant,
# and payment verification/fulfillment paths are never touched.


async def add_manual_grant(
    *,
    user_id: int,
    product: dict[str, Any],
    duration_days: Optional[float],
    is_lifetime: bool,
    action_id: str,
    added_by: int,
) -> dict[str, Any]:
    """Atomically activate or extend a membership as a manual staff grant.

    Idempotent on ``action_id``: replaying the same action_id (e.g. a
    stale/duplicated Confirm callback) leaves the membership fields
    untouched, matching ``activate_or_extend``'s own idempotency guarantee
    (its ``order_id`` is namespaced as ``manual:<action_id>``).
    """
    plan: dict[str, Any] = {
        "_id": ObjectId(),
        "code": "MANUAL",
        "name": "Lifetime (manual)" if is_lifetime else f"{duration_days:g}d (manual)",
        "is_lifetime": is_lifetime,
        "duration_days": duration_days or 0,
    }
    manual_order_id = f"manual:{action_id}"
    membership = await activate_or_extend(
        user_id=user_id, product=product, plan=plan, order_id=manual_order_id
    )

    now = datetime.now(timezone.utc)
    already_recorded = {"$in": [action_id, {"$ifNull": ["$manual_grant_ids", []]}]}
    try:
        result = await _memberships().find_one_and_update(
            {"user_id": user_id, "product_id": product["_id"]},
            [
                {
                    "$set": {
                        "manual_grant_ids": {
                            "$cond": {
                                "if": already_recorded,
                                "then": "$manual_grant_ids",
                                "else": {
                                    "$concatArrays": [
                                        {"$ifNull": ["$manual_grant_ids", []]},
                                        [action_id],
                                    ]
                                },
                            }
                        },
                        "last_manual_added_by": {
                            "$cond": {
                                "if": already_recorded,
                                "then": {"$ifNull": ["$last_manual_added_by", {"$literal": added_by}]},
                                "else": {"$literal": added_by},
                            }
                        },
                        "last_manual_added_at": {
                            "$cond": {
                                "if": already_recorded,
                                "then": {"$ifNull": ["$last_manual_added_at", {"$literal": now}]},
                                "else": {"$literal": now},
                            }
                        },
                    }
                }
            ],
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to record manual grant audit fields.") from error
    return result if result is not None else membership


async def remove_manual_grant(
    *,
    user_id: int,
    product_id: ObjectId,
    action_id: str,
    removed_by: int,
) -> Optional[dict[str, Any]]:
    """Atomically deactivate an active membership as a manual staff removal.

    Only matches a currently-``active`` membership. A replayed call after
    the membership was already removed will not match the filter and
    returns ``None`` -- callers must treat that as 'already processed',
    never as an error, to keep double-clicked/stale Confirm idempotent.
    """
    now = datetime.now(timezone.utc)
    already_recorded = {"$in": [action_id, {"$ifNull": ["$manual_removal_ids", []]}]}
    pipeline = [
        {
            "$set": {
                "status": "removed",
                "is_lifetime": False,
                "expires_at": {"$literal": now},
                "manual_removal_ids": {
                    "$cond": {
                        "if": already_recorded,
                        "then": "$manual_removal_ids",
                        "else": {
                            "$concatArrays": [
                                {"$ifNull": ["$manual_removal_ids", []]},
                                [action_id],
                            ]
                        },
                    }
                },
                "last_manual_removed_by": {"$literal": removed_by},
                "last_manual_removed_at": {"$literal": now},
                "updated_at": {"$literal": now},
            }
        }
    ]
    try:
        return await _memberships().find_one_and_update(
            {"user_id": user_id, "product_id": product_id, "status": "active"},
            pipeline,
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to remove manual membership grant.") from error


def _active_membership_query(now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    return {"status": "active", "$or": [{"is_lifetime": True}, {"expires_at": {"$gt": now}}]}


async def list_active_memberships_paginated(
    *, skip: int = 0, limit: int = 8
) -> list[dict[str, Any]]:
    """Paginated list of currently-active memberships, newest-updated first
    (used by the staff-only ``/premiumlist`` report)."""
    try:
        cursor = (
            _memberships()
            .find(_active_membership_query())
            .sort([("updated_at", -1), ("_id", -1)])
            .skip(skip)
            .limit(limit)
        )
        return await cursor.to_list(length=limit)
    except PyMongoError as error:
        raise RuntimeError("Failed to list active memberships.") from error


async def count_active_memberships() -> int:
    try:
        return await _memberships().count_documents(_active_membership_query())
    except PyMongoError as error:
        raise RuntimeError("Failed to count active memberships.") from error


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



async def iter_active_memberships_for_product(product_id: ObjectId):
    """Yield every currently-active membership for one product.

    Streaming iterator used by channel replacement so there is no arbitrary
    cap on how many existing paid users receive the replacement channel.
    """
    now = datetime.now(timezone.utc)
    query = {
        "product_id": product_id,
        "status": "active",
        "$or": [
            {"is_lifetime": True},
            {"expires_at": {"$gt": now}},
        ],
    }
    try:
        cursor = _memberships().find(query).sort("_id", 1)
        async for document in cursor:
            yield document
    except PyMongoError as error:
        raise RuntimeError("Failed to iterate active product memberships.") from error
