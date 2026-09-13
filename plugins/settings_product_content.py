"""Settings > Premium > product poster/details manager.

Each premium product can have its own Telegram photo poster and plain-text
details. Details are rendered as native Telegram HTML blockquotes on the buyer
screen; raw admin text is never trusted as HTML.
"""

from __future__ import annotations

import re

from bson import ObjectId
from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from database import catalog, settings as global_settings
from database.admins import is_staff
from database.sessions import clear_session, start_session
from plugins._menu import (
    MENU_UNAVAILABLE_ALERT_TEXT,
    edit_menu_message,
    require_staff_callback,
    safe_answer_callback,
)
from plugins._settings_flow import delete_user_input, edit_session_menu
from services.product_view import build_product_caption, plan_button_label, product_poster
from services.rich_text import message_to_safe_html, rich_text_help_html
from utils import safe_text

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


async def _load_product(callback_query: CallbackQuery, code: str) -> dict | None:
    product = await catalog.get_product_by_code(code)
    if product is None or product.get("deleted"):
        await safe_answer_callback(
            callback_query,
            "ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.",
            show_alert=True,
        )
        return None
    return product


def _back_keyboard(code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:product:{code}")]]
    )


@Client.on_callback_query(filters.regex(r"^settings:content:buy_poster$"))
async def set_buy_poster_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await start_session(
        callback_query.from_user.id,
        flow="set_buy_poster",
        step="awaiting_photo",
        data={},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view="premium_home",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            "<b>sᴇʟᴇᴄᴛ ᴘᴀɢᴇ ᴘᴏsᴛᴇʀ</b>\n\n"
            "sᴇɴᴅ ᴛʜᴇ ᴘʜᴏᴛᴏ ᴛʜᴀᴛ sʜᴏᴜʟᴅ ᴀᴘᴘᴇᴀʀ ᴏɴ ᴛʜᴇ ʙᴜʏᴇʀ's sᴇʟᴇᴄᴛ ᴀ ᴄʜᴀɴɴᴇʟ ᴘᴀɢᴇ. "
            "sᴇɴᴅ /cancel ᴛᴏ sᴛᴏᴘ."
        ),
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


async def handle_set_buy_poster_upload(client: Client, message: Message, session: dict) -> None:
    if message.photo is None:
        return
    try:
        await message.delete()
    except Exception:  # noqa: BLE001
        pass

    if not await is_staff(message.from_user.id):
        await clear_session(message.from_user.id)
        return

    await global_settings.update_settings(
        {
            "buy_poster_file_id": message.photo.file_id,
            "buy_poster_file_unique_id": message.photo.file_unique_id,
        },
        updated_by=message.from_user.id,
    )
    await clear_session(message.from_user.id)
    from plugins.settings_premium import get_premium_menu_keyboard
    await edit_session_menu(
        client,
        session,
        caption_or_text="<b>sᴇʟᴇᴄᴛ ᴘᴀɢᴇ ᴘᴏsᴛᴇʀ sᴀᴠᴇᴅ.</b>\n\nʙᴜʏᴇʀs ᴡɪʟʟ sᴇᴇ ɪᴛ ʙᴇғᴏʀᴇ ᴄʜᴏᴏsɪɴɢ ᴀ ᴘʀᴇᴍɪᴜᴍ ᴄʜᴀɴɴᴇʟ.",
        keyboard=get_premium_menu_keyboard(),
        fallback_user_id=message.from_user.id,
    )


@Client.on_callback_query(filters.regex(r"^settings:content:buy_poster_reset$"))
async def reset_buy_poster_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await global_settings.update_settings(
        {"buy_poster_file_id": None, "buy_poster_file_unique_id": None},
        updated_by=callback_query.from_user.id,
    )
    await safe_answer_callback(callback_query, "sᴇʟᴇᴄᴛ ᴘᴀɢᴇ ᴘᴏsᴛᴇʀ ʀᴇsᴇᴛ.", show_alert=True)
    from plugins.settings_premium import get_premium_menu_keyboard
    await edit_menu_message(
        message,
        caption_or_text="<b>ᴘʀᴇᴍɪᴜᴍ ᴄᴀᴛᴀʟᴏɢ</b>",
        keyboard=get_premium_menu_keyboard(),
        photo=config.SETTINGS_PIC,
        fallback_photo=config.START_PIC,
    )


@Client.on_callback_query(filters.regex(r"^settings:content:details:([0-9a-f]{6})$"))
async def edit_product_details_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product(callback_query, code)
    if product is None:
        return

    await start_session(
        callback_query.from_user.id,
        flow="set_product_details",
        step="awaiting_text",
        data={"product_id": str(product["_id"]), "product_code": code},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"product:{code}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>{safe_text(product['name'])}</b>\n\n"
            "<b>sᴇɴᴅ ᴄʜᴀɴɴᴇʟ ᴅᴇᴛᴀɪʟs</b>\n\n"
            f"sᴇɴᴅ ᴛᴇxᴛ ᴜᴘ ᴛᴏ {catalog.PRODUCT_DETAILS_MAX_LENGTH} ᴠɪsɪʙʟᴇ ᴄʜᴀʀᴀᴄᴛᴇʀs.\n"
            "ᴛᴇʟᴇɢʀᴀᴍ <b>ʙᴏʟᴅ</b> + <blockquote>ǫᴜᴏᴛᴇ/ʙʟᴏᴄᴋǫᴜᴏᴛᴇ</blockquote> ғᴏʀᴍᴀᴛᴛɪɴɢ ɪs ᴘʀᴇsᴇʀᴠᴇᴅ.\n"
            "ᴘʟᴀɪɴ ᴘᴀʀᴀɢʀᴀᴘʜs ᴀʀᴇ ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ sʜᴏᴡɴ ᴀs ǫᴜᴏᴛᴇ ʙʟᴏᴄᴋs.\n\n"
            "ʏᴏᴜ ᴍᴀʏ ᴀʟsᴏ ᴛʏᴘᴇ &lt;b&gt;...&lt;/b&gt; ᴏʀ &lt;blockquote&gt;...&lt;/blockquote&gt;.\n\n"
            "sᴇɴᴅ /cancel ᴛᴏ sᴛᴏᴘ."
        ),
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


async def handle_set_product_details_input(client: Client, message: Message, session: dict) -> None:
    rich_html, raw, _has_formatting = message_to_safe_html(message)
    raw = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    rich_html = rich_html.strip()
    await delete_user_input(message)

    if (
        not raw
        or len(raw) > catalog.PRODUCT_DETAILS_MAX_LENGTH
        or _CONTROL_RE.search(raw)
        or not rich_html
    ):
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                "<b>ɪɴᴠᴀʟɪᴅ ᴅᴇᴛᴀɪʟs</b>\n\n"
                f"sᴇɴᴅ 1-{catalog.PRODUCT_DETAILS_MAX_LENGTH} ᴠɪsɪʙʟᴇ ᴄʜᴀʀᴀᴄᴛᴇʀs. "
                "ʙᴏʟᴅ, ǫᴜᴏᴛᴇ/ʙʟᴏᴄᴋǫᴜᴏᴛᴇ ᴀɴᴅ ᴏᴛʜᴇʀ sᴜᴘᴘᴏʀᴛᴇᴅ ᴛᴇʟᴇɢʀᴀᴍ ғᴏʀᴍᴀᴛᴛɪɴɢ ᴀʀᴇ ᴀʟʟᴏᴡᴇᴅ, ᴏʀ sᴇɴᴅ /cancel."
            ),
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    product = await catalog.get_product_by_id(ObjectId(session["data"]["product_id"]))
    if product is None or product.get("deleted"):
        await clear_session(message.from_user.id)
        return

    await catalog.update_product(
        product["_id"],
        {"details_text": raw, "details_html": rich_html, "details_format": "html"},
        updated_by=message.from_user.id,
    )
    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text="<b>ᴄʜᴀɴɴᴇʟ ᴅᴇᴛᴀɪʟs sᴀᴠᴇᴅ.</b>\n\nᴛʜᴇʏ ᴡɪʟʟ ʙᴇ sʜᴏᴡɴ ᴀs ǫᴜᴏᴛᴇ ʙʟᴏᴄᴋs ᴏɴ ᴛʜᴇ ʙᴜʏᴇʀ sᴄʀᴇᴇɴ.",
        keyboard=_back_keyboard(product["code"]),
        fallback_user_id=message.from_user.id,
    )


@Client.on_callback_query(filters.regex(r"^settings:content:clear_details:([0-9a-f]{6})$"))
async def clear_product_details_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    code = callback_query.matches[0].group(1)
    product = await _load_product(callback_query, code)
    if product is None:
        return
    await catalog.update_product(
        product["_id"],
        {"details_text": "", "details_html": "", "details_format": "plain"},
        updated_by=callback_query.from_user.id,
    )
    await safe_answer_callback(callback_query, "ᴅᴇᴛᴀɪʟs ᴄʟᴇᴀʀᴇᴅ.", show_alert=True)
    product = await catalog.get_product_by_id(product["_id"])
    from plugins.settings_premium import build_product_detail_keyboard, build_product_detail_text
    await edit_menu_message(
        message,
        caption_or_text=build_product_detail_text(product),
        keyboard=build_product_detail_keyboard(product),
        photo=config.SETTINGS_PIC,
        fallback_photo=config.START_PIC,
    )


@Client.on_callback_query(filters.regex(r"^settings:content:format_help:([0-9a-f]{6})$"))
async def product_format_help_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    code = callback_query.matches[0].group(1)
    product = await _load_product(callback_query, code)
    if product is None:
        return
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=rich_text_help_html(title="ʙᴏʟᴅ / ʙʟᴏᴄᴋǫᴜᴏᴛᴇ ғᴏʀᴍᴀᴛ"),
        keyboard=_back_keyboard(code),
    )


@Client.on_callback_query(filters.regex(r"^settings:content:poster:([0-9a-f]{6})$"))
async def set_product_poster_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product(callback_query, code)
    if product is None:
        return

    await start_session(
        callback_query.from_user.id,
        flow="set_product_poster",
        step="awaiting_photo",
        data={"product_id": str(product["_id"]), "product_code": code},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"product:{code}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>{safe_text(product['name'])}</b>\n\n"
            "<b>sᴇɴᴅ ᴛʜᴇ ᴘʀᴏᴅᴜᴄᴛ ᴘᴏsᴛᴇʀ ᴀs ᴀ ᴛᴇʟᴇɢʀᴀᴍ ᴘʜᴏᴛᴏ.</b>\n\n"
            "ᴛʜᴇ ʙᴏᴛ sᴛᴏʀᴇs ᴛᴇʟᴇɢʀᴀᴍ's ʀᴇᴜsᴀʙʟᴇ ғɪʟᴇ ɪᴅ, sᴏ ɴᴏ ʟᴏᴄᴀʟ ɪᴍᴀɢᴇ ғɪʟᴇ ɪs ʀᴇǫᴜɪʀᴇᴅ.\n\n"
            "sᴇɴᴅ /cancel ᴛᴏ sᴛᴏᴘ."
        ),
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


async def handle_set_product_poster_upload(client: Client, message: Message, session: dict) -> None:
    if message.photo is None:
        return
    try:
        await message.delete()
    except Exception:  # noqa: BLE001
        pass

    if not await is_staff(message.from_user.id):
        await clear_session(message.from_user.id)
        return

    product = await catalog.get_product_by_id(ObjectId(session["data"]["product_id"]))
    if product is None or product.get("deleted"):
        await clear_session(message.from_user.id)
        return

    await catalog.update_product(
        product["_id"],
        {
            "poster_file_id": message.photo.file_id,
            "poster_file_unique_id": message.photo.file_unique_id,
        },
        updated_by=message.from_user.id,
    )
    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text="<b>ᴘʀᴏᴅᴜᴄᴛ ᴘᴏsᴛᴇʀ sᴀᴠᴇᴅ.</b>\n\nᴛʜɪs ᴘᴏsᴛᴇʀ ᴡɪʟʟ ɴᴏᴡ ʙᴇ sʜᴏᴡɴ ᴡʜᴇɴ ʙᴜʏᴇʀs sᴇʟᴇᴄᴛ ᴛʜɪs ᴄʜᴀɴɴᴇʟ.",
        keyboard=_back_keyboard(product["code"]),
        fallback_user_id=message.from_user.id,
    )


@Client.on_callback_query(filters.regex(r"^settings:content:remove_poster:([0-9a-f]{6})$"))
async def remove_product_poster_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    code = callback_query.matches[0].group(1)
    product = await _load_product(callback_query, code)
    if product is None:
        return

    await catalog.update_product(
        product["_id"],
        {"poster_file_id": None, "poster_file_unique_id": None},
        updated_by=callback_query.from_user.id,
    )
    await safe_answer_callback(callback_query, "ᴘᴏsᴛᴇʀ ʀᴇᴍᴏᴠᴇᴅ.", show_alert=True)
    product = await catalog.get_product_by_id(product["_id"])
    from plugins.settings_premium import build_product_detail_keyboard, build_product_detail_text
    await edit_menu_message(
        message,
        caption_or_text=build_product_detail_text(product),
        keyboard=build_product_detail_keyboard(product),
        photo=config.SETTINGS_PIC,
        fallback_photo=config.START_PIC,
    )


@Client.on_callback_query(filters.regex(r"^settings:content:preview:([0-9a-f]{6})$"))
async def preview_product_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    code = callback_query.matches[0].group(1)
    product = await _load_product(callback_query, code)
    if product is None:
        return

    plans = await catalog.list_enabled_plans(product["_id"])
    rows = [
        [InlineKeyboardButton(plan_button_label(plan), callback_data="settings:content:noop")]
        for plan in plans
    ]
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:product:{code}")])

    current_settings = await global_settings.get_settings()
    buy_poster = current_settings.get("buy_poster_file_id") or config.BUY_PIC

    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=build_product_caption(product),
        keyboard=InlineKeyboardMarkup(rows),
        photo=product_poster(product, buy_poster),
        fallback_photo=buy_poster,
    )


@Client.on_callback_query(filters.regex(r"^settings:content:noop$"))
async def preview_noop_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await safe_answer_callback(callback_query, "ᴘʀᴇᴠɪᴇᴡ ᴏɴʟʏ.", show_alert=True)
