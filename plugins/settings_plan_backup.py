"""Settings > Premium > Plan backup-channel entitlement.

Backup access is configured per plan, not per product.  This allows a product
to sell (for example) a cheaper main-only plan and a higher-priced plan that
includes both the main channel and a backup channel.
"""

from __future__ import annotations

import asyncio
import logging

from bson import ObjectId
from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database import catalog
from database.sessions import clear_session, start_session
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, require_staff_callback, safe_answer_callback
from plugins._settings_flow import delete_user_input, edit_session_menu
from services.channel_service import ChannelValidationError, validate_channel
from utils import safe_text

log = logging.getLogger("miko")


def _backup_is_on(plan: dict) -> bool:
    return bool(plan.get("backup_enabled") and (plan.get("backup_channel") or {}).get("channel_id"))


async def build_plan_backup_screen(plan: dict) -> tuple[str, InlineKeyboardMarkup]:
    product = await catalog.get_product_by_id(plan["product_id"])
    backup = plan.get("backup_channel") or {}
    enabled = _backup_is_on(plan)

    product_name = safe_text((product or {}).get("name") or "ᴜɴᴋɴᴏᴡɴ")
    plan_name = safe_text(plan.get("name") or "ᴜɴᴋɴᴏᴡɴ")
    channel_title = safe_text(backup.get("channel_title") or "ɴᴏᴛ sᴇᴛ")
    channel_id = backup.get("channel_id")

    text = (
        "<b>ᴘʟᴀɴ ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss</b>\n\n"
        f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {product_name}\n"
        f"<b>ᴘʟᴀɴ:</b> {plan_name}\n"
        f"<b>sᴛᴀᴛᴜs:</b> {'ᴏɴ' if enabled else 'ᴏғғ'}\n"
        f"<b>ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ:</b> {channel_title}"
    )
    if channel_id:
        text += f"\n<b>ᴄʜᴀɴɴᴇʟ ɪᴅ:</b> <code>{channel_id}</code>"

    text += (
        "\n\n<blockquote>ᴏɴʟʏ ʙᴜʏᴇʀs ᴏғ ᴛʜɪs ᴘʟᴀɴ ɢᴇᴛ ᴛʜɪs ʙᴀᴄᴋᴜᴘ. "
        "ᴏᴛʜᴇʀ ᴘʟᴀɴs ɪɴ ᴛʜᴇ sᴀᴍᴇ ᴘʀᴏᴅᴜᴄᴛ ᴀʀᴇ ɴᴏᴛ ᴀғғᴇᴄᴛᴇᴅ.</blockquote>"
    )

    rows = [
        [
            InlineKeyboardButton(
                "sᴇᴛ / ʀᴇᴘʟᴀᴄᴇ ʙᴀᴄᴋᴜᴘ" if enabled else "ᴀᴅᴅ ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ",
                callback_data=f"settings:planbackup:set:{plan['code']}",
            )
        ]
    ]
    if enabled:
        rows.append(
            [InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ ʙᴀᴄᴋᴜᴘ", callback_data=f"settings:planbackup:remove:{plan['code']}")]
        )
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:plan:{plan['code']}")])
    return text, InlineKeyboardMarkup(rows)


async def _load_plan(callback_query: CallbackQuery, code: str) -> dict | None:
    plan = await catalog.get_plan_by_code(code)
    if plan is None or plan.get("deleted"):
        await safe_answer_callback(callback_query, "ᴛʜɪs ᴘʟᴀɴ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.", show_alert=True)
        return None
    return plan


@Client.on_callback_query(filters.regex(r"^settings:planbackup:([0-9a-f]{6})$"))
async def plan_backup_view_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    if callback_query.message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    plan = await _load_plan(callback_query, callback_query.matches[0].group(1))
    if plan is None:
        return
    await safe_answer_callback(callback_query)
    text, keyboard = await build_plan_backup_screen(plan)
    await edit_menu_message(callback_query.message, caption_or_text=text, keyboard=keyboard)


@Client.on_callback_query(filters.regex(r"^settings:planbackup:set:([0-9a-f]{6})$"))
async def plan_backup_set_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    plan = await _load_plan(callback_query, callback_query.matches[0].group(1))
    if plan is None:
        return

    await start_session(
        callback_query.from_user.id,
        flow="set_plan_backup_channel_id",
        step="awaiting_channel_id",
        data={"plan_id": str(plan["_id"])},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"plan:{plan['code']}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            "<b>sᴇᴛ ᴘʟᴀɴ ʙᴀᴄᴋᴜᴘ</b>\n\n"
            f"<b>ᴘʟᴀɴ:</b> {safe_text(plan['name'])}\n\n"
            "<b>sᴇɴᴅ ᴛʜᴇ ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ ɪᴅ.</b>\n"
            "<blockquote>ᴇxᴀᴍᴘʟᴇ: <code>-1001234567890</code>\n"
            "ᴛʜᴇ ʙᴏᴛ ᴍᴜsᴛ ʙᴇ ᴀɴ ᴀᴅᴍɪɴ ᴡɪᴛʜ ɪɴᴠɪᴛᴇ + ʀᴇsᴛʀɪᴄᴛ ᴘᴇʀᴍɪssɪᴏɴs.</blockquote>"
        ),
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


@Client.on_callback_query(filters.regex(r"^settings:planbackup:remove:([0-9a-f]{6})$"))
async def plan_backup_remove_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    if callback_query.message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return
    plan = await _load_plan(callback_query, callback_query.matches[0].group(1))
    if plan is None:
        return

    await catalog.remove_plan_backup_channel(plan["_id"], updated_by=callback_query.from_user.id)
    refreshed = await catalog.get_plan_by_id(plan["_id"])
    await safe_answer_callback(callback_query, "ʙᴀᴄᴋᴜᴘ ʀᴇᴍᴏᴠᴇᴅ.", show_alert=True)
    if refreshed is not None:
        text, keyboard = await build_plan_backup_screen(refreshed)
        await edit_menu_message(callback_query.message, caption_or_text=text, keyboard=keyboard)


async def handle_set_plan_backup_channel_id_input(client: Client, message: Message, session: dict) -> None:
    """Validate and save one plan's backup channel."""
    raw = (message.text or "").strip()
    await delete_user_input(message)

    try:
        plan_id = ObjectId(session["data"]["plan_id"])
    except (KeyError, TypeError, ValueError):
        await clear_session(message.from_user.id)
        return

    plan = await catalog.get_plan_by_id(plan_id)
    if plan is None or plan.get("deleted"):
        await clear_session(message.from_user.id)
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴛʜɪs ᴘʟᴀɴ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:premium:products")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    try:
        channel_data = await validate_channel(client, raw)
    except ChannelValidationError as exc:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                "<b>sᴇᴛ ᴘʟᴀɴ ʙᴀᴄᴋᴜᴘ</b>\n\n"
                f"<b>{safe_text(str(exc))}</b>\n\n"
                "<b>sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ᴄʜᴀɴɴᴇʟ ɪᴅ, ᴏʀ /cancel.</b>"
            ),
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    product = await catalog.get_product_by_id(plan["product_id"])
    main_channel = (product or {}).get("access_channel") or {}
    if main_channel.get("channel_id") and int(main_channel["channel_id"]) == int(channel_data["channel_id"]):
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                "<b>ᴛʜɪs ɪs ᴀʟʀᴇᴀᴅʏ ᴛʜᴇ ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ.</b>\n\n"
                "<b>sᴇɴᴅ ᴀ ᴅɪғғᴇʀᴇɴᴛ ᴄʜᴀɴɴᴇʟ ɪᴅ ғᴏʀ ʙᴀᴄᴋᴜᴘ.</b>"
            ),
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    await catalog.set_plan_backup_channel(
        plan["_id"], channel_data, updated_by=message.from_user.id
    )
    await clear_session(message.from_user.id)
    refreshed = await catalog.get_plan_by_id(plan["_id"])

    if refreshed is None:
        return

    text, keyboard = await build_plan_backup_screen(refreshed)
    await edit_session_menu(
        client,
        session,
        caption_or_text=text + "\n\n<b>ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ sᴀᴠᴇᴅ.</b>",
        keyboard=keyboard,
        fallback_user_id=message.from_user.id,
    )

    # Best-effort propagation for active buyers whose current membership is
    # this exact plan.  A periodic reconciliation also retries after restarts.
    async def _sync() -> None:
        try:
            from services.channel_migration import sync_plan_backup_channel_access
            fresh_plan = await catalog.get_plan_by_id(plan["_id"])
            fresh_product = await catalog.get_product_by_id(plan["product_id"])
            if fresh_plan is not None and fresh_product is not None:
                await sync_plan_backup_channel_access(
                    client, product=fresh_product, plan=fresh_plan
                )
        except Exception:  # noqa: BLE001
            log.exception("Plan backup sync failed; periodic reconciliation will retry.")

    asyncio.create_task(_sync())
