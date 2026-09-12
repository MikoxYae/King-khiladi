"""Settings > Support: configure the support contact shown to buyers."""

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database.sessions import clear_session, start_session
from database.settings import build_support_url, clear_support, get_settings, update_settings
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, require_staff_callback, safe_answer_callback
from plugins._settings_flow import delete_user_input, edit_session_menu
from utils import parse_positive_user_id, safe_text


def get_support_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("sᴇᴛ sᴜᴘᴘᴏʀᴛ ɪᴅ", callback_data="settings:support:set")],
            [InlineKeyboardButton("ᴄʟᴇᴀʀ sᴜᴘᴘᴏʀᴛ", callback_data="settings:support:clear")],
            [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:home")],
        ]
    )


async def build_support_caption() -> str:
    current_settings = await get_settings()
    support_user_id = current_settings.get("support_user_id")
    if not support_user_id:
        return "<b>sᴜᴘᴘᴏʀᴛ</b>\n\n<b>ᴄᴜʀʀᴇɴᴛ: ɴᴏᴛ sᴇᴛ</b>"

    url = build_support_url(current_settings)
    return f"<b>sᴜᴘᴘᴏʀᴛ</b>\n\n<b>ᴄᴜʀʀᴇɴᴛ ᴜsᴇʀ ɪᴅ: {support_user_id}</b>\n<b>ʟɪɴᴋ: {safe_text(url)}</b>"


@Client.on_callback_query(filters.regex("^settings:support$"))
async def settings_support_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await safe_answer_callback(callback_query)
    await edit_menu_message(message, caption_or_text=await build_support_caption(), keyboard=get_support_keyboard())


@Client.on_callback_query(filters.regex("^settings:support:set$"))
async def settings_support_set_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await start_session(
        callback_query.from_user.id,
        flow="set_support_id",
        step="awaiting_user_id",
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view="support_home",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text="<b>sᴇᴛ sᴜᴘᴘᴏʀᴛ ɪᴅ</b>\n\n<b>sᴇɴᴅ ᴛʜᴇ ᴛᴇʟᴇɢʀᴀᴍ ᴜsᴇʀ ɪᴅ ᴛᴏ ᴜsᴇ ғᴏʀ sᴜᴘᴘᴏʀᴛ, ᴏʀ /cancel.</b>",
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


@Client.on_callback_query(filters.regex("^settings:support:clear$"))
async def settings_support_clear_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await clear_support(updated_by=callback_query.from_user.id)
    await safe_answer_callback(callback_query, "sᴜᴘᴘᴏʀᴛ ᴄʟᴇᴀʀᴇᴅ.", show_alert=True)
    await edit_menu_message(message, caption_or_text=await build_support_caption(), keyboard=get_support_keyboard())


async def handle_set_support_id_input(client: Client, message: Message, session: dict) -> None:
    """Step handler dispatched from plugins/settings_input.py."""
    user_id_val = parse_positive_user_id(message.text or "")
    await delete_user_input(message)

    if user_id_val is None:
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>sᴇᴛ sᴜᴘᴘᴏʀᴛ ɪᴅ</b>\n\n<b>ɪɴᴠᴀʟɪᴅ ɪᴅ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍᴇʀɪᴄ ᴜsᴇʀ ɪᴅ, ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    username = None
    try:
        target_chat = await client.get_chat(user_id_val)
        username = target_chat.username
    except Exception:  # noqa: BLE001 - the numeric ID alone is still usable without a username
        username = None

    await update_settings(
        {"support_user_id": user_id_val, "support_username": username, "support_name": None},
        updated_by=message.from_user.id,
    )
    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text=await build_support_caption(),
        keyboard=get_support_keyboard(),
        fallback_user_id=message.from_user.id,
    )
