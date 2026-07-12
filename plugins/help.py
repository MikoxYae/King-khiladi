"""Help menu: /help command plus its callback navigation."""

import logging

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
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
    # Imported lazily to avoid a circular import between start.py and help.py.
    from database.admins import is_staff
    from plugins.start import get_start_caption, get_start_keyboard

    if is_maintenance_blocked(callback_query.from_user.id) and not await is_staff(callback_query.from_user.id):
        await safe_answer_callback(callback_query, MAINTENANCE_ALERT_TEXT, show_alert=True)
        return

    message = callback_query.message

    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    caption = get_start_caption(callback_query.from_user, client.bot_name)
    keyboard = get_start_keyboard(show_settings=await is_staff(callback_query.from_user.id))

    # Answer first to stop the loading spinner immediately; the menu edit
    # that follows is best-effort and must not block or duplicate this.
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=caption,
        keyboard=keyboard,
    )
