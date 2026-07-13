"""Settings > Admin: add/list/remove dynamic admins.

Permission matrix (Req 17-18)
-------------------------------
- Owner: all operations (add, list, remove any admin).
- Admin (staff but not owner): view home, view list, remove other admins.
         Cannot add or remove the owner. Cannot remove themselves.
         (DB layer enforces the self-remove and owner-remove restrictions.)
- Normal user: no access.

When a staff member loses their admin status mid-flow, the next callback
re-checks their current DB permission and denies access immediately.

Add-admin confirmation flow (Req 18)
--------------------------------------
1. Owner opens Add Admin, sends a Telegram user ID.
2. Bot tries to resolve the user via ``get_users()`` to show a human-readable name.
3. Bot replies with a confirmation card (resolved name + ID) and "ᴄᴏɴғɪʀᴍ" /
   "ᴄᴀɴᴄᴇʟ" inline buttons.  Session is cleared before the confirmation is sent
   so no further text from the owner is misrouted.
4. On "ᴄᴏɴғɪʀᴍ": owner permission is re-checked from the DB, then the admin is
   added.  The target is also re-validated (still not already an admin, not the
   owner) before writing.
"""

import logging

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database.admins import add_admin, count_admins, is_owner, is_staff, list_admins, remove_admin
from database.sessions import clear_session, start_session
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, safe_answer_callback
from utils import parse_positive_user_id, safe_text

log = logging.getLogger("miko")

_PAGE_SIZE = 8

OWNER_ONLY_ALERT_TEXT = "ᴏɴʟʏ ᴛʜᴇ ᴏᴡɴᴇʀ ᴄᴀɴ ᴀᴅᴅ ᴀᴅᴍɪɴs."
STAFF_ONLY_ALERT_TEXT = "ᴛʜɪs sᴇᴄᴛɪᴏɴ ɪs ғᴏʀ sᴛᴀғғ ᴏɴʟʏ."
CANNOT_REMOVE_SELF_ALERT_TEXT = "ʏᴏᴜ ᴄᴀɴɴᴏᴛ ʀᴇᴍᴏᴠᴇ ʏᴏᴜʀsᴇʟғ."
CANNOT_REMOVE_OWNER_ALERT_TEXT = "ᴛʜᴇ ᴏᴡɴᴇʀ ᴄᴀɴɴᴏᴛ ʙᴇ ʀᴇᴍᴏᴠᴇᴅ."
ADMIN_REMOVED_ALERT_TEXT = "ᴀᴅᴍɪɴ ʀᴇᴍᴏᴠᴇᴅ."
NOT_AN_ADMIN_ALERT_TEXT = "ᴛʜɪs ᴜsᴇʀ ɪs ɴᴏᴛ ᴀɴ ᴀᴅᴍɪɴ."


async def _require_owner_callback(callback_query: CallbackQuery) -> bool:
    """Return True if the caller is the owner; otherwise send an alert and return False."""
    if not is_owner(callback_query.from_user.id):
        await safe_answer_callback(callback_query, OWNER_ONLY_ALERT_TEXT, show_alert=True)
        return False
    return True


async def _require_staff_callback(callback_query: CallbackQuery) -> bool:
    """Return True if the caller is staff (owner or admin); otherwise alert and return False.

    Re-checks DB on every call so permission loss during an active session is
    detected immediately.
    """
    if not await is_staff(callback_query.from_user.id):
        await safe_answer_callback(callback_query, STAFF_ONLY_ALERT_TEXT, show_alert=True)
        return False
    return True


def get_admins_menu_keyboard(*, show_add: bool = False) -> InlineKeyboardMarkup:
    """Build the admin-management menu keyboard.

    ``show_add=True`` only for the owner -- admins may view and remove but not add.
    """
    rows = []
    if show_add:
        rows.append([InlineKeyboardButton("ᴀᴅᴅ ᴀᴅᴍɪɴ", callback_data="settings:admins:add")])
    rows.append([InlineKeyboardButton("ᴀᴅᴍɪɴ ʟɪsᴛ", callback_data="settings:admins:list:0")])
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:home")])
    return InlineKeyboardMarkup(rows)


async def _build_list_caption_and_keyboard(page: int) -> tuple[str, InlineKeyboardMarkup]:
    total = await count_admins()
    admins = await list_admins(skip=page * _PAGE_SIZE, limit=_PAGE_SIZE)

    if not admins:
        lines = ["<b>ᴀᴅᴍɪɴ ʟɪsᴛ</b>", "", "<b>ɴᴏ ᴀᴅᴍɪɴs ʜᴀᴠᴇ ʙᴇᴇɴ ᴀᴅᴅᴇᴅ ʏᴇᴛ.</b>"]
    else:
        lines = ["<b>ᴀᴅᴍɪɴ ʟɪsᴛ</b>", ""]
        for admin in admins:
            lines.append(f"<b>• {admin['user_id']}</b>")

    rows = [
        [
            InlineKeyboardButton(
                "ʀᴇᴍᴏᴠᴇ ᴀᴅᴍɪɴ", callback_data=f"settings:admins:remove_menu:{admin['user_id']}"
            )
        ]
        for admin in admins
    ]

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("◀", callback_data=f"settings:admins:list:{page - 1}"))
    if (page + 1) * _PAGE_SIZE < total:
        nav_row.append(InlineKeyboardButton("▶", callback_data=f"settings:admins:list:{page + 1}"))
    if nav_row:
        rows.append(nav_row)

    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:admins")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------------------
# Callback handlers
# ---------------------------------------------------------------------------

@Client.on_callback_query(filters.regex("^settings:admins$"))
async def settings_admins_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Admin section home. Accessible to all staff (owner + admins).
    Only owners see the 'Add Admin' button."""
    if not await _require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    caller_is_owner = is_owner(callback_query.from_user.id)
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text="<b>ᴀᴅᴍɪɴ ᴍᴀɴᴀɢᴇᴍᴇɴᴛ</b>",
        keyboard=get_admins_menu_keyboard(show_add=caller_is_owner),
    )


@Client.on_callback_query(filters.regex(r"^settings:admins:list:(\d+)$"))
async def settings_admins_list_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Admin list. Accessible to all staff."""
    if not await _require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    page = int(callback_query.matches[0].group(1))
    caption, keyboard = await _build_list_caption_and_keyboard(page)

    await safe_answer_callback(callback_query)
    await edit_menu_message(message, caption_or_text=caption, keyboard=keyboard)


@Client.on_callback_query(filters.regex(r"^settings:admins:remove_menu:(\d+)$"))
async def settings_admins_remove_menu_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Remove-confirmation prompt. Accessible to all staff.
    The DB layer enforces that admins cannot remove the owner or themselves."""
    if not await _require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    target_user_id = int(callback_query.matches[0].group(1))
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=f"<b>ʀᴇᴍᴏᴠᴇ ᴀᴅᴍɪɴ {target_user_id}?</b>",
        keyboard=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ", callback_data=f"settings:admins:remove:{target_user_id}")],
                [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:admins:list:0")],
            ]
        ),
    )


@Client.on_callback_query(filters.regex(r"^settings:admins:remove:(\d+)$"))
async def settings_admins_remove_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Execute admin removal. Accessible to all staff.
    DB layer enforces: cannot remove owner, cannot remove self."""
    if not await _require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    target_user_id = int(callback_query.matches[0].group(1))
    try:
        removed = await remove_admin(target_user_id, requested_by=callback_query.from_user.id)
    except ValueError as error:
        text = str(error)
        alert = CANNOT_REMOVE_SELF_ALERT_TEXT if "yourself" in text else CANNOT_REMOVE_OWNER_ALERT_TEXT
        await safe_answer_callback(callback_query, alert, show_alert=True)
        return

    await safe_answer_callback(
        callback_query, ADMIN_REMOVED_ALERT_TEXT if removed else NOT_AN_ADMIN_ALERT_TEXT, show_alert=True
    )
    caption, keyboard = await _build_list_caption_and_keyboard(0)
    await edit_menu_message(message, caption_or_text=caption, keyboard=keyboard)


@Client.on_callback_query(filters.regex("^settings:admins:add$"))
async def settings_admins_add_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Start the add-admin flow. Owner-only."""
    if not await _require_owner_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await start_session(callback_query.from_user.id, flow="add_admin", step="awaiting_user_id")
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            "<b>ᴀᴅᴅ ᴀᴅᴍɪɴ</b>\n\n"
            "<b>sᴇɴᴅ ᴛʜᴇ ᴛᴇʟᴇɢʀᴀᴍ ᴜsᴇʀ ɪᴅ ᴏғ ᴛʜᴇ ᴘᴇʀsᴏɴ ᴛᴏ ᴀᴅᴅ, ᴏʀ /cancel.</b>"
        ),
        keyboard=InlineKeyboardMarkup([[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:admins")]]),
    )


@Client.on_callback_query(filters.regex(r"^settings:admins:confirm_add:(\d+)$"))
async def settings_admins_confirm_add_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Execute the add-admin after the owner confirmed the user identity. Owner-only.

    Re-checks owner permission and target validity before writing to the DB.
    """
    if not await _require_owner_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    target_user_id = int(callback_query.matches[0].group(1))
    try:
        await add_admin(target_user_id, added_by=callback_query.from_user.id)
    except ValueError as error:
        err_text = "ᴛʜɪs ᴜsᴇʀ ɪs ᴀʟʀᴇᴀᴅʏ ᴀɴ ᴀᴅᴍɪɴ." if "already" in str(error) else safe_text(str(error))
        await safe_answer_callback(callback_query, err_text, show_alert=True)
        return

    await safe_answer_callback(callback_query, f"ᴀᴅᴍɪɴ {target_user_id} ᴀᴅᴅᴇᴅ.", show_alert=True)
    caption, keyboard = await _build_list_caption_and_keyboard(0)
    await edit_menu_message(message, caption_or_text=caption, keyboard=keyboard)


# ---------------------------------------------------------------------------
# Input flow handler (dispatched from settings_input.py)
# ---------------------------------------------------------------------------

async def handle_add_admin_input(client: Client, message: Message, session: dict) -> None:
    """Handle the owner's user-ID message in the add_admin flow.

    Step:
      1. Parse the user ID.
      2. Try to resolve the user's name via get_users() (best-effort).
      3. Clear the session (confirmation is handled via inline buttons, not session).
      4. Reply with a confirmation card showing the resolved user identity.
    """
    if not is_owner(message.from_user.id):
        await clear_session(message.from_user.id)
        return

    user_id = parse_positive_user_id(message.text or "")
    if user_id is None:
        await message.reply_text("<b>ᴘʟᴇᴀsᴇ sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍᴇʀɪᴄ ᴜsᴇʀ ɪᴅ, ᴏʀ /cancel.</b>")
        return

    # Attempt to resolve the user's display name (best-effort, never fails the flow).
    display_name = str(user_id)
    try:
        resolved = await client.get_users(user_id)
        name_parts = [resolved.first_name or ""]
        if resolved.last_name:
            name_parts.append(resolved.last_name)
        name = " ".join(p for p in name_parts if p).strip() or str(user_id)
        username_part = f" (@{resolved.username})" if resolved.username else ""
        display_name = f"{safe_text(name)}{safe_text(username_part)}"
    except (RPCError, ValueError, TypeError, OSError):
        pass  # Could not resolve -- display raw ID instead.

    # Clear the session now -- confirmation is handled via callback_data, not a session step.
    await clear_session(message.from_user.id)

    await message.reply_text(
        f"<b>ᴀᴅᴅ ᴀᴅᴍɪɴ?</b>\n\n"
        f"<b>ᴜsᴇʀ: {display_name}</b>\n"
        f"<b>ɪᴅ: {user_id}</b>\n\n"
        "<b>ᴘʟᴇᴀsᴇ ᴄᴏɴғɪʀᴍ ᴛʜᴀᴛ ʏᴏᴜ ᴡᴀɴᴛ ᴛᴏ ᴀᴅᴅ ᴛʜɪs ᴘᴇʀsᴏɴ ᴀs ᴀɴ ᴀᴅᴍɪɴ.</b>",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✅ ᴄᴏɴғɪʀᴍ", callback_data=f"settings:admins:confirm_add:{user_id}")],
                [InlineKeyboardButton("❌ ᴄᴀɴᴄᴇʟ", callback_data="settings:admins")],
            ]
        ),
    )
