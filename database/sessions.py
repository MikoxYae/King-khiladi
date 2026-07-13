"""Central FSM session store for multi-step Settings input flows.

Pyrogram has no built-in conversation state machine, so the active
staff input flow (e.g. "waiting for the new UPI ID") is persisted here
instead of kept in memory -- a session survives a bot restart and expires
automatically via a MongoDB TTL index (``ADMIN_SESSION_TTL_MINUTES``).

Menu-message reference (extended)
----------------------------------
Every session now stores the chat and message IDs of the persistent bot
Settings card that started the flow, plus a ``return_view`` token that
tells the cancel / return handlers which parent menu to render next.
These fields are written by ``start_session`` and preserved automatically
across ``update_session`` calls because they are not part of the
``data`` sub-document.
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


async def start_session(
    user_id: int,
    *,
    flow: str,
    step: str,
    data: Optional[dict[str, Any]] = None,
    menu_chat_id: int = 0,
    menu_message_id: int = 0,
    return_view: str = "",
) -> None:
    """Start (or replace) the active session for a user.

    ``menu_chat_id`` / ``menu_message_id`` identify the persistent bot
    Settings card that this flow must edit instead of replying with new
    messages.  ``return_view`` is the token the cancel handler uses to
    rebuild the correct parent menu (e.g. ``"payment_home"``,
    ``"product:abc123"``).

    Only one input flow can be active per user at a time -- starting a new
    one discards any unfinished previous flow.
    """
    now = datetime.now(timezone.utc)
    try:
        await _sessions().update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "flow": flow,
                    "step": step,
                    "data": data or {},
                    "menu_chat_id": menu_chat_id,
                    "menu_message_id": menu_message_id,
                    "return_view": return_view,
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
    menu_chat_id: Optional[int] = None,
    menu_message_id: Optional[int] = None,
    return_view: Optional[str] = None,
) -> None:
    """Advance an existing session to its next step, refreshing its TTL.

    ``flow`` is optional because most steps stay within the same flow name.
    ``menu_chat_id`` / ``menu_message_id`` / ``return_view`` are optional;
    when omitted the stored values are preserved (MongoDB $set only touches
    the fields you pass).
    """
    fields: dict[str, Any] = {"updated_at": datetime.now(timezone.utc), "expires_at": _expiry()}
    if flow is not None:
        fields["flow"] = flow
    if step is not None:
        fields["step"] = step
    if data is not None:
        fields["data"] = data
    if menu_chat_id is not None:
        fields["menu_chat_id"] = menu_chat_id
    if menu_message_id is not None:
        fields["menu_message_id"] = menu_message_id
    if return_view is not None:
        fields["return_view"] = return_view

    try:
        await _sessions().update_one({"user_id": user_id}, {"$set": fields})
    except PyMongoError as error:
        raise RuntimeError("Failed to update input session.") from error


async def clear_session(user_id: int) -> None:
    try:
        await _sessions().delete_one({"user_id": user_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to clear input session.") from error
