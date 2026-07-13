"""Central FSM input router for multi-step Settings text flows.

Whenever another Settings plugin starts a session (``database.sessions.start_session``),
the next private text message from that same user is routed here instead of
being treated as an ordinary message. This is the *only* plugin that reads
``admin_sessions`` for dispatch -- individual flow step handlers live next to
the feature they belong to (settings_admins.py, settings_support.py,
settings_payment.py, settings_premium.py) and are simply looked up here by
the session's ``flow`` name.

Command prefix handling (Req 19-20)
------------------------------------
All command/cancel handling respects all three configured prefixes
(``/``, ``!``, ``.`` by default via ``config.COMMAND_PREFIXES``).  A message
whose text starts with any configured prefix followed by a non-space character
is treated as a command and is never swallowed by an active input session --
it passes through to the appropriate command handler.
"""

import logging

from pyrogram import Client, filters
from pyrogram.types import Message

import config
from database.admins import is_staff
from database.sessions import clear_session, get_session
from plugins import settings_admins, settings_payment, settings_premium, settings_support

log = logging.getLogger("miko")

# flow name -> async handler(client, message, session)
_FLOW_HANDLERS = {
    "add_admin": settings_admins.handle_add_admin_input,
    "set_support_id": settings_support.handle_set_support_id_input,
    "set_upi_id": settings_payment.handle_set_upi_id_input,
    "set_payee_name": settings_payment.handle_set_payee_name_input,
    "set_api_key": settings_payment.handle_set_api_key_input,
    "add_product_name": settings_premium.handle_add_product_name_input,
    "rename_product": settings_premium.handle_rename_product_input,
    "add_plan_name": settings_premium.handle_add_plan_name_input,
    "add_plan_duration": settings_premium.handle_add_plan_duration_input,
    "add_plan_rate": settings_premium.handle_add_plan_price_input,
    "edit_plan_name": settings_premium.handle_edit_plan_name_input,
    "edit_plan_duration": settings_premium.handle_edit_plan_duration_input,
    "edit_plan_rate": settings_premium.handle_edit_plan_rate_input,
}

# The multi-step "add plan" flow advances flow names as it goes -- the
# session's `flow` field is updated in-place by settings_premium.py's own
# handlers via update_session(), so the dispatch table above only needs the
# *current* flow name at each step, not the whole sequence.


def _looks_like_command(message: Message) -> bool:
    """True when the message text starts with any configured command prefix.

    Prevents command messages (e.g. ``!start``, ``.help``) from being silently
    consumed by an active input session. All three configured prefixes are
    checked (``/``, ``!``, ``.`` by default).
    """
    text = message.text
    if not text:
        return False
    for prefix in config.COMMAND_PREFIXES:
        if text.startswith(prefix) and len(text) > len(prefix) and not text[len(prefix)].isspace():
            return True
    return False


@Client.on_message(filters.private & filters.text, group=1)
async def settings_input_router(client: Client, message: Message) -> None:
    """Runs in group 1 (after group 0's command handlers) so /start, /help,
    and /settings are never swallowed by an in-progress input session.

    Command-like messages (any prefix) are also explicitly rejected before
    the session is even fetched, so they always reach the command handler."""
    # Silently pass through any command-like message -- don't try to route it
    # as session input. It will be handled by a group-0 command handler.
    if _looks_like_command(message):
        return

    user_id = message.from_user.id

    session = await get_session(user_id)
    if session is None:
        return

    if not await is_staff(user_id):
        # Staff status was revoked mid-flow -- clear the stale session.
        await clear_session(user_id)
        return

    handler = _FLOW_HANDLERS.get(session.get("flow"))
    if handler is None:
        log.warning("No input handler registered for flow %r; clearing session.", session.get("flow"))
        await clear_session(user_id)
        return

    await handler(client, message, session)


@Client.on_message(
    filters.private & filters.command(["cancel"], prefixes=config.COMMAND_PREFIXES),
    group=1,
)
async def settings_cancel_command(client: Client, message: Message) -> None:
    """Cancel the current input flow. Accepts all configured prefixes
    (e.g. ``/cancel``, ``!cancel``, ``.cancel``)."""
    session = await get_session(message.from_user.id)
    if session is None:
        await message.reply_text("<b>ɴᴏᴛʜɪɴɢ ᴛᴏ ᴄᴀɴᴄᴇʟ.</b>")
        return

    await clear_session(message.from_user.id)
    await message.reply_text("<b>ᴄᴀɴᴄᴇʟʟᴇᴅ.</b>")
