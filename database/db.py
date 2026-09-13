"""Asynchronous MongoDB connection manager built on Motor.

Owns a single Motor client and database handle shared across the
application. Domain-specific repositories (users, admins, catalog, orders,
memberships, sessions, settings) call ``get_collection()`` here instead of
constructing their own client -- there is exactly one global Motor client
for the whole process.
"""

from datetime import timezone
from typing import Optional

from motor.motor_asyncio import (
    AsyncIOMotorClient,
    AsyncIOMotorCollection,
    AsyncIOMotorDatabase,
)
from pymongo import ASCENDING

import config


class Database:
    """Wraps the MongoDB connection and exposes named collections."""

    def __init__(self, mongo_url: str, database_name: str) -> None:
        self._mongo_url = mongo_url
        self._database_name = database_name
        self._client: Optional[AsyncIOMotorClient] = None
        self._db: Optional[AsyncIOMotorDatabase] = None

    async def connect(self) -> None:
        """Open the MongoDB connection, verify it, and ensure all indexes.

        Any existing client is closed first. Client construction, the ping,
        and index creation are all inside the same protected block, and the
        new client/database are only assigned to instance state after every
        step succeeds -- so a failed (re)connect never leaves a
        half-initialized client behind, and repeated/retried calls never
        leak multiple Motor clients.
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

            new_db = new_client[self._database_name]
            await self._ensure_indexes(new_db)
        except Exception:  # noqa: BLE001 - sanitize before re-raising
            if new_client is not None:
                new_client.close()

            self._client = None
            self._db = None

            # The original Motor/PyMongo exception (and its text, which may
            # contain the connection string, hostname, or credentials) is
            # deliberately not chained or logged.
            raise RuntimeError("Failed to connect to the database.") from None

        self._client = new_client
        self._db = new_db

    async def close(self) -> None:
        """Close the MongoDB connection cleanly. Safe to call repeatedly."""
        self._close_current_client()

    def _close_current_client(self) -> None:
        """Close and clear the current client/database reference, if any."""
        if self._client is not None:
            self._client.close()
        self._client = None
        self._db = None

    def get_collection(self, name: str) -> AsyncIOMotorCollection:
        if self._db is None:
            raise RuntimeError("Database is not connected. Call connect_database() first.")
        return self._db[name]

    @staticmethod
    async def _ensure_indexes(database: AsyncIOMotorDatabase) -> None:
        """Create every required index. Idempotent -- safe to run on every connect."""
        await database["users"].create_index("user_id", unique=True)

        await database["admins"].create_index("user_id", unique=True)

        await database["products"].create_index("code", unique=True)
        await database["products"].create_index(
            [("enabled", ASCENDING), ("deleted", ASCENDING), ("sort_order", ASCENDING)]
        )

        await database["plans"].create_index("code", unique=True)
        await database["plans"].create_index(
            [
                ("product_id", ASCENDING),
                ("enabled", ASCENDING),
                ("deleted", ASCENDING),
                ("sort_order", ASCENDING),
            ]
        )

        await database["orders"].create_index("order_id", unique=True)
        await database["orders"].create_index("lookup_code", unique=True)
        await database["orders"].create_index([("status", ASCENDING), ("next_check_at", ASCENDING)])
        await database["orders"].create_index([("user_id", ASCENDING), ("status", ASCENDING)])
        await database["orders"].create_index("expires_at")
        await database["orders"].create_index("payment_reference", unique=True, sparse=True)
        # Reporting: /id, /amount, /ord filter by status=="paid" and sort/range
        # by paid_at -- this compound index (plus the _id tiebreaker implicit
        # in a compound sort) keeps those queries index-covered.
        await database["orders"].create_index([("status", ASCENDING), ("paid_at", ASCENDING)])

        await database["memberships"].create_index(
            [("user_id", ASCENDING), ("product_id", ASCENDING)], unique=True
        )
        await database["memberships"].create_index([("status", ASCENDING), ("expires_at", ASCENDING)])
        await database["memberships"].create_index(
            [("product_id", ASCENDING), ("status", ASCENDING), ("expires_at", ASCENDING)]
        )

        await database["admin_sessions"].create_index("user_id", unique=True)
        await database["admin_sessions"].create_index("expires_at", expireAfterSeconds=0)

        # channel_access: unique per membership+channel, sweep and user lookups
        await database["channel_access"].create_index("access_id", unique=True)
        await database["channel_access"].create_index(
            [("membership_id", ASCENDING), ("channel_id", ASCENDING)], unique=True
        )
        await database["channel_access"].create_index(
            [("user_id", ASCENDING), ("channel_id", ASCENDING), ("status", ASCENDING)]
        )
        await database["channel_access"].create_index(
            [("status", ASCENDING), ("next_delivery_retry_at", ASCENDING)]
        )


db = Database(config.MONGO_URL, config.DATABASE_NAME)


async def connect_database() -> None:
    await db.connect()


async def close_database() -> None:
    await db.close()


def get_collection(name: str) -> AsyncIOMotorCollection:
    return db.get_collection(name)
