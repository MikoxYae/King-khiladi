"""Channel access service: validation, invite-link creation, delivery, and approval.

This module handles the complete lifecycle of a channel access entitlement:

1.  Admin configures a product's access channel (validation).
2.  After premium activation, a channel access record is created and the
    user receives a one-time delivery message (deliver_channel_access).
3.  The buyer taps the single channel button and sends a join request.
4.  The bot verifies the entitlement and auto-approves that exact buyer.
    The old manual approval callback remains only for already-sent legacy
    messages.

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
from utils import format_ist, mask_order_id, safe_text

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


class _UnbanOutcome:
    """Result of :func:`_try_unban_user`.

    - ``ok=True``                     → confirmed not banned, or successfully unbanned.
    - ``ok=False, permission_error=True``  → bot lacks permission / bad peer; must not
      proceed to link/message delivery (fail closed).
    - ``ok=False, permission_error=False`` → transient/uncertain RPC failure
      (e.g. FloodWait exhausted); retryable, must not proceed this attempt.
    """

    def __init__(self, ok: bool, *, permission_error: bool = False, detail: str = "") -> None:
        self.ok = ok
        self.permission_error = permission_error
        self.detail = detail


async def _try_unban_user(
    client: Client,
    *,
    channel_id: int,
    user_id: int,
) -> _UnbanOutcome:
    """Check ban status and unban the user from a channel if, and only if,
    they are confirmed banned — before any new invite link is generated.

    This handles the repeat-purchase case where the user was previously
    ban+unbanned during expiry cleanup, but it must never blindly call
    ``unban_chat_member`` without first confirming the user is actually
    banned via ``get_chat_member`` — a blind unban call can silently no-op
    for reasons other than "not banned" (e.g. a bad peer or a transient RPC
    hiccup) and delivery must not proceed on unverified ground.

    Returns an ``_UnbanOutcome``:
    - Not a member / never banned / confirmed not banned → ``ok=True``.
    - Confirmed ``BANNED`` and the unban call succeeds → ``ok=True``.
    - ``ChatAdminRequired``/``PeerIdInvalid`` at any step → ``ok=False,
      permission_error=True`` (bot lacks permission or channel misconfigured;
      block delivery and let the caller notify admins/log channel).
    - ``FloodWait`` (after one bounded retry) or any other RPC/transport
      error → ``ok=False, permission_error=False`` (retryable; caller should
      persist a ``delivery_failed`` state with ``next_delivery_retry_at``
      rather than silently continuing on an unknown ban state).
    """
    import asyncio as _asyncio

    async def _get_status() -> Optional[ChatMemberStatus]:
        member = await client.get_chat_member(channel_id, user_id)
        return member.status

    try:
        status = await _get_status()
    except UserNotParticipant:
        return _UnbanOutcome(ok=True)  # never joined — nothing to unban
    except (ChatAdminRequired, PeerIdInvalid) as exc:
        log.error(
            "channel_service: cannot check ban status for user %s in channel %s (%s); "
            "bot may lack permissions.",
            _mask_uid(user_id),
            channel_id,
            type(exc).__name__,
        )
        return _UnbanOutcome(ok=False, permission_error=True, detail=type(exc).__name__)
    except FloodWait as fw:
        wait = min(fw.value, _MAX_FLOOD_WAIT)
        await _asyncio.sleep(wait)
        try:
            status = await _get_status()
        except UserNotParticipant:
            return _UnbanOutcome(ok=True)
        except (ChatAdminRequired, PeerIdInvalid) as exc:
            return _UnbanOutcome(ok=False, permission_error=True, detail=type(exc).__name__)
        except (RPCError, ValueError, TypeError, OSError) as exc:
            return _UnbanOutcome(ok=False, detail=type(exc).__name__)
    except (RPCError, ValueError, TypeError, OSError) as exc:
        # Uncertain outcome — do not assume "not banned"; treat as retryable.
        return _UnbanOutcome(ok=False, detail=type(exc).__name__)

    if status != ChatMemberStatus.BANNED:
        return _UnbanOutcome(ok=True)  # confirmed not banned — nothing to do

    try:
        await client.unban_chat_member(channel_id, user_id)
        log.info(
            "channel_service: unbanned user %s in channel %s before re-delivery.",
            _mask_uid(user_id),
            channel_id,
        )
        return _UnbanOutcome(ok=True)
    except (ChatAdminRequired, PeerIdInvalid) as exc:
        log.error(
            "channel_service: cannot unban user %s from channel %s (%s); "
            "bot may lack permissions.",
            _mask_uid(user_id),
            channel_id,
            type(exc).__name__,
        )
        return _UnbanOutcome(ok=False, permission_error=True, detail=type(exc).__name__)
    except FloodWait as fw:
        wait = min(fw.value, _MAX_FLOOD_WAIT)
        await _asyncio.sleep(wait)
        try:
            await client.unban_chat_member(channel_id, user_id)
            return _UnbanOutcome(ok=True)
        except (RPCError, ValueError, TypeError, OSError) as exc:
            return _UnbanOutcome(ok=False, detail=type(exc).__name__)
    except (RPCError, ValueError, TypeError, OSError) as exc:
        return _UnbanOutcome(ok=False, detail=type(exc).__name__)


async def deliver_product_channel_access(
    client: Client,
    *,
    membership: dict[str, Any],
    product_name: str,
    plan_name: str,
    channel_data: dict[str, Any],
    settings_doc: dict[str, Any],
    order_id: Optional[str] = None,
    channel_role: str = "main",
) -> bool:
    """Central helper for all premium channel access delivery. This is the
    only entry point payment fulfillment paths and the retry sweep should
    call — do not call the internal link/message helper directly.

    Ordering, and why it matters
    -----------------------------
    1.  Get-or-create the access record and decide whether ``order_id``
        continues the current cycle (resume/idempotent retry) or starts a
        new one (renewal/re-purchase) — see ``database/channel_access.py``'s
        "Delivery cycles" docs. A record already genuinely delivered in the
        *current* cycle (status in waiting_join_request/join_requested/
        approved) is a true no-op only when ``order_id`` matches
        ``cycle_order_id``; a terminal status (revoked/expired/
        permission_error) always needs re-delivery on resume, never a no-op.
    2.  Acquire a short delivery claim (lease) on the record. This makes the
        whole delivery attempt exclusive: a concurrent retry for the same
        record (webhook vs. sweep) must not run the ban-check/unban and
        link/message steps twice.
    3.  Only once the claim is held: check the user's actual ban status via
        ``get_chat_member`` and unban only if confirmed banned. A permission
        failure here must block link generation entirely (fail closed) —
        never fall through to creating a link for a channel we can't
        actually manage. A transient/uncertain RPC outcome is persisted as
        ``delivery_failed`` with ``next_delivery_retry_at`` so the sweep
        retries the whole thing (including this unban step) later.
    4.  Only if the unban step succeeded (or was unnecessary): proceed to
        the existing invite-link + message delivery logic.
    5.  Release the claim in a ``finally`` so a raised exception never
        leaves a record stuck un-retryable until the lease naturally expires.

    Idempotency
    -----------
    - A record already delivered in the *current* cycle is never redelivered.
    - A different ``order_id`` always starts a fresh cycle (new access_id,
      fresh invite link and message) regardless of the old record's status.

    Error handling
    --------------
    Premium membership is NEVER rolled back due to channel delivery failure.
    Callers must catch any exception from this function independently.
    """
    channel_role = "backup" if channel_role == "backup" else "main"
    channel_id: int = channel_data["channel_id"]
    membership_id = membership["_id"]
    user_id: int = membership["user_id"]
    expires_at: Optional[datetime] = membership.get("expires_at")
    is_lifetime: bool = bool(membership.get("is_lifetime"))
    plan_id = membership.get("plan_id") or membership["_id"]
    membership_started_at = membership.get("started_at", membership.get("created_at", datetime.now(timezone.utc)))

    # Step 1: get-or-create the record and resolve cycle identity ---------
    record = await ca.get_access_by_membership_and_channel(membership_id, channel_id)
    if record is None:
        try:
            record = await ca.create_access_record(
                membership_id=membership_id,
                user_id=user_id,
                product_id=membership["product_id"],
                product_name=product_name,
                plan_id=plan_id,
                plan_name=plan_name,
                channel_id=channel_id,
                channel_title=channel_data.get("channel_title", ""),
                channel_role=channel_role,
                membership_started_at=membership_started_at,
                membership_expires_at=expires_at,
                is_lifetime=is_lifetime,
                order_id=order_id,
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
                return False

    access_id: str = record["access_id"]
    if record.get("channel_role") != channel_role:
        await ca._update(access_id, {"channel_role": channel_role})
        record["channel_role"] = channel_role
    same_order = order_id is not None and record.get("cycle_order_id") == order_id

    if order_id is not None and not same_order:
        # Different order than the record's current cycle — always start a
        # new cycle, regardless of the old record's status. Best-effort
        # revoke the old invite link first (uses the still-valid old
        # access_id/channel_id from `record`), then reset the DB state.
        old_invite_link = record.get("invite_link")
        if old_invite_link:
            try:
                await client.revoke_chat_invite_link(channel_id, old_invite_link)
            except (RPCError, ValueError, TypeError, OSError) as exc:
                log.warning(
                    "channel_service: could not revoke previous invite link for access %s (%s).",
                    _mask_access_id(access_id),
                    type(exc).__name__,
                )
        new_record = await ca.start_new_cycle(
            access_id,
            order_id=order_id,
            membership_expires_at=expires_at,
            is_lifetime=is_lifetime,
            membership_started_at=membership_started_at,
            plan_id=plan_id,
            plan_name=plan_name,
        )
        if new_record is None:
            log.error(
                "channel_service: access record disappeared while starting new cycle for user %s channel %s.",
                _mask_uid(user_id),
                channel_id,
            )
            return False
        record = new_record
        access_id = record["access_id"]
    elif record.get("access_message_sent"):
        status = record.get("status", "")
        if status not in _TERMINAL_ACCESS_STATUSES:
            # Genuinely already delivered in the current cycle — true no-op.
            # A second channel may have been delivered separately earlier;
            # best-effort merge both buttons into one buyer access card.
            await _maybe_merge_product_channel_messages(
                client,
                membership=membership,
                settings_doc=settings_doc,
            )
            return False
        # Terminal status on a same-order resume: the previous delivery
        # attempt ended badly (e.g. revoked by an expiry sweep race, or a
        # permission error) and must be retried, not treated as done.

    # Step 2: acquire an exclusive delivery claim before touching Telegram -
    got_claim = await ca.acquire_delivery_claim(access_id)
    if not got_claim:
        log.info(
            "channel_service: delivery already in progress for access %s; skipping duplicate attempt.",
            _mask_access_id(access_id),
        )
        return False

    delivered = False
    try:
        if order_id is not None and same_order:
            await ca.touch_cycle(access_id)

        # Step 3: verify ban status and unban only if actually banned ------
        unban_outcome = await _try_unban_user(client, channel_id=channel_id, user_id=user_id)
        if not unban_outcome.ok:
            if unban_outcome.permission_error:
                await ca.mark_permission_error(
                    access_id,
                    reason=f"Unban check failed: {unban_outcome.detail}",
                )
                log.error(
                    "channel_service: permission error unbanning user %s in channel %s (%s); "
                    "blocking delivery.",
                    _mask_uid(user_id),
                    channel_id,
                    unban_outcome.detail,
                )
            else:
                await ca.mark_delivery_failed(
                    access_id,
                    error_text=f"unban_check:{unban_outcome.detail}",
                    next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=_DELIVERY_RETRY_SECONDS),
                )
                log.warning(
                    "channel_service: transient failure checking/clearing ban for user %s in "
                    "channel %s (%s); will retry.",
                    _mask_uid(user_id),
                    channel_id,
                    unban_outcome.detail,
                )
            return False

        # Step 4: proceed to invite-link + message delivery ----------------
        delivered = await _deliver_link_and_message(
            client,
            record=record,
            channel_id=channel_id,
            user_id=user_id,
            product_name=product_name,
            plan_name=plan_name,
            settings_doc=settings_doc,
            expires_at=expires_at,
            is_lifetime=is_lifetime,
            channel_role=channel_role,
        )
    finally:
        await ca.release_delivery_claim(access_id)

    if delivered:
        await _maybe_merge_product_channel_messages(
            client,
            membership=membership,
            settings_doc=settings_doc,
        )
    return delivered


async def _deliver_link_and_message(
    client: Client,
    *,
    record: dict[str, Any],
    channel_id: int,
    user_id: int,
    product_name: str,
    plan_name: str,
    settings_doc: dict[str, Any],
    expires_at: Optional[datetime],
    is_lifetime: bool,
    channel_role: str,
) -> bool:
    """Generate the invite link (if missing) and send the delivery message.

    Extracted from the old ``deliver_channel_access`` so both the main
    delivery path and any future direct callers within this module share one
    idempotent implementation. Not part of the public API — always go
    through ``deliver_product_channel_access``, which holds the delivery
    claim and performs the ban check before calling this.
    """
    access_id: str = record["access_id"]

    # Step: create invite link if not yet created --------------------------
    if not record.get("invite_link"):
        invite_link = await _create_invite_link(
            client,
            access_id=access_id,
            channel_id=channel_id,
            expires_at=expires_at,
            is_lifetime=is_lifetime,
        )
        if invite_link is None:
            return False  # logged in _create_invite_link
        # invite_link already saved inside _create_invite_link
        record = await ca.get_access_by_id(access_id)
        if record is None:
            return False

    # Step: send delivery message -------------------------------------------
    link_url: Optional[str] = record.get("invite_link")
    if not link_url:
        log.error(
            "channel_service: invite link missing for access %s; cannot deliver.",
            _mask_access_id(access_id),
        )
        return False

    # Build the post-payment access card from the immutable order snapshot.
    # This restores the buyer-facing details that must accompany the channel
    # button: purchased amount/duration, activation time and final membership
    # expiry.  On a retry, cycle_order_id still points to the same paid order,
    # so the message remains deterministic and does not depend on a live plan.
    order_doc = None
    cycle_order_id = record.get("cycle_order_id")
    if cycle_order_id:
        try:
            from database import orders as _orders_db
            order_doc = await _orders_db.get_order_by_order_id(cycle_order_id)
        except Exception:  # noqa: BLE001
            log.exception(
                "channel_service: could not load order snapshot for access %s; "
                "using access-record fallbacks.",
                _mask_access_id(access_id),
            )

    amount = order_doc.get("amount") if order_doc else None
    duration_days = order_doc.get("duration_days") if order_doc else None
    activated_at = (
        (order_doc.get("paid_at") if order_doc else None)
        or (order_doc.get("fulfilled_at") if order_doc else None)
        or record.get("cycle_started_at")
        or record.get("membership_started_at")
        or datetime.now(timezone.utc)
    )
    order_id_text = (
        (order_doc.get("order_id") if order_doc else None)
        or cycle_order_id
        or "-"
    )

    channel_title = record.get("channel_title") or str(channel_id)
    expiry_text = "ʟɪғᴇᴛɪᴍᴇ" if is_lifetime else format_ist(expires_at)
    duration_text = (
        "ʟɪғᴇᴛɪᴍᴇ"
        if is_lifetime
        else f"{duration_days} ᴅᴀʏs" if duration_days is not None else "-"
    )
    amount_text = f"₹{amount}" if amount is not None else "-"
    activated_text = format_ist(activated_at)

    role_text = "ʙᴀᴄᴋᴜᴘ" if channel_role == "backup" else "ᴍᴀɪɴ"
    details = "\n".join([
        f"<b>ᴄʜᴀɴɴᴇʟ ᴛʏᴘᴇ:</b> {role_text}",
        f"<b>ᴄʜᴀɴɴᴇʟ:</b> {safe_text(channel_title)}",
        f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {safe_text(product_name)}",
        f"<b>ᴘʟᴀɴ:</b> {safe_text(plan_name)}",
        f"<b>ᴀᴍᴏᴜɴᴛ:</b> {safe_text(amount_text)}",
        f"<b>ᴅᴜʀᴀᴛɪᴏɴ:</b> {safe_text(duration_text)}",
        f"<b>ᴀᴄᴛɪᴠᴀᴛᴇᴅ:</b> {safe_text(activated_text)}",
        f"<b>ᴇxᴘɪʀᴇs:</b> {safe_text(expiry_text)}",
        f"<b>ᴏʀᴅᴇʀ ɪᴅ:</b> {safe_text(order_id_text)}",
    ])

    access_line = (
        "<b>ʏᴏᴜʀ ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ɪs ʀᴇᴀᴅʏ.</b>\n"
        "ᴋᴇᴇᴘ ᴛʜɪs ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ ғᴏʀ sᴀғᴇᴛʏ ɪғ ᴛʜᴇ ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ ɢᴏᴇs ᴅᴏᴡɴ."
        if channel_role == "backup"
        else (
            "<b>ʏᴏᴜʀ ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ɪs ʀᴇᴀᴅʏ.</b>\n"
            "ᴛᴀᴘ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ᴏᴘᴇɴ ʏᴏᴜʀ ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ."
        )
    )
    text = (
        "<b>ᴘʀᴇᴍɪᴜᴍ ᴀᴄᴛɪᴠᴀᴛᴇᴅ</b>\n\n"
        "<blockquote>" + details + "</blockquote>\n\n"
        + access_line
    )

    button_label = "ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ" if channel_role == "backup" else "ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ"
    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(button_label, url=link_url)],
    ]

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
        return False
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
        return False

    await ca.mark_delivery_sent(access_id, chat_id=msg.chat.id, message_id=msg.id)
    log.info(
        "channel_service: access delivered to user %s, access %s.",
        _mask_uid(user_id),
        _mask_access_id(access_id),
    )
    return True


async def _maybe_merge_product_channel_messages(
    client: Client,
    *,
    membership: dict[str, Any],
    settings_doc: dict[str, Any],
) -> None:
    """Merge main + backup access into one buyer-facing message when possible.

    Main and backup remain separate access records/invite links in MongoDB, so
    join-request approval, expiry, retry and revocation stay independent.  The
    UI layer simply points both records at one message containing two buttons.

    This is deliberately best-effort: a failure to merge never invalidates
    either entitlement.  If one channel is delivered later by the retry sweep,
    the helper runs again and can merge the cards at that time.
    """
    del settings_doc  # reserved for future card additions (e.g. support button)

    try:
        from database import catalog as _catalog
        from database import orders as _orders_db

        product = await _catalog.get_product_by_id(membership["product_id"])
        if product is None or product.get("deleted"):
            return

        # Merge only access records belonging to the CURRENT paid order.
        # This is essential now that backup is plan-level: an older premium
        # plan may have had backup while a newer/main-only plan does not.
        cycle_order_id = membership.get("last_order_id")
        if not cycle_order_id or str(cycle_order_id).startswith("manual:"):
            return

        main_record = await ca.get_access_by_membership_role_and_order(
            membership["_id"], "main", cycle_order_id
        )
        backup_record = await ca.get_access_by_membership_role_and_order(
            membership["_id"], "backup", cycle_order_id
        )
        if not main_record or not backup_record:
            return

        main_id = main_record.get("channel_id")
        backup_id = backup_record.get("channel_id")
        if not main_id or not backup_id or int(main_id) == int(backup_id):
            return

        ready_statuses = {"waiting_join_request", "join_requested", "approved"}
        for rec in (main_record, backup_record):
            if (
                not rec.get("access_message_sent")
                or rec.get("status") not in ready_statuses
                or not rec.get("invite_link")
                or not rec.get("access_message_chat_id")
                or not rec.get("access_message_id")
            ):
                return

        # Use the current order as the canonical purchase snapshot.
        order_doc = None
        if cycle_order_id:
            try:
                order_doc = await _orders_db.get_order_by_order_id(cycle_order_id)
            except Exception:  # noqa: BLE001
                log.exception(
                    "channel_service: could not load order while merging main/backup access for %s.",
                    _mask_access_id(main_record.get("access_id", "")),
                )

        amount = order_doc.get("amount") if order_doc else None
        duration_days = order_doc.get("duration_days") if order_doc else None
        activated_at = (
            (order_doc.get("paid_at") if order_doc else None)
            or (order_doc.get("fulfilled_at") if order_doc else None)
            or main_record.get("cycle_started_at")
            or main_record.get("membership_started_at")
            or datetime.now(timezone.utc)
        )
        order_id_text = (
            (order_doc.get("order_id") if order_doc else None)
            or cycle_order_id
            or "-"
        )
        is_lifetime = bool(membership.get("is_lifetime"))
        expires_at = membership.get("expires_at")
        expiry_text = "ʟɪғᴇᴛɪᴍᴇ" if is_lifetime else format_ist(expires_at)
        duration_text = (
            "ʟɪғᴇᴛɪᴍᴇ"
            if is_lifetime
            else f"{duration_days} ᴅᴀʏs" if duration_days is not None else "-"
        )
        amount_text = f"₹{amount}" if amount is not None else "-"
        activated_text = format_ist(activated_at)
        product_name = main_record.get("product_name") or product.get("name") or "Premium"
        plan_name = main_record.get("plan_name") or backup_record.get("plan_name") or "Premium"
        main_cfg = product.get("access_channel") or {}
        main_title = main_record.get("channel_title") or main_cfg.get("channel_title") or str(main_id)
        backup_title = backup_record.get("channel_title") or str(backup_id)

        details = "\n".join(
            [
                f"<b>ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ:</b> {safe_text(main_title)}",
                f"<b>ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ:</b> {safe_text(backup_title)}",
                f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {safe_text(product_name)}",
                f"<b>ᴘʟᴀɴ:</b> {safe_text(plan_name)}",
                f"<b>ᴀᴍᴏᴜɴᴛ:</b> {safe_text(amount_text)}",
                f"<b>ᴅᴜʀᴀᴛɪᴏɴ:</b> {safe_text(duration_text)}",
                f"<b>ᴀᴄᴛɪᴠᴀᴛᴇᴅ:</b> {safe_text(activated_text)}",
                f"<b>ᴇxᴘɪʀᴇs:</b> {safe_text(expiry_text)}",
                f"<b>ᴏʀᴅᴇʀ ɪᴅ:</b> {safe_text(order_id_text)}",
            ]
        )
        text = (
            "<b>ᴘʀᴇᴍɪᴜᴍ ᴀᴄᴛɪᴠᴀᴛᴇᴅ</b>\n\n"
            "<blockquote>" + details + "</blockquote>\n\n"
            "<b>ʏᴏᴜʀ ᴍᴀɪɴ + ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ɪs ʀᴇᴀᴅʏ.</b>\n"
            "ᴊᴏɪɴ ʙᴏᴛʜ ᴄʜᴀɴɴᴇʟs. ɪғ ᴛʜᴇ ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ ɢᴏᴇs ᴅᴏᴡɴ, ʏᴏᴜʀ ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss ɪs ᴀʟʀᴇᴀᴅʏ ʀᴇᴀᴅʏ."
        )
        keyboard = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ", url=main_record["invite_link"])],
                [InlineKeyboardButton("ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ", url=backup_record["invite_link"])],
            ]
        )

        # Prefer the main channel's message as the permanent combined card.
        targets = [main_record, backup_record]
        target = None
        for candidate in targets:
            try:
                await client.edit_message_text(
                    chat_id=candidate["access_message_chat_id"],
                    message_id=candidate["access_message_id"],
                    text=text,
                    reply_markup=keyboard,
                )
                target = candidate
                break
            except (RPCError, ValueError, TypeError, OSError):
                continue

        if target is None:
            return

        target_chat_id = target["access_message_chat_id"]
        target_message_id = target["access_message_id"]

        # Remove the second temporary delivery card only after the combined
        # card exists.  Ignore failures so access never depends on cleanup.
        for other in targets:
            other_chat_id = other.get("access_message_chat_id")
            other_message_id = other.get("access_message_id")
            if (
                not other_chat_id
                or not other_message_id
                or (other_chat_id == target_chat_id and other_message_id == target_message_id)
            ):
                continue
            try:
                await client.delete_messages(other_chat_id, other_message_id)
            except (RPCError, ValueError, TypeError, OSError):
                pass

        now = datetime.now(timezone.utc)
        shared_message_fields = {
            "access_message_sent": True,
            "access_message_chat_id": target_chat_id,
            "access_message_id": target_message_id,
            "access_message_sent_at": target.get("access_message_sent_at") or now,
        }
        for rec in (main_record, backup_record):
            await ca._update(rec["access_id"], shared_message_fields)

        log.info(
            "channel_service: merged main+backup access card for user %s.",
            _mask_uid(membership["user_id"]),
        )
    except Exception:  # noqa: BLE001
        # UI merging is never allowed to block a paid entitlement.
        log.exception("channel_service: main/backup access-card merge failed; keeping separate cards.")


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
# Automatic join-request approval for the single-button access flow
# ---------------------------------------------------------------------------

async def auto_approve_join_request(client: Client, record: dict[str, Any]) -> bool:
    """Approve an authorized buyer's join request immediately.

    New Premium Access messages contain only one URL button.  Telegram still
    emits a join request because the managed invite uses
    ``creates_join_request=True``; this helper validates that the matching
    premium membership is still active and approves that request without a
    second callback button.

    Returns True once the record is marked approved.  Old messages with the
    manual approval button continue to work through ``handle_approve_callback``.
    """
    from database import memberships as _memberships
    from pyrogram.errors import UserAlreadyParticipant

    access_id: str = record["access_id"]
    user_id: int = record["user_id"]
    channel_id: int = record["channel_id"]

    membership = await _memberships.get_membership(user_id, record["product_id"])
    if membership is None or not _memberships.is_active(membership):
        log.info(
            "channel_service: not auto-approving expired access %s for user %s.",
            _mask_access_id(access_id),
            _mask_uid(user_id),
        )
        return False

    try:
        await client.approve_chat_join_request(channel_id, user_id)
    except UserAlreadyParticipant:
        pass
    except FloodWait as fw:
        import asyncio as _asyncio

        wait = min(fw.value, _MAX_FLOOD_WAIT)
        await _asyncio.sleep(wait)
        try:
            await client.approve_chat_join_request(channel_id, user_id)
        except UserAlreadyParticipant:
            pass
        except (RPCError, ValueError, TypeError, OSError) as exc:
            log.warning(
                "channel_service: auto approval retry failed for access %s (%s).",
                _mask_access_id(access_id),
                type(exc).__name__,
            )
            return False
    except (ChatAdminRequired, PeerIdInvalid) as exc:
        await ca.mark_permission_error(
            access_id, reason=f"Auto approval permission error: {type(exc).__name__}"
        )
        log.warning(
            "channel_service: auto approval permission error for access %s (%s).",
            _mask_access_id(access_id),
            type(exc).__name__,
        )
        return False
    except (RPCError, ValueError, TypeError, OSError) as exc:
        log.warning(
            "channel_service: auto approval failed for access %s (%s).",
            _mask_access_id(access_id),
            type(exc).__name__,
        )
        return False

    await ca.mark_approved(access_id)
    log.info(
        "channel_service: access %s auto-approved for user %s.",
        _mask_access_id(access_id),
        _mask_uid(user_id),
    )
    return True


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
    expiry_text = "ʟɪғᴇᴛɪᴍᴇ" if is_lifetime else format_ist(expires_at)
    text = (
        "<b>ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ɢʀᴀɴᴛᴇᴅ</b>\n\n"
        f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {safe_text(record.get('product_name', ''))}\n"
        f"<b>ᴘʟᴀɴ:</b> {safe_text(record.get('plan_name', ''))}\n"
        f"<b>ᴠᴀʟɪᴅ ᴜɴᴛɪʟ:</b> {safe_text(expiry_text)}\n\n"
        "<b>ʏᴏᴜʀ ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ɪs ᴀᴄᴛɪᴠᴇ.</b>"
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
        f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {safe_text(record.get('product_name', ''))}\n\n"
        "<b>ʏᴏᴜʀ ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ʜᴀs ᴇxᴘɪʀᴇᴅ.</b>"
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
