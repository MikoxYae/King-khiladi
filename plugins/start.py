"""Start plugin: /start command and its help button."""

import logging

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, User

import config
from database.admins import is_staff
from database.users import add_user
from utils import is_maintenance_blocked, safe_mention, safe_text

log = logging.getLogger("miko")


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
