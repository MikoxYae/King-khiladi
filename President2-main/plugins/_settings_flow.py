"""Reusable helpers for the persistent one-message Settings flow.

This module provides three utilities used by every Settings input handler
to maintain the UX rule of editing one persistent bot message throughout
a multi-step input flow rather than sending new messages at each step.

This module intentionally defines NO ``@Client.on_message`` /
``@Client.on_callback_query`` handlers -- it is a plain helper module
imported by the feature plugin files. Pyrogram's plugin loader finds
nothing to register here, which is harmless.
"""

import logging
from typing import Optional

from pyrogram import Client
from pyrogram.errors import RPCError
from pyrogram.types import InlineKeyboardMarkup, Message

from plugins._menu import edit_menu_message

log = logging.getLogger("miko")


async def delete_user_input(message: Message) -> None:
    """Delete the user's message best-effort. Never raises.

    Used after reading (and validating) the user's text so that typed
    input does not linger in the chat history.
    """
    try:
        await message.delete()
    except (RPCError, ValueError, TypeError, OSError, AttributeError):
        pass


async def get_session_menu_message(
    client: Client,
    session: dict,
) -> Optional[Message]:
    """Fetch the persistent bot Settings message stored in the session.

    Returns ``None`` when the session has no stored reference, when the
    message has been deleted, or when Telegram returns any error.
    """
    chat_id: int = session.get("menu_chat_id", 0)
    message_id: int = session.get("menu_message_id", 0)
    if not chat_id or not message_id:
        return None
    try:
        result = await client.get_messages(chat_id, message_id)
        if isinstance(result, list):
            msg = result[0] if result else None
        else:
            msg = result
        if msg is None or getattr(msg, "empty", False):
            return None
        return msg
    except (RPCError, ValueError, TypeError, OSError, AttributeError) as exc:
        log.debug("Could not fetch session menu message (%s).", type(exc).__name__)
        return None


async def edit_session_menu(
    client: Client,
    session: dict,
    *,
    caption_or_text: str,
    keyboard: InlineKeyboardMarkup,
    fallback_user_id: int,
) -> Optional[Message]:
    """Edit the persistent bot Settings message stored in the session.

    Normal path:
      Fetch the original message and edit it in-place via
      ``edit_menu_message()``.

    Fallback path (original gone / uneditable):
      Send exactly one replacement bot message and update the active
      session to point to it, so every subsequent step edits the
      replacement rather than sending another new message.

    Returns the resulting bot message when useful (may be ``None`` if
    even the fallback send failed).
    """
    from database.sessions import update_session  # local import avoids any circularity

    msg = await get_session_menu_message(client, session)
    if msg is not None:
        await edit_menu_message(msg, caption_or_text=caption_or_text, keyboard=keyboard)
        return msg

    # Fallback: original message is missing or uneditable.
    log.debug("Session menu message unavailable; sending one replacement.")
    try:
        new_msg: Message = await client.send_message(
            fallback_user_id,
            caption_or_text,
            reply_markup=keyboard,
        )
        # Point the active session at the replacement so later steps edit it.
        await update_session(
            fallback_user_id,
            menu_chat_id=new_msg.chat.id,
            menu_message_id=new_msg.id,
        )
        return new_msg
    except (RPCError, ValueError, TypeError, OSError, AttributeError) as exc:
        log.warning("Could not send fallback Settings message (%s).", type(exc).__name__)
        return None
