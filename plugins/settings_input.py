"""Central FSM input router for multi-step Settings text flows.

Whenever another Settings plugin starts a session (``database.sessions.start_session``),
the next private text message from that same user is routed here instead of
being treated as an ordinary message. This is the *only* plugin that reads
``admin_sessions`` for dispatch -- individual flow step handlers live next to
the feature they belong to (settings_admins.py, settings_support.py,
settings_payment.py, settings_premium.py) and are simply looked up here by
the session's ``flow`` name.
"""

import logging

from pyrogram import Client, filters
from pyrogram.types import Message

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


@Client.on_message(filters.private & filters.text & ~filters.command(["cancel"]), group=1)
async def settings_input_router(client: Client, message: Message) -> None:
    """Runs in group 1 (after group 0's command handlers) so /start, /help,
    and /settings are never swallowed by an in-progress input session."""
    user_id = message.from_user.id

    session = await get_session(user_id)
    if session is None:
        return

    if not await is_staff(user_id):
        # Staff status was revoked mid-flow -- silently drop the stale session.
        await clear_session(user_id)
        return

    handler = _FLOW_HANDLERS.get(session.get("flow"))
    if handler is None:
        log.warning("No input handler registered for flow %r; clearing session.", session.get("flow"))
        await clear_session(user_id)
        return

    await handler(client, message, session)


@Client.on_message(filters.private & filters.command(["cancel"]), group=1)
async def settings_cancel_command(client: Client, message: Message) -> None:
    session = await get_session(message.from_user.id)
    if session is None:
        await message.reply_text("<b>ɴᴏᴛʜɪɴɢ ᴛᴏ ᴄᴀɴᴄᴇʟ.</b>")
        return

    await clear_session(message.from_user.id)
    await message.reply_text("<b>ᴄᴀɴᴄᴇʟʟᴇᴅ.</b>")
