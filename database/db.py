"""Asynchronous MongoDB access layer built on Motor.

Provides a single Database instance shared across the application. All
operations are async and safe to call from Pyrogram handlers.
"""

from datetime import datetime, timezone
from typing import Any, Optional

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import PyMongoError

import config


class Database:
    """Wraps the MongoDB connection and user collection operations."""

    def __init__(self, mongo_url: str, database_name: str) -> None:
        self._mongo_url = mongo_url
        self._database_name = database_name
        self._client: Optional[AsyncIOMotorClient] = None
        self._users = None

    async def connect(self) -> None:
        """Open the MongoDB connection and verify it is reachable.

        Any existing client is closed first. Client construction, the ping,
        and index creation are all inside the same protected block, and the
        new client is only assigned to instance state after every step
        succeeds -- so a failed (re)connect never leaves a half-initialized
        client behind, and repeated/retried calls never leak multiple Motor
        clients.
        """
        self._close_current_client()
        new_client: Optional[AsyncIOMotorClient] = None

        try:
            new_client = AsyncIOMotorClient(
                self._mongo_url,
                serverSelectionTimeoutMS=8000,
                tz_aware=True,
                tzinfo=timezone.utc,
            )

            # Fails fast with a clear error if MongoDB is unreachable, without
            # ever leaking the connection string.
            await new_client.admin.command("ping")

            users = new_client[self._database_name]["users"]
            await users.create_index("user_id", unique=True)
        except Exception:  # noqa: BLE001 - sanitize before re-raising
            if new_client is not None:
                new_client.close()

            self._client = None
            self._users = None

            # The original Motor/PyMongo exception (and its text, which may
            # contain the connection string, hostname, or credentials) is
            # deliberately not chained or logged.
            raise RuntimeError("Failed to connect to the database.") from None

        self._client = new_client
        self._users = users

    async def close(self) -> None:
        """Close the MongoDB connection cleanly. Safe to call repeatedly."""
        self._close_current_client()

    def _close_current_client(self) -> None:
        """Close and clear the current client/collection reference, if any."""
        if self._client is not None:
            self._client.close()
        self._client = None
        self._users = None

    def _require_connection(self):
        if self._users is None:
            raise RuntimeError("Database is not connected. Call connect_database() first.")
        return self._users

    async def add_user(
        self,
        user_id: int,
        first_name: str,
        last_name: Optional[str],
        username: Optional[str],
        mention: str,
    ) -> None:
        """Insert a new user or update their profile fields if they already exist."""
        users = self._require_connection()
        now = datetime.now(timezone.utc)

        try:
            await users.update_one(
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

    async def get_user(self, user_id: int) -> Optional[dict[str, Any]]:
        """Fetch a single user document by user_id."""
        users = self._require_connection()
        try:
            return await users.find_one({"user_id": user_id})
        except PyMongoError as error:
            raise RuntimeError("Failed to fetch user from the database.") from error

    async def update_user(self, user_id: int, fields: dict[str, Any]) -> None:
        """Update arbitrary fields on an existing user document."""
        users = self._require_connection()
        fields = dict(fields)
        fields["updated_at"] = datetime.now(timezone.utc)

        try:
            await users.update_one({"user_id": user_id}, {"$set": fields})
        except PyMongoError as error:
            raise RuntimeError("Failed to update user in the database.") from error

    async def get_total_users(self) -> int:
        """Return the total number of stored users."""
        users = self._require_connection()
        try:
            return await users.count_documents({})
        except PyMongoError as error:
            raise RuntimeError("Failed to count users in the database.") from error

    async def delete_user(self, user_id: int) -> None:
        """Remove a user document by user_id."""
        users = self._require_connection()
        try:
            await users.delete_one({"user_id": user_id})
        except PyMongoError as error:
            raise RuntimeError("Failed to delete user from the database.") from error


db = Database(config.MONGO_URL, config.DATABASE_NAME)


async def connect_database() -> None:
    await db.connect()


async def close_database() -> None:
    await db.close()


async def add_user(
    user_id: int,
    first_name: str,
    last_name: Optional[str],
    username: Optional[str],
    mention: str,
) -> None:
    await db.add_user(user_id, first_name, last_name, username, mention)


async def get_user(user_id: int) -> Optional[dict[str, Any]]:
    return await db.get_user(user_id)


async def update_user(user_id: int, fields: dict[str, Any]) -> None:
    await db.update_user(user_id, fields)


async def get_total_users() -> int:
    return await db.get_total_users()


async def delete_user(user_id: int) -> None:
    await db.delete_user(user_id)
