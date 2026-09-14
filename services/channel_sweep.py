"""Background worker: channel access expiry and delivery retry.

Runs on a configurable interval (``CHANNEL_ACCESS_SWEEP_SECONDS``).

Each sweep tick:
1.  Finds memberships that have expired (status=active, is_lifetime=False,
    expires_at < now).
2.  Finds channel_access records for those memberships with non-revoked status.
3.  For each such record, checks whether the user has *another* active
    entitlement for the same channel (a different membership).
    - If yes → only mark the current record expired (no removal).
    - If no  → ban+unban the user, revoke the invite link, edit the access
               message to the expired notice, mark the record revoked, and
               archive to history.
4.  Retries pending channel-access deliveries (status=delivery_failed or
    pending_delivery with a past next_delivery_retry_at).
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from pyrogram import Client
from pyrogram.errors import (
    ChatAdminRequired,
    FloodWait,
    InviteHashExpired,
    InviteHashInvalid,
    PeerIdInvalid,
    RPCError,
    UserNotParticipant,
)
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import config
from database import channel_access as ca
from database import memberships as _memberships
from database import settings as _settings_db
from database.db import get_collection
from utils import safe_text

log = logging.getLogger("miko")

# Bounded retry count for permanent permission errors.
_MAX_PERM_ERROR_RETRIES = 3


class ChannelAccessSweep:
    """Owns the sweep asyncio task and lets it be started/stopped cleanly
    alongside the bot's own lifecycle."""

    def __init__(self, client: Client) -> None:
        self._client = client
        self._task: Optional[asyncio.Task] = None
        self._stopping = asyncio.Event()
        # Reconcile current product channels at startup and then every 5 min.
        # This makes channel replacement/backup propagation crash-safe without
        # hammering MongoDB/Telegram every normal 30s sweep tick.
        self._last_channel_reconcile_at: float = 0.0

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping = asyncio.Event()
        self._task = asyncio.create_task(
            self._run_loop(), name="channel-access-sweep"
        )

    async def stop(self) -> None:
        self._stopping.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._stopping = asyncio.Event()

    async def _run_loop(self) -> None:
        log.info(
            "Channel access sweep started (interval: %ss).",
            config.CHANNEL_ACCESS_SWEEP_SECONDS,
        )
        while not self._stopping.is_set():
            try:
                await self._run_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Unexpected error in channel access sweep tick; continuing.")
            try:
                await asyncio.wait_for(
                    self._stopping.wait(),
                    timeout=config.CHANNEL_ACCESS_SWEEP_SECONDS,
                )
            except asyncio.TimeoutError:
                pass

    async def _run_once(self) -> None:
        await self._sweep_expired_memberships()
        await self._retry_pending_deliveries()

        now_mono = asyncio.get_running_loop().time()
        if self._last_channel_reconcile_at == 0.0 or now_mono - self._last_channel_reconcile_at >= 300:
            self._last_channel_reconcile_at = now_mono
            await self._reconcile_current_product_channels()

    async def _reconcile_current_product_channels(self) -> None:
        """Crash-safe backup-channel propagation for active premium users."""
        try:
            from services.channel_migration import sync_all_current_product_channels
            stats = await sync_all_current_product_channels(self._client)
            if stats.get("missing") or stats.get("failed"):
                log.info(
                    "channel_sweep: current-channel reconciliation products=%s missing=%s delivered=%s failed=%s",
                    stats.get("products", 0),
                    stats.get("missing", 0),
                    stats.get("delivered", 0),
                    stats.get("failed", 0),
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("channel_sweep: current-channel reconciliation failed; will retry later.")

    # ------------------------------------------------------------------
    # Expiry sweep
    # ------------------------------------------------------------------

    async def _sweep_expired_memberships(self) -> None:
        """Find expired memberships and revoke channel access for each one."""
        now = datetime.now(timezone.utc)

        # Query memberships collection for expired, non-lifetime active memberships.
        memberships_col = get_collection("memberships")
        try:
            cursor = memberships_col.find({
                "status": "active",
                "is_lifetime": {"$ne": True},
                "expires_at": {"$lt": now},
            }, {"_id": 1})
            expired_docs = await cursor.to_list(length=500)
        except Exception:  # noqa: BLE001
            log.exception("channel_sweep: failed to query expired memberships.")
            return

        if not expired_docs:
            return

        from bson import ObjectId
        expired_ids: list[ObjectId] = [d["_id"] for d in expired_docs]

        try:
            records = await ca.list_records_for_expiry_sweep(expired_ids)
        except RuntimeError:
            log.exception("channel_sweep: failed to list expiry records.")
            return

        if not records:
            return

        log.info("channel_sweep: processing %d access record(s) for expiry.", len(records))

        for record in records:
            try:
                await self._process_expiry_record(record, expired_ids)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception(
                    "channel_sweep: error processing access %s.",
                    _mask_aid(record.get("access_id", "")),
                )

    async def _process_expiry_record(
        self,
        record: dict[str, Any],
        expired_membership_ids: list,
    ) -> None:
        from bson import ObjectId
        access_id: str = record["access_id"]
        user_id: int = record["user_id"]
        channel_id: int = record["channel_id"]
        membership_id = record["membership_id"]

        # Check for other active entitlements on the same channel.
        # Exclude all expired membership IDs from the "active" count so we
        # only count entitlements backed by non-expired memberships.
        other_active = await ca.count_active_entitlements_for_channel(
            user_id,
            channel_id,
            exclude_membership_ids=expired_membership_ids,
        )
        if other_active > 0:
            # Another valid entitlement remains — only mark this one expired.
            await ca._update(access_id, {"status": "expired"})
            log.info(
                "channel_sweep: access %s expired but user %s has %d other active "
                "entitlement(s) for channel %s; not removing.",
                _mask_aid(access_id),
                _mask_uid(user_id),
                other_active,
                channel_id,
            )
            return

        # No other entitlement — remove the user from the channel.
        await self._revoke_channel_access(record)

    async def _revoke_channel_access(self, record: dict[str, Any]) -> None:
        """Ban+unban the user, revoke the invite link, update the message,
        mark the record revoked, and archive to history.

        Delegates to the module-level ``revoke_channel_access_record`` so
        the expiry sweep and manual staff removal (``/removepremium``)
        always execute the exact same removal sequence.
        """
        await revoke_channel_access_record(self._client, record)

    async def _edit_expired_message(self, record: dict[str, Any]) -> None:
        """Best-effort: edit the user's access message to an expiry notice."""
        await _edit_expired_message(self._client, record)

    # ------------------------------------------------------------------
    # Delivery retry
    # ------------------------------------------------------------------

    async def _retry_pending_deliveries(self) -> None:
        """Retry delivery for records that failed or are still pending."""
        try:
            records = await ca.list_pending_delivery_records(limit=20)
        except RuntimeError:
            log.exception("channel_sweep: failed to list pending delivery records.")
            return

        if not records:
            return

        for record in records:
            try:
                await self._retry_one_delivery(record)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception(
                    "channel_sweep: error retrying delivery for access %s.",
                    _mask_aid(record.get("access_id", "")),
                )

    async def _retry_one_delivery(self, record: dict[str, Any]) -> None:
        """Retry channel access delivery for one record.

        Calls the canonical ``deliver_product_channel_access`` helper (never
        an internal link/message-only helper directly) so a retry re-runs the
        *entire* delivery sequence — including the ban-check/unban step —
        not just the invite-link/message send. Passes
        ``order_id=record["cycle_order_id"]`` so this retry resumes the
        record's current cycle rather than being misread as a new order.
        """
        from services.channel_service import deliver_product_channel_access

        user_id: int = record["user_id"]
        # Re-load the membership to get current expiry and status.
        membership = await _memberships.get_membership(user_id, record["product_id"])
        if membership is None or not _memberships.is_active(membership):
            # Membership has expired/been deleted — don't retry delivery.
            await ca._update(record["access_id"], {"status": "expired"})
            return

        settings_doc = await _settings_db.get_settings()
        await deliver_product_channel_access(
            self._client,
            membership=membership,
            product_name=record.get("product_name", ""),
            plan_name=record.get("plan_name", ""),
            channel_data={
                "channel_id": record["channel_id"],
                "channel_title": record.get("channel_title", ""),
            },
            settings_doc=settings_doc,
            order_id=record.get("cycle_order_id"),
            channel_role=record.get("channel_role") or "main",
        )


# ---------------------------------------------------------------------------
# Shared channel-access removal sequence
# ---------------------------------------------------------------------------
#
# Module-level so both the expiry sweep (``ChannelAccessSweep._revoke_channel_access``)
# and manual staff removal (``plugins/premium_manual.py``'s ``/removepremium``)
# call the exact same ban/unban/revoke/decline/archive sequence instead of
# duplicating-and-drifting into two slightly different implementations.


async def revoke_channel_access_record(client: Client, record: dict[str, Any]) -> None:
    """Ban+unban the user, revoke the invite link, update the message,
    mark the record revoked, and archive to history."""
    access_id: str = record["access_id"]
    user_id: int = record["user_id"]
    channel_id: int = record["channel_id"]

    await ca._update(access_id, {"status": "revocation_pending"})

    # 1. Ban then unban (removes user and allows rejoining later).
    try:
        await client.ban_chat_member(channel_id, user_id)
    except UserNotParticipant:
        pass  # already not a member
    except (PeerIdInvalid, ChatAdminRequired) as exc:
        await ca.mark_permission_error(access_id, reason=type(exc).__name__)
        log.warning(
            "channel_sweep: cannot remove user %s from channel %s (%s); "
            "marked permission_error.",
            _mask_uid(user_id),
            channel_id,
            type(exc).__name__,
        )
        return
    except FloodWait as fw:
        log.warning(
            "channel_sweep: FloodWait %ss banning user %s.",
            fw.value,
            _mask_uid(user_id),
        )
        await asyncio.sleep(min(fw.value, 60))
        try:
            await client.ban_chat_member(channel_id, user_id)
        except (RPCError, ValueError, TypeError, OSError):
            pass
    except (RPCError, ValueError, TypeError, OSError):
        pass  # already removed or inaccessible — continue cleanup

    try:
        await client.unban_chat_member(channel_id, user_id)
    except (RPCError, ValueError, TypeError, OSError):
        pass  # best-effort

    # 2. Revoke the invite link.
    invite_link: Optional[str] = record.get("invite_link")
    if invite_link:
        try:
            await client.revoke_chat_invite_link(channel_id, invite_link)
        except (InviteHashExpired, InviteHashInvalid):
            pass  # already expired/revoked
        except (RPCError, ValueError, TypeError, OSError):
            pass  # best-effort

    # 3. Decline any pending join request.
    try:
        await client.decline_chat_join_request(channel_id, user_id)
    except (RPCError, ValueError, TypeError, OSError):
        pass  # best-effort; no pending request is fine

    # 4. Edit the original access message to the expired notice.
    await _edit_expired_message(client, record)

    # 5. Mark revoked and archive.
    await ca.mark_revoked(access_id)
    try:
        await ca.archive_to_history(record)
    except Exception:  # noqa: BLE001
        pass

    log.info(
        "channel_sweep: access %s revoked for user %s (channel %s).",
        _mask_aid(access_id),
        _mask_uid(user_id),
        channel_id,
    )


async def _edit_expired_message(client: Client, record: dict[str, Any]) -> None:
    """Best-effort: edit the user's access message to an expiry notice."""
    chat_id: Optional[int] = record.get("access_message_chat_id")
    message_id: Optional[int] = record.get("access_message_id")
    if not chat_id or not message_id:
        return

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

    try:
        await client.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
        )
    except (RPCError, ValueError, TypeError, OSError):
        pass  # best-effort


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mask_aid(access_id: str) -> str:
    return f"****-{access_id[-4:]}" if len(access_id) >= 4 else "****"


def _mask_uid(user_id: int) -> str:
    s = str(user_id)
    return f"****{s[-4:]}" if len(s) >= 4 else "****"
