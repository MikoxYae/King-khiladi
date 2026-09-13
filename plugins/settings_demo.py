"""Settings > Premium > Product > Demo Manager configuration.

Allows admins to configure a product-specific demo shown to buyers on the
plan screen. Every product's demo is fully isolated -- configuring or
removing one product's demo never touches another product's demo, plans,
access channel, orders, memberships, or historical snapshots.

Callback pattern:
  settings:demo:{product_code}                -- demo manager screen
  settings:demo:set_text:{product_code}        -- start set-text input flow
  settings:demo:set_url:{product_code}         -- start set-url input flow
  settings:demo:edit_label:{product_code}      -- start edit-button-label flow
  settings:demo:toggle:{product_code}          -- enable/disable current demo
  settings:demo:check:{product_code}           -- preview the buyer-facing demo
  settings:demo:remove:{product_code}          -- remove demo from product

Input flows:
  flow = "set_demo_text",  step = "awaiting_text"
  flow = "set_demo_url",   step = "awaiting_url"
  flow = "edit_demo_label", step = "awaiting_label"
  session data = {"product_code": code}
  return_view  = "product_demo:{code}"

All multi-step flows reuse and edit the same persistent Settings message.
Admin input messages are deleted best-effort. Cancel returns to the Demo
Manager screen.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database import catalog
from database.admins import is_staff
from database.sessions import clear_session, start_session
from plugins._menu import (
    MENU_UNAVAILABLE_ALERT_TEXT,
    edit_menu_message,
    require_staff_callback,
    safe_answer_callback,
)
from plugins._settings_flow import delete_user_input, edit_session_menu
from utils import safe_text
from services.rich_text import message_to_safe_html, rich_text_help_html, sanitize_telegram_html

log = logging.getLogger("miko")


# ---------------------------------------------------------------------------
# Demo screen builder
# ---------------------------------------------------------------------------

def render_demo_content(demo: dict[str, Any]) -> str:
    """Render the exact buyer-facing demo body for a text-type demo.

    Shared by the buyer flow (``buy:demo:<code>``) and the admin Check Demo
    action so both paths always show identical content.
    """
    if demo.get("content_format") == "html" and demo.get("content_html"):
        return sanitize_telegram_html(str(demo.get("content_html") or ""))
    return safe_text(demo.get("content", ""))


def _demo_status_text(product: dict, demo: Optional[dict]) -> str:
    name_line = f"<b>Product:</b> {safe_text(product['name'])}"
    if not demo or not demo.get("content"):
        return (
            f"{name_line}\n"
            "<b>Demo Status:</b> Not Configured\n\n"
            "<b>sᴇᴛ ᴀ ᴅᴇᴍᴏ ᴛᴏ sʜᴏᴡ ʙᴜʏᴇʀs ᴀ ᴘʀᴇᴠɪᴇᴡ.</b>"
        )
    status = "ᴇɴᴀʙʟᴇᴅ" if demo.get("enabled") else "ᴅɪsᴀʙʟᴇᴅ"
    demo_type = "ᴛᴇxᴛ / ɪɴsᴛʀᴜᴄᴛɪᴏɴs" if demo.get("type") == catalog.DEMO_TYPE_TEXT else "ʟɪɴᴋ"
    return (
        f"{name_line}\n"
        f"<b>Demo Status:</b> {status}\n"
        f"<b>Type:</b> {demo_type}\n"
        f"<b>Button Label:</b> {safe_text(demo.get('button_text', catalog.DEMO_DEFAULT_BUTTON_TEXT))}"
    )


def _demo_keyboard(product_code: str, demo: Optional[dict]) -> InlineKeyboardMarkup:
    has_demo = bool(demo and demo.get("content"))
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("sᴇᴛ ᴛᴇxᴛ / ɪɴsᴛʀᴜᴄᴛɪᴏɴs", callback_data=f"settings:demo:set_text:{product_code}"),
            InlineKeyboardButton("sᴇᴛ ʟɪɴᴋ", callback_data=f"settings:demo:set_url:{product_code}"),
        ],
    ]
    if has_demo:
        toggle_label = "ᴅɪsᴀʙʟᴇ" if demo.get("enabled") else "ᴇɴᴀʙʟᴇ"
        rows.append(
            [
                InlineKeyboardButton("ᴇᴅɪᴛ ʙᴜᴛᴛᴏɴ ɴᴀᴍᴇ", callback_data=f"settings:demo:edit_label:{product_code}"),
                InlineKeyboardButton(toggle_label, callback_data=f"settings:demo:toggle:{product_code}"),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton("ᴄʜᴇᴄᴋ ᴅᴇᴍᴏ", callback_data=f"settings:demo:check:{product_code}"),
                InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ ᴅᴇᴍᴏ", callback_data=f"settings:demo:remove:{product_code}"),
            ]
        )
    rows.append([InlineKeyboardButton("ʙᴏʟᴅ / ʙʟᴏᴄᴋǫᴜᴏᴛᴇ ʜᴇʟᴘ", callback_data=f"settings:demo:format_help:{product_code}")])
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:product:{product_code}")])
    return InlineKeyboardMarkup(rows)


async def build_demo_screen(product: dict) -> tuple[str, InlineKeyboardMarkup]:
    demo = product.get("demo")
    text = _demo_status_text(product, demo)
    keyboard = _demo_keyboard(product["code"], demo)
    return text, keyboard


# ---------------------------------------------------------------------------
# Callbacks
# ---------------------------------------------------------------------------

async def _load_product_or_alert(callback_query: CallbackQuery, code: str) -> Optional[dict]:
    product = await catalog.get_product_by_code(code)
    if product is None or product.get("deleted"):
        await safe_answer_callback(
            callback_query, "ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.", show_alert=True
        )
        return None
    return product


@Client.on_callback_query(filters.regex(r"^settings:demo:([0-9a-f]{6})$"))
async def settings_demo_view_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return

    await safe_answer_callback(callback_query)
    text, keyboard = await build_demo_screen(product)
    await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


def _cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]])


@Client.on_callback_query(filters.regex(r"^settings:demo:format_help:([0-9a-f]{6})$"))
async def settings_demo_format_help_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=rich_text_help_html(title="ᴅᴇᴍᴏ ᴛᴇxᴛ ғᴏʀᴍᴀᴛ"),
        keyboard=InlineKeyboardMarkup([[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:demo:{code}")]]),
    )


@Client.on_callback_query(filters.regex(r"^settings:demo:set_text:([0-9a-f]{6})$"))
async def settings_demo_set_text_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return

    await start_session(
        callback_query.from_user.id,
        flow="set_demo_text",
        step="awaiting_text",
        data={"product_code": code},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"product_demo:{code}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>{safe_text(product['name'])}</b>\n\n"
            "<b>sᴇᴛ ᴅᴇᴍᴏ ᴛᴇxᴛ / ɪɴsᴛʀᴜᴄᴛɪᴏɴs</b>\n\n"
            f"<b>sᴇɴᴅ ᴛʜᴇ ᴅᴇᴍᴏ ᴛᴇxᴛ</b> (ᴜᴘ ᴛᴏ {catalog.DEMO_MAX_TEXT_LENGTH} ᴠɪsɪʙʟᴇ ᴄʜᴀʀᴀᴄᴛᴇʀs).\n\n"
            "<b>ʙᴏʟᴅ</b> ᴀɴᴅ <blockquote>ǫᴜᴏᴛᴇ/ʙʟᴏᴄᴋǫᴜᴏᴛᴇ</blockquote> ғᴏʀᴍᴀᴛᴛɪɴɢ ᴡɪʟʟ ʙᴇ ᴘʀᴇsᴇʀᴠᴇᴅ. ᴏʀ /cancel."
        ),
        keyboard=_cancel_keyboard(),
    )


@Client.on_callback_query(filters.regex(r"^settings:demo:set_url:([0-9a-f]{6})$"))
async def settings_demo_set_url_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return

    await start_session(
        callback_query.from_user.id,
        flow="set_demo_url",
        step="awaiting_url",
        data={"product_code": code},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"product_demo:{code}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>{safe_text(product['name'])}</b>\n\n"
            "<b>sᴇᴛ ᴅᴇᴍᴏ ʟɪɴᴋ</b>\n\n"
            "<b>sᴇɴᴅ ᴀ https:// ᴏʀ tg:// ʟɪɴᴋ</b>, ᴏʀ /cancel."
        ),
        keyboard=_cancel_keyboard(),
    )


@Client.on_callback_query(filters.regex(r"^settings:demo:edit_label:([0-9a-f]{6})$"))
async def settings_demo_edit_label_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return
    demo = product.get("demo")
    if not demo or not demo.get("content"):
        await safe_answer_callback(callback_query, "ɴᴏ ᴅᴇᴍᴏ ᴄᴏɴғɪɢᴜʀᴇᴅ.", show_alert=True)
        return

    await start_session(
        callback_query.from_user.id,
        flow="edit_demo_label",
        step="awaiting_label",
        data={"product_code": code},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"product_demo:{code}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>{safe_text(product['name'])}</b>\n\n"
            "<b>ᴇᴅɪᴛ ᴅᴇᴍᴏ ʙᴜᴛᴛᴏɴ ɴᴀᴍᴇ</b>\n\n"
            f"<b>sᴇɴᴅ ᴀ ɴᴇᴡ ʙᴜᴛᴛᴏɴ ʟᴀʙᴇʟ</b> (ᴜᴘ ᴛᴏ {catalog.DEMO_MAX_LABEL_LENGTH} ᴄʜᴀʀᴀᴄᴛᴇʀs), ᴏʀ /cancel."
        ),
        keyboard=_cancel_keyboard(),
    )


@Client.on_callback_query(filters.regex(r"^settings:demo:toggle:([0-9a-f]{6})$"))
async def settings_demo_toggle_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return
    demo = product.get("demo")
    if not demo or not demo.get("content"):
        await safe_answer_callback(callback_query, "ɴᴏ ᴅᴇᴍᴏ ᴄᴏɴғɪɢᴜʀᴇᴅ.", show_alert=True)
        return

    try:
        await catalog.set_product_demo_enabled(
            product["_id"], not demo.get("enabled"), callback_query.from_user.id
        )
    except RuntimeError as exc:
        await safe_answer_callback(callback_query, safe_text(str(exc)), show_alert=True)
        return

    product = await catalog.get_product_by_code(code)
    if product is None:
        return
    await safe_answer_callback(callback_query)
    text, keyboard = await build_demo_screen(product)
    await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


@Client.on_callback_query(filters.regex(r"^settings:demo:check:([0-9a-f]{6})$"))
async def settings_demo_check_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return
    demo = product.get("demo")
    if not demo or not demo.get("content"):
        await safe_answer_callback(callback_query, "ɴᴏ ᴅᴇᴍᴏ ᴄᴏɴғɪɢᴜʀᴇᴅ.", show_alert=True)
        return

    await safe_answer_callback(callback_query)
    back_keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:demo:{code}")]]
    )

    if demo.get("type") == catalog.DEMO_TYPE_URL:
        button_text = safe_text(demo.get("button_text", catalog.DEMO_DEFAULT_BUTTON_TEXT))
        await edit_menu_message(
            message,
            caption_or_text=(
                f"<b>{safe_text(product['name'])}</b>\n\n"
                "<b>ᴄʜᴇᴄᴋ ᴅᴇᴍᴏ — ʟɪɴᴋ</b>\n\n"
                "<b>ᴛʜɪs ɪs ᴛʜᴇ ᴇxᴀᴄᴛ ʙᴜᴛᴛᴏɴ ʙᴜʏᴇʀs sᴇᴇ:</b>"
            ),
            keyboard=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(demo.get("button_text", catalog.DEMO_DEFAULT_BUTTON_TEXT), url=demo["content"])],
                    [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:demo:{code}")],
                ]
            ),
        )
        return

    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>{safe_text(product['name'])}</b>\n\n"
            "<b>ᴄʜᴇᴄᴋ ᴅᴇᴍᴏ — ᴘʀᴇᴠɪᴇᴡ</b>\n\n"
            f"{render_demo_content(demo)}"
        ),
        keyboard=back_keyboard,
    )


@Client.on_callback_query(filters.regex(r"^settings:demo:remove:([0-9a-f]{6})$"))
async def settings_demo_remove_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _load_product_or_alert(callback_query, code)
    if product is None:
        return

    # Re-check admin permission before final removal.
    if not await is_staff(callback_query.from_user.id):
        await safe_answer_callback(callback_query, "ᴀᴜᴛʜᴏʀɪᴢᴀᴛɪᴏɴ ʀᴇᴠᴏᴋᴇᴅ.", show_alert=True)
        return

    await safe_answer_callback(callback_query)
    await catalog.remove_product_demo(product["_id"], callback_query.from_user.id)

    product = await catalog.get_product_by_code(code)
    if product is None:
        return
    text, keyboard = await build_demo_screen(product)
    await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


# ---------------------------------------------------------------------------
# Input handlers (registered in settings_input.py)
# ---------------------------------------------------------------------------

def _default_demo(existing: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Seed a fresh demo dict, preserving button_text/enabled if a demo
    already exists on the product (e.g. switching type from text to url)."""
    existing = existing or {}
    return {
        "enabled": existing.get("enabled", True),
        "button_text": existing.get("button_text", catalog.DEMO_DEFAULT_BUTTON_TEXT),
    }


async def _reject_missing_product(client: Client, message: Message, session: dict) -> Optional[dict]:
    product_code: str = session.get("data", {}).get("product_code", "")
    product = await catalog.get_product_by_code(product_code) if product_code else None
    if product is None or product.get("deleted"):
        await clear_session(message.from_user.id)
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:premium:products")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return None
    return product


async def handle_set_demo_text_input(client: Client, message: Message, session: dict) -> None:
    rich_html, raw, _has_formatting = message_to_safe_html(message)
    await delete_user_input(message)

    product = await _reject_missing_product(client, message, session)
    if product is None:
        return

    ok, err = catalog.validate_demo_text(raw)
    if not ok:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                f"<b>{safe_text(product['name'])}</b>\n\n"
                "<b>sᴇᴛ ᴅᴇᴍᴏ ᴛᴇxᴛ / ɪɴsᴛʀᴜᴄᴛɪᴏɴs</b>\n\n"
                f"<b>ɪɴᴠᴀʟɪᴅ:</b> {safe_text(err)}\n\n"
                "<b>sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ᴅᴇᴍᴏ ᴛᴇxᴛ, ᴏʀ /cancel.</b>"
            ),
            keyboard=_cancel_keyboard(),
            fallback_user_id=message.from_user.id,
        )
        return

    if not await is_staff(message.from_user.id):
        await clear_session(message.from_user.id)
        return

    demo = _default_demo(product.get("demo"))
    demo.update({
        "type": catalog.DEMO_TYPE_TEXT,
        "content": raw.strip(),
        "content_html": rich_html.strip(),
        "content_format": "html",
        "updated_by": message.from_user.id,
        "updated_at": datetime.now(timezone.utc),
    })
    await catalog.set_product_demo(product["_id"], demo, message.from_user.id)
    await clear_session(message.from_user.id)

    product = await catalog.get_product_by_code(product["code"])
    if product is None:
        return
    text, keyboard = await build_demo_screen(product)
    await edit_session_menu(
        client,
        session,
        caption_or_text=text + "\n\n<b>ᴅᴇᴍᴏ sᴀᴠᴇᴅ.</b>",
        keyboard=keyboard,
        fallback_user_id=message.from_user.id,
    )


async def handle_set_demo_url_input(client: Client, message: Message, session: dict) -> None:
    raw = (message.text or "").strip()
    await delete_user_input(message)

    product = await _reject_missing_product(client, message, session)
    if product is None:
        return

    ok, err = catalog.validate_demo_url(raw)
    if not ok:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                f"<b>{safe_text(product['name'])}</b>\n\n"
                "<b>sᴇᴛ ᴅᴇᴍᴏ ʟɪɴᴋ</b>\n\n"
                f"<b>ɪɴᴠᴀʟɪᴅ:</b> {safe_text(err)}\n\n"
                "<b>sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ https:// ᴏʀ tg:// ʟɪɴᴋ, ᴏʀ /cancel.</b>"
            ),
            keyboard=_cancel_keyboard(),
            fallback_user_id=message.from_user.id,
        )
        return

    if not await is_staff(message.from_user.id):
        await clear_session(message.from_user.id)
        return

    demo = _default_demo(product.get("demo"))
    demo.update({
        "type": catalog.DEMO_TYPE_URL,
        "content": raw,
        "updated_by": message.from_user.id,
        "updated_at": datetime.now(timezone.utc),
    })
    await catalog.set_product_demo(product["_id"], demo, message.from_user.id)
    await clear_session(message.from_user.id)

    product = await catalog.get_product_by_code(product["code"])
    if product is None:
        return
    text, keyboard = await build_demo_screen(product)
    await edit_session_menu(
        client,
        session,
        caption_or_text=text + "\n\n<b>ᴅᴇᴍᴏ sᴀᴠᴇᴅ.</b>",
        keyboard=keyboard,
        fallback_user_id=message.from_user.id,
    )


async def handle_edit_demo_label_input(client: Client, message: Message, session: dict) -> None:
    raw = (message.text or "").strip()
    await delete_user_input(message)

    product = await _reject_missing_product(client, message, session)
    if product is None:
        return

    demo = product.get("demo")
    if not demo or not demo.get("content"):
        await clear_session(message.from_user.id)
        return

    ok, err = catalog.validate_demo_button_label(raw)
    if not ok:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                f"<b>{safe_text(product['name'])}</b>\n\n"
                "<b>ᴇᴅɪᴛ ᴅᴇᴍᴏ ʙᴜᴛᴛᴏɴ ɴᴀᴍᴇ</b>\n\n"
                f"<b>ɪɴᴠᴀʟɪᴅ:</b> {safe_text(err)}\n\n"
                "<b>sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ʟᴀʙᴇʟ, ᴏʀ /cancel.</b>"
            ),
            keyboard=_cancel_keyboard(),
            fallback_user_id=message.from_user.id,
        )
        return

    if not await is_staff(message.from_user.id):
        await clear_session(message.from_user.id)
        return

    updated_demo = dict(demo)
    updated_demo["button_text"] = raw.strip()
    updated_demo["updated_by"] = message.from_user.id
    updated_demo["updated_at"] = datetime.now(timezone.utc)
    await catalog.set_product_demo(product["_id"], updated_demo, message.from_user.id)
    await clear_session(message.from_user.id)

    product = await catalog.get_product_by_code(product["code"])
    if product is None:
        return
    text, keyboard = await build_demo_screen(product)
    await edit_session_menu(
        client,
        session,
        caption_or_text=text + "\n\n<b>ʙᴜᴛᴛᴏɴ ɴᴀᴍᴇ ᴜᴘᴅᴀᴛᴇᴅ.</b>",
        keyboard=keyboard,
        fallback_user_id=message.from_user.id,
    )
