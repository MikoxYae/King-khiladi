"""Channel access service: validation, invite-link creation, delivery, and approval.

This module handles the complete lifecycle of a channel access entitlement:

1.  Admin configures a product's access channel (validation).
2.  After premium activation, a channel access record is created and the
    user receives a one-time delivery message (deliver_channel_access).
3.  The user sends a join request; the bot records it.
4.  The user clicks "Click Here To Approve"; the bot approves
    (handle_approve_callback).

Design rules enforced here:
- No global channel setting; channel always comes from the product snapshot.
- Invite links are never logged; masked IDs appear in log lines.
- Callback data carries only the short access_id token.
- Delivery is idempotent: each step is persisted before advancing.
- Premium remains active even if channel delivery fails.
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Optional

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus, ChatType
from pyrogram.errors import (
    ChatAdminRequired,
    FloodWait,
    InviteHashExpired,
    InviteHashInvalid,
    PeerIdInvalid,
    RPCError,
    UserNotParticipant,
)
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from database import channel_access as ca
from database import settings as _settings_db
from utils import mask_order_id, safe_text

log = logging.getLogger("miko")

# Maximum time to wait on a FloodWait before giving up (seconds).
_MAX_FLOOD_WAIT = 30

# Delivery retry interval on failure.
_DELIVERY_RETRY_SECONDS = 120


class ChannelValidationError(Exception):
    """Raised by validate_channel when the input or bot permissions fail."""


# ---------------------------------------------------------------------------
# Channel ID normalization and validation
# ---------------------------------------------------------------------------

async def validate_channel(client: Client, channel_input: str) -> dict[str, Any]:
    """Validate a numeric channel ID and return the resolved channel info.

    Accepts:
      ``-1001234567890``  -- canonical supergroup/channel ID (starts with -100)
      ``1234567890``      -- positive bare ID; candidate ``-100<n>`` is formed

    Rejects usernames, invalid numbers, private/group chats, deleted chats,
    inaccessible chats, and channels where the bot lacks required permissions.

    Returns a dict with:
      channel_id, channel_title, channel_username,
      bot_can_invite_users, bot_can_restrict_members, validated_at
    """
    cleaned = channel_input.strip()

    # Build candidate list -------------------------------------------------
    candidates: list[int] = []
    if cleaned.startswith("-100") and len(cleaned) > 4:
        # Already looks like a canonical Telegram supergroup/channel ID.
        try:
            candidates = [int(cleaned)]
        except ValueError:
            raise ChannelValidationError("sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍᴇʀɪᴄ ᴄʜᴀɴɴᴇʟ ɪᴅ.")
    elif cleaned.startswith("-") and not cleaned.startswith("-100"):
        # Negative but not in -100 range — not a valid channel.
        raise ChannelValidationError("ɪɴᴠᴀʟɪᴅ ᴄʜᴀɴɴᴇʟ ɪᴅ ғᴏʀᴍᴀᴛ. ᴜsᴇ -100xxxxxxxxxx.")
    elif cleaned.lstrip("0").isdigit() or cleaned.isdigit():
        # Positive bare number — form one candidate in the -100 range.
        try:
            num = int(cleaned)
        except ValueError:
            raise ChannelValidationError("sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍᴇʀɪᴄ ᴄʜᴀɴɴᴇʟ ɪᴅ.")
        if num <= 0:
            raise ChannelValidationError("sᴇɴᴅ ᴀ ᴘᴏsɪᴛɪᴠᴇ ɴᴜᴍᴇʀɪᴄ ᴄʜᴀɴɴᴇʟ ɪᴅ.")
        candidates = [int(f"-100{num}")]
    else:
        # Username or unsupported format.
        raise ChannelValidationError(
            "sᴇɴᴅ ᴀ ɴᴜᴍᴇʀɪᴄ ᴄʜᴀɴɴᴇʟ ɪᴅ. ᴜsᴇʀɴᴀᴍᴇs ᴀʀᴇ ɴᴏᴛ sᴜᴘᴘᴏʀᴛᴇᴅ."
        )

    # Resolve candidate via Telegram API -----------------------------------
    chat = None
    for cand in candidates:
        try:
            chat = await client.get_chat(cand)
            break
        except PeerIdInvalid:
            continue
        except FloodWait as fw:
            if fw.value <= _MAX_FLOOD_WAIT:
                import asyncio
                await asyncio.sleep(fw.value)
                try:
                    chat = await client.get_chat(cand)
                    break
                except RPCError:
                    continue
            raise ChannelValidationError("ᴛᴇʟᴇɢʀᴀᴍ ʀᴀᴛᴇ ʟɪᴍɪᴛ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ sʜᴏʀᴛʟʏ.")
        except RPCError:
            continue

    if chat is None:
        raise ChannelValidationError(
            "ᴄʜᴀɴɴᴇʟ ɴᴏᴛ ғᴏᴜɴᴅ ᴏʀ ʙᴏᴛ ɪs ɴᴏᴛ ᴀ ᴍᴇᴍʙᴇʀ. "
            "ᴀᴅᴅ ᴛʜᴇ ʙᴏᴛ ᴀs ᴀɴ ᴀᴅᴍɪɴ ᴀɴᴅ ᴛʀʏ ᴀɢᴀɪɴ."
        )

    # Accept only channels and supergroups ---------------------------------
    if chat.type not in (ChatType.CHANNEL, ChatType.SUPERGROUP):
        raise ChannelValidationError(
            "ᴏɴʟʏ ᴄʜᴀɴɴᴇʟs ᴀɴᴅ sᴜᴘᴇʀɢʀᴏᴜᴘs ᴀʀᴇ sᴜᴘᴘᴏʀᴛᴇᴅ ғᴏʀ ᴀᴄᴄᴇss ᴄᴏɴᴛʀᴏʟ."
        )

    resolved_id: int = chat.id  # Use Telegram's canonical ID.

    # Check bot admin permissions -----------------------------------------
    try:
        me = client.me or await client.get_me()
        bot_member = await client.get_chat_member(resolved_id, me.id)
    except (RPCError, ValueError, TypeError, OSError) as exc:
        raise ChannelValidationError(
            f"ᴄᴏᴜʟᴅ ɴᴏᴛ ᴠᴇʀɪғʏ ʙᴏᴛ ᴘᴇʀᴍɪssɪᴏɴs ({type(exc).__name__})."
        )

    if bot_member.status != ChatMemberStatus.ADMINISTRATOR:
        raise ChannelValidationError(
            "ʙᴏᴛ ᴍᴜsᴛ ʙᴇ ᴀɴ ᴀᴅᴍɪɴɪsᴛʀᴀᴛᴏʀ ɪɴ ᴛʜɪs ᴄʜᴀɴɴᴇʟ."
        )

    privileges = bot_member.privileges
    can_invite = bool(privileges and privileges.can_invite_users)
    can_restrict = bool(privileges and privileges.can_restrict_members)

    missing: list[str] = []
    if not can_invite:
        missing.append("ᴄᴀɴ_ɪɴᴠɪᴛᴇ_ᴜsᴇʀs")
    if not can_restrict:
        missing.append("ᴄᴀɴ_ʀᴇsᴛʀɪᴄᴛ_ᴍᴇᴍʙᴇʀs")

    if missing:
        raise ChannelValidationError(
            "ʙᴏᴛ ɪs ᴍɪssɪɴɢ ᴘᴇʀᴍɪssɪᴏɴ(s): " + ", ".join(missing)
        )

    return {
        "channel_id": resolved_id,
        "channel_title": chat.title or str(resolved_id),
        "channel_username": getattr(chat, "username", None),
        "bot_can_invite_users": True,
        "bot_can_restrict_members": True,
        "validated_at": datetime.now(timezone.utc),
    }


# ---------------------------------------------------------------------------
# Access delivery
# ---------------------------------------------------------------------------

def _mask_access_id(access_id: str) -> str:
    """Mask an access_id for log output."""
    if not access_id:
        return "ᴜɴᴋɴᴏᴡɴ"
    return f"****-{access_id[-4:]}" if len(access_id) >= 4 else "****"


# ---------------------------------------------------------------------------
# Central premium channel delivery helper (PART 2)
# ---------------------------------------------------------------------------

# Terminal record states that block re-delivery for a renewed membership.
# When a record is in one of these states and the membership has been
# renewed/re-purchased, the record must be reset before a new invite link
# and message can be delivered.
_TERMINAL_ACCESS_STATUSES = frozenset({
    "revoked",
    "expired",
    "permission_error",
})


async def _try_unban_user(
    client: Client,
    *,
    channel_id: int,
    user_id: int,
) -> None:
    """Best-effort unban of a user from a channel before generating a new invite link.

    Handles the repeat-purchase case where the user was previously
    ban+unbanned during expiry cleanup.  If the user was never banned, is
    not a member, or is already unbanned, the call is effectively a no-op.
    Only genuine permission / configuration failures are logged as errors;
    all other outcomes are silently absorbed so this never blocks delivery.
    """
    import asyncio as _asyncio
    try:
        await client.unban_chat_member(channel_id, user_id)
        log.info(
            "channel_service: pre-delivery unban issued for user %s in channel %s.",
            _mask_uid(user_id),
            channel_id,
        )
    except (ChatAdminRequired, PeerIdInvalid) as exc:
        log.error(
            "channel_service: cannot unban user %s from channel %s (%s); "
            "bot may lack permissions — continuing with delivery.",
            _mask_uid(user_id),
            channel_id,
            type(exc).__name__,
        )
    except FloodWait as fw:
        log.warning(
            "channel_service: FloodWait %ss unbanning user %s from channel %s; "
            "retrying once.",
            fw.value,
            _mask_uid(user_id),
            channel_id,
        )
        await _asyncio.sleep(min(fw.value, 10))
        try:
            await client.unban_chat_member(channel_id, user_id)
        except (RPCError, ValueError, TypeError, OSError):
            pass  # best-effort; do not block delivery
    except (RPCError, ValueError, TypeError, OSError):
        pass  # user was not banned or channel inaccessible — harmless


async def deliver_product_channel_access(
    client: Client,
    *,
    membership: dict[str, Any],
    product_name: str,
    plan_name: str,
    channel_data: dict[str, Any],
    settings_doc: dict[str, Any],
    order_id: Optional[str] = None,
) -> None:
    """Central helper for all premium channel access delivery.

    Handles the full lifecycle for both first-time and repeat purchases:

    1.  Resolve the channel from channel_data.
    2.  Attempt to unban the user (harmless if not banned — handles the
        repeat-purchase case where the user was removed at expiry).
    3.  Get or create the channel access record.  If an existing record is in
        a terminal state (revoked/expired) from a previous membership cycle,
        reset it so a fresh invite link and message can be generated.
    4.  Generate a fresh invite link (persisted before delivery).
    5.  Send the delivery message.
    6.  Persist the new delivery state.

    Idempotency
    -----------
    - A record that was already delivered in the current cycle
      (access_message_sent=True, non-terminal status) is never redelivered.
    - Terminal states (revoked/expired) always trigger a reset so the new
      cycle gets a fresh link and message.

    Error handling
    --------------
    Premium membership is NEVER rolled back due to channel delivery failure.
    Callers must catch any exception from this function independently.

    Use this helper in all payment fulfillment paths.  Do not call
    ``deliver_channel_access`` directly from outside this module.
    """
    channel_id: int = channel_data["channel_id"]
    user_id: int = membership["user_id"]
    membership_id = membership["_id"]

    # Step 1: unban the user before doing anything with the channel.
    # This is critical for repeat purchases where the user was ban+unbanned
    # during expiry cleanup.  Pyrogram's unban_chat_member is safe to call
    # even when the user is not currently banned.
    await _try_unban_user(client, channel_id=channel_id, user_id=user_id)

    # Step 2: delegate to deliver_channel_access which handles the full
    # idempotent record + link + message lifecycle (now with stale-record
    # reset logic built in).
    await deliver_channel_access(
        client,
        membership=membership,
        product_name=product_name,
        plan_name=plan_name,
        channel_data=channel_data,
        settings_doc=settings_doc,
    )


async def deliver_channel_access(
    client: Client,
    *,
    membership: dict[str, Any],
    product_name: str,
    plan_name: str,
    channel_data: dict[str, Any],
    settings_doc: dict[str, Any],
) -> None:
    """Create a channel access record, generate an invite link, and send the
    delivery message to the user.

    Idempotent: each step is persisted before advancing.  If the process is
    interrupted and retried, it resumes from the incomplete step.

    REPEAT-PURCHASE FIX: when an existing access record is in a terminal state
    (revoked, expired, permission_error) — meaning the previous membership
    cycle has ended — the record is reset to pending_delivery so a fresh invite
    link and message are generated for the renewed cycle.  This prevents the
    bug where a user who repurchases after expiry receives no new invite link
    because the old revoked record blocks delivery.

    Premium remains active even if this function raises: the caller catches all
    exceptions and logs them without rolling back the membership.

    For new fulfillment paths, prefer calling ``deliver_product_channel_access``
    which additionally handles the pre-delivery unban.
    """
    channel_id: int = channel_data["channel_id"]
    membership_id = membership["_id"]
    user_id: int = membership["user_id"]
    expires_at: Optional[datetime] = membership.get("expires_at")
    is_lifetime: bool = bool(membership.get("is_lifetime"))

    # Step 1: get or create the access record (idempotent) ----------------
    record = await ca.get_access_by_membership_and_channel(membership_id, channel_id)
    if record is None:
        try:
            record = await ca.create_access_record(
                membership_id=membership_id,
                user_id=user_id,
                product_id=membership["product_id"],
                product_name=product_name,
                plan_id=membership.get("plan_id") or membership["_id"],  # fallback
                plan_name=plan_name,
                channel_id=channel_id,
                channel_title=channel_data.get("channel_title", ""),
                membership_started_at=membership.get("created_at", datetime.now(timezone.utc)),
                membership_expires_at=expires_at,
                is_lifetime=is_lifetime,
            )
        except RuntimeError:
            # A parallel fulfill call beat us — reload the existing record.
            record = await ca.get_access_by_membership_and_channel(membership_id, channel_id)
            if record is None:
                log.error(
                    "channel_service: could not get or create access record for user %s channel %s",
                    _mask_uid(user_id),
                    channel_id,
                )
                return

    access_id: str = record["access_id"]

    # Step 1b: handle stale records from a previous membership cycle ------
    # CRITICAL FIX: if the record was previously delivered (access_message_sent=True)
    # but is now in a terminal state (revoked/expired/permission_error), the
    # previous cycle has ended and the user has re-purchased.  Reset the record
    # so a fresh invite link and delivery message are generated.
    if record.get("access_message_sent"):
        record_status = record.get("status", "")
        if record_status in _TERMINAL_ACCESS_STATUSES:
            log.info(
                "channel_service: access %s is in terminal state '%s' for user %s; "
                "resetting for new membership cycle.",
                _mask_access_id(access_id),
                record_status,
                _mask_uid(user_id),
            )
            await ca.reset_access_record_for_renewal(
                access_id,
                membership_expires_at=expires_at,
                is_lifetime=is_lifetime,
                membership_started_at=membership.get("started_at", membership.get("created_at", datetime.now(timezone.utc))),
                plan_id=membership.get("plan_id") or membership["_id"],
                plan_name=plan_name,
            )
            # Reload the reset record so the rest of the function sees the fresh state.
            record = await ca.get_access_by_membership_and_channel(membership_id, channel_id)
            if record is None:
                log.error(
                    "channel_service: access record disappeared after reset for user %s channel %s.",
                    _mask_uid(user_id),
                    channel_id,
                )
                return
            access_id = record["access_id"]
        else:
            # Still in an active delivery state — genuinely already delivered.
            # This covers waiting_join_request, join_requested, approved, delivery_failed.
            # No action needed; delivery is either in progress or complete.
            return

    # Step 2: create invite link if not yet created -----------------------
    if not record.get("invite_link"):
        invite_link = await _create_invite_link(
            client,
            access_id=access_id,
            channel_id=channel_id,
            expires_at=expires_at,
            is_lifetime=is_lifetime,
        )
        if invite_link is None:
            return  # logged in _create_invite_link
        # invite_link already saved inside _create_invite_link
        record = await ca.get_access_by_membership_and_channel(membership_id, channel_id)
        if record is None:
            return

    # Step 3: send delivery message ---------------------------------------
    link_url: Optional[str] = record.get("invite_link")
    if not link_url:
        log.error(
            "channel_service: invite link missing for access %s; cannot deliver.",
            _mask_access_id(access_id),
        )
        return

    support_url = _settings_db.build_support_url(settings_doc)
    expiry_text = "Lifetime" if is_lifetime else (
        expires_at.strftime("%d %b %Y, %H:%M UTC") if expires_at else "N/A"
    )

    text = (
        "<b>ᴘʀᴇᴍɪᴜᴍ ᴀᴄᴄᴇss</b>\n\n"
        f"<b>Product:</b> {safe_text(product_name)}\n"
        f"<b>Plan:</b> {safe_text(plan_name)}\n"
        f"<b>Valid Until:</b> {safe_text(expiry_text)}\n\n"
        "Open the channel link and send a join request.\n\n"
        "After sending the join request, return here and press "
        "<b>Click Here To Approve</b>."
    )

    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("ᴊᴏɪɴ ᴄʜᴀɴɴᴇʟ", url=link_url)],
        [InlineKeyboardButton(
            "ᴄʟɪᴄᴋ ʜᴇʀᴇ ᴛᴏ ᴀᴘᴘʀᴏᴠᴇ",
            callback_data=f"chaccess:approve:{access_id}",
        )],
    ]
    if support_url:
        buttons.append([InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", url=support_url)])

    try:
        msg = await client.send_message(
            user_id,
            text,
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    except FloodWait as fw:
        await ca.mark_delivery_failed(
            access_id,
            error_text=f"FloodWait:{fw.value}",
            next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=fw.value + 5),
        )
        return
    except (RPCError, ValueError, TypeError, OSError) as exc:
        await ca.mark_delivery_failed(
            access_id,
            error_text=type(exc).__name__,
            next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=_DELIVERY_RETRY_SECONDS),
        )
        log.warning(
            "channel_service: could not send delivery message to user %s (%s).",
            _mask_uid(user_id),
            type(exc).__name__,
        )
        return

    await ca.mark_delivery_sent(access_id, chat_id=msg.chat.id, message_id=msg.id)
    log.info(
        "channel_service: access delivered to user %s, access %s.",
        _mask_uid(user_id),
        _mask_access_id(access_id),
    )


async def _create_invite_link(
    client: Client,
    *,
    access_id: str,
    channel_id: int,
    expires_at: Optional[datetime],
    is_lifetime: bool,
) -> Optional[str]:
    """Create a one-time join-request invite link and persist it.

    Returns the link URL on success, None on failure (already logged).
    The link URL is never logged.
    """
    link_name = f"AC-{access_id[:4].upper()}"
    expire_date: Optional[datetime] = None
    if not is_lifetime and expires_at is not None:
        expire_date = expires_at

    try:
        link_obj = await client.create_chat_invite_link(
            chat_id=channel_id,
            creates_join_request=True,
            expire_date=expire_date,
            name=link_name,
        )
        link_url: str = link_obj.invite_link
    except FloodWait as fw:
        log.warning(
            "channel_service: FloodWait %ss creating invite link for access %s.",
            fw.value,
            _mask_access_id(access_id),
        )
        await ca.mark_delivery_failed(
            access_id,
            error_text=f"FloodWait:{fw.value}",
            next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=fw.value + 5),
        )
        return None
    except (RPCError, ValueError, TypeError, OSError) as exc:
        log.warning(
            "channel_service: could not create invite link for access %s (%s).",
            _mask_access_id(access_id),
            type(exc).__name__,
        )
        await ca.mark_delivery_failed(
            access_id,
            error_text=type(exc).__name__,
            next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=_DELIVERY_RETRY_SECONDS),
        )
        return None

    link_expires_at = expire_date  # may be None for lifetime
    await ca.mark_invite_link_stored(
        access_id,
        invite_link=link_url,
        invite_link_name=link_name,
        invite_link_expires_at=link_expires_at,
    )
    return link_url


def _mask_uid(user_id: int) -> str:
    s = str(user_id)
    return f"****{s[-4:]}" if len(s) >= 4 else "****"


# ---------------------------------------------------------------------------
# Approval callback
# ---------------------------------------------------------------------------

async def handle_approve_callback(
    client: Client,
    callback_query: CallbackQuery,
    access_id: str,
) -> None:
    """Handle the 'ᴄʟɪᴄᴋ ʜᴇʀᴇ ᴛᴏ ᴀᴘᴘʀᴏᴠᴇ' callback.

    Loads the access record by safe token only.  Never trusts user_id,
    channel_id, product_id, or membership_id from the callback payload.
    """
    from database import memberships as _memberships
    from pyrogram.errors import UserAlreadyParticipant

    caller_id: int = callback_query.from_user.id

    # 1. Load record by safe token.
    record = await ca.get_access_by_id(access_id)
    if record is None:
        await _answer(callback_query, "ᴀᴄᴄᴇss ʀᴇᴄᴏʀᴅ ɴᴏᴛ ғᴏᴜɴᴅ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.", show_alert=True)
        return

    # 2. Verify caller owns the record.
    if record["user_id"] != caller_id:
        await _answer(callback_query, "ᴛʜɪs ᴀᴄᴄᴇss ʟɪɴᴋ ᴅᴏᴇs ɴᴏᴛ ʙᴇʟᴏɴɢ ᴛᴏ ʏᴏᴜʀ ᴀᴄᴄᴏᴜɴᴛ.", show_alert=True)
        return

    status = record.get("status", "")
    channel_id: int = record["channel_id"]

    # 3. Already approved.
    if status == "approved":
        await _answer(callback_query, "ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ɪs ᴀʟʀᴇᴀᴅʏ ᴀᴄᴛɪᴠᴇ.", show_alert=True)
        return

    # 4. Check membership validity.
    membership = await _memberships.get_membership(caller_id, record["product_id"])
    now = datetime.now(timezone.utc)
    if membership is None or not _memberships.is_active(membership, now=now):
        # Membership expired — edit message to expired notice.
        await _edit_expired_message(client, callback_query, record)
        await _answer(callback_query)
        return

    # 5. Revoked / terminal states.
    if status in ("revoked", "expired", "permission_error"):
        await _answer(callback_query, "ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴀᴄᴛɪᴠᴇ.", show_alert=True)
        return

    # 6. No pending join request.
    if status == "waiting_join_request":
        await _answer(
            callback_query,
            "First open the channel link and send a join request.",
            show_alert=True,
        )
        return

    if status not in ("join_requested", "approved"):
        await _answer(callback_query, "First open the channel link and send a join request.", show_alert=True)
        return

    # 7. Verify bot still has permissions.
    try:
        me = client.me or await client.get_me()
        bot_member = await client.get_chat_member(channel_id, me.id)
        if bot_member.status != ChatMemberStatus.ADMINISTRATOR:
            raise ChatAdminRequired
        privileges = bot_member.privileges
        if not (privileges and privileges.can_invite_users and privileges.can_restrict_members):
            raise ChatAdminRequired
    except (ChatAdminRequired, RPCError, ValueError, TypeError, OSError):
        await ca.mark_permission_error(access_id, reason="Bot lost admin permissions during approval.")
        settings_doc = await _settings_db.get_settings()
        support_url = _settings_db.build_support_url(settings_doc)
        msg_text = "ᴀᴄᴄᴇss ᴀᴘᴘʀᴏᴠᴀʟ ᴜɴᴀᴠᴀɪʟᴀʙʟᴇ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ."
        await _answer(callback_query, msg_text, show_alert=True)
        return

    # 8. Approve the join request.
    try:
        await client.approve_chat_join_request(channel_id, caller_id)
    except UserAlreadyParticipant:
        pass  # Already a member — treat as approved.
    except FloodWait as fw:
        wait = min(fw.value, _MAX_FLOOD_WAIT)
        import asyncio
        await asyncio.sleep(wait)
        try:
            await client.approve_chat_join_request(channel_id, caller_id)
        except (RPCError, ValueError, TypeError, OSError) as exc:
            await _answer(callback_query, "ᴀᴘᴘʀᴏᴠᴀʟ ғᴀɪʟᴇᴅ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.", show_alert=True)
            log.warning(
                "channel_service: approve_chat_join_request failed for access %s (%s).",
                _mask_access_id(access_id),
                type(exc).__name__,
            )
            return
    except (RPCError, ValueError, TypeError, OSError) as exc:
        # join_request not found or already handled.
        err_name = type(exc).__name__
        if "join_request" in err_name.lower() or "USER_ALREADY" in str(exc).upper():
            pass  # treat as already approved
        else:
            await _answer(callback_query, "ᴀᴘᴘʀᴏᴠᴀʟ ғᴀɪʟᴇᴅ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.", show_alert=True)
            log.warning(
                "channel_service: approve_chat_join_request failed for access %s (%s).",
                _mask_access_id(access_id),
                type(exc).__name__,
            )
            return

    # 9. Mark approved and edit the message.
    await ca.mark_approved(access_id)
    await _edit_approved_message(client, callback_query, record)
    await _answer(callback_query)
    log.info(
        "channel_service: access approved for user %s, access %s.",
        _mask_uid(caller_id),
        _mask_access_id(access_id),
    )


async def _answer(
    callback_query: CallbackQuery,
    text: Optional[str] = None,
    *,
    show_alert: bool = False,
) -> None:
    try:
        await callback_query.answer(text=text, show_alert=show_alert)
    except (RPCError, ValueError, TypeError, OSError):
        pass


async def _edit_approved_message(
    client: Client,
    callback_query: CallbackQuery,
    record: dict[str, Any],
) -> None:
    settings_doc = await _settings_db.get_settings()
    support_url = _settings_db.build_support_url(settings_doc)
    expires_at = record.get("membership_expires_at")
    is_lifetime = bool(record.get("is_lifetime"))
    expiry_text = "Lifetime" if is_lifetime else (
        expires_at.strftime("%d %b %Y, %H:%M UTC") if expires_at else "N/A"
    )
    text = (
        "<b>ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ɢʀᴀɴᴛᴇᴅ</b>\n\n"
        f"<b>Product:</b> {safe_text(record.get('product_name', ''))}\n"
        f"<b>Plan:</b> {safe_text(record.get('plan_name', ''))}\n"
        f"<b>Valid Until:</b> {safe_text(expiry_text)}\n\n"
        "Your channel access is active."
    )
    invite_link: Optional[str] = record.get("invite_link")
    buttons: list[list[InlineKeyboardButton]] = []
    if invite_link:
        buttons.append([InlineKeyboardButton("ᴏᴘᴇɴ ᴄʜᴀɴɴᴇʟ", url=invite_link)])
    if support_url:
        buttons.append([InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", url=support_url)])

    msg = callback_query.message
    if msg is None:
        return
    try:
        await msg.edit_text(text, reply_markup=InlineKeyboardMarkup(buttons) if buttons else None)
    except (RPCError, ValueError, TypeError, OSError):
        pass


async def _edit_expired_message(
    client: Client,
    callback_query: CallbackQuery,
    record: dict[str, Any],
) -> None:
    settings_doc = await _settings_db.get_settings()
    support_url = _settings_db.build_support_url(settings_doc)
    text = (
        "<b>ᴘʀᴇᴍɪᴜᴍ ᴇxᴘɪʀᴇᴅ</b>\n\n"
        f"<b>Product:</b> {safe_text(record.get('product_name', ''))}\n\n"
        "Your channel access has expired."
    )
    buttons: list[list[InlineKeyboardButton]] = []
    if support_url:
        buttons.append([InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", url=support_url)])

    msg = callback_query.message
    if msg is None:
        return
    try:
        await msg.edit_text(
            text,
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
        )
    except (RPCError, ValueError, TypeError, OSError):
        pass
