"""Settings > Premium > Product > Access Channel configuration.

Allows admins to configure a product-specific Telegram channel.

Callback pattern:
  settings:channel:{product_code}            -- channel config screen
  settings:channel:set:{product_code}        -- start set-channel input flow
  settings:channel:test:{product_code}       -- re-validate current channel
  settings:channel:remove:{product_code}     -- remove channel from product

Input flow:
  flow = "set_channel_id", step = "awaiting_id"
  session data = {"product_code": code}
  return_view  = "product_channel:{code}"

All multi-step flows reuse and edit the same persistent Settings message.
Admin input messages are deleted best-effort.
Cancel returns to the product channel screen.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from bson import ObjectId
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
from services.channel_service import ChannelValidationError, validate_channel
from services.channel_migration import sync_product_channel_access
from utils import safe_text

log = logging.getLogger("miko")


async def _sync_existing_buyers_after_channel_change(client: Client, product_code: str) -> None:
    """Best-effort immediate propagation after a channel is added/replaced.

    The periodic channel sweep runs the same reconciliation as crash recovery,
    so a restart during this task cannot permanently miss any active buyer.
    """
    try:
        product = await catalog.get_product_by_code(product_code)
        if product is None or product.get("deleted") or not product.get("access_channel"):
            return
        stats = await sync_product_channel_access(client, product=product)
        log.info(
            "Premium channel sync completed for product %s: eligible=%s missing=%s delivered=%s failed=%s",
            product_code,
            stats["eligible"],
            stats["missing"],
            stats["delivered"],
            stats["failed"],
        )
    except Exception:  # noqa: BLE001
        log.exception("Premium channel sync failed for product %s; periodic recovery will retry.", product_code)


# ---------------------------------------------------------------------------
# Channel screen builder
# ---------------------------------------------------------------------------

def _channel_status_text(product: dict, channel: Optional[dict]) -> str:
    name_line = f"<b>Product:</b> {safe_text(product['name'])}"
    if channel is None:
        return (
            f"{name_line}\n"
            "<b>Channel Status:</b> Not Configured\n\n"
            "<b>sᴇᴛ ᴀ ᴄʜᴀɴɴᴇʟ ᴛᴏ ᴇɴᴀʙʟᴇ ᴀᴄᴄᴇss ᴅᴇʟɪᴠᴇʀʏ.</b>"
        )
    can_invite = "Available" if channel.get("bot_can_invite_users") else "Missing"
    can_restrict = "Available" if channel.get("bot_can_restrict_members") else "Missing"
    return (
        f"{name_line}\n"
        "<b>Channel Status:</b> Configured\n"
        f"<b>Channel Title:</b> {safe_text(channel.get('channel_title', 'Unknown'))}\n"
        f"<b>Channel ID:</b> {channel.get('channel_id', 'Unknown')}\n"
        f"<b>Invite Permission:</b> {can_invite}\n"
        f"<b>Remove Permission:</b> {can_restrict}\n\n"
        "<b>ʙᴀᴄᴋᴜᴘ/ʀᴇᴘʟᴀᴄᴇᴍᴇɴᴛ:</b> ɪғ ʏᴏᴜ sᴇᴛ ᴀ ᴅɪғғᴇʀᴇɴᴛ ᴄʜᴀɴɴᴇʟ ʟᴀᴛᴇʀ, ᴀʟʟ ᴄᴜʀʀᴇɴᴛʟʏ ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴜsᴇʀs ᴡɪʟʟ ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ ʀᴇᴄᴇɪᴠᴇ ᴀᴄᴄᴇss ᴛᴏ ᴛʜᴇ ɴᴇᴡ ᴄʜᴀɴɴᴇʟ."
    )


def _channel_keyboard(product_code: str, has_channel: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("sᴇᴛ / ʀᴇᴘʟᴀᴄᴇ ᴄʜᴀɴɴᴇʟ", callback_data=f"settings:channel:set:{product_code}")],
    ]
    if has_channel:
        rows.append([InlineKeyboardButton("ᴛᴇsᴛ ᴄʜᴀɴɴᴇʟ", callback_data=f"settings:channel:test:{product_code}")])
        rows.append([InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ ᴄʜᴀɴɴᴇʟ", callback_data=f"settings:channel:remove:{product_code}")])
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:product:{product_code}")])
    return InlineKeyboardMarkup(rows)


async def build_channel_screen(
    product: dict,
) -> tuple[str, InlineKeyboardMarkup]:
    channel = product.get("access_channel")
    text = _channel_status_text(product, channel)
    keyboard = _channel_keyboard(product["code"], has_channel=channel is not None)
    return text, keyboard


# ---------------------------------------------------------------------------
# Callbacks
# ---------------------------------------------------------------------------

@Client.on_callback_query(filters.regex(r"^settings:channel:([0-9a-f]{6})$"))
async def settings_channel_view_callback(client: Client, callback_query: CallbackQuery) -> None:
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
    text, keyboard = await build_channel_screen(product)
    await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


@Client.on_callback_query(filters.regex(r"^settings:channel:set:([0-9a-f]{6})$"))
async def settings_channel_set_callback(client: Client, callback_query: CallbackQuery) -> None:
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

    await start_session(
        callback_query.from_user.id,
        flow="set_channel_id",
        step="awaiting_id",
        data={"product_code": code},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"product_channel:{code}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>{safe_text(product['name'])}</b>\n\n"
            "<b>sᴇᴛ ᴀᴄᴄᴇss ᴄʜᴀɴɴᴇʟ</b>\n\n"
            "<b>sᴇɴᴅ ᴛʜᴇ ᴄʜᴀɴɴᴇʟ ɪᴅ</b> (e.g. -1001234567890 or 1234567890), "
            "ᴏʀ /cancel."
        ),
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


@Client.on_callback_query(filters.regex(r"^settings:channel:test:([0-9a-f]{6})$"))
async def settings_channel_test_callback(client: Client, callback_query: CallbackQuery) -> None:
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

    channel = product.get("access_channel")
    if channel is None:
        await safe_answer_callback(callback_query, "ɴᴏ ᴄʜᴀɴɴᴇʟ ᴄᴏɴғɪɢᴜʀᴇᴅ.", show_alert=True)
        return

    await safe_answer_callback(callback_query)

    # Re-validate the stored channel ID.
    channel_id: int = channel["channel_id"]
    try:
        result = await validate_channel(client, str(channel_id))
        # Update the stored validation data.
        updated_channel = dict(channel)
        updated_channel.update({
            "bot_can_invite_users": result["bot_can_invite_users"],
            "bot_can_restrict_members": result["bot_can_restrict_members"],
            "validated_at": result["validated_at"],
            "channel_title": result["channel_title"],
            "channel_username": result.get("channel_username"),
        })
        await catalog.set_product_access_channel(
            product["_id"], updated_channel, callback_query.from_user.id
        )
        product["access_channel"] = updated_channel
        text, keyboard = await build_channel_screen(product)
        status_note = "\n\n<b>ᴄʜᴀɴɴᴇʟ ᴠᴀʟɪᴅᴀᴛᴇᴅ ᴏᴋ.</b>"
    except ChannelValidationError as exc:
        # Update stored flags to reflect current failure.
        updated_channel = dict(channel)
        updated_channel["bot_can_invite_users"] = False
        updated_channel["bot_can_restrict_members"] = False
        updated_channel["validated_at"] = datetime.now(timezone.utc)
        await catalog.set_product_access_channel(
            product["_id"], updated_channel, callback_query.from_user.id
        )
        product["access_channel"] = updated_channel
        text, keyboard = await build_channel_screen(product)
        status_note = f"\n\n<b>ᴛᴇsᴛ ғᴀɪʟᴇᴅ:</b> {safe_text(str(exc))}"

    await edit_menu_message(
        message,
        caption_or_text=text + status_note,
        keyboard=keyboard,
    )


@Client.on_callback_query(filters.regex(r"^settings:channel:remove:([0-9a-f]{6})$"))
async def settings_channel_remove_callback(client: Client, callback_query: CallbackQuery) -> None:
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

    # Re-check admin permission before final removal.
    if not await is_staff(callback_query.from_user.id):
        await safe_answer_callback(callback_query, "ᴀᴜᴛʜᴏʀɪᴢᴀᴛɪᴏɴ ʀᴇᴠᴏᴋᴇᴅ.", show_alert=True)
        return

    await safe_answer_callback(callback_query)
    await catalog.remove_product_access_channel(product["_id"], callback_query.from_user.id)

    # Reload and show updated screen.
    product = await catalog.get_product_by_code(code)
    if product is None:
        return
    text, keyboard = await build_channel_screen(product)
    await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


# ---------------------------------------------------------------------------
# Input handler (registered in settings_input.py)
# ---------------------------------------------------------------------------

async def handle_set_channel_id_input(
    client: Client, message: Message, session: dict
) -> None:
    """Handle the admin's channel ID message in the set-channel flow."""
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

    # Validate channel.
    try:
        result = await validate_channel(client, raw)
    except ChannelValidationError as exc:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                f"<b>{safe_text(product['name'])}</b>\n\n"
                f"<b>sᴇᴛ ᴀᴄᴄᴇss ᴄʜᴀɴɴᴇʟ</b>\n\n"
                f"<b>ɪɴᴠᴀʟɪᴅ:</b> {safe_text(str(exc))}\n\n"
                "<b>sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍᴇʀɪᴄ ᴄʜᴀɴɴᴇʟ ɪᴅ, ᴏʀ /cancel.</b>"
            ),
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    # Re-check admin permission before saving.
    if not await is_staff(message.from_user.id):
        await clear_session(message.from_user.id)
        return

    # Build and save channel data.
    previous_channel = product.get("access_channel") or {}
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
    await catalog.set_product_access_channel(product["_id"], channel_data, message.from_user.id)

    await clear_session(message.from_user.id)

    # Adding a channel later, or replacing a banned channel, must not force
    # existing paid users to purchase again. Start an immediate sync now;
    # the periodic recovery sweep also reconciles this after restarts.
    channel_changed = previous_channel_id != channel_data["channel_id"]
    if channel_changed:
        asyncio.create_task(
            _sync_existing_buyers_after_channel_change(client, product_code),
            name=f"premium-channel-sync-{product_code}",
        )

    # Reload and show updated channel screen.
    product = await catalog.get_product_by_code(product_code)
    if product is None:
        return
    text, keyboard = await build_channel_screen(product)
    sync_note = (
        "\n\n<b>ᴄʜᴀɴɴᴇʟ sᴀᴠᴇᴅ.</b>\n"
        "<b>ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴜsᴇʀs ᴀʀᴇ ʙᴇɪɴɢ sʏɴᴄᴇᴅ ᴛᴏ ᴛʜɪs ᴄʜᴀɴɴᴇʟ ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ.</b>"
        if channel_changed
        else "\n\n<b>ᴄʜᴀɴɴᴇʟ sᴀᴠᴇᴅ.</b>"
    )
    await edit_session_menu(
        client,
        session,
        caption_or_text=text + sync_note,
        keyboard=keyboard,
        fallback_user_id=message.from_user.id,
    )


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

async def _load_product_or_alert(
    callback_query: CallbackQuery, code: str
) -> Optional[dict]:
    product = await catalog.get_product_by_code(code)
    if product is None or product.get("deleted"):
        await safe_answer_callback(
            callback_query, "ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.", show_alert=True
        )
        return None
    return product
