"""Start plugin: /start command, back_start navigation callback, and help button."""

import logging

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, User

import config
from database.admins import is_staff
from database.users import add_user
from plugins._menu import edit_menu_message, safe_answer_callback
from utils import html_to_plain_text, is_maintenance_blocked, safe_mention, safe_text

log = logging.getLogger("miko")

_MAINTENANCE_ALERT_TEXT = html_to_plain_text(config.MAINTENANCE_TEXT)
_MENU_UNAVAILABLE_TEXT = "ᴍᴇɴᴜ ᴜɴᴀᴠᴀɪʟᴀʙʟᴇ. ᴘʟᴇᴀsᴇ ᴜsᴇ /start ᴛᴏ ʀᴇᴏᴘᴇɴ."


def get_start_caption(user: User, bot_name: str) -> str:
    mention = safe_mention(user)
    name = safe_text(bot_name)
    return (
        f"<b>ʜᴇʟʟᴏ {mention}</b>\n\n"
        f"<b>ɪ ᴀᴍ {name}.</b>\n\n"
        "<b>ᴜsᴇ ᴛʜᴇ ʙᴜᴛᴛᴏɴs ʙᴇʟᴏᴡ ᴛᴏ ʙʀᴏᴡsᴇ ᴘʀᴇᴍɪᴜᴍ ᴘʟᴀɴs ᴏʀ ᴠɪᴇᴡ ʜᴇʟᴘ.</b>"
    )


def get_start_keyboard(*, show_settings: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("ʙᴜʏ", callback_data="buy:home"),
            InlineKeyboardButton("ʜᴇʟᴘ", callback_data="open_help"),
        ]
    ]
    if show_settings:
        rows.append([InlineKeyboardButton("sᴇᴛᴛɪɴɢs", callback_data="settings:home")])
    return InlineKeyboardMarkup(rows)


@Client.on_message(
    filters.command("start", prefixes=config.COMMAND_PREFIXES) & filters.private
)
async def start_command(client: Client, message: Message) -> None:
    user = message.from_user

    if is_maintenance_blocked(user.id) and not await is_staff(user.id):
        await message.reply_text(config.MAINTENANCE_TEXT)
        return

    try:
        await add_user(
            user_id=user.id,
            first_name=user.first_name or "",
            last_name=user.last_name,
            username=user.username,
            mention=safe_mention(user),
        )
    except RuntimeError as error:
        client.log.warning("Failed to save user %s: %s", user.id, error)

    caption = get_start_caption(user, client.bot_name)
    keyboard = get_start_keyboard(show_settings=await is_staff(user.id))

    try:
        await message.reply_photo(
            photo=config.START_PIC,
            caption=caption,
            reply_markup=keyboard,
        )
    except (RPCError, ValueError, TypeError, OSError) as error:
        log.warning(
            "Photo response failed on /start; using text fallback (%s).",
            type(error).__name__,
        )
        try:
            await message.reply_text(caption, reply_markup=keyboard)
        except (RPCError, ValueError, TypeError, OSError) as fallback_error:
            log.warning(
                "Text fallback also failed on /start (%s).",
                type(fallback_error).__name__,
            )


@Client.on_callback_query(filters.regex("^back_start$"))
async def back_start_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Navigate back to the start menu from any sub-screen.

    Used by: buy product list Back button, settings Back button, etc.
    Edits the existing message in place (caption or text) so the user stays
    in the same chat message rather than receiving a new one.
    """
    user = callback_query.from_user

    if is_maintenance_blocked(user.id) and not await is_staff(user.id):
        await safe_answer_callback(callback_query, _MAINTENANCE_ALERT_TEXT, show_alert=True)
        return

    if callback_query.message is None:
        await safe_answer_callback(callback_query, _MENU_UNAVAILABLE_TEXT, show_alert=True)
        return

    caption = get_start_caption(user, client.bot_name)
    keyboard = get_start_keyboard(show_settings=await is_staff(user.id))

    await safe_answer_callback(callback_query)
    await edit_menu_message(callback_query.message, caption_or_text=caption, keyboard=keyboard)
