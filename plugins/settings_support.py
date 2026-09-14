"""Settings > Support: configure the buyer-facing Telegram support contact.

The contact can be entered as ``@username``, ``username``, a ``t.me`` link,
or a numeric Telegram user ID.  Public usernames are preferred because they
produce normal HTTPS buttons that work consistently across Telegram clients.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database.sessions import clear_session, start_session
from database.settings import build_support_url, clear_support, get_settings, update_settings
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, require_staff_callback, safe_answer_callback
from plugins._settings_flow import delete_user_input, edit_session_menu
from utils import safe_text

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")


def get_support_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("sᴇᴛ / ᴄʜᴀɴɢᴇ sᴜᴘᴘᴏʀᴛ", callback_data="settings:support:set")],
            [InlineKeyboardButton("ᴛᴇsᴛ sᴜᴘᴘᴏʀᴛ ʙᴜᴛᴛᴏɴ", callback_data="settings:support:test")],
            [InlineKeyboardButton("ᴄʟᴇᴀʀ sᴜᴘᴘᴏʀᴛ", callback_data="settings:support:clear")],
            [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:home")],
        ]
    )


def _clean_username(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None

    # @username
    if value.startswith("@"):
        value = value[1:]

    # https://t.me/username, http://t.me/username, t.me/username
    lowered = value.lower()
    if lowered.startswith("t.me/"):
        value = "https://" + value
        lowered = value.lower()
    if lowered.startswith("http://") or lowered.startswith("https://"):
        try:
            parsed = urlparse(value)
        except Exception:
            return None
        if parsed.netloc.lower() not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}:
            return None
        candidate = parsed.path.strip("/").split("/", 1)[0]
        # Invite links are groups/channels, not a direct support username.
        if not candidate or candidate.startswith("+") or candidate.lower() in {"joinchat", "share", "addstickers"}:
            return None
        value = candidate

    value = value.strip().lstrip("@").split("?", 1)[0]
    if not _USERNAME_RE.fullmatch(value):
        return None
    return value


def _parse_support_value(raw: str) -> tuple[str, str | int] | None:
    value = (raw or "").strip()
    if not value:
        return None

    # User IDs are positive decimal integers. Keep this before username
    # parsing because all-digit usernames are not valid Telegram usernames.
    if value.isdigit():
        user_id = int(value)
        if user_id > 0:
            return ("id", user_id)
        return None

    username = _clean_username(value)
    if username:
        return ("username", username)
    return None


async def build_support_caption() -> str:
    current_settings = await get_settings()
    support_user_id = current_settings.get("support_user_id")
    username = str(current_settings.get("support_username") or "").strip().lstrip("@")
    url = build_support_url(current_settings)

    if not url:
        return (
            "<b>sᴜᴘᴘᴏʀᴛ</b>\n\n"
            "<b>ᴄᴜʀʀᴇɴᴛ: ɴᴏᴛ sᴇᴛ</b>\n\n"
            "<blockquote>ᴜsᴇ @ᴜsᴇʀɴᴀᴍᴇ ᴏʀ ᴀ t.me ʟɪɴᴋ ғᴏʀ ᴛʜᴇ ᴍᴏsᴛ ʀᴇʟɪᴀʙʟᴇ sᴜᴘᴘᴏʀᴛ ʙᴜᴛᴛᴏɴ.</blockquote>"
        )

    lines = ["<b>sᴜᴘᴘᴏʀᴛ</b>", ""]
    if username:
        lines.append(f"<b>ᴜsᴇʀɴᴀᴍᴇ:</b> @{safe_text(username)}")
    if support_user_id:
        lines.append(f"<b>ᴜsᴇʀ ɪᴅ:</b> {int(support_user_id)}")
    lines.extend(["", f"<b>ʟɪɴᴋ:</b> {safe_text(url)}"])
    return "\n".join(lines)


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
        # Keep the old flow token for compatibility with any session created
        # by a previous build before a restart.
        flow="set_support_id",
        step="awaiting_support_contact",
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view="support_home",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            "<b>sᴇᴛ sᴜᴘᴘᴏʀᴛ</b>\n\n"
            "<blockquote>ᴘʀᴇғᴇʀʀᴇᴅ: sᴇɴᴅ @ᴜsᴇʀɴᴀᴍᴇ ᴏʀ https://t.me/username.</blockquote>\n\n"
            "<b>ʏᴏᴜ ᴄᴀɴ ᴀʟsᴏ sᴇɴᴅ ᴀ ɴᴜᴍᴇʀɪᴄ ᴛᴇʟᴇɢʀᴀᴍ ᴜsᴇʀ ɪᴅ.</b>\n"
            "<b>sᴇɴᴅ /cancel ᴛᴏ ᴄᴀɴᴄᴇʟ.</b>"
        ),
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


@Client.on_callback_query(filters.regex("^settings:support:test$"))
async def settings_support_test_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return

    current_settings = await get_settings()
    support_url = build_support_url(current_settings)
    if not support_url:
        await safe_answer_callback(callback_query, "sᴜᴘᴘᴏʀᴛ ɪs ɴᴏᴛ sᴇᴛ ʏᴇᴛ.", show_alert=True)
        return

    # Send a real URL button to the staff member. This tests the same button
    # type buyers see on payment/access screens, instead of merely printing
    # the stored value.
    try:
        await client.send_message(
            callback_query.from_user.id,
            "<b>sᴜᴘᴘᴏʀᴛ ʙᴜᴛᴛᴏɴ ᴛᴇsᴛ</b>\n\n<b>ᴛᴀᴘ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ.</b>",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", url=support_url)]]
            ),
        )
    except (RPCError, ValueError, TypeError, OSError):
        await safe_answer_callback(
            callback_query,
            "sᴜᴘᴘᴏʀᴛ ʟɪɴᴋ ᴄᴏᴜʟᴅ ɴᴏᴛ ʙᴇ ᴜsᴇᴅ. sᴇᴛ ᴀ @ᴜsᴇʀɴᴀᴍᴇ ᴏʀ t.me ʟɪɴᴋ.",
            show_alert=True,
        )
        return

    await safe_answer_callback(callback_query, "ᴛᴇsᴛ ʙᴜᴛᴛᴏɴ sᴇɴᴛ.", show_alert=True)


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
    """Handle Support input; the historical function name is retained so the
    existing Settings input router and old in-flight sessions keep working."""
    parsed = _parse_support_value(message.text or "")
    await delete_user_input(message)

    if parsed is None:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                "<b>sᴇᴛ sᴜᴘᴘᴏʀᴛ</b>\n\n"
                "<b>ɪɴᴠᴀʟɪᴅ ᴠᴀʟᴜᴇ.</b>\n"
                "<blockquote>sᴇɴᴅ @ᴜsᴇʀɴᴀᴍᴇ, https://t.me/username, ᴏʀ ᴀ ɴᴜᴍᴇʀɪᴄ ᴜsᴇʀ ɪᴅ.</blockquote>\n\n"
                "<b>ᴏʀ sᴇɴᴅ /cancel.</b>"
            ),
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    kind, value = parsed
    support_user_id = None
    support_username = None
    support_name = None

    if kind == "username":
        requested_username = str(value)
        try:
            target_chat = await client.get_chat(requested_username)
        except Exception:  # noqa: BLE001 - Telegram returns several possible lookup errors
            await edit_session_menu(
                client,
                session,
                caption_or_text=(
                    "<b>sᴇᴛ sᴜᴘᴘᴏʀᴛ</b>\n\n"
                    "<b>ᴛʜᴀᴛ ᴜsᴇʀɴᴀᴍᴇ/ʟɪɴᴋ ᴄᴏᴜʟᴅ ɴᴏᴛ ʙᴇ ʀᴇsᴏʟᴠᴇᴅ.</b>\n"
                    "<blockquote>ᴄʜᴇᴄᴋ ᴛʜᴇ @ᴜsᴇʀɴᴀᴍᴇ ᴀɴᴅ sᴇɴᴅ ɪᴛ ᴀɢᴀɪɴ.</blockquote>"
                ),
                keyboard=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
                ),
                fallback_user_id=message.from_user.id,
            )
            return

        support_user_id = getattr(target_chat, "id", None)
        support_username = (getattr(target_chat, "username", None) or requested_username).lstrip("@")
        support_name = getattr(target_chat, "first_name", None) or getattr(target_chat, "title", None)

    else:
        requested_id = int(value)
        try:
            target_chat = await client.get_chat(requested_id)
        except Exception:  # noqa: BLE001
            # Numeric IDs can be valid even when the bot cannot resolve the
            # peer. Keep the backwards-compatible tg://user?id link, but the
            # Settings test button makes it obvious if the current Telegram
            # client cannot open it.
            support_user_id = requested_id
        else:
            support_user_id = getattr(target_chat, "id", requested_id)
            support_username = getattr(target_chat, "username", None)
            support_name = getattr(target_chat, "first_name", None) or getattr(target_chat, "title", None)

    await update_settings(
        {
            "support_user_id": support_user_id,
            "support_username": support_username,
            "support_name": support_name,
        },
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
