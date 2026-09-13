"""Start Manager Settings plugin.

Manages the dynamic /start configuration: photo, message, and custom buttons.
All UI stays in the persistent Settings message; never sends new messages
unless the Settings message is unavailable (fallback handled by _settings_flow).

Callback namespace: ``settings:stmgr:*``
Input flows registered in settings_input._FLOW_HANDLERS:
  ``set_start_photo``        — text step (URL), photo step handled separately
  ``set_start_message``      — text step
  ``add_start_btn``          — step "waiting_label", then callback for type/target
  ``edit_start_btn_label``   — text step, data["btn_id"] set by caller
  ``edit_start_btn_url``     — text step, data["btn_id"] set by caller
"""

import logging

from pyrogram import Client, filters
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from database import start_manager as sm
from database.catalog import list_enabled_products
from database.sessions import clear_session, get_session, start_session
from plugins._menu import (
    MENU_UNAVAILABLE_ALERT_TEXT,
    edit_menu_message,
    require_staff_callback,
    safe_answer_callback,
)
from plugins._settings_flow import delete_user_input, edit_session_menu
from services.rich_text import message_to_safe_html, rich_text_help_html

log = logging.getLogger("miko")

_CANCEL_BTN = InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")
_BACK_HOME_BTN = InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:stmgr:home")


# ------------------------------------------------------------------ home --

async def build_home_caption() -> str:
    cfg = await sm.get_start_config()
    photo_label = {
        sm.PHOTO_DEFAULT: "ᴅᴇꜰᴀᴜʟᴛ",
        sm.PHOTO_CUSTOM: "ᴄᴜsᴛᴏᴍ",
        sm.PHOTO_REMOVED: "ʀᴇᴍᴏᴠᴇᴅ",
    }.get(cfg["photo_state"], "ᴅᴇꜰᴀᴜʟᴛ")
    msg_label = "ᴄᴜsᴛᴏᴍ" if cfg["message"] else "ᴅᴇꜰᴀᴜʟᴛ"
    active_btns = sum(1 for b in cfg["buttons"] if b.get("enabled", True))
    return (
        "<b>sᴛᴀʀᴛ ᴍᴀɴᴀɢᴇʀ</b>\n\n"
        f"<b>ᴘʜᴏᴛᴏ:</b> {photo_label}\n"
        f"<b>ᴍᴇssᴀɢᴇ:</b> {msg_label}\n"
        f"<b>ʙᴜᴛᴛᴏɴs:</b> {active_btns} ᴀᴄᴛɪᴠᴇ"
    )


def get_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("sᴇᴛ ᴘʜᴏᴛᴏ", callback_data="settings:stmgr:set_photo"),
                InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ ᴘʜᴏᴛᴏ", callback_data="settings:stmgr:remove_photo"),
            ],
            [
                InlineKeyboardButton("ᴇᴅɪᴛ ᴍᴇssᴀɢᴇ", callback_data="settings:stmgr:edit_msg"),
                InlineKeyboardButton("ʀᴇsᴇᴛ ᴍᴇssᴀɢᴇ", callback_data="settings:stmgr:reset_msg"),
            ],
            [
                InlineKeyboardButton("ᴀᴅᴅ ʙᴜᴛᴛᴏɴ", callback_data="settings:stmgr:add_btn"),
                InlineKeyboardButton("ᴍᴀɴᴀɢᴇ ʙᴜᴛᴛᴏɴs", callback_data="settings:stmgr:manage_btns"),
            ],
            [InlineKeyboardButton("ᴄʜᴇᴄᴋ sᴛᴀʀᴛ", callback_data="settings:stmgr:check_start")],
            [InlineKeyboardButton("ʙᴏʟᴅ / ʙʟᴏᴄᴋǫᴜᴏᴛᴇ ʜᴇʟᴘ", callback_data="settings:stmgr:format_help")],
            [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:home")],
        ]
    )


async def render_home(message: Message) -> None:
    caption = await build_home_caption()
    await edit_menu_message(message, caption_or_text=caption, keyboard=get_home_keyboard())


# ------------------------------------------------------------------ home callback --

@Client.on_callback_query(filters.regex("^settings:stmgr:home$"))
async def stmgr_home_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    await clear_session(callback_query.from_user.id)
    await safe_answer_callback(callback_query)
    await render_home(message)


@Client.on_callback_query(filters.regex("^settings:stmgr:format_help$"))
async def stmgr_format_help_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=rich_text_help_html(title="sᴛᴀʀᴛ ᴍᴇssᴀɢᴇ ғᴏʀᴍᴀᴛ"),
        keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
    )


# ------------------------------------------------------------------ photo --

@Client.on_callback_query(filters.regex("^settings:stmgr:set_photo$"))
async def stmgr_set_photo_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    user_id = callback_query.from_user.id
    await start_session(
        user_id,
        flow="set_start_photo",
        step="waiting_photo",
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view="start_manager_home",
    )
    prompt = (
        "<b>sᴇᴛ sᴛᴀʀᴛ ᴘʜᴏᴛᴏ</b>\n\n"
        "<b>sᴇɴᴅ ᴀ ᴘʜᴏᴛᴏ</b> ᴏʀ ᴘᴀsᴛᴇ ᴀɴ <b>https:// ɪᴍᴀɢᴇ ᴜʀʟ</b>.\n\n"
        "<b>ᴛʏᴘᴇ /cancel ᴛᴏ ᴀʙᴏʀᴛ.</b>"
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=prompt,
        keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
    )


@Client.on_callback_query(filters.regex("^settings:stmgr:remove_photo$"))
async def stmgr_remove_photo_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    await sm.remove_photo()
    await safe_answer_callback(callback_query)
    await render_home(message)


# Input handler called by settings_input.py for text (URL) input
async def handle_set_start_photo_text_input(
    client: Client, message: Message, session: dict
) -> None:
    url = (message.text or "").strip()
    await delete_user_input(message)

    ok, err = sm.validate_url(url)
    if not ok:
        # Edit menu to show validation error
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                f"<b>sᴇᴛ sᴛᴀʀᴛ ᴘʜᴏᴛᴏ</b>\n\n"
                f"<b>ɪɴᴠᴀʟɪᴅ URL:</b> {err}\n\n"
                "<b>sᴇɴᴅ ᴀ ᴘʜᴏᴛᴏ ᴏʀ ᴘᴀsᴛᴇ ᴀɴ https:// ᴜʀʟ. ᴛʏᴘᴇ /cancel ᴛᴏ ᴀʙᴏʀᴛ.</b>"
            ),
            keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
            fallback_user_id=message.from_user.id,
        )
        return

    await sm.set_photo(url)
    await clear_session(message.from_user.id)
    menu_msg = await edit_session_menu(
        client,
        session,
        caption_or_text="<b>sᴛᴀʀᴛ ᴘʜᴏᴛᴏ ᴜᴘᴅᴀᴛᴇᴅ.</b>",
        keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
        fallback_user_id=message.from_user.id,
    )


# Photo upload handler called by settings_input.py for photo messages
async def handle_set_start_photo_upload(
    client: Client, message: Message, session: dict
) -> None:
    """Handle an uploaded photo during the set_start_photo flow."""
    await delete_user_input(message)

    photo = message.photo
    if not photo:
        return

    # Use the largest available size's file_id
    file_id = photo.file_id
    await sm.set_photo(file_id)
    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text="<b>sᴛᴀʀᴛ ᴘʜᴏᴛᴏ ᴜᴘᴅᴀᴛᴇᴅ.</b>",
        keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
        fallback_user_id=message.from_user.id,
    )


# ------------------------------------------------------------------ message --

@Client.on_callback_query(filters.regex("^settings:stmgr:edit_msg$"))
async def stmgr_edit_msg_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    user_id = callback_query.from_user.id
    await start_session(
        user_id,
        flow="set_start_message",
        step="waiting_message",
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view="start_manager_home",
    )
    prompt = (
        "<b>ᴇᴅɪᴛ sᴛᴀʀᴛ ᴍᴇssᴀɢᴇ</b>\n\n"
        "<b>ᴀʟʟᴏᴡᴇᴅ ᴘʟᴀᴄᴇʜᴏʟᴅᴇʀs:</b>\n"
        "<code>{mention}</code> — ᴜsᴇʀ ᴍᴇɴᴛɪᴏɴ\n"
        "<code>{first_name}</code> — ᴜsᴇʀ's ꜰɪʀsᴛ ɴᴀᴍᴇ\n"
        "<code>{bot_name}</code> — ʙᴏᴛ ɴᴀᴍᴇ\n\n"
        "<b>sᴇɴᴅ ʏᴏᴜʀ ɴᴇᴡ ᴍᴇssᴀɢᴇ ᴛᴇxᴛ.</b>\n"
        "ʙᴏʟᴅ ᴀɴᴅ ǫᴜᴏᴛᴇ/ʙʟᴏᴄᴋǫᴜᴏᴛᴇ ғᴏʀᴍᴀᴛᴛɪɴɢ ғʀᴏᴍ ᴛᴇʟᴇɢʀᴀᴍ ᴡɪʟʟ ʙᴇ ᴘʀᴇsᴇʀᴠᴇᴅ.\n"
        "ʏᴏᴜ ᴄᴀɴ ᴀʟsᴏ ᴛʏᴘᴇ &lt;b&gt;...&lt;/b&gt; ᴀɴᴅ &lt;blockquote&gt;...&lt;/blockquote&gt;.\n\n"
        "<b>ᴛʏᴘᴇ /cancel ᴛᴏ ᴀʙᴏʀᴛ.</b>"
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=prompt,
        keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
    )


@Client.on_callback_query(filters.regex("^settings:stmgr:reset_msg$"))
async def stmgr_reset_msg_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    await sm.reset_message()
    await safe_answer_callback(callback_query)
    await render_home(message)


async def handle_set_start_message_input(
    client: Client, message: Message, session: dict
) -> None:
    formatted_template, plain_template, _has_formatting = message_to_safe_html(message)
    template = plain_template
    await delete_user_input(message)

    ok, err = sm.validate_message_template(template)
    if not ok:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                f"<b>ᴇᴅɪᴛ sᴛᴀʀᴛ ᴍᴇssᴀɢᴇ</b>\n\n"
                f"<b>ᴇʀʀᴏʀ:</b> {err}\n\n"
                "<b>ᴛʀʏ ᴀɢᴀɪɴ ᴏʀ ᴛʏᴘᴇ /cancel ᴛᴏ ᴀʙᴏʀᴛ.</b>"
            ),
            keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
            fallback_user_id=message.from_user.id,
        )
        return

    await sm.set_message(formatted_template)
    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text="<b>sᴛᴀʀᴛ ᴍᴇssᴀɢᴇ ᴜᴘᴅᴀᴛᴇᴅ.</b>",
        keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
        fallback_user_id=message.from_user.id,
    )


# ----------------------------------------------------------- add button --

@Client.on_callback_query(filters.regex("^settings:stmgr:add_btn$"))
async def stmgr_add_btn_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    cfg = await sm.get_start_config()
    if len(cfg["buttons"]) >= sm.MAX_BUTTONS:
        await safe_answer_callback(
            callback_query,
            f"Maximum of {sm.MAX_BUTTONS} buttons allowed.",
            show_alert=True,
        )
        return

    user_id = callback_query.from_user.id
    await start_session(
        user_id,
        flow="add_start_btn",
        step="waiting_label",
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view="start_manager_home",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            "<b>ᴀᴅᴅ ʙᴜᴛᴛᴏɴ</b>\n\n"
            "<b>sᴇɴᴅ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʟᴀʙᴇʟ</b> (ᴍᴀx 64 ᴄʜᴀʀs).\n"
            "<b>ᴛʏᴘᴇ /cancel ᴛᴏ ᴀʙᴏʀᴛ.</b>"
        ),
        keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
    )


async def handle_add_start_btn_input(
    client: Client, message: Message, session: dict
) -> None:
    """Handle text input during the add_start_btn flow."""
    step = session.get("step", "")
    user_id = message.from_user.id

    if step == "waiting_label":
        label = (message.text or "").strip()
        await delete_user_input(message)
        ok, err = sm.validate_button_label(label)
        if not ok:
            await edit_session_menu(
                client,
                session,
                caption_or_text=(
                    f"<b>ᴀᴅᴅ ʙᴜᴛᴛᴏɴ</b>\n\n"
                    f"<b>ɪɴᴠᴀʟɪᴅ ʟᴀʙᴇʟ:</b> {err}\n\n"
                    "<b>sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ʟᴀʙᴇʟ ᴏʀ ᴛʏᴘᴇ /cancel.</b>"
                ),
                keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
                fallback_user_id=user_id,
            )
            return

        # Label valid — advance to type selection via session update and keyboard
        from database.sessions import update_session
        await update_session(user_id, step="waiting_type", data={"label": label})
        updated_session = dict(session)
        updated_session["step"] = "waiting_type"
        updated_session["data"] = {"label": label}
        await edit_session_menu(
            client,
            updated_session,
            caption_or_text=(
                f"<b>ᴀᴅᴅ ʙᴜᴛᴛᴏɴ</b>\n\n"
                f"<b>ʟᴀʙᴇʟ:</b> {label}\n\n"
                "<b>ᴄʜᴏᴏsᴇ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ᴛʏᴘᴇ:</b>"
            ),
            keyboard=_type_selection_keyboard(),
            fallback_user_id=user_id,
        )

    elif step == "waiting_url":
        # URL for a url-type button
        url = (message.text or "").strip()
        await delete_user_input(message)
        ok, err = sm.validate_url(url)
        if not ok:
            await edit_session_menu(
                client,
                session,
                caption_or_text=(
                    f"<b>ᴀᴅᴅ ʙᴜᴛᴛᴏɴ</b>\n\n"
                    f"<b>ɪɴᴠᴀʟɪᴅ ᴜʀʟ:</b> {err}\n\n"
                    "<b>ᴘᴀsᴛᴇ ᴀ ᴠᴀʟɪᴅ https:// ᴜʀʟ ᴏʀ ᴛʏᴘᴇ /cancel.</b>"
                ),
                keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
                fallback_user_id=user_id,
            )
            return
        label = (session.get("data") or {}).get("label", "")
        try:
            await sm.add_button(label, sm.BTN_URL, target=url)
        except (ValueError, RuntimeError) as exc:
            await edit_session_menu(
                client,
                session,
                caption_or_text=f"<b>ᴇʀʀᴏʀ:</b> {exc}",
                keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
                fallback_user_id=user_id,
            )
            await clear_session(user_id)
            return
        await clear_session(user_id)
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ʙᴜᴛᴛᴏɴ ᴀᴅᴅᴇᴅ.</b>",
            keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
            fallback_user_id=user_id,
        )


def _type_selection_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("ʙᴜʏ", callback_data="settings:stmgr:btn_type:buy"),
                InlineKeyboardButton("ʜᴇʟᴘ", callback_data="settings:stmgr:btn_type:help"),
            ],
            [
                InlineKeyboardButton("ᴘʀᴏᴅᴜᴄᴛ", callback_data="settings:stmgr:btn_type:product"),
                InlineKeyboardButton("ᴜʀʟ", callback_data="settings:stmgr:btn_type:url"),
            ],
            [InlineKeyboardButton("ᴘʀᴏᴅᴜᴄᴛ ᴅᴇᴍᴏ", callback_data="settings:stmgr:btn_type:product_demo")],
            [_CANCEL_BTN],
        ]
    )


@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_type:(\w+)$"))
async def stmgr_btn_type_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    user_id = callback_query.from_user.id
    session = await get_session(user_id)
    if session is None or session.get("flow") != "add_start_btn":
        await safe_answer_callback(callback_query, "sᴇssɪᴏɴ ᴇxᴘɪʀᴇᴅ.", show_alert=True)
        return

    btn_type = callback_query.matches[0].group(1)
    if btn_type not in sm.VALID_BTN_TYPES:
        await safe_answer_callback(callback_query, "ɪɴᴠᴀʟɪᴅ ᴛʏᴘᴇ.", show_alert=True)
        return

    label = (session.get("data") or {}).get("label", "")
    await safe_answer_callback(callback_query)

    if btn_type in (sm.BTN_BUY, sm.BTN_HELP):
        # No target needed — save immediately
        try:
            await sm.add_button(label, btn_type)
        except (ValueError, RuntimeError) as exc:
            await edit_menu_message(
                message,
                caption_or_text=f"<b>ᴇʀʀᴏʀ:</b> {exc}",
                keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
            )
            await clear_session(user_id)
            return
        await clear_session(user_id)
        await render_home(message)

    elif btn_type == sm.BTN_URL:
        # Ask for URL via text input
        from database.sessions import update_session
        await update_session(user_id, step="waiting_url")
        await edit_menu_message(
            message,
            caption_or_text=(
                "<b>ᴀᴅᴅ ʙᴜᴛᴛᴏɴ — URL</b>\n\n"
                "<b>ᴘᴀsᴛᴇ ᴛʜᴇ https:// ʟɪɴᴋ</b> ꜰᴏʀ ᴛʜɪs ʙᴜᴛᴛᴏɴ.\n"
                "<b>ᴛʏᴘᴇ /cancel ᴛᴏ ᴀʙᴏʀᴛ.</b>"
            ),
            keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
        )

    elif btn_type == sm.BTN_PRODUCT:
        # Show enabled product list
        try:
            products = await list_enabled_products()
        except RuntimeError:
            products = []

        if not products:
            await edit_menu_message(
                message,
                caption_or_text=(
                    "<b>ᴀᴅᴅ ʙᴜᴛᴛᴏɴ — ᴘʀᴏᴅᴜᴄᴛ</b>\n\n"
                    "<b>ɴᴏ ᴇɴᴀʙʟᴇᴅ ᴘʀᴏᴅᴜᴄᴛs ꜰᴏᴜɴᴅ.</b>"
                ),
                keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
            )
            return

        rows = []
        for p in products[:20]:
            rows.append([
                InlineKeyboardButton(
                    p["name"],
                    callback_data=f"settings:stmgr:btn_product:{p['code']}",
                )
            ])
        rows.append([_CANCEL_BTN])
        await edit_menu_message(
            message,
            caption_or_text="<b>ᴀᴅᴅ ʙᴜᴛᴛᴏɴ — ᴄʜᴏᴏsᴇ ᴘʀᴏᴅᴜᴄᴛ:</b>",
            keyboard=InlineKeyboardMarkup(rows),
        )

    elif btn_type == sm.BTN_PRODUCT_DEMO:
        # Show only products that currently have a valid, enabled demo.
        try:
            products = await list_enabled_products()
        except RuntimeError:
            products = []
        from database.catalog import has_valid_enabled_demo
        demo_products = [p for p in products if has_valid_enabled_demo(p)]

        if not demo_products:
            await edit_menu_message(
                message,
                caption_or_text=(
                    "<b>ᴀᴅᴅ ʙᴜᴛᴛᴏɴ — ᴘʀᴏᴅᴜᴄᴛ ᴅᴇᴍᴏ</b>\n\n"
                    "<b>ɴᴏ ᴘʀᴏᴅᴜᴄᴛs ᴡɪᴛʜ ᴀɴ ᴇɴᴀʙʟᴇᴅ ᴅᴇᴍᴏ ꜰᴏᴜɴᴅ.</b>"
                ),
                keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
            )
            return

        rows = []
        for p in demo_products[:20]:
            rows.append([
                InlineKeyboardButton(
                    p["name"],
                    callback_data=f"settings:stmgr:btn_demo_product:{p['code']}",
                )
            ])
        rows.append([_CANCEL_BTN])
        await edit_menu_message(
            message,
            caption_or_text="<b>ᴀᴅᴅ ʙᴜᴛᴛᴏɴ — ᴄʜᴏᴏsᴇ ᴘʀᴏᴅᴜᴄᴛ ᴅᴇᴍᴏ:</b>",
            keyboard=InlineKeyboardMarkup(rows),
        )


@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_product:([a-f0-9]{6})$"))
async def stmgr_btn_product_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    user_id = callback_query.from_user.id
    session = await get_session(user_id)
    if session is None or session.get("flow") != "add_start_btn":
        await safe_answer_callback(callback_query, "sᴇssɪᴏɴ ᴇxᴘɪʀᴇᴅ.", show_alert=True)
        return

    product_code = callback_query.matches[0].group(1)
    label = (session.get("data") or {}).get("label", "")

    try:
        await sm.add_button(label, sm.BTN_PRODUCT, target=product_code)
    except (ValueError, RuntimeError) as exc:
        await safe_answer_callback(callback_query, str(exc), show_alert=True)
        return

    await clear_session(user_id)
    await safe_answer_callback(callback_query)
    await render_home(message)


@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_demo_product:([a-f0-9]{6})$"))
async def stmgr_btn_demo_product_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    user_id = callback_query.from_user.id
    session = await get_session(user_id)
    if session is None or session.get("flow") != "add_start_btn":
        await safe_answer_callback(callback_query, "sᴇssɪᴏɴ ᴇxᴘɪʀᴇᴅ.", show_alert=True)
        return

    product_code = callback_query.matches[0].group(1)
    label = (session.get("data") or {}).get("label", "")

    try:
        await sm.add_button(label, sm.BTN_PRODUCT_DEMO, target=product_code)
    except (ValueError, RuntimeError) as exc:
        await safe_answer_callback(callback_query, str(exc), show_alert=True)
        return

    await clear_session(user_id)
    await safe_answer_callback(callback_query)
    await render_home(message)


# ------------------------------------------------------- manage buttons --

@Client.on_callback_query(filters.regex("^settings:stmgr:manage_btns$"))
async def stmgr_manage_btns_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    cfg = await sm.get_start_config()
    buttons = sorted(cfg["buttons"], key=lambda b: b.get("sort_order", 0))

    if not buttons:
        await safe_answer_callback(callback_query)
        await edit_menu_message(
            message,
            caption_or_text="<b>ᴍᴀɴᴀɢᴇ ʙᴜᴛᴛᴏɴs</b>\n\n<b>ɴᴏ ʙᴜᴛᴛᴏɴs ᴄᴏɴꜰɪɢᴜʀᴇᴅ.</b>",
            keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
        )
        return

    rows = []
    for btn in buttons[:12]:
        status = "" if btn.get("enabled", True) else " [ᴏꜰꜰ]"
        rows.append([
            InlineKeyboardButton(
                f"{btn['label']}{status}",
                callback_data=f"settings:stmgr:btn:{btn['id']}",
            )
        ])
    rows.append([_BACK_HOME_BTN])

    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text="<b>ᴍᴀɴᴀɢᴇ ʙᴜᴛᴛᴏɴs</b>\n\n<b>ᴛᴀᴘ ᴀ ʙᴜᴛᴛᴏɴ ᴛᴏ ᴇᴅɪᴛ:</b>",
        keyboard=InlineKeyboardMarkup(rows),
    )


@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn:([a-f0-9]{6})$"))
async def stmgr_btn_detail_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    bid = callback_query.matches[0].group(1)
    btn = await sm.get_button(bid)
    if btn is None:
        await safe_answer_callback(callback_query, "ʙᴜᴛᴛᴏɴ ɴᴏᴛ ꜰᴏᴜɴᴅ.", show_alert=True)
        return

    status = "ᴇɴᴀʙʟᴇᴅ" if btn.get("enabled", True) else "ᴅɪsᴀʙʟᴇᴅ"
    type_label = btn.get("type", "").upper()
    target = btn.get("target") or "ɴ/ᴀ"
    caption = (
        f"<b>ʙᴜᴛᴛᴏɴ: {btn['label']}</b>\n"
        f"<b>ᴛʏᴘᴇ:</b> {type_label}\n"
        f"<b>ᴛᴀʀɢᴇᴛ:</b> {target}\n"
        f"<b>sᴛᴀᴛᴜs:</b> {status}"
    )

    toggle_lbl = "ᴅɪsᴀʙʟᴇ" if btn.get("enabled", True) else "ᴇɴᴀʙʟᴇ"
    toggle_cb = (
        f"settings:stmgr:btn_disable:{bid}"
        if btn.get("enabled", True)
        else f"settings:stmgr:btn_enable:{bid}"
    )

    rows = [
        [
            InlineKeyboardButton("ᴇᴅɪᴛ ʟᴀʙᴇʟ", callback_data=f"settings:stmgr:btn_edit_lbl:{bid}"),
        ],
    ]
    # Target edit only for product/url types
    if btn.get("type") in (sm.BTN_PRODUCT, sm.BTN_URL):
        rows[0].append(InlineKeyboardButton("ᴇᴅɪᴛ ᴛᴀʀɢᴇᴛ", callback_data=f"settings:stmgr:btn_edit_tgt:{bid}"))
    rows.append([
        InlineKeyboardButton(toggle_lbl, callback_data=toggle_cb),
        InlineKeyboardButton("ᴍᴏᴠᴇ ᴜᴘ", callback_data=f"settings:stmgr:btn_up:{bid}"),
    ])
    rows.append([
        InlineKeyboardButton("ᴍᴏᴠᴇ ᴅᴏᴡɴ", callback_data=f"settings:stmgr:btn_down:{bid}"),
        InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ", callback_data=f"settings:stmgr:btn_remove:{bid}"),
    ])
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:stmgr:manage_btns")])

    await safe_answer_callback(callback_query)
    await edit_menu_message(message, caption_or_text=caption, keyboard=InlineKeyboardMarkup(rows))


@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_enable:([a-f0-9]{6})$"))
async def stmgr_btn_enable_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    bid = callback_query.matches[0].group(1)
    await sm.enable_button(bid)
    await safe_answer_callback(callback_query)
    # Re-show detail
    fake = type("FakeCBQ", (), {
        "from_user": callback_query.from_user,
        "message": callback_query.message,
        "matches": callback_query.matches,
    })()
    await stmgr_btn_detail_callback(client, callback_query)


@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_disable:([a-f0-9]{6})$"))
async def stmgr_btn_disable_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    bid = callback_query.matches[0].group(1)
    await sm.disable_button(bid)
    await safe_answer_callback(callback_query)
    await stmgr_btn_detail_callback(client, callback_query)


@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_up:([a-f0-9]{6})$"))
async def stmgr_btn_up_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    bid = callback_query.matches[0].group(1)
    await sm.move_button_up(bid)
    await safe_answer_callback(callback_query)
    await stmgr_btn_detail_callback(client, callback_query)


@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_down:([a-f0-9]{6})$"))
async def stmgr_btn_down_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    bid = callback_query.matches[0].group(1)
    await sm.move_button_down(bid)
    await safe_answer_callback(callback_query)
    await stmgr_btn_detail_callback(client, callback_query)


@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_remove:([a-f0-9]{6})$"))
async def stmgr_btn_remove_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    bid = callback_query.matches[0].group(1)
    try:
        await sm.remove_button(bid)
    except ValueError as exc:
        await safe_answer_callback(callback_query, str(exc), show_alert=True)
        return
    await safe_answer_callback(callback_query)
    await render_home(message)


# ---------------------------------------- edit button label (text flow) --

@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_edit_lbl:([a-f0-9]{6})$"))
async def stmgr_btn_edit_lbl_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    bid = callback_query.matches[0].group(1)
    user_id = callback_query.from_user.id
    await start_session(
        user_id,
        flow="edit_start_btn_label",
        step="waiting_label",
        data={"btn_id": bid},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view="start_manager_home",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            "<b>ᴇᴅɪᴛ ʙᴜᴛᴛᴏɴ ʟᴀʙᴇʟ</b>\n\n"
            "<b>sᴇɴᴅ ᴛʜᴇ ɴᴇᴡ ʟᴀʙᴇʟ</b> (ᴍᴀx 64 ᴄʜᴀʀs). /cancel ᴛᴏ ᴀʙᴏʀᴛ."
        ),
        keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
    )


async def handle_edit_start_btn_label_input(
    client: Client, message: Message, session: dict
) -> None:
    label = (message.text or "").strip()
    await delete_user_input(message)
    ok, err = sm.validate_button_label(label)
    if not ok:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                f"<b>ᴇᴅɪᴛ ʙᴜᴛᴛᴏɴ ʟᴀʙᴇʟ</b>\n\n"
                f"<b>ɪɴᴠᴀʟɪᴅ:</b> {err}\n\n"
                "<b>ᴛʀʏ ᴀɢᴀɪɴ ᴏʀ /cancel.</b>"
            ),
            keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
            fallback_user_id=message.from_user.id,
        )
        return

    bid = (session.get("data") or {}).get("btn_id", "")
    try:
        await sm.update_button_label(bid, label)
    except (ValueError, RuntimeError) as exc:
        await edit_session_menu(
            client,
            session,
            caption_or_text=f"<b>ᴇʀʀᴏʀ:</b> {exc}",
            keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
            fallback_user_id=message.from_user.id,
        )
        await clear_session(message.from_user.id)
        return

    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text="<b>ʙᴜᴛᴛᴏɴ ʟᴀʙᴇʟ ᴜᴘᴅᴀᴛᴇᴅ.</b>",
        keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
        fallback_user_id=message.from_user.id,
    )


# ---------------------------------------- edit button target (url/product) --

@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_edit_tgt:([a-f0-9]{6})$"))
async def stmgr_btn_edit_tgt_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    bid = callback_query.matches[0].group(1)
    btn = await sm.get_button(bid)
    if btn is None:
        await safe_answer_callback(callback_query, "ʙᴜᴛᴛᴏɴ ɴᴏᴛ ꜰᴏᴜɴᴅ.", show_alert=True)
        return

    user_id = callback_query.from_user.id

    if btn["type"] == sm.BTN_URL:
        await start_session(
            user_id,
            flow="edit_start_btn_url",
            step="waiting_url",
            data={"btn_id": bid},
            menu_chat_id=message.chat.id,
            menu_message_id=message.id,
            return_view="start_manager_home",
        )
        await safe_answer_callback(callback_query)
        await edit_menu_message(
            message,
            caption_or_text=(
                "<b>ᴇᴅɪᴛ ʙᴜᴛᴛᴏɴ URL</b>\n\n"
                "<b>ᴘᴀsᴛᴇ ᴛʜᴇ ɴᴇᴡ https:// ʟɪɴᴋ.</b> /cancel ᴛᴏ ᴀʙᴏʀᴛ."
            ),
            keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
        )

    elif btn["type"] == sm.BTN_PRODUCT:
        # Show product list for re-selection
        try:
            products = await list_enabled_products()
        except RuntimeError:
            products = []

        if not products:
            await safe_answer_callback(callback_query, "ɴᴏ ᴇɴᴀʙʟᴇᴅ ᴘʀᴏᴅᴜᴄᴛs.", show_alert=True)
            return

        # Reuse add-btn flow for product selection, storing btn_id
        await start_session(
            user_id,
            flow="edit_start_btn_product",
            step="waiting_product",
            data={"btn_id": bid},
            menu_chat_id=message.chat.id,
            menu_message_id=message.id,
            return_view="start_manager_home",
        )
        rows = [
            [InlineKeyboardButton(p["name"], callback_data=f"settings:stmgr:btn_retgt_product:{bid}:{p['code']}")]
            for p in products[:20]
        ]
        rows.append([_CANCEL_BTN])
        await safe_answer_callback(callback_query)
        await edit_menu_message(
            message,
            caption_or_text="<b>ᴇᴅɪᴛ ᴘʀᴏᴅᴜᴄᴛ ᴛᴀʀɢᴇᴛ — ᴄʜᴏᴏsᴇ:</b>",
            keyboard=InlineKeyboardMarkup(rows),
        )


@Client.on_callback_query(filters.regex(r"^settings:stmgr:btn_retgt_product:([a-f0-9]{6}):([a-f0-9]{6})$"))
async def stmgr_btn_retgt_product_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    bid = callback_query.matches[0].group(1)
    product_code = callback_query.matches[0].group(2)
    user_id = callback_query.from_user.id

    try:
        await sm.update_button_target(bid, product_code)
    except (ValueError, RuntimeError) as exc:
        await safe_answer_callback(callback_query, str(exc), show_alert=True)
        return

    await clear_session(user_id)
    await safe_answer_callback(callback_query)
    await render_home(message)


async def handle_edit_start_btn_url_input(
    client: Client, message: Message, session: dict
) -> None:
    url = (message.text or "").strip()
    await delete_user_input(message)
    ok, err = sm.validate_url(url)
    if not ok:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                f"<b>ᴇᴅɪᴛ ʙᴜᴛᴛᴏɴ URL</b>\n\n"
                f"<b>ɪɴᴠᴀʟɪᴅ:</b> {err}\n\n"
                "<b>ᴛʀʏ ᴀɢᴀɪɴ ᴏʀ /cancel.</b>"
            ),
            keyboard=InlineKeyboardMarkup([[_CANCEL_BTN]]),
            fallback_user_id=message.from_user.id,
        )
        return

    bid = (session.get("data") or {}).get("btn_id", "")
    try:
        await sm.update_button_target(bid, url)
    except (ValueError, RuntimeError) as exc:
        await edit_session_menu(
            client,
            session,
            caption_or_text=f"<b>ᴇʀʀᴏʀ:</b> {exc}",
            keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
            fallback_user_id=message.from_user.id,
        )
        await clear_session(message.from_user.id)
        return

    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text="<b>ʙᴜᴛᴛᴏɴ URL ᴜᴘᴅᴀᴛᴇᴅ.</b>",
        keyboard=InlineKeyboardMarkup([[_BACK_HOME_BTN]]),
        fallback_user_id=message.from_user.id,
    )


# ---------------------------------------------------------- check start --

@Client.on_callback_query(filters.regex("^settings:stmgr:check_start$"))
async def stmgr_check_start_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    user = callback_query.from_user
    from utils import safe_mention, safe_text
    from plugins.start import build_dynamic_start_screen

    caption, _, keyboard = await build_dynamic_start_screen(user, client.bot_name)
    # Replace the last row with a Back button to Start Manager home
    rows = list(keyboard.inline_keyboard) if keyboard else []
    rows = [r for r in rows if not any(b.callback_data == "settings:home" for b in r)]
    rows.append([_BACK_HOME_BTN])

    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=caption,
        keyboard=InlineKeyboardMarkup(rows),
    )
