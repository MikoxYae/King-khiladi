"""Channel access: join-request handler and approval callback.

Join request handler
--------------------
Triggered when a user sends a join request through a managed invite link.
Identifies the access record by the invite link URL, verifies the requesting
user matches the record, records the join request status, and auto-approves
the entitled buyer so new delivery messages need only one channel button.

Approval callback (chaccess:approve:{access_id})
-------------------------------------------------
Triggered when the user presses "ᴄʟɪᴄᴋ ʜᴇʀᴇ ᴛᴏ ᴀᴘᴘʀᴏᴠᴇ".
Loads the access record by the safe short token only; never trusts any
user_id, channel_id, product_id, or membership_id from the callback payload.

Security rules:
- No invite link is ever logged.
- Callback data contains only the safe access_id token.
- Wrong-user join requests are silently declined and marked suspicious.
"""

from __future__ import annotations

import logging
from typing import Any

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery

from database import channel_access as ca
from services.channel_service import (
    _mask_access_id,
    _mask_uid,
    auto_approve_join_request,
    handle_approve_callback,
)

log = logging.getLogger("miko")


# ---------------------------------------------------------------------------
# Join request handler
# ---------------------------------------------------------------------------

@Client.on_chat_join_request()
async def handle_join_request(client: Client, join_request: Any) -> None:
    """Record a user's join request and update the access record status.

    The invite link URL is used only as a lookup key; it is never logged.
    """
    try:
        requesting_user_id: int = join_request.from_user.id
        chat_id: int = join_request.chat.id

        # Identify the invite link used.
        invite_link_obj = getattr(join_request, "invite_link", None)
        link_url: str | None = None
        if invite_link_obj is not None:
            link_url = getattr(invite_link_obj, "invite_link", None)

        if not link_url:
            # Cannot identify which access record this belongs to.
            log.debug(
                "channel_access: join request from user %s with no identifiable invite link.",
                _mask_uid(requesting_user_id),
            )
            return

        # Find access record by invite link.
        record = await ca.get_access_by_invite_link(link_url)
        if record is None:
            # Not one of our managed links — ignore silently.
            return

        access_id: str = record["access_id"]

        # Verify requesting user matches the record.
        if record["user_id"] != requesting_user_id:
            log.warning(
                "channel_access: join request for access %s from user %s — "
                "expected user %s. Declining request.",
                _mask_access_id(access_id),
                _mask_uid(requesting_user_id),
                _mask_uid(record["user_id"]),
            )
            # Decline the unauthorized join request best-effort.
            try:
                await client.decline_chat_join_request(chat_id, requesting_user_id)
            except (RPCError, ValueError, TypeError, OSError):
                pass
            return

        # Verify channel matches the snapshotted channel.
        if record["channel_id"] != chat_id:
            log.warning(
                "channel_access: join request for access %s via unexpected channel %s.",
                _mask_access_id(access_id),
                chat_id,
            )
            return

        # Only record the request if it hasn't already been recorded.
        status = record.get("status", "")
        if status in ("waiting_join_request", "pending_delivery", "delivery_failed"):
            await ca.mark_join_requested(access_id)
            log.info(
                "channel_access: join request recorded for access %s, user %s.",
                _mask_access_id(access_id),
                _mask_uid(requesting_user_id),
            )

            # Single-button Premium Access flow: once Telegram reports the
            # authorized buyer's request, approve it immediately.  No second
            # "Click Here To Approve" button is required for new messages.
            refreshed = await ca.get_access_by_id(access_id)
            if refreshed is not None:
                await auto_approve_join_request(client, refreshed)
        # Already join_requested or approved — no action needed.

    except Exception:  # noqa: BLE001 — must never crash the bot
        log.exception("channel_access: unexpected error in join request handler.")


# ---------------------------------------------------------------------------
# Approval callback
# ---------------------------------------------------------------------------

@Client.on_callback_query(filters.regex(r"^chaccess:approve:([0-9a-f]{8})$"))
async def channel_approve_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Handle the 'ᴄʟɪᴄᴋ ʜᴇʀᴇ ᴛᴏ ᴀᴘᴘʀᴏᴠᴇ' button.

    Callback data carries only the short access_id token; all identity
    verification is performed inside handle_approve_callback.
    """
    try:
        access_id: str = callback_query.matches[0].group(1)
        await handle_approve_callback(client, callback_query, access_id)
    except Exception:  # noqa: BLE001
        log.exception("channel_access: unexpected error in approval callback.")
        try:
            await callback_query.answer(
                "ᴀɴ ᴇʀʀᴏʀ ᴏᴄᴄᴜʀʀᴇᴅ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.", show_alert=True
            )
        except (RPCError, ValueError, TypeError, OSError):
            pass
