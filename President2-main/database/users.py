"""User repository: registration (from /start) and user statistics."""

from datetime import datetime, timezone
from typing import Any, Optional

from pymongo.errors import PyMongoError

from database.db import get_collection


def _users():
    return get_collection("users")


async def add_user(
    user_id: int,
    first_name: str,
    last_name: Optional[str],
    username: Optional[str],
    mention: str,
) -> None:
    """Insert a new user or update their profile fields if they already exist."""
    now = datetime.now(timezone.utc)

    try:
        await _users().update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "first_name": first_name,
                    "last_name": last_name,
                    "username": username,
                    "mention": mention,
                    "updated_at": now,
                },
                "$setOnInsert": {
                    "user_id": user_id,
                    "created_at": now,
                },
            },
            upsert=True,
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to save user to the database.") from error


async def get_user(user_id: int) -> Optional[dict[str, Any]]:
    """Fetch a single user document by user_id."""
    try:
        return await _users().find_one({"user_id": user_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch user from the database.") from error


async def update_user(user_id: int, fields: dict[str, Any]) -> None:
    """Update arbitrary fields on an existing user document."""
    fields = dict(fields)
    fields["updated_at"] = datetime.now(timezone.utc)

    try:
        await _users().update_one({"user_id": user_id}, {"$set": fields})
    except PyMongoError as error:
        raise RuntimeError("Failed to update user in the database.") from error


async def get_total_users() -> int:
    """Return the total number of distinct users saved by /start."""
    try:
        return await _users().count_documents({})
    except PyMongoError as error:
        raise RuntimeError("Failed to count users in the database.") from error


async def delete_user(user_id: int) -> None:
    """Remove a user document by user_id."""
    try:
        await _users().delete_one({"user_id": user_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to delete user from the database.") from error
