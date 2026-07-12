"""Help menu: /help command plus its callback navigation."""

import logging

from pyrogram import Client, filters
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from utils import html_to_plain_text, is_maintenance_blocked

log = logging.getLogger("miko")

HELP_CAPTION = """<b>ʜᴇʟᴘ ᴍᴇɴᴜ</b>

<b>ᴛʜɪs ɪs ᴛʜᴇ ʙᴀsᴇ ᴠᴇʀsɪᴏɴ ᴏғ ᴛʜᴇ ʙᴏᴛ.</b>

<b>ᴀᴅᴅɪᴛɪᴏɴᴀʟ ғᴇᴀᴛᴜʀᴇs ᴀɴᴅ ᴄᴏᴍᴍᴀɴᴅs ᴡɪʟʟ ʙᴇ ᴀᴅᴅᴇᴅ ʟᴀᴛᴇʀ.</b>

<b>ᴀᴠᴀɪʟᴀʙʟᴇ ᴄᴏᴍᴍᴀɴᴅs</b>

<b>/start — ᴏᴘᴇɴ ᴛʜᴇ sᴛᴀʀᴛ ᴍᴇɴᴜ</b>
<b>/help — ᴏᴘᴇɴ ᴛʜᴇ ʜᴇʟᴘ ᴍᴇɴᴜ</b>"""

# CallbackQuery.answer() does not render HTML, so maintenance alerts shown
# there must be plain text -- generated once from the single source of
# truth (config.MAINTENANCE_TEXT) instead of duplicated per file.
MAINTENANCE_ALERT_TEXT = html_to_plain_text(config.MAINTENANCE_TEXT)

# Shown when a callback's source message is gone (deleted / unavailable).
MENU_UNAVAILABLE_ALERT_TEXT = "ᴛʜɪs ᴍᴇɴᴜ ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴀᴠᴀɪʟᴀʙʟᴇ."


def get_help_caption() -> str:
    return HELP_CAPTION


def get_help_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="back_start")]]
    )


@Client.on_message(
    filters.command("help", prefixes=config.COMMAND_PREFIXES) & filters.private
)
async def help_command(client: Client, message: Message) -> None:
    if is_maintenance_blocked(message.from_user.id):
        await message.reply_text(config.MAINTENANCE_TEXT)
        return

    try:
        await message.reply_photo(
            photo=config.START_PIC,
            caption=get_help_caption(),
            reply_markup=get_help_keyboard(),
        )
    except (RPCError, ValueError, TypeError, OSError) as error:
        log.warning(
            "Photo response failed on /help; using text fallback (%s).",
            type(error).__name__,
        )
        try:
            await message.reply_text(
                get_help_caption(),
                reply_markup=get_help_keyboard(),
            )
        except (RPCError, ValueError, TypeError, OSError) as fallback_error:
            log.warning(
                "Text fallback also failed on /help (%s).",
                type(fallback_error).__name__,
            )


async def safe_answer_callback(
    callback_query: CallbackQuery,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    """Acknowledge a callback query, never letting the acknowledgment itself
    raise. This is what stops Telegram's client-side loading spinner, so it
    must succeed independently of whatever else the handler does.
    """
    try:
        await callback_query.answer(text=text, show_alert=show_alert)
    except RPCError as error:
        log.warning("Could not answer callback query (%s).", type(error).__name__)
    except (ValueError, TypeError, OSError) as error:
        log.warning("Could not answer callback query (%s).", type(error).__name__)


async def _edit_menu_message(
    message: Message,
    *,
    caption_or_text: str,
    keyboard: InlineKeyboardMarkup,
) -> None:
    """Edit a callback's source message in place.

    Uses caption editing for photo messages and text editing for the text
    fallback, never mixing the two. A no-op edit (``MessageNotModified``) is
    treated as harmless; any other edit failure (Telegram error or a local
    formatting/input error) is logged by exception class only -- never the
    full message, which could contain internal detail -- and never stops
    the bot or sends a duplicate message.
    """
    try:
        if message.photo:
            await message.edit_caption(caption=caption_or_text, reply_markup=keyboard)
        else:
            await message.edit_text(caption_or_text, reply_markup=keyboard)
    except MessageNotModified:
        pass
    except (RPCError, ValueError, TypeError, OSError, AttributeError) as error:
        log.warning("Could not edit menu message (%s).", type(error).__name__)


@Client.on_callback_query(filters.regex("^open_help$"))
async def open_help_callback(client: Client, callback_query: CallbackQuery) -> None:
    if is_maintenance_blocked(callback_query.from_user.id):
        await safe_answer_callback(callback_query, MAINTENANCE_ALERT_TEXT, show_alert=True)
        return

    message = callback_query.message

    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    # Answer first to stop the loading spinner immediately; the menu edit
    # that follows is best-effort and must not block or duplicate this.
    await safe_answer_callback(callback_query)
    await _edit_menu_message(
        message,
        caption_or_text=get_help_caption(),
        keyboard=get_help_keyboard(),
    )


@Client.on_callback_query(filters.regex("^back_start$"))
async def back_start_callback(client: Client, callback_query: CallbackQuery) -> None:
    # Imported lazily to avoid a circular import between start.py and help.py.
    from plugins.start import get_start_caption, get_start_keyboard

    if is_maintenance_blocked(callback_query.from_user.id):
        await safe_answer_callback(callback_query, MAINTENANCE_ALERT_TEXT, show_alert=True)
        return

    message = callback_query.message

    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    caption = get_start_caption(callback_query.from_user, client.bot_name)

    # Answer first to stop the loading spinner immediately; the menu edit
    # that follows is best-effort and must not block or duplicate this.
    await safe_answer_callback(callback_query)
    await _edit_menu_message(
        message,
        caption_or_text=caption,
        keyboard=get_start_keyboard(),
    )
