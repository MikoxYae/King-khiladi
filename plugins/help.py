"""Help menu: /help command plus its callback navigation."""

import logging

from pyrogram import Client, filters
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from utils import html_to_plain_text, is_maintenance_blocked

log = logging.getLogger("miko")

HELP_CAPTION = """<b>ʜᴇʟᴘ ᴍᴇɴᴜ</b>

<b>ᴛʜɪs ɪs ᴛʜᴇ ʙᴀsᴇ ᴠᴇʀsɪᴏɴ ᴏғ ᴛʜᴇ ʙᴏᴛ.</b>

<b>ᴀᴅᴅɪᴛɪᴏɴᴀʟ ғᴇᴀᴛᴜʀᴇs ᴀɴᴅ ᴄᴏᴍᴍᴀɴᴅs ᴡɪʟʟ ʙᴇ ᴀᴅᴅᴇᴅ ʟᴀᴛᴇʀ.</b>

<b>ᴀᴠᴀɪʟᴀʙʟᴇ ᴄᴏᴍᴍᴀɴᴅs</b>

<b>/start — ᴏᴘᴇɴ ᴛʜᴇ sᴛᴀʀᴛ ᴍᴇɴᴜ</b>
<b>/help — ᴏᴘᴇɴ ᴛʜᴇ ʜᴇʟᴘ ᴍᴇɴᴜ</b>"""

# CallbackQuery.answer() does not render HTML, so maintenance alerts shown
# there must be plain text -- generated once from the single source of
# truth (config.MAINTENANCE_TEXT) instead of duplicated per file.
MAINTENANCE_ALERT_TEXT = html_to_plain_text(config.MAINTENANCE_TEXT)

# Shown when a callback's source message is gone (deleted / unavailable).
MENU_UNAVAILABLE_ALERT_TEXT = "ᴛʜɪs ᴍᴇɴᴜ ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴀᴠᴀɪʟᴀʙʟᴇ."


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

    try:
        await message.reply_photo(
            photo=config.START_PIC,
            caption=get_help_caption(),
            reply_markup=get_help_keyboard(),
        )
    except (RPCError, ValueError, TypeError, OSError) as error:
        log.warning("Failed to send START_PIC on /help, falling back to text: %s", error)
        await message.reply_text(
            get_help_caption(),
            reply_markup=get_help_keyboard(),
        )


async def _edit_menu_message(
    message: Message,
    *,
    caption_or_text: str,
    keyboard: InlineKeyboardMarkup,
) -> None:
    """Edit a callback's source message in place.

    Uses caption editing for photo messages and text editing for the text
    fallback, never mixing the two. A no-op edit (``MessageNotModified``) is
    treated as harmless; any other edit failure is logged (without exposing
    secrets) but does not stop the bot or send a duplicate message.
    """
    try:
        if message.photo:
            await message.edit_caption(caption=caption_or_text, reply_markup=keyboard)
        else:
            await message.edit_text(caption_or_text, reply_markup=keyboard)
    except MessageNotModified:
        pass
    except RPCError as error:
        log.warning("Failed to edit menu message: %s", error)


@Client.on_callback_query(filters.regex("^open_help$"))
async def open_help_callback(client: Client, callback_query: CallbackQuery) -> None:
    if is_maintenance_blocked(callback_query.from_user.id):
        await callback_query.answer(MAINTENANCE_ALERT_TEXT, show_alert=True)
        return

    message = callback_query.message

    if message is None:
        await callback_query.answer(MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await _edit_menu_message(
        message,
        caption_or_text=get_help_caption(),
        keyboard=get_help_keyboard(),
    )
    await callback_query.answer()


@Client.on_callback_query(filters.regex("^back_start$"))
async def back_start_callback(client: Client, callback_query: CallbackQuery) -> None:
    # Imported lazily to avoid a circular import between start.py and help.py.
    from plugins.start import get_start_caption, get_start_keyboard

    if is_maintenance_blocked(callback_query.from_user.id):
        await callback_query.answer(MAINTENANCE_ALERT_TEXT, show_alert=True)
        return

    message = callback_query.message

    if message is None:
        await callback_query.answer(MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    caption = get_start_caption(callback_query.from_user, client.bot_name)

    await _edit_menu_message(
        message,
        caption_or_text=caption,
        keyboard=get_start_keyboard(),
    )
    await callback_query.answer()
