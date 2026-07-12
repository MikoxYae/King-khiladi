"""Start plugin: /start command and its help button."""

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, User

import config
from database.db import add_user
from utils import is_maintenance_blocked, safe_first_name, safe_last_name, safe_mention, safe_username


def get_start_caption(user: User, bot_name: str) -> str:
    mention = safe_mention(user)
    return (
        f"<b>ʜᴇʟʟᴏ {mention}</b>\n\n"
        f"<b>ɪ ᴀᴍ {bot_name}.</b>\n\n"
        "<b>ᴛʜɪs ʙᴏᴛ ɪs ᴄᴜʀʀᴇɴᴛʟʏ ʙᴇɪɴɢ ᴘʀᴇᴘᴀʀᴇᴅ ғᴏʀ ɪᴛs ᴍᴀɪɴ sᴇʀᴠɪᴄᴇs.</b>\n\n"
        "<b>ᴜsᴇ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ᴠɪᴇᴡ ᴛʜᴇ ʙᴀsɪᴄ ʜᴇʟᴘ ᴍᴇɴᴜ.</b>"
    )


def get_start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("ʜᴇʟᴘ", callback_data="open_help")]]
    )


@Client.on_message(filters.command("start") & filters.private)
async def start_command(client: Client, message: Message) -> None:
    user = message.from_user

    if is_maintenance_blocked(user.id):
        await message.reply_text(config.MAINTENANCE_TEXT)
        return

    try:
        await add_user(
            user_id=user.id,
            first_name=safe_first_name(user),
            last_name=safe_last_name(user),
            username=safe_username(user),
            mention=safe_mention(user),
        )
    except RuntimeError as error:
        client.log.warning("Failed to save user %s: %s", user.id, error)

    caption = get_start_caption(user, client.bot_name)
    keyboard = get_start_keyboard()

    try:
        await message.reply_photo(
            photo=config.START_PIC,
            caption=caption,
            reply_markup=keyboard,
        )
    except RPCError:
        await message.reply_text(caption, reply_markup=keyboard)
