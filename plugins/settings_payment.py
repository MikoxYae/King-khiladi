"""Settings > Payment: UPI ID, payee name, payment API key, merchant, enable/disable."""

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database.catalog import count_enabled_plans, count_enabled_products
from database.sessions import clear_session, start_session
from database.settings import (
    SELLGRAM_MERCHANT,
    SELLGRAM_UPI_ID,
    apply_sellgram_profile,
    get_settings,
    is_payment_configured,
    update_settings,
)
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, require_staff_callback, safe_answer_callback
from plugins._settings_flow import delete_user_input, edit_session_menu
from utils import clean_display_text, mask_secret, mask_upi_id, safe_text

_MAX_UPI_ID_LENGTH = 64
_MAX_PAYEE_NAME_LENGTH = 64
_MAX_API_KEY_LENGTH = 256
_MAX_MERCHANT_LENGTH = 128


def get_payment_keyboard(*, payments_enabled: bool) -> InlineKeyboardMarkup:
    toggle_label = "ᴅɪsᴀʙʟᴇ ᴘᴀʏᴍᴇɴᴛs" if payments_enabled else "ᴇɴᴀʙʟᴇ ᴘᴀʏᴍᴇɴᴛs"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("sᴇᴛ ᴜᴘɪ ɪᴅ", callback_data="settings:payment:set_upi")],
            [InlineKeyboardButton("sᴇᴛ ᴘᴀʏᴇᴇ ɴᴀᴍᴇ", callback_data="settings:payment:set_payee")],
            [InlineKeyboardButton("sᴇᴛ ᴀᴘɪ ᴋᴇʏ", callback_data="settings:payment:set_key")],
            [InlineKeyboardButton("sᴇᴛ ᴍᴇʀᴄʜᴀɴᴛ", callback_data="settings:payment:set_merchant")],
            [InlineKeyboardButton("ᴀᴘᴘʟʏ sᴇʟʟɢʀᴀᴍ ᴘʀᴏғɪʟᴇ", callback_data="settings:payment:apply_sellgram")],
            [InlineKeyboardButton(toggle_label, callback_data="settings:payment:toggle")],
            [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:home")],
        ]
    )


async def build_payment_caption() -> tuple[str, bool]:
    current_settings = await get_settings()
    configured = is_payment_configured(current_settings)
    payments_enabled = bool(current_settings.get("payments_enabled"))

    merchant_display = mask_secret(current_settings.get("payment_merchant")) if current_settings.get("payment_merchant") else "ɴᴏᴛ sᴇᴛ (ᴏᴘᴛɪᴏɴᴀʟ)"

    lines = [
        "<b>ᴘᴀʏᴍᴇɴᴛ sᴇᴛᴛɪɴɢs</b>",
        "",
        f"<b>ᴜᴘɪ ɪᴅ: {safe_text(mask_upi_id(current_settings.get('upi_id')))}</b>",
        f"<b>ᴘᴀʏᴇᴇ ɴᴀᴍᴇ: {safe_text(current_settings.get('payee_name') or 'ɴᴏᴛ sᴇᴛ')}</b>",
        f"<b>ᴀᴘɪ ᴋᴇʏ: {safe_text(mask_secret(current_settings.get('payment_api_key')))}</b>",
        f"<b>ᴍᴇʀᴄʜᴀɴᴛ: {safe_text(merchant_display)}</b>",
        "<b>ᴀᴘɪ ᴍᴇᴛʜᴏᴅ: ɢᴇᴛ + ᴀᴜᴛᴏ ᴘᴏsᴛ ғᴀʟʟʙᴀᴄᴋ</b>",
        f"<b>sᴛᴀᴛᴜs: {'ᴇɴᴀʙʟᴇᴅ' if payments_enabled else 'ᴅɪsᴀʙʟᴇᴅ'}</b>",
    ]
    if not configured:
        lines.append("")
        lines.append("<b>sᴇᴛ ᴜᴘɪ ɪᴅ, ᴘᴀʏᴇᴇ ɴᴀᴍᴇ ᴀɴᴅ ᴀᴘɪ ᴋᴇʏ ʙᴇғᴏʀᴇ ᴇɴᴀʙʟɪɴɢ ᴘᴀʏᴍᴇɴᴛs.</b>")
    return "\n".join(lines), payments_enabled


@Client.on_callback_query(filters.regex("^settings:payment$"))
async def settings_payment_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await safe_answer_callback(callback_query)
    caption, payments_enabled = await build_payment_caption()
    await edit_menu_message(message, caption_or_text=caption, keyboard=get_payment_keyboard(payments_enabled=payments_enabled))


async def _start_input_flow(callback_query: CallbackQuery, *, flow: str, prompt: str) -> None:
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await start_session(
        callback_query.from_user.id,
        flow=flow,
        step="awaiting_value",
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view="payment_home",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=prompt,
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


@Client.on_callback_query(filters.regex("^settings:payment:set_upi$"))
async def settings_payment_set_upi_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await _start_input_flow(
        callback_query,
        flow="set_upi_id",
        prompt="<b>sᴇᴛ ᴜᴘɪ ɪᴅ</b>\n\n<b>sᴇɴᴅ ᴛʜᴇ ᴜᴘɪ ɪᴅ (ᴇ.ɢ. ɴᴀᴍᴇ@ʙᴀɴᴋ), ᴏʀ /cancel.</b>",
    )


@Client.on_callback_query(filters.regex("^settings:payment:set_payee$"))
async def settings_payment_set_payee_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await _start_input_flow(
        callback_query,
        flow="set_payee_name",
        prompt="<b>sᴇᴛ ᴘᴀʏᴇᴇ ɴᴀᴍᴇ</b>\n\n<b>sᴇɴᴅ ᴛʜᴇ ᴘᴀʏᴇᴇ ɴᴀᴍᴇ ᴛᴏ sʜᴏᴡ ᴏɴ ᴛʜᴇ QR, ᴏʀ /cancel.</b>",
    )


@Client.on_callback_query(filters.regex("^settings:payment:set_key$"))
async def settings_payment_set_key_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await _start_input_flow(
        callback_query,
        flow="set_api_key",
        prompt="<b>sᴇᴛ ᴀᴘɪ ᴋᴇʏ</b>\n\n<b>sᴇɴᴅ ᴛʜᴇ ᴘᴀʏᴍᴇɴᴛ ᴀᴘɪ ᴋᴇʏ, ᴏʀ /cancel.</b>\n\n<b>ᴛʜɪs ᴍᴇssᴀɢᴇ ᴡɪʟʟ ɴᴏᴛ ʙᴇ ʟᴏɢɢᴇᴅ.</b>",
    )


@Client.on_callback_query(filters.regex("^settings:payment:set_merchant$"))
async def settings_payment_set_merchant_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await _start_input_flow(
        callback_query,
        flow="set_merchant",
        prompt=(
            "<b>sᴇᴛ ᴍᴇʀᴄʜᴀɴᴛ</b>\n\n"
            "<b>sᴇɴᴅ ᴛʜᴇ ᴍᴇʀᴄʜᴀɴᴛ ɪᴅᴇɴᴛɪғɪᴇʀ ᴘʀᴏᴠɪᴅᴇᴅ ʙʏ ʏᴏᴜʀ ᴘᴀʏᴍᴇɴᴛ ᴘʀᴏᴠɪᴅᴇʀ, ᴏʀ /cancel.</b>\n\n"
            "<b>ᴛʜɪs ɪs ᴏᴘᴛɪᴏɴᴀʟ — ᴏɴʟʏ ᴄᴏɴғɪɢᴜʀᴇ ɪᴛ ɪғ ʏᴏᴜʀ ᴘʀᴏᴠɪᴅᴇʀ ʀᴇϙᴜɪʀᴇs ɪᴛ.</b>\n\n"
            "<b>ᴛʜɪs ᴍᴇssᴀɢᴇ ᴡɪʟʟ ɴᴏᴛ ʙᴇ ʟᴏɢɢᴇᴅ.</b>"
        ),
    )


@Client.on_callback_query(filters.regex("^settings:payment:apply_sellgram$"))
async def settings_payment_apply_sellgram_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await apply_sellgram_profile(updated_by=callback_query.from_user.id)
    await safe_answer_callback(
        callback_query,
        f"Sellgram profile applied: {SELLGRAM_UPI_ID} / {SELLGRAM_MERCHANT}",
        show_alert=True,
    )
    caption, payments_enabled = await build_payment_caption()
    await edit_menu_message(
        message,
        caption_or_text=caption,
        keyboard=get_payment_keyboard(payments_enabled=payments_enabled),
    )


@Client.on_callback_query(filters.regex("^settings:payment:toggle$"))
async def settings_payment_toggle_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    current_settings = await get_settings()
    payments_enabled = bool(current_settings.get("payments_enabled"))

    if not payments_enabled:
        if not is_payment_configured(current_settings):
            await safe_answer_callback(
                callback_query, "sᴇᴛ ᴜᴘɪ ɪᴅ, ᴘᴀʏᴇᴇ ɴᴀᴍᴇ ᴀɴᴅ ᴀᴘɪ ᴋᴇʏ ғɪʀsᴛ.", show_alert=True
            )
            return
        if await count_enabled_products() == 0 or await count_enabled_plans() == 0:
            await safe_answer_callback(
                callback_query, "ᴀᴅᴅ ᴀᴛ ʟᴇᴀsᴛ ᴏɴᴇ ᴘʀᴏᴅᴜᴄᴛ ᴀɴᴅ ᴘʟᴀɴ ғɪʀsᴛ.", show_alert=True
            )
            return

    await update_settings({"payments_enabled": not payments_enabled}, updated_by=callback_query.from_user.id)
    await safe_answer_callback(callback_query)
    caption, new_state = await build_payment_caption()
    await edit_menu_message(message, caption_or_text=caption, keyboard=get_payment_keyboard(payments_enabled=new_state))


async def handle_set_upi_id_input(client: Client, message: Message, session: dict) -> None:
    value = clean_display_text(message.text, max_length=_MAX_UPI_ID_LENGTH)
    await delete_user_input(message)

    if value is None or "@" not in value:
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>sᴇᴛ ᴜᴘɪ ɪᴅ</b>\n\n<b>ɪɴᴠᴀʟɪᴅ ᴜᴘɪ ɪᴅ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ᴜᴘɪ ɪᴅ (ᴇ.ɢ. ɴᴀᴍᴇ@ʙᴀɴᴋ), ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    await update_settings({"upi_id": value}, updated_by=message.from_user.id)
    await clear_session(message.from_user.id)
    caption, payments_enabled = await build_payment_caption()
    await edit_session_menu(
        client,
        session,
        caption_or_text=caption,
        keyboard=get_payment_keyboard(payments_enabled=payments_enabled),
        fallback_user_id=message.from_user.id,
    )


async def handle_set_payee_name_input(client: Client, message: Message, session: dict) -> None:
    value = clean_display_text(message.text, max_length=_MAX_PAYEE_NAME_LENGTH)
    await delete_user_input(message)

    if value is None:
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>sᴇᴛ ᴘᴀʏᴇᴇ ɴᴀᴍᴇ</b>\n\n<b>ɪɴᴠᴀʟɪᴅ ɴᴀᴍᴇ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ᴘᴀʏᴇᴇ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    await update_settings({"payee_name": value}, updated_by=message.from_user.id)
    await clear_session(message.from_user.id)
    caption, payments_enabled = await build_payment_caption()
    await edit_session_menu(
        client,
        session,
        caption_or_text=caption,
        keyboard=get_payment_keyboard(payments_enabled=payments_enabled),
        fallback_user_id=message.from_user.id,
    )


async def handle_set_api_key_input(client: Client, message: Message, session: dict) -> None:
    value = clean_display_text(message.text, max_length=_MAX_API_KEY_LENGTH)

    # Delete the raw API key message first (mandatory best-effort, before any other action).
    await delete_user_input(message)

    if value is None:
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>sᴇᴛ ᴀᴘɪ ᴋᴇʏ</b>\n\n<b>ɪɴᴠᴀʟɪᴅ ᴋᴇʏ. sᴇɴᴅ ᴛʜᴇ ᴘᴀʏᴍᴇɴᴛ ᴀᴘɪ ᴋᴇʏ, ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    await update_settings({"payment_api_key": value}, updated_by=message.from_user.id)
    await clear_session(message.from_user.id)

    # Show only masked status -- never repeat the raw key.
    caption, payments_enabled = await build_payment_caption()
    await edit_session_menu(
        client,
        session,
        caption_or_text=caption,
        keyboard=get_payment_keyboard(payments_enabled=payments_enabled),
        fallback_user_id=message.from_user.id,
    )


async def handle_set_merchant_input(client: Client, message: Message, session: dict) -> None:
    """Handle the merchant identifier input.

    The merchant value is deleted from chat best-effort before any other
    action (same policy as the API key). It is never logged or shown in full
    -- only masked in the Settings panel.
    """
    value = clean_display_text(message.text, max_length=_MAX_MERCHANT_LENGTH)

    # Delete the raw merchant message first -- best-effort, before any other action.
    await delete_user_input(message)

    if value is None:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                "<b>sᴇᴛ ᴍᴇʀᴄʜᴀɴᴛ</b>\n\n"
                "<b>ɪɴᴠᴀʟɪᴅ ᴠᴀʟᴜᴇ. sᴇɴᴅ ᴛʜᴇ ᴍᴇʀᴄʜᴀɴᴛ ɪᴅᴇɴᴛɪғɪᴇʀ, ᴏʀ /cancel.</b>"
            ),
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    await update_settings({"payment_merchant": value}, updated_by=message.from_user.id)
    await clear_session(message.from_user.id)

    # Show only masked status -- never repeat the raw merchant value.
    caption, payments_enabled = await build_payment_caption()
    await edit_session_menu(
        client,
        session,
        caption_or_text=caption,
        keyboard=get_payment_keyboard(payments_enabled=payments_enabled),
        fallback_user_id=message.from_user.id,
    )
