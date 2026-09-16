"""Settings > Premium > Product channel configuration.

Each premium product may have two independently managed channels:

* ``access_channel``  -- the main premium channel.
* ``backup_channel``  -- an optional safety/backup channel.

When a buyer's payment is fulfilled, access is delivered to every configured
channel.  The backup channel therefore already contains paid users before the
main channel is ever banned.  Adding/replacing either channel later also
reconciles all currently-active buyers automatically.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database import catalog
from database.admins import is_staff
from database.sessions import clear_session, start_session
from plugins._menu import (
    MENU_UNAVAILABLE_ALERT_TEXT,
    edit_menu_message,
    require_staff_callback,
    safe_answer_callback,
)
from plugins._settings_flow import delete_user_input, edit_session_menu
from services.channel_migration import (
    sync_product_backup_channel_access,
    sync_product_channel_access,
)
from services.channel_service import ChannelValidationError, validate_channel
from utils import safe_text

log = logging.getLogger("miko")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _channel_kind_meta(kind: str) -> tuple[str, str, str, str]:
    """Return (field, title, callback_prefix, flow_name) for a channel kind."""
    if kind == "backup":
        return (
            "backup_channel",
            "ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ",
            "backup_channel",
            "set_backup_channel_id",
        )
    return (
        "access_channel",
        "ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ",
        "channel",
        "set_channel_id",
    )


async def _sync_existing_buyers_after_channel_change(
    client: Client,
    product_code: str,
    *,
    kind: str,
) -> None:
    """Best-effort immediate propagation after main/backup channel changes.

    The periodic channel sweep performs the same reconciliation, so a restart
    during this task cannot permanently miss an active buyer.
    """
    try:
        product = await catalog.get_product_by_code(product_code)
        if product is None or product.get("deleted"):
            return

        if kind == "backup":
            if not product.get("backup_channel"):
                return
            stats = await sync_product_backup_channel_access(client, product=product)
            label = "backup"
        else:
            if not product.get("access_channel"):
                return
            stats = await sync_product_channel_access(client, product=product)
            label = "main"

        log.info(
            "Premium %s channel sync completed for product %s: eligible=%s missing=%s delivered=%s failed=%s",
            label,
            product_code,
            stats["eligible"],
            stats["missing"],
            stats["delivered"],
            stats["failed"],
        )
    except Exception:  # noqa: BLE001
        log.exception(
            "Premium %s channel sync failed for product %s; periodic recovery will retry.",
            kind,
            product_code,
        )


def _channel_status_text(product: dict, channel: Optional[dict], *, kind: str) -> str:
    _field, title, _prefix, _flow = _channel_kind_meta(kind)
    name_line = f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {safe_text(product['name'])}"

    if channel is None:
        if kind == "backup":
            explanation = (
                "<blockquote>"
                "ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ ɪs ᴏᴘᴛɪᴏɴᴀʟ. ɪғ ʏᴏᴜ ᴀᴅᴅ ɪᴛ, ᴇᴠᴇʀʏ ɴᴇᴡ ᴘᴀɪᴅ ᴜsᴇʀ "
                "ᴡɪʟʟ ʀᴇᴄᴇɪᴠᴇ ʙᴏᴛʜ ᴍᴀɪɴ + ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss. ᴄᴜʀʀᴇɴᴛ ᴀᴄᴛɪᴠᴇ ᴜsᴇʀs "
                "ᴡɪʟʟ ᴀʟsᴏ ʙᴇ sʏɴᴄᴇᴅ ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ."
                "</blockquote>"
            )
        else:
            explanation = (
                "<blockquote>"
                "sᴇᴛ ᴛʜᴇ ᴍᴀɪɴ ᴘʀᴇᴍɪᴜᴍ ᴄʜᴀɴɴᴇʟ. ɪғ ʏᴏᴜ ʀᴇᴘʟᴀᴄᴇ ɪᴛ ʟᴀᴛᴇʀ, "
                "ᴀʟʟ ᴄᴜʀʀᴇɴᴛʟʏ ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴜsᴇʀs ᴡɪʟʟ ʙᴇ sʏɴᴄᴇᴅ ᴛᴏ ᴛʜᴇ ɴᴇᴡ ᴄʜᴀɴɴᴇʟ."
                "</blockquote>"
            )
        return (
            f"{name_line}\n\n"
            f"<b>{title}</b>\n"
            "<b>sᴛᴀᴛᴜs:</b> ɴᴏᴛ sᴇᴛ\n\n"
            f"{explanation}"
        )

    can_invite = "ᴀᴠᴀɪʟᴀʙʟᴇ" if channel.get("bot_can_invite_users") else "ᴍɪssɪɴɢ"
    can_restrict = "ᴀᴠᴀɪʟᴀʙʟᴇ" if channel.get("bot_can_restrict_members") else "ᴍɪssɪɴɢ"
    extra = (
        "<blockquote>"
        "ᴘᴀɪᴅ ᴜsᴇʀs ʀᴇᴄᴇɪᴠᴇ ᴛʜɪs ʙᴀᴄᴋᴜᴘ ʟɪɴᴋ ᴀʟᴏɴɢ ᴡɪᴛʜ ᴛʜᴇ ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ, "
        "sᴏ ᴛʜᴇʏ ᴀʟʀᴇᴀᴅʏ ʜᴀᴠᴇ ᴀ sᴀғᴇ ᴄʜᴀɴɴᴇʟ ɪғ ᴛʜᴇ ᴍᴀɪɴ ᴏɴᴇ ɪs ʙᴀɴɴᴇᴅ."
        "</blockquote>"
        if kind == "backup"
        else (
            "<blockquote>"
            "ʀᴇᴘʟᴀᴄɪɴɢ ᴛʜᴇ ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ ᴡɪʟʟ ᴀᴜᴛᴏ-sʏɴᴄ ᴀʟʟ ᴄᴜʀʀᴇɴᴛʟʏ ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴜsᴇʀs."
            "</blockquote>"
        )
    )
    return (
        f"{name_line}\n\n"
        f"<b>{title}</b>\n"
        "<b>sᴛᴀᴛᴜs:</b> ᴄᴏɴғɪɢᴜʀᴇᴅ\n"
        f"<b>ᴄʜᴀɴɴᴇʟ ɴᴀᴍᴇ:</b> {safe_text(channel.get('channel_title', 'ᴜɴᴋɴᴏᴡɴ'))}\n"
        f"<b>ᴄʜᴀɴɴᴇʟ ɪᴅ:</b> <code>{channel.get('channel_id', 'ᴜɴᴋɴᴏᴡɴ')}</code>\n"
        f"<b>ɪɴᴠɪᴛᴇ ᴘᴇʀᴍɪssɪᴏɴ:</b> {can_invite}\n"
        f"<b>ʀᴇᴍᴏᴠᴇ ᴘᴇʀᴍɪssɪᴏɴ:</b> {can_restrict}\n\n"
        f"{extra}"
    )


def _channel_keyboard(product_code: str, has_channel: bool, *, kind: str) -> InlineKeyboardMarkup:
    _field, _title, prefix, _flow = _channel_kind_meta(kind)
    if kind == "backup":
        set_label = "sᴇᴛ / ʀᴇᴘʟᴀᴄᴇ ʙᴀᴄᴋᴜᴘ"
        test_label = "ᴛᴇsᴛ ʙᴀᴄᴋᴜᴘ"
        remove_label = "ʀᴇᴍᴏᴠᴇ ʙᴀᴄᴋᴜᴘ"
    else:
        set_label = "sᴇᴛ / ʀᴇᴘʟᴀᴄᴇ ᴍᴀɪɴ"
        test_label = "ᴛᴇsᴛ ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ"
        remove_label = "ʀᴇᴍᴏᴠᴇ ᴍᴀɪɴ"

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(set_label, callback_data=f"settings:{prefix}:set:{product_code}")],
    ]
    if has_channel:
        rows.append([InlineKeyboardButton(test_label, callback_data=f"settings:{prefix}:test:{product_code}")])
        rows.append([InlineKeyboardButton(remove_label, callback_data=f"settings:{prefix}:remove:{product_code}")])
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:product:{product_code}")])
    return InlineKeyboardMarkup(rows)


async def build_channel_screen(product: dict) -> tuple[str, InlineKeyboardMarkup]:
    channel = product.get("access_channel")
    return (
        _channel_status_text(product, channel, kind="main"),
        _channel_keyboard(product["code"], has_channel=channel is not None, kind="main"),
    )


async def build_backup_channel_screen(product: dict) -> tuple[str, InlineKeyboardMarkup]:
    channel = product.get("backup_channel")
    return (
        _channel_status_text(product, channel, kind="backup"),
        _channel_keyboard(product["code"], has_channel=channel is not None, kind="backup"),
    )


async def _load_product_or_alert(callback_query: CallbackQuery, code: str) -> Optional[dict]:
    product = await catalog.get_product_by_code(code)
    if product is None or product.get("deleted"):
        await safe_answer_callback(
            callback_query,
            "ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.",
            show_alert=True,
        )
        return None
    return product


# ---------------------------------------------------------------------------
# Screen callbacks
# ---------------------------------------------------------------------------


@Client.on_callback_query(filters.regex(r"^settings:channel:([0-9a-f]{6})$"))
async def settings_channel_view_callback(client: Client, callback_query: CallbackQuery) -> None:
    await _view_channel(client, callback_query, kind="main")


@Client.on_callback_query(filters.regex(r"^settings:backup_channel:([0-9a-f]{6})$"))
async def settings_backup_channel_view_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await safe_answer_callback(
        callback_query,
        "ʙᴀᴄᴋᴜᴘ ɪs ɴᴏᴡ ᴘʟᴀɴ-ʟᴇᴠᴇʟ. ᴏᴘᴇɴ ᴘʀᴇᴍɪᴜᴍ → ᴘʀᴏᴅᴜᴄᴛ → ᴘʟᴀɴ.",
        show_alert=True,
    )


async def _view_channel(client: Client, callback_query: CallbackQuery, *, kind: str) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return

    await safe_answer_callback(callback_query)
    if kind == "backup":
        text, keyboard = await build_backup_channel_screen(product)
    else:
        text, keyboard = await build_channel_screen(product)
    await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


# ---------------------------------------------------------------------------
# Set callbacks
# ---------------------------------------------------------------------------


@Client.on_callback_query(filters.regex(r"^settings:channel:set:([0-9a-f]{6})$"))
async def settings_channel_set_callback(client: Client, callback_query: CallbackQuery) -> None:
    await _start_set_channel(client, callback_query, kind="main")


@Client.on_callback_query(filters.regex(r"^settings:backup_channel:set:([0-9a-f]{6})$"))
async def settings_backup_channel_set_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await safe_answer_callback(
        callback_query,
        "ʙᴀᴄᴋᴜᴘ ɪs ɴᴏᴡ ᴘʟᴀɴ-ʟᴇᴠᴇʟ. ᴏᴘᴇɴ ᴛʜᴇ ᴘʟᴀɴ ᴀɴᴅ sᴇᴛ ɪᴛ ᴛʜᴇʀᴇ.",
        show_alert=True,
    )


async def _start_set_channel(client: Client, callback_query: CallbackQuery, *, kind: str) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return

    _field, title, _prefix, flow_name = _channel_kind_meta(kind)
    return_view = f"product_backup_channel:{code}" if kind == "backup" else f"product_channel:{code}"
    await start_session(
        callback_query.from_user.id,
        flow=flow_name,
        step="awaiting_id",
        data={"product_code": code},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=return_view,
    )
    await safe_answer_callback(callback_query)
    note = (
        "<blockquote>ᴛʜɪs ᴍᴜsᴛ ʙᴇ ᴅɪғғᴇʀᴇɴᴛ ғʀᴏᴍ ᴛʜᴇ ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ.</blockquote>\n\n"
        if kind == "backup"
        else ""
    )
    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>{safe_text(product['name'])}</b>\n\n"
            f"<b>sᴇᴛ {title}</b>\n\n"
            f"{note}"
            "<b>sᴇɴᴅ ᴛʜᴇ ɴᴜᴍᴇʀɪᴄ ᴄʜᴀɴɴᴇʟ ɪᴅ</b>\n"
            "ᴇxᴀᴍᴘʟᴇ: <code>-1001234567890</code>\n\n"
            "ᴛʜᴇ ʙᴏᴛ ᴍᴜsᴛ ʙᴇ ᴀɴ ᴀᴅᴍɪɴ ᴡɪᴛʜ ɪɴᴠɪᴛᴇ + ʀᴇsᴛʀɪᴄᴛ ᴘᴇʀᴍɪssɪᴏɴs."
        ),
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


# ---------------------------------------------------------------------------
# Test callbacks
# ---------------------------------------------------------------------------


@Client.on_callback_query(filters.regex(r"^settings:channel:test:([0-9a-f]{6})$"))
async def settings_channel_test_callback(client: Client, callback_query: CallbackQuery) -> None:
    await _test_channel(client, callback_query, kind="main")


@Client.on_callback_query(filters.regex(r"^settings:backup_channel:test:([0-9a-f]{6})$"))
async def settings_backup_channel_test_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await safe_answer_callback(
        callback_query,
        "ᴛʜɪs ᴏʟᴅ ᴘʀᴏᴅᴜᴄᴛ-ʟᴇᴠᴇʟ ʙᴀᴄᴋᴜᴘ ᴍᴇɴᴜ ɪs ʀᴇᴛɪʀᴇᴅ.",
        show_alert=True,
    )


async def _test_channel(client: Client, callback_query: CallbackQuery, *, kind: str) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return

    field, _title, _prefix, _flow = _channel_kind_meta(kind)
    channel = product.get(field)
    if channel is None:
        await safe_answer_callback(callback_query, "ɴᴏ ᴄʜᴀɴɴᴇʟ ᴄᴏɴғɪɢᴜʀᴇᴅ.", show_alert=True)
        return

    await safe_answer_callback(callback_query)
    try:
        result = await validate_channel(client, str(channel["channel_id"]))
        updated_channel = dict(channel)
        updated_channel.update(
            {
                "bot_can_invite_users": result["bot_can_invite_users"],
                "bot_can_restrict_members": result["bot_can_restrict_members"],
                "validated_at": result["validated_at"],
                "channel_title": result["channel_title"],
                "channel_username": result.get("channel_username"),
            }
        )
        if kind == "backup":
            await catalog.set_product_backup_channel(product["_id"], updated_channel, callback_query.from_user.id)
        else:
            await catalog.set_product_access_channel(product["_id"], updated_channel, callback_query.from_user.id)
        product[field] = updated_channel
        status_note = "\n\n<b>ᴄʜᴀɴɴᴇʟ ᴠᴀʟɪᴅᴀᴛᴇᴅ ᴏᴋ.</b>"
    except ChannelValidationError as exc:
        updated_channel = dict(channel)
        updated_channel["bot_can_invite_users"] = False
        updated_channel["bot_can_restrict_members"] = False
        updated_channel["validated_at"] = datetime.now(timezone.utc)
        if kind == "backup":
            await catalog.set_product_backup_channel(product["_id"], updated_channel, callback_query.from_user.id)
        else:
            await catalog.set_product_access_channel(product["_id"], updated_channel, callback_query.from_user.id)
        product[field] = updated_channel
        status_note = f"\n\n<b>ᴛᴇsᴛ ғᴀɪʟᴇᴅ:</b> {safe_text(str(exc))}"

    if kind == "backup":
        text, keyboard = await build_backup_channel_screen(product)
    else:
        text, keyboard = await build_channel_screen(product)
    await edit_menu_message(message, caption_or_text=text + status_note, keyboard=keyboard)


# ---------------------------------------------------------------------------
# Remove callbacks
# ---------------------------------------------------------------------------


@Client.on_callback_query(filters.regex(r"^settings:channel:remove:([0-9a-f]{6})$"))
async def settings_channel_remove_callback(client: Client, callback_query: CallbackQuery) -> None:
    await _remove_channel(client, callback_query, kind="main")


@Client.on_callback_query(filters.regex(r"^settings:backup_channel:remove:([0-9a-f]{6})$"))
async def settings_backup_channel_remove_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await safe_answer_callback(
        callback_query,
        "ᴛʜɪs ᴏʟᴅ ᴘʀᴏᴅᴜᴄᴛ-ʟᴇᴠᴇʟ ʙᴀᴄᴋᴜᴘ ᴍᴇɴᴜ ɪs ʀᴇᴛɪʀᴇᴅ.",
        show_alert=True,
    )


async def _remove_channel(client: Client, callback_query: CallbackQuery, *, kind: str) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return
    if not await is_staff(callback_query.from_user.id):
        await safe_answer_callback(callback_query, "ᴀᴜᴛʜᴏʀɪᴢᴀᴛɪᴏɴ ʀᴇᴠᴏᴋᴇᴅ.", show_alert=True)
        return

    await safe_answer_callback(callback_query)
    if kind == "backup":
        await catalog.remove_product_backup_channel(product["_id"], callback_query.from_user.id)
    else:
        await catalog.remove_product_access_channel(product["_id"], callback_query.from_user.id)

    product = await catalog.get_product_by_code(code)
    if product is None:
        return
    if kind == "backup":
        text, keyboard = await build_backup_channel_screen(product)
    else:
        text, keyboard = await build_channel_screen(product)
    await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


# ---------------------------------------------------------------------------
# Input handlers (registered in settings_input.py)
# ---------------------------------------------------------------------------


async def handle_set_channel_id_input(client: Client, message: Message, session: dict) -> None:
    await _handle_set_channel_id_input(client, message, session, kind="main")


async def handle_set_backup_channel_id_input(client: Client, message: Message, session: dict) -> None:
    await _handle_set_channel_id_input(client, message, session, kind="backup")


async def _handle_set_channel_id_input(
    client: Client,
    message: Message,
    session: dict,
    *,
    kind: str,
) -> None:
    raw = (message.text or "").strip()
    await delete_user_input(message)

    product_code: str = session.get("data", {}).get("product_code", "")
    product = await catalog.get_product_by_code(product_code) if product_code else None
    if product is None or product.get("deleted"):
        await clear_session(message.from_user.id)
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:premium:products")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    _field, title, _prefix, _flow = _channel_kind_meta(kind)
    try:
        result = await validate_channel(client, raw)
    except ChannelValidationError as exc:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                f"<b>{safe_text(product['name'])}</b>\n\n"
                f"<b>sᴇᴛ {title}</b>\n\n"
                f"<b>ɪɴᴠᴀʟɪᴅ:</b> {safe_text(str(exc))}\n\n"
                "<b>sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍᴇʀɪᴄ ᴄʜᴀɴɴᴇʟ ɪᴅ, ᴏʀ /cancel.</b>"
            ),
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    # Main and backup must never point to the same Telegram chat.
    other_field = "access_channel" if kind == "backup" else "backup_channel"
    other_channel = product.get(other_field) or {}
    if other_channel.get("channel_id") == result["channel_id"]:
        other_label = "ᴍᴀɪɴ" if kind == "backup" else "ʙᴀᴄᴋᴜᴘ"
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                f"<b>{safe_text(product['name'])}</b>\n\n"
                f"<b>sᴇᴛ {title}</b>\n\n"
                f"<blockquote>ᴛʜɪs ᴄʜᴀɴɴᴇʟ ɪs ᴀʟʀᴇᴀᴅʏ sᴇᴛ ᴀs ᴛʜᴇ {other_label} ᴄʜᴀɴɴᴇʟ. "
                "ᴘʟᴇᴀsᴇ sᴇɴᴅ ᴀ ᴅɪғғᴇʀᴇɴᴛ ᴄʜᴀɴɴᴇʟ ɪᴅ.</blockquote>"
            ),
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    if not await is_staff(message.from_user.id):
        await clear_session(message.from_user.id)
        return

    field, _title, _prefix, _flow = _channel_kind_meta(kind)
    previous_channel = product.get(field) or {}
    previous_channel_id = previous_channel.get("channel_id")
    channel_data: dict[str, Any] = {
        "channel_id": result["channel_id"],
        "channel_title": result["channel_title"],
        "channel_username": result.get("channel_username"),
        "configured_at": datetime.now(timezone.utc),
        "configured_by": message.from_user.id,
        "validated_at": result["validated_at"],
        "bot_can_invite_users": result["bot_can_invite_users"],
        "bot_can_restrict_members": result["bot_can_restrict_members"],
    }

    if kind == "backup":
        await catalog.set_product_backup_channel(product["_id"], channel_data, message.from_user.id)
    else:
        await catalog.set_product_access_channel(product["_id"], channel_data, message.from_user.id)

    await clear_session(message.from_user.id)

    channel_changed = previous_channel_id != channel_data["channel_id"]
    if channel_changed:
        asyncio.create_task(
            _sync_existing_buyers_after_channel_change(client, product_code, kind=kind),
            name=f"premium-{kind}-channel-sync-{product_code}",
        )

    product = await catalog.get_product_by_code(product_code)
    if product is None:
        return
    if kind == "backup":
        text, keyboard = await build_backup_channel_screen(product)
        sync_note = (
            "\n\n<b>ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ sᴀᴠᴇᴅ.</b>\n"
            "<blockquote>ᴀʟʟ ᴄᴜʀʀᴇɴᴛʟʏ ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴜsᴇʀs ᴀʀᴇ ʙᴇɪɴɢ sʏɴᴄᴇᴅ ᴛᴏ ᴛʜɪs ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ.</blockquote>"
            if channel_changed
            else "\n\n<b>ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ sᴀᴠᴇᴅ.</b>"
        )
    else:
        text, keyboard = await build_channel_screen(product)
        sync_note = (
            "\n\n<b>ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ sᴀᴠᴇᴅ.</b>\n"
            "<blockquote>ᴀʟʟ ᴄᴜʀʀᴇɴᴛʟʏ ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴜsᴇʀs ᴀʀᴇ ʙᴇɪɴɢ sʏɴᴄᴇᴅ ᴛᴏ ᴛʜɪs ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ.</blockquote>"
            if channel_changed
            else "\n\n<b>ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ sᴀᴠᴇᴅ.</b>"
        )

    await edit_session_menu(
        client,
        session,
        caption_or_text=text + sync_note,
        keyboard=keyboard,
        fallback_user_id=message.from_user.id,
    )
