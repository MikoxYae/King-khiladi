"""Help menu: /help command plus its callback navigation.

This file owns the single canonical ``back_start`` callback handler.
(start.py previously registered the same filter — that duplicate was
removed as part of the Start Manager refactor; brain.md §16 MEDIUM gap.)
"""

import logging

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from database import settings as settings_db
from plugins._menu import (
    MENU_UNAVAILABLE_ALERT_TEXT,
    edit_menu_message,
    safe_answer_callback,
    send_menu_photo,
)
from utils import html_to_plain_text, is_maintenance_blocked

log = logging.getLogger("miko")

HELP_CAPTION = """<b>ʜᴇʟᴘ ᴍᴇɴᴜ</b>

<b>ᴀᴠᴀɪʟᴀʙʟᴇ ᴄᴏᴍᴍᴀɴᴅs</b>

<b>/start — ᴏᴘᴇɴ ᴛʜᴇ sᴛᴀʀᴛ ᴍᴇɴᴜ</b>
<b>/help — ᴏᴘᴇɴ ᴛʜᴇ ʜᴇʟᴘ ᴍᴇɴᴜ</b>
<b>/support — ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ</b>
<b>/settings — ᴏᴘᴇɴ ᴛʜᴇ ᴀᴅᴍɪɴ sᴇᴛᴛɪɴɢs ᴘᴀɴᴇʟ (ᴏᴡɴᴇʀ/ᴀᴅᴍɪɴs ᴏɴʟʏ)</b>

<b>ᴜsᴇ ᴛʜᴇ ʙᴜʏ ʙᴜᴛᴛᴏɴ ᴏɴ /start ᴛᴏ ᴠɪᴇᴡ ᴘʀᴇᴍɪᴜᴍ ᴘʟᴀɴs.</b>"""

# CallbackQuery.answer() does not render HTML, so maintenance alerts shown
# there must be plain text -- generated once from the single source of
# truth (config.MAINTENANCE_TEXT) instead of duplicated per file.
MAINTENANCE_ALERT_TEXT = html_to_plain_text(config.MAINTENANCE_TEXT)


def get_help_caption() -> str:
    return HELP_CAPTION


def get_help_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="back_start")]]
    )


@Client.on_message(
    filters.command("help", prefixes=config.COMMAND_PREFIXES) & filters.private
)
async def help_command(client: Client, message: Message) -> None:
    if is_maintenance_blocked(message.from_user.id):
        await message.reply_text(config.MAINTENANCE_TEXT)
        return

    await send_menu_photo(
        message,
        photo=config.START_PIC,
        caption=get_help_caption(),
        keyboard=get_help_keyboard(),
    )


@Client.on_callback_query(filters.regex("^open_help$"))
async def open_help_callback(client: Client, callback_query: CallbackQuery) -> None:
    if is_maintenance_blocked(callback_query.from_user.id):
        await safe_answer_callback(callback_query, MAINTENANCE_ALERT_TEXT, show_alert=True)
        return

    message = callback_query.message

    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    # Answer first to stop the loading spinner immediately; the menu edit
    # that follows is best-effort and must not block or duplicate this.
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=get_help_caption(),
        keyboard=get_help_keyboard(),
    )


@Client.on_callback_query(filters.regex("^back_start$"))
async def back_start_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Canonical back_start handler — navigates to the dynamic /start screen.

    Edits the existing message in-place (caption or text) so no new message
    is created during callback navigation.  This is the single handler for
    ``back_start``; the duplicate in the old start.py has been removed.
    """
    from database.admins import is_staff
    from plugins.start import build_dynamic_start_screen

    user = callback_query.from_user

    if is_maintenance_blocked(user.id) and not await is_staff(user.id):
        await safe_answer_callback(callback_query, MAINTENANCE_ALERT_TEXT, show_alert=True)
        return

    message = callback_query.message

    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    caption, _photo_info, keyboard = await build_dynamic_start_screen(user, client.bot_name)

    # Answer first to stop the loading spinner immediately.
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=caption,
        keyboard=keyboard,
    )


@Client.on_message(
    filters.command("support", prefixes=config.COMMAND_PREFIXES) & filters.private
)
async def support_command(client: Client, message: Message) -> None:
    """Buyer-facing /support command using the same configured contact as QR/access buttons."""
    if is_maintenance_blocked(message.from_user.id):
        await message.reply_text(config.MAINTENANCE_TEXT)
        return

    current_settings = await settings_db.get_settings()
    support_url = settings_db.build_support_url(current_settings)
    if not support_url:
        await message.reply_text("<b>sᴜᴘᴘᴏʀᴛ ɪs ɴᴏᴛ ᴄᴏɴғɪɢᴜʀᴇᴅ ʏᴇᴛ.</b>")
        return

    await message.reply_text(
        "<b>sᴜᴘᴘᴏʀᴛ</b>\n\n<b>ᴛᴀᴘ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.</b>",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", url=support_url)]]
        ),
    )
