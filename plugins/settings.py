"""Settings entry point: /settings command and its main menu navigation."""

import logging

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from database.admins import is_staff
from database.sessions import clear_session
from plugins._menu import (
    MENU_UNAVAILABLE_ALERT_TEXT,
    edit_menu_message,
    require_staff_callback,
    safe_answer_callback,
    send_menu_photo,
)
from services.rich_text import rich_text_help_html

log = logging.getLogger("miko")

SETTINGS_CAPTION = "<b>sᴇᴛᴛɪɴɢs</b>\n\n<b>ᴄʜᴏᴏsᴇ ᴀ ᴄᴀᴛᴇɢᴏʀʏ ᴛᴏ ᴍᴀɴᴀɢᴇ.</b>"
NOT_STAFF_TEXT = "<b>ʏᴏᴜ ᴀʀᴇ ɴᴏᴛ ᴀᴜᴛʜᴏʀɪᴢᴇᴅ ᴛᴏ ᴜsᴇ ᴛʜɪs ᴄᴏᴍᴍᴀɴᴅ.</b>"


def get_settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("ᴜsᴇʀs", callback_data="settings:users"),
                InlineKeyboardButton("ᴀᴅᴍɪɴ", callback_data="settings:admins"),
            ],
            [
                InlineKeyboardButton("ᴘʀᴇᴍɪᴜᴍ", callback_data="settings:premium"),
                InlineKeyboardButton("sᴛᴀʀᴛ ᴍᴀɴᴀɢᴇʀ", callback_data="settings:stmgr:home"),
            ],
            [
                InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", callback_data="settings:support"),
                InlineKeyboardButton("ᴘᴀʏᴍᴇɴᴛ", callback_data="settings:payment"),
            ],
            [InlineKeyboardButton("ʙᴏʟᴅ / ʙʟᴏᴄᴋǫᴜᴏᴛᴇ", callback_data="settings:text_format_help")],
            [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="back_start")],
        ]
    )


@Client.on_message(
    filters.command("settings", prefixes=config.COMMAND_PREFIXES) & filters.private
)
async def settings_command(client: Client, message: Message) -> None:
    if not await is_staff(message.from_user.id):
        await message.reply_text(NOT_STAFF_TEXT)
        return

    # A fresh /settings invocation always discards any half-finished input
    # flow, so a stale "waiting for text" session never silently swallows an
    # unrelated later message.
    await clear_session(message.from_user.id)

    await send_menu_photo(
        message,
        photo=config.SETTINGS_PIC,
        caption=SETTINGS_CAPTION,
        keyboard=get_settings_keyboard(),
    )


@Client.on_callback_query(filters.regex("^settings:home$"))
async def settings_home_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return

    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await clear_session(callback_query.from_user.id)
    await safe_answer_callback(callback_query)
    await edit_menu_message(message, caption_or_text=SETTINGS_CAPTION, keyboard=get_settings_keyboard())


@Client.on_callback_query(filters.regex("^settings:text_format_help$"))
async def settings_text_format_help_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=rich_text_help_html(title="ʙᴏʟᴅ / ʙʟᴏᴄᴋǫᴜᴏᴛᴇ"),
        keyboard=InlineKeyboardMarkup([[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:home")]]),
    )
