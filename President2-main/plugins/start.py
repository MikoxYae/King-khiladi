"""Start plugin: /start command with dynamic configuration from Start Manager.

``build_dynamic_start_screen`` is the canonical renderer used by both
the /start command and any ``back_start`` navigation that rebuilds the
start menu.  The ``back_start`` callback itself lives in help.py to
avoid registering the same filter twice (brain.md §16 MEDIUM gap).
"""

import logging
from typing import Optional

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, User

import config
from database.admins import is_staff
from database.start_manager import (
    PHOTO_CUSTOM,
    PHOTO_DEFAULT,
    PHOTO_REMOVED,
    get_effective_buttons,
    get_start_config,
    render_message_template,
)
from database.users import add_user
from plugins._menu import safe_answer_callback, send_menu_photo
from utils import html_to_plain_text, is_maintenance_blocked, safe_mention, safe_text

log = logging.getLogger("miko")

_MAINTENANCE_ALERT_TEXT = html_to_plain_text(config.MAINTENANCE_TEXT)


async def build_dynamic_start_screen(
    user: User,
    bot_name: str,
) -> tuple[str, dict, InlineKeyboardMarkup]:
    """Build the full effective /start screen from MongoDB config + defaults.

    Returns ``(caption, photo_info, keyboard)`` where ``photo_info`` is:
      ``{"state": PHOTO_DEFAULT, "value": config.START_PIC}``
      ``{"state": PHOTO_CUSTOM,  "value": file_id_or_url}``
      ``{"state": PHOTO_REMOVED, "value": None}``

    Falls back gracefully: when no custom config exists the output is
    identical to the old hardcoded /start.
    """
    cfg = await get_start_config()

    # -- caption --
    mention = safe_mention(user)
    first_name = user.first_name or ""
    caption = render_message_template(
        cfg["message"],
        mention_html=mention,
        first_name=first_name,
        bot_name=bot_name,
    )

    # -- photo --
    state = cfg["photo_state"]
    if state == PHOTO_CUSTOM and cfg["photo_value"]:
        photo_info = {"state": PHOTO_CUSTOM, "value": cfg["photo_value"]}
    elif state == PHOTO_REMOVED:
        photo_info = {"state": PHOTO_REMOVED, "value": None}
    else:
        photo_info = {"state": PHOTO_DEFAULT, "value": config.START_PIC}

    # -- keyboard --
    effective_btns = await get_effective_buttons()
    is_staff_user = await is_staff(user.id)

    if effective_btns:
        rows = []
        for btn in effective_btns:
            if btn.get("url"):
                rows.append([InlineKeyboardButton(btn["label"], url=btn["url"])])
            else:
                rows.append([InlineKeyboardButton(btn["label"], callback_data=btn["callback_data"])])
        if is_staff_user:
            rows.append([InlineKeyboardButton("sᴇᴛᴛɪɴɢs", callback_data="settings:home")])
        keyboard = InlineKeyboardMarkup(rows)
    else:
        # Default: Buy + Help (reproduces original hardcoded behaviour exactly)
        rows = [
            [
                InlineKeyboardButton("ʙᴜʏ", callback_data="buy:home"),
                InlineKeyboardButton("ʜᴇʟᴘ", callback_data="open_help"),
            ]
        ]
        if is_staff_user:
            rows.append([InlineKeyboardButton("sᴇᴛᴛɪɴɢs", callback_data="settings:home")])
        keyboard = InlineKeyboardMarkup(rows)

    return caption, photo_info, keyboard


async def _send_start(message: Message, caption: str, photo_info: dict, keyboard: InlineKeyboardMarkup) -> None:
    """Send the /start screen using the effective photo configuration."""
    state = photo_info["state"]
    photo_val = photo_info["value"]

    if state == PHOTO_REMOVED or not photo_val:
        # Text-only mode
        try:
            await message.reply_text(caption, reply_markup=keyboard)
        except (RPCError, ValueError, TypeError, OSError) as exc:
            log.warning("Text /start failed (%s).", type(exc).__name__)
        return

    # Photo mode (PHOTO_DEFAULT or PHOTO_CUSTOM)
    try:
        await message.reply_photo(photo=photo_val, caption=caption, reply_markup=keyboard)
        return
    except (RPCError, ValueError, TypeError, OSError) as exc:
        log.warning("Photo /start failed (%s); trying text fallback.", type(exc).__name__)

    try:
        await message.reply_text(caption, reply_markup=keyboard)
    except (RPCError, ValueError, TypeError, OSError) as exc2:
        log.warning("Text fallback also failed on /start (%s).", type(exc2).__name__)


@Client.on_message(
    filters.command("start", prefixes=config.COMMAND_PREFIXES) & filters.private
)
async def start_command(client: Client, message: Message) -> None:
    user = message.from_user

    if is_maintenance_blocked(user.id) and not await is_staff(user.id):
        await message.reply_text(config.MAINTENANCE_TEXT)
        return

    try:
        await add_user(
            user_id=user.id,
            first_name=user.first_name or "",
            last_name=user.last_name,
            username=user.username,
            mention=safe_mention(user),
        )
    except RuntimeError as error:
        client.log.warning("Failed to save user %s: %s", user.id, error)

    caption, photo_info, keyboard = await build_dynamic_start_screen(user, client.bot_name)
    await _send_start(message, caption, photo_info, keyboard)
