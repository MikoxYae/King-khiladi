"""Settings > Admin: add/list/remove dynamic admins (owner-only)."""

import logging

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database.admins import add_admin, count_admins, is_owner, list_admins, remove_admin
from database.sessions import clear_session, start_session
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, safe_answer_callback
from utils import parse_positive_user_id, safe_text

log = logging.getLogger("miko")

_PAGE_SIZE = 8
OWNER_ONLY_ALERT_TEXT = "ᴏɴʟʏ ᴛʜᴇ ᴏᴡɴᴇʀ ᴄᴀɴ ᴍᴀɴᴀɢᴇ ᴀᴅᴍɪɴs."
CANNOT_REMOVE_SELF_ALERT_TEXT = "ʏᴏᴜ ᴄᴀɴɴᴏᴛ ʀᴇᴍᴏᴠᴇ ʏᴏᴜʀsᴇʟғ."
CANNOT_REMOVE_OWNER_ALERT_TEXT = "ᴛʜᴇ ᴏᴡɴᴇʀ ᴄᴀɴɴᴏᴛ ʙᴇ ʀᴇᴍᴏᴠᴇᴅ."
ADMIN_REMOVED_ALERT_TEXT = "ᴀᴅᴍɪɴ ʀᴇᴍᴏᴠᴇᴅ."
NOT_AN_ADMIN_ALERT_TEXT = "ᴛʜɪs ᴜsᴇʀ ɪs ɴᴏᴛ ᴀɴ ᴀᴅᴍɪɴ."


async def _require_owner_callback(callback_query: CallbackQuery) -> bool:
    if not is_owner(callback_query.from_user.id):
        await safe_answer_callback(callback_query, OWNER_ONLY_ALERT_TEXT, show_alert=True)
        return False
    return True


def get_admins_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("ᴀᴅᴅ ᴀᴅᴍɪɴ", callback_data="settings:admins:add")],
            [InlineKeyboardButton("ᴀᴅᴍɪɴ ʟɪsᴛ", callback_data="settings:admins:list:0")],
            [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:home")],
        ]
    )


async def _build_list_caption_and_keyboard(page: int) -> tuple[str, InlineKeyboardMarkup]:
    total = await count_admins()
    admins = await list_admins(skip=page * _PAGE_SIZE, limit=_PAGE_SIZE)

    if not admins:
        lines = ["<b>ᴀᴅᴍɪɴ ʟɪsᴛ</b>", "", "<b>ɴᴏ ᴀᴅᴍɪɴs ʜᴀᴠᴇ ʙᴇᴇɴ ᴀᴅᴅᴇᴅ ʏᴇᴛ.</b>"]
    else:
        lines = ["<b>ᴀᴅᴍɪɴ ʟɪsᴛ</b>", ""]
        for admin in admins:
            lines.append(f"<b>• {admin['user_id']}</b>")

    rows = [
        [
            InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ ᴀᴅᴍɪɴ", callback_data=f"settings:admins:remove_menu:{admin['user_id']}")
        ]
        for admin in admins
    ]

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("◀", callback_data=f"settings:admins:list:{page - 1}"))
    if (page + 1) * _PAGE_SIZE < total:
        nav_row.append(InlineKeyboardButton("▶", callback_data=f"settings:admins:list:{page + 1}"))
    if nav_row:
        rows.append(nav_row)

    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:admins")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


@Client.on_callback_query(filters.regex("^settings:admins$"))
async def settings_admins_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await _require_owner_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text="<b>ᴀᴅᴍɪɴ ᴍᴀɴᴀɢᴇᴍᴇɴᴛ</b>",
        keyboard=get_admins_menu_keyboard(),
    )


@Client.on_callback_query(filters.regex(r"^settings:admins:list:(\d+)$"))
async def settings_admins_list_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await _require_owner_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    page = int(callback_query.matches[0].group(1))
    caption, keyboard = await _build_list_caption_and_keyboard(page)

    await safe_answer_callback(callback_query)
    await edit_menu_message(message, caption_or_text=caption, keyboard=keyboard)


@Client.on_callback_query(filters.regex(r"^settings:admins:remove_menu:(\d+)$"))
async def settings_admins_remove_menu_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await _require_owner_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    target_user_id = int(callback_query.matches[0].group(1))
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=f"<b>ʀᴇᴍᴏᴠᴇ ᴀᴅᴍɪɴ {target_user_id}?</b>",
        keyboard=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ", callback_data=f"settings:admins:remove:{target_user_id}")],
                [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:admins:list:0")],
            ]
        ),
    )


@Client.on_callback_query(filters.regex(r"^settings:admins:remove:(\d+)$"))
async def settings_admins_remove_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await _require_owner_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    target_user_id = int(callback_query.matches[0].group(1))
    try:
        removed = await remove_admin(target_user_id, requested_by=callback_query.from_user.id)
    except ValueError as error:
        text = str(error)
        alert = CANNOT_REMOVE_SELF_ALERT_TEXT if "yourself" in text else CANNOT_REMOVE_OWNER_ALERT_TEXT
        await safe_answer_callback(callback_query, alert, show_alert=True)
        return

    await safe_answer_callback(
        callback_query, ADMIN_REMOVED_ALERT_TEXT if removed else NOT_AN_ADMIN_ALERT_TEXT, show_alert=True
    )
    caption, keyboard = await _build_list_caption_and_keyboard(0)
    await edit_menu_message(message, caption_or_text=caption, keyboard=keyboard)


@Client.on_callback_query(filters.regex("^settings:admins:add$"))
async def settings_admins_add_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await _require_owner_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await start_session(callback_query.from_user.id, flow="add_admin", step="awaiting_user_id")
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            "<b>ᴀᴅᴅ ᴀᴅᴍɪɴ</b>\n\n"
            "<b>sᴇɴᴅ ᴛʜᴇ ᴛᴇʟᴇɢʀᴀᴍ ᴜsᴇʀ ɪᴅ ᴏғ ᴛʜᴇ ᴘᴇʀsᴏɴ ᴛᴏ ᴀᴅᴅ, ᴏʀ /cancel.</b>"
        ),
        keyboard=InlineKeyboardMarkup([[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:admins")]]),
    )


async def handle_add_admin_input(client: Client, message: Message, session: dict) -> None:
    """Step handler dispatched from plugins/settings_input.py."""
    from database.sessions import clear_session as _clear_session

    if not is_owner(message.from_user.id):
        await _clear_session(message.from_user.id)
        return

    user_id = parse_positive_user_id(message.text or "")
    if user_id is None:
        await message.reply_text("<b>ᴘʟᴇᴀsᴇ sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍᴇʀɪᴄ ᴜsᴇʀ ɪᴅ, ᴏʀ /cancel.</b>")
        return

    try:
        await add_admin(user_id, added_by=message.from_user.id)
    except ValueError as error:
        text = "ᴛʜɪs ᴜsᴇʀ ɪs ᴀʟʀᴇᴀᴅʏ ᴀɴ ᴀᴅᴍɪɴ." if "already" in str(error) else safe_text(str(error))
        await message.reply_text(f"<b>{text}</b>")
        return

    await clear_session(message.from_user.id)
    await message.reply_text(
        f"<b>ᴀᴅᴍɪɴ ᴀᴅᴅᴇᴅ: {user_id}</b>",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:admins")]]),
    )
