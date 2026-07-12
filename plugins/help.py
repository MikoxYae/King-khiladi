"""Help menu: /help command plus its callback navigation."""

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from utils import is_maintenance_blocked

HELP_CAPTION = """<b>ʜᴇʟᴘ ᴍᴇɴᴜ</b>

<b>ᴛʜɪs ɪs ᴛʜᴇ ʙᴀsᴇ ᴠᴇʀsɪᴏɴ ᴏғ ᴛʜᴇ ʙᴏᴛ.</b>

<b>ᴀᴅᴅɪᴛɪᴏɴᴀʟ ғᴇᴀᴛᴜʀᴇs ᴀɴᴅ ᴄᴏᴍᴍᴀɴᴅs ᴡɪʟʟ ʙᴇ ᴀᴅᴅᴇᴅ ʟᴀᴛᴇʀ.</b>

<b>ᴀᴠᴀɪʟᴀʙʟᴇ ᴄᴏᴍᴍᴀɴᴅs</b>

<b>/start — ᴏᴘᴇɴ ᴛʜᴇ sᴛᴀʀᴛ ᴍᴇɴᴜ</b>
<b>/help — ᴏᴘᴇɴ ᴛʜᴇ ʜᴇʟᴘ ᴍᴇɴᴜ</b>"""


def get_help_caption() -> str:
    return HELP_CAPTION


def get_help_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="back_start")]]
    )


@Client.on_message(filters.command("help") & filters.private)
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
    except RPCError:
        await message.reply_text(
            get_help_caption(),
            reply_markup=get_help_keyboard(),
        )


@Client.on_callback_query(filters.regex("^open_help$"))
async def open_help_callback(client: Client, callback_query: CallbackQuery) -> None:
    if is_maintenance_blocked(callback_query.from_user.id):
        await callback_query.answer(config.MAINTENANCE_TEXT.strip(), show_alert=True)
        return

    message = callback_query.message

    try:
        if message.photo:
            await message.edit_caption(
                caption=get_help_caption(),
                reply_markup=get_help_keyboard(),
            )
        else:
            await message.edit_text(
                get_help_caption(),
                reply_markup=get_help_keyboard(),
            )
    except RPCError:
        pass

    await callback_query.answer()


@Client.on_callback_query(filters.regex("^back_start$"))
async def back_start_callback(client: Client, callback_query: CallbackQuery) -> None:
    # Imported lazily to avoid a circular import between start.py and help.py.
    from plugins.start import get_start_caption, get_start_keyboard

    if is_maintenance_blocked(callback_query.from_user.id):
        await callback_query.answer(config.MAINTENANCE_TEXT.strip(), show_alert=True)
        return

    message = callback_query.message
    caption = get_start_caption(callback_query.from_user, client.bot_name)

    try:
        if message.photo:
            await message.edit_caption(
                caption=caption,
                reply_markup=get_start_keyboard(),
            )
        else:
            await message.edit_text(
                caption,
                reply_markup=get_start_keyboard(),
            )
    except RPCError:
        pass

    await callback_query.answer()
