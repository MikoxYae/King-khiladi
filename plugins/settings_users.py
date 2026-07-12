"""Settings > Users: read-only stats panel."""

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from database.memberships import get_user_stats
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, require_staff_callback, safe_answer_callback


def get_users_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("ʀᴇғʀᴇsʜ", callback_data="settings:users")],
            [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:home")],
        ]
    )


async def _build_caption() -> str:
    stats = await get_user_stats()
    return (
        "<b>ᴜsᴇʀ sᴛᴀᴛs</b>\n\n"
        f"<b>ᴛᴏᴛᴀʟ ᴜsᴇʀs: {stats['total']}</b>\n"
        f"<b>ᴘʀᴇᴍɪᴜᴍ ᴜsᴇʀs: {stats['premium']}</b>\n"
        f"<b>ɴᴏʀᴍᴀʟ ᴜsᴇʀs: {stats['normal']}</b>"
    )


@Client.on_callback_query(filters.regex("^settings:users$"))
async def settings_users_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return

    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await safe_answer_callback(callback_query)
    await edit_menu_message(message, caption_or_text=await _build_caption(), keyboard=get_users_keyboard())
