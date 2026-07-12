"""Admin repository and staff permission helpers.

Owner status is static (``config.OWNER_ID``, re-exported here from
``utils.is_owner``). Admin status is dynamic and lives in the ``admins``
MongoDB collection -- added/removed only through the Telegram Settings
panel. Every sensitive Settings callback and command must call
``is_staff()`` itself rather than trusting a cached/UI-only permission
check, so that a removed admin loses access immediately.
"""

from datetime import datetime, timezone
from typing import Any, Optional

from pymongo.errors import PyMongoError

from database.db import get_collection
from utils import is_owner  # noqa: F401 - re-exported for convenience

_PAGE_SIZE_DEFAULT = 10


def _admins():
    return get_collection("admins")


async def is_admin(user_id: int) -> bool:
    """True when ``user_id`` is stored in the admins collection."""
    try:
        doc = await _admins().find_one({"user_id": user_id}, {"_id": 1})
    except PyMongoError as error:
        raise RuntimeError("Failed to check admin status.") from error
    return doc is not None


async def is_staff(user_id: int) -> bool:
    """Owner or a currently authorized admin. Always re-checks the database."""
    if is_owner(user_id):
        return True
    return await is_admin(user_id)


async def add_admin(user_id: int, added_by: int) -> None:
    """Add a new admin. Rejects the owner ID and duplicate admins."""
    if is_owner(user_id):
        raise ValueError("The owner cannot be added as a removable admin.")
    if await is_admin(user_id):
        raise ValueError("This user is already an admin.")

    now = datetime.now(timezone.utc)
    try:
        await _admins().update_one(
            {"user_id": user_id},
            {
                "$set": {"updated_at": now},
                "$setOnInsert": {
                    "user_id": user_id,
                    "added_by": added_by,
                    "created_at": now,
                },
            },
            upsert=True,
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to save admin to the database.") from error


async def remove_admin(user_id: int, *, requested_by: int) -> bool:
    """Remove an admin, enforcing owner/self restrictions at the DB layer.

    Applying the rules here (not only in the UI) means a crafted callback
    can never bypass them: the owner can never be removed, and an admin can
    never remove themselves.
    """
    if is_owner(user_id):
        raise ValueError("The owner cannot be removed.")
    if requested_by == user_id:
        raise ValueError("You cannot remove yourself.")

    try:
        result = await _admins().delete_one({"user_id": user_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to remove admin from the database.") from error
    return result.deleted_count > 0


async def list_admins(*, skip: int = 0, limit: int = _PAGE_SIZE_DEFAULT) -> list[dict[str, Any]]:
    try:
        cursor = _admins().find({}).sort("created_at", 1).skip(skip).limit(limit)
        return await cursor.to_list(length=limit)
    except PyMongoError as error:
        raise RuntimeError("Failed to list admins.") from error


async def count_admins() -> int:
    try:
        return await _admins().count_documents({})
    except PyMongoError as error:
        raise RuntimeError("Failed to count admins.") from error


async def get_admin(user_id: int) -> Optional[dict[str, Any]]:
    try:
        return await _admins().find_one({"user_id": user_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch admin from the database.") from error
