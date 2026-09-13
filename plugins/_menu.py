"""Shared menu-rendering and callback-safety helpers.

This module intentionally defines no ``@Client.on_message`` /
``@Client.on_callback_query`` handlers -- it is a plain helper module
imported by the plugin files below, not a plugin itself. Pyrogram's plugin
loader simply finds nothing to register here, which is harmless.
"""

from __future__ import annotations

import logging

from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardMarkup, InputMediaPhoto, Message

from utils import html_to_plain_text

log = logging.getLogger("miko")

MENU_UNAVAILABLE_ALERT_TEXT = "ᴛʜɪs ᴍᴇɴᴜ ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴀᴠᴀɪʟᴀʙʟᴇ."
ACCESS_DENIED_TEXT = "<b>ʏᴏᴜ ᴀʀᴇ ɴᴏᴛ ᴀᴜᴛʜᴏʀɪᴢᴇᴅ ᴛᴏ ᴜsᴇ ᴛʜɪs.</b>"
ACCESS_DENIED_ALERT_TEXT = html_to_plain_text(ACCESS_DENIED_TEXT)


async def safe_answer_callback(
    callback_query: CallbackQuery,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    """Acknowledge a callback query, never letting the acknowledgment itself
    raise. This is what stops Telegram's client-side loading spinner, so it
    must succeed independently of whatever else the handler does."""
    try:
        await callback_query.answer(text=text, show_alert=show_alert)
    except RPCError as error:
        log.warning("Could not answer callback query (%s).", type(error).__name__)
    except (ValueError, TypeError, OSError) as error:
        log.warning("Could not answer callback query (%s).", type(error).__name__)


async def edit_menu_message(
    message: Message,
    *,
    caption_or_text: str,
    keyboard: InlineKeyboardMarkup,
    photo: str | None = None,
    fallback_photo: str | None = None,
) -> None:
    """Edit a callback menu, optionally replacing its photo.

    ``photo`` is used by the Premium catalog so each product can display its
    own poster while keeping one message/thread. If the current menu is text
    only, a fresh photo message is sent and the old text message is deleted.
    ``fallback_photo`` is tried when a stored Telegram ``file_id`` is stale.

    Existing callers that omit ``photo`` keep the old caption/text-only
    behaviour unchanged.
    """

    async def _edit_photo(media: str) -> None:
        if message.photo:
            await message.edit_media(
                InputMediaPhoto(media=media, caption=caption_or_text),
                reply_markup=keyboard,
            )
        else:
            await message.reply_photo(
                photo=media,
                caption=caption_or_text,
                reply_markup=keyboard,
            )
            try:
                await message.delete()
            except (RPCError, ValueError, TypeError, OSError, AttributeError):
                pass

    if photo:
        try:
            await _edit_photo(photo)
            return
        except MessageNotModified:
            return
        except (RPCError, ValueError, TypeError, OSError, AttributeError) as error:
            log.warning("Could not replace menu photo (%s).", type(error).__name__)
            if fallback_photo and fallback_photo != photo:
                try:
                    await _edit_photo(fallback_photo)
                    return
                except MessageNotModified:
                    return
                except (RPCError, ValueError, TypeError, OSError, AttributeError) as fallback_error:
                    log.warning(
                        "Could not replace menu photo with fallback (%s).",
                        type(fallback_error).__name__,
                    )

    try:
        if message.photo:
            await message.edit_caption(caption=caption_or_text, reply_markup=keyboard)
        else:
            await message.edit_text(caption_or_text, reply_markup=keyboard)
    except MessageNotModified:
        pass
    except (RPCError, ValueError, TypeError, OSError, AttributeError) as error:
        log.warning("Could not edit menu message (%s).", type(error).__name__)


async def send_menu_photo(message: Message, *, photo: str, caption: str, keyboard: InlineKeyboardMarkup) -> None:
    """Send a fresh photo menu with a text fallback (used by entry commands,
    as opposed to editing an existing message via a callback)."""
    try:
        await message.reply_photo(photo=photo, caption=caption, reply_markup=keyboard)
    except (RPCError, ValueError, TypeError, OSError) as error:
        log.warning("Photo response failed; using text fallback (%s).", type(error).__name__)
        try:
            await message.reply_text(caption, reply_markup=keyboard)
        except (RPCError, ValueError, TypeError, OSError) as fallback_error:
            log.warning("Text fallback also failed (%s).", type(fallback_error).__name__)


async def require_staff_callback(callback_query: CallbackQuery) -> bool:
    """Re-check staff permission for a Settings callback against the
    database (never trust that the menu was only shown to staff). Answers
    with a denial alert and returns False when unauthorized."""
    from database.admins import is_staff  # local import: avoids a module-load-time DB dependency

    if not await is_staff(callback_query.from_user.id):
        await safe_answer_callback(callback_query, ACCESS_DENIED_ALERT_TEXT, show_alert=True)
        return False
    return True
