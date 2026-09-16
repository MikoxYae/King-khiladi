"""Central FSM input router for multi-step Settings text flows.

Whenever another Settings plugin starts a session (``database.sessions.start_session``),
the next private text message from that same user is routed here instead of
being treated as an ordinary message. This is the *only* plugin that reads
``admin_sessions`` for dispatch -- individual flow step handlers live next to
the feature they belong to (settings_admins.py, settings_support.py,
settings_payment.py, settings_premium.py, settings_channel.py,
settings_demo.py, settings_start_manager.py) and are simply looked up here by
the session's ``flow`` name.

Command prefix handling
------------------------------------
All command/cancel handling respects all three configured prefixes
(``/``, ``!``, ``.`` by default via ``config.COMMAND_PREFIXES``).  A message
whose text starts with any configured prefix followed by a non-space character
is treated as a command and is never swallowed by an active input session --
it passes through to the appropriate command handler.

Cancel flows
------------------------------------
``/cancel`` (and ``!cancel``, ``.cancel``):
  - With an active session: deletes the command message best-effort,
    clears the session, and edits the persistent bot Settings card back
    to its parent view.
  - Without an active session: sends a short reply (no persistent form exists
    to edit).

``settings:flow:cancel`` (inline button):
  - Clears the active session (if any).
  - Edits the current callback message to its parent view.
  - Safe against stale buttons: falls back to settings_home when no session
    exists.
"""

import logging

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardMarkup, Message

import config
from database.admins import is_owner, is_staff
from database.sessions import clear_session, get_session
from plugins import (
    premium_manual,
    settings_admins,
    settings_channel,
    settings_demo,
    settings_payment,
    settings_plan_backup,
    settings_premium,
    settings_product_content,
    settings_support,
)
from plugins._menu import (
    MENU_UNAVAILABLE_ALERT_TEXT,
    edit_menu_message,
    require_staff_callback,
    safe_answer_callback,
)
from plugins._settings_flow import delete_user_input, edit_session_menu, get_session_menu_message

log = logging.getLogger("miko")


# ---------------------------------------------------------------------------
# Lazy-import shims for Start Manager flow handlers.
# Defined before _FLOW_HANDLERS so they can be referenced in the dict.
# ---------------------------------------------------------------------------

async def _stmgr_photo_text(client, message, session):
    from plugins.settings_start_manager import handle_set_start_photo_text_input
    return await handle_set_start_photo_text_input(client, message, session)


async def _stmgr_message(client, message, session):
    from plugins.settings_start_manager import handle_set_start_message_input
    return await handle_set_start_message_input(client, message, session)


async def _stmgr_add_btn(client, message, session):
    from plugins.settings_start_manager import handle_add_start_btn_input
    return await handle_add_start_btn_input(client, message, session)


async def _stmgr_edit_btn_label(client, message, session):
    from plugins.settings_start_manager import handle_edit_start_btn_label_input
    return await handle_edit_start_btn_label_input(client, message, session)


async def _stmgr_edit_btn_url(client, message, session):
    from plugins.settings_start_manager import handle_edit_start_btn_url_input
    return await handle_edit_start_btn_url_input(client, message, session)


# flow name -> async handler(client, message, session)
_FLOW_HANDLERS = {
    "add_admin": settings_admins.handle_add_admin_input,
    "set_support_id": settings_support.handle_set_support_id_input,
    "set_upi_id": settings_payment.handle_set_upi_id_input,
    "set_payee_name": settings_payment.handle_set_payee_name_input,
    "set_api_key": settings_payment.handle_set_api_key_input,
    "add_product_name": settings_premium.handle_add_product_name_input,
    "rename_product": settings_premium.handle_rename_product_input,
    "set_product_details": settings_product_content.handle_set_product_details_input,
    "add_plan_name": settings_premium.handle_add_plan_name_input,
    "add_plan_duration": settings_premium.handle_add_plan_duration_input,
    "add_plan_rate": settings_premium.handle_add_plan_price_input,
    "add_plan_backup_choice": settings_premium.handle_add_plan_backup_choice_text,
    "edit_plan_name": settings_premium.handle_edit_plan_name_input,
    "edit_plan_duration": settings_premium.handle_edit_plan_duration_input,
    "edit_plan_rate": settings_premium.handle_edit_plan_rate_input,
    "set_plan_backup_channel_id": settings_plan_backup.handle_set_plan_backup_channel_id_input,
    "set_channel_id": settings_channel.handle_set_channel_id_input,
    "set_demo_text": settings_demo.handle_set_demo_text_input,
    "set_demo_url": settings_demo.handle_set_demo_url_input,
    "edit_demo_label": settings_demo.handle_edit_demo_label_input,
    # Start Manager flows
    "set_start_photo": _stmgr_photo_text,
    "set_start_message": _stmgr_message,
    "add_start_btn": _stmgr_add_btn,
    "edit_start_btn_label": _stmgr_edit_btn_label,
    "edit_start_btn_url": _stmgr_edit_btn_url,
    # Manual premium management (/addpremium, /removepremium) -- standalone
    # commands, not launched from the Settings menu, so their own module
    # dispatches on `session["step"]` internally rather than one flow name
    # per step.
    "addpremium": premium_manual.handle_addpremium_text_input,
    "removepremium": premium_manual.handle_removepremium_text_input,
}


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


# ---------------------------------------------------------------------------
# Return-view renderer
# ---------------------------------------------------------------------------

async def _render_return_view(
    client: Client,
    message_to_edit: Message,
    return_view: str,
    user_id: int,
) -> None:
    """Render the correct parent menu into an existing bot message.

    ``return_view`` tokens and their targets:

    - ``settings_home``              -> Settings main menu
    - ``start_manager_home``         -> Start Manager home
    - ``admins_home``                -> Admin management home
    - ``admin_list``                 -> Admin list page 0
    - ``support_home``               -> Support settings
    - ``payment_home``               -> Payment settings
    - ``premium_home``               -> Premium catalog home
    - ``products_list``              -> All products
    - ``product:<code>``             -> Product detail
    - ``plans:<product_code>``       -> Plans list for a product
    - ``plan:<plan_code>``           -> Plan detail

    Missing or unknown tokens fall back to ``settings_home``.
    """
    from plugins.settings import SETTINGS_CAPTION, get_settings_keyboard  # local avoids load-time DB hits

    try:
        if return_view == "settings_home" or not return_view:
            await edit_menu_message(
                message_to_edit,
                caption_or_text=SETTINGS_CAPTION,
                keyboard=get_settings_keyboard(),
            )

        elif return_view == "start_manager_home":
            from plugins.settings_start_manager import build_home_caption, get_home_keyboard
            caption = await build_home_caption()
            await edit_menu_message(
                message_to_edit,
                caption_or_text=caption,
                keyboard=get_home_keyboard(),
            )

        elif return_view == "admins_home":
            await edit_menu_message(
                message_to_edit,
                caption_or_text="<b>ᴀᴅᴍɪɴ ᴍᴀɴᴀɢᴇᴍᴇɴᴛ</b>",
                keyboard=settings_admins.get_admins_menu_keyboard(show_add=is_owner(user_id)),
            )

        elif return_view == "admin_list":
            caption, keyboard = await settings_admins.build_admins_list_caption_and_keyboard(0)
            await edit_menu_message(message_to_edit, caption_or_text=caption, keyboard=keyboard)

        elif return_view == "support_home":
            await edit_menu_message(
                message_to_edit,
                caption_or_text=await settings_support.build_support_caption(),
                keyboard=settings_support.get_support_keyboard(),
            )

        elif return_view == "payment_home":
            caption, payments_enabled = await settings_payment.build_payment_caption()
            await edit_menu_message(
                message_to_edit,
                caption_or_text=caption,
                keyboard=settings_payment.get_payment_keyboard(payments_enabled=payments_enabled),
            )

        elif return_view == "premium_home":
            await edit_menu_message(
                message_to_edit,
                caption_or_text="<b>ᴘʀᴇᴍɪᴜᴍ ᴄᴀᴛᴀʟᴏɢ</b>",
                keyboard=settings_premium.get_premium_menu_keyboard(),
            )

        elif return_view == "products_list":
            text, keyboard = await settings_premium.build_products_list()
            await edit_menu_message(message_to_edit, caption_or_text=text, keyboard=keyboard)

        elif return_view.startswith("product:"):
            code = return_view[len("product:"):]
            from database import catalog as _cat
            product = await _cat.get_product_by_code(code)
            if product is None or product.get("deleted"):
                text, keyboard = await settings_premium.build_products_list()
                await edit_menu_message(message_to_edit, caption_or_text=text, keyboard=keyboard)
            else:
                await edit_menu_message(
                    message_to_edit,
                    caption_or_text=settings_premium.build_product_detail_text(product),
                    keyboard=settings_premium.build_product_detail_keyboard(product),
                    photo=config.SETTINGS_PIC,
                    fallback_photo=config.START_PIC,
                )

        elif return_view.startswith("plans:"):
            product_code = return_view[len("plans:"):]
            from database import catalog as _cat
            product = await _cat.get_product_by_code(product_code)
            if product is None or product.get("deleted"):
                text, keyboard = await settings_premium.build_products_list()
                await edit_menu_message(message_to_edit, caption_or_text=text, keyboard=keyboard)
            else:
                text, keyboard = await settings_premium.build_plans_list(product)
                await edit_menu_message(message_to_edit, caption_or_text=text, keyboard=keyboard)

        elif return_view.startswith("product_channel:"):
            code = return_view[len("product_channel:"):]
            from database import catalog as _cat2
            product = await _cat2.get_product_by_code(code)
            if product is None or product.get("deleted"):
                text, keyboard = await settings_premium.build_products_list()
                await edit_menu_message(message_to_edit, caption_or_text=text, keyboard=keyboard)
            else:
                text, keyboard = await settings_channel.build_channel_screen(product)
                await edit_menu_message(message_to_edit, caption_or_text=text, keyboard=keyboard)

        elif return_view.startswith("product_backup_channel:"):
            code = return_view[len("product_backup_channel:"):]
            from database import catalog as _cat_backup
            product = await _cat_backup.get_product_by_code(code)
            if product is None or product.get("deleted"):
                text, keyboard = await settings_premium.build_products_list()
                await edit_menu_message(message_to_edit, caption_or_text=text, keyboard=keyboard)
            else:
                await edit_menu_message(
                    message_to_edit,
                    caption_or_text=settings_premium.build_product_detail_text(product),
                    keyboard=settings_premium.build_product_detail_keyboard(product),
                )

        elif return_view.startswith("product_demo:"):
            code = return_view[len("product_demo:"):]
            from database import catalog as _cat3
            product = await _cat3.get_product_by_code(code)
            if product is None or product.get("deleted"):
                text, keyboard = await settings_premium.build_products_list()
                await edit_menu_message(message_to_edit, caption_or_text=text, keyboard=keyboard)
            else:
                text, keyboard = await settings_demo.build_demo_screen(product)
                await edit_menu_message(message_to_edit, caption_or_text=text, keyboard=keyboard)

        elif return_view == "premium_manual_cancel":
            # /addpremium and /removepremium are standalone commands (not
            # launched from the Settings menu) -- cancelling one has no
            # parent Settings screen to return to, so it just confirms.
            await edit_menu_message(
                message_to_edit,
                caption_or_text="<b>ᴄᴀɴᴄᴇʟʟᴇᴅ.</b>",
                keyboard=InlineKeyboardMarkup([]),
            )

        elif return_view.startswith("plan:"):
            plan_code = return_view[len("plan:"):]
            from database import catalog as _cat
            plan = await _cat.get_plan_by_code(plan_code)
            if plan is None or plan.get("deleted"):
                text, keyboard = await settings_premium.build_products_list()
                await edit_menu_message(message_to_edit, caption_or_text=text, keyboard=keyboard)
            else:
                product = await _cat.get_product_by_id(plan["product_id"])
                await edit_menu_message(
                    message_to_edit,
                    caption_or_text=settings_premium.build_plan_detail_text(plan),
                    keyboard=settings_premium.build_plan_detail_keyboard(
                        plan, product["code"] if product else ""
                    ),
                )

        else:
            log.warning("Unknown return_view token %r; falling back to settings_home.", return_view)
            await edit_menu_message(
                message_to_edit,
                caption_or_text=SETTINGS_CAPTION,
                keyboard=get_settings_keyboard(),
            )

    except Exception as exc:  # noqa: BLE001
        log.warning("_render_return_view failed for %r (%s).", return_view, type(exc).__name__)


# ---------------------------------------------------------------------------
# Message router (text)
# ---------------------------------------------------------------------------

@Client.on_message(filters.private & filters.text, group=1)
async def settings_input_router(client: Client, message: Message) -> None:
    """Runs in group 1 (after group 0's command handlers) so /start, /help,
    and /settings are never swallowed by an in-progress input session.

    Command-like messages (any prefix) are also explicitly rejected before
    the session is even fetched, so they always reach the command handler."""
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


# ---------------------------------------------------------------------------
# Photo message router (Start Manager photo upload only)
# ---------------------------------------------------------------------------

@Client.on_message(filters.private & filters.photo, group=1)
async def settings_photo_router(client: Client, message: Message) -> None:
    """Route photo uploads for Settings flows that explicitly expect a photo.

    Handles Start Manager, per-product Premium posters, and the global
    Select-a-Channel poster. All unrelated photo messages pass through.
    """
    user_id = message.from_user.id

    session = await get_session(user_id)
    if session is None:
        return

    flow = session.get("flow")
    if flow not in {"set_start_photo", "set_product_poster", "set_buy_poster"}:
        return

    if not await is_staff(user_id):
        await clear_session(user_id)
        return

    if flow == "set_product_poster":
        from plugins.settings_product_content import handle_set_product_poster_upload
        await handle_set_product_poster_upload(client, message, session)
        return

    if flow == "set_buy_poster":
        from plugins.settings_product_content import handle_set_buy_poster_upload
        await handle_set_buy_poster_upload(client, message, session)
        return

    from plugins.settings_start_manager import handle_set_start_photo_upload
    await handle_set_start_photo_upload(client, message, session)


# ---------------------------------------------------------------------------
# Text cancel command  (/cancel  !cancel  .cancel)
# ---------------------------------------------------------------------------

@Client.on_message(
    filters.private & filters.command(["cancel"], prefixes=config.COMMAND_PREFIXES),
    group=1,
)
async def settings_cancel_command(client: Client, message: Message) -> None:
    """Cancel the current input flow. Accepts all configured prefixes."""
    user_id = message.from_user.id
    session = await get_session(user_id)

    if session is None:
        await message.reply_text("<b>ɴᴏᴛʜɪɴɢ ᴛᴏ ᴄᴀɴᴄᴇʟ.</b>")
        return

    return_view: str = session.get("return_view", "settings_home")

    await delete_user_input(message)
    await clear_session(user_id)

    menu_msg = await get_session_menu_message(client, session)
    if menu_msg is not None:
        await _render_return_view(client, menu_msg, return_view, user_id=user_id)
        return

    try:
        await client.send_message(user_id, "<b>ᴄᴀɴᴄᴇʟʟᴇᴅ.</b>")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Inline cancel callback  (settings:flow:cancel button)
# ---------------------------------------------------------------------------

@Client.on_callback_query(filters.regex("^settings:flow:cancel$"))
async def settings_flow_cancel_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Handle every inline Cancel button attached to an input-flow prompt.

    Clears the active session (if any), then edits the current callback
    message to the correct parent view.  Safe against stale buttons: falls
    back to settings_home when no session exists or the return_view token
    is unknown.
    """
    user_id = callback_query.from_user.id

    if not await is_staff(user_id):
        await safe_answer_callback(
            callback_query, "ʏᴏᴜ ᴀʀᴇ ɴᴏᴛ ᴀᴜᴛʜᴏʀɪᴢᴇᴅ.", show_alert=True
        )
        return

    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    session = await get_session(user_id)
    if session is not None:
        return_view: str = session.get("return_view", "settings_home")
        await clear_session(user_id)
    else:
        return_view = "settings_home"

    await safe_answer_callback(callback_query)
    await _render_return_view(client, message, return_view, user_id=user_id)
