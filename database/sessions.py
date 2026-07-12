"""Central FSM session store for multi-step Settings input flows.

Pyrogram has no built-in conversation state machine, so the active
staff input flow (e.g. "waiting for the new UPI ID") is persisted here
instead of kept in memory -- a session survives a bot restart and expires
automatically via a MongoDB TTL index (``ADMIN_SESSION_TTL_MINUTES``).
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from pymongo.errors import PyMongoError

import config
from database.db import get_collection


def _sessions():
    return get_collection("admin_sessions")


def _expiry() -> datetime:
    return datetime.now(timezone.utc) + timedelta(minutes=config.ADMIN_SESSION_TTL_MINUTES)


async def start_session(user_id: int, *, flow: str, step: str, data: Optional[dict[str, Any]] = None) -> None:
    """Start (or replace) the active session for a user. Only one input flow
    can be active per user at a time -- starting a new one discards any
    unfinished previous flow."""
    now = datetime.now(timezone.utc)
    try:
        await _sessions().update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "flow": flow,
                    "step": step,
                    "data": data or {},
                    "expires_at": _expiry(),
                    "updated_at": now,
                },
                "$setOnInsert": {"user_id": user_id, "created_at": now},
            },
            upsert=True,
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to start input session.") from error


async def get_session(user_id: int) -> Optional[dict[str, Any]]:
    """Fetch the active session. An expired session is treated as absent
    (and eagerly cleared) even if the TTL index has not swept it yet."""
    try:
        session = await _sessions().find_one({"user_id": user_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch input session.") from error

    if session is None:
        return None

    expires_at = session.get("expires_at")
    if expires_at is not None and expires_at <= datetime.now(timezone.utc):
        await clear_session(user_id)
        return None

    return session


async def update_session(
    user_id: int,
    *,
    flow: Optional[str] = None,
    step: Optional[str] = None,
    data: Optional[dict[str, Any]] = None,
) -> None:
    """Advance an existing session to its next step, refreshing its TTL.

    ``flow`` is optional because most steps stay within the same flow name;
    pass it when a flow deliberately hands off to the next named step of a
    multi-step wizard (e.g. "add_plan_name" -> "add_plan_duration") so the
    central router in plugins/settings_input.py dispatches to the right
    handler on the next message.
    """
    fields: dict[str, Any] = {"updated_at": datetime.now(timezone.utc), "expires_at": _expiry()}
    if flow is not None:
        fields["flow"] = flow
    if step is not None:
        fields["step"] = step
    if data is not None:
        fields["data"] = data

    try:
        await _sessions().update_one({"user_id": user_id}, {"$set": fields})
    except PyMongoError as error:
        raise RuntimeError("Failed to update input session.") from error


async def clear_session(user_id: int) -> None:
    try:
        await _sessions().delete_one({"user_id": user_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to clear input session.") from error
