"""Staff manual premium management: /addpremium, /removepremium, /premiumlist.

Fast forms are supported too: ``/addpremium USER_ID 12 h`` / ``30 d`` / ``2 w`` / ``6 m`` / ``1 y``
(or compact forms like ``12h`` / ``30d`` / ``6m`` / ``lifetime``) opens the enabled product list and grants on the selected
product; ``/removepremium USER_ID`` opens the user's active products and
removes the selected membership.

Lets staff grant or revoke premium access by hand (e.g. off-platform
payments, goodwill grants, support corrections) without creating a fake
payment order. Reuses the exact same primitives the real payment flow
uses so behaviour never drifts from it:

- ``database.memberships.activate_or_extend`` (via ``add_manual_grant``)
  for the membership write -- lifetime-never-downgraded and
  extension-stacks-from-current-expiry protections apply for free.
- ``services.channel_service.deliver_product_channel_access`` for channel
  delivery -- unban-before-relink and same-cycle/new-cycle handling apply
  for free.
- ``services.channel_sweep.revoke_channel_access_record`` for channel
  removal -- the exact same ban/unban/revoke-link/decline-request/archive
  sequence the expiry sweep uses.

No document is ever written to the ``orders`` collection, and none of the
real payment verification/fulfillment/expiry sweep code paths are
modified.

Security model
---------------
- Every command and every callback independently re-checks ``is_staff()``
  against the database -- never trusts that a menu was only shown to
  staff, and never trusts a cached permission.
- Commands only respond in private chat (``filters.private``).
- Multi-step flows are bound to (staff user, pending session, exact menu
  message): every callback verifies the session's ``flow``/``step``, that
  the callback arrived on the same ``menu_chat_id``/``menu_message_id``
  the session was started against, and (for the final mutation) that the
  callback's action token matches the token stored server-side in the
  session. Callback data therefore only ever carries short, low-entropy
  tokens (6-hex product codes already used elsewhere in the bot, 8-hex
  action ids) -- never raw ObjectIds, user ids, or long payloads.
- The session is cleared *before* the mutation runs, so a stale, replayed,
  or double-clicked Confirm fails the session lookup on any later attempt.
  ``add_manual_grant``/``remove_manual_grant`` are additionally idempotent
  on the same action id at the database level, as defense in depth.
- All dynamic values placed into HTML messages go through ``safe_text``.
"""

import logging
import re
import secrets
from typing import Any, Optional

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from database import catalog as _catalog
from database import channel_access as _ca
from database import memberships as _memberships
from database import settings as _settings_db
from database import users as _users
from database.admins import is_owner, is_staff
from database.sessions import clear_session, get_session, start_session, update_session
from plugins._menu import safe_answer_callback
from plugins._settings_flow import delete_user_input, edit_session_menu
from services.channel_service import deliver_product_channel_access
from services.channel_sweep import revoke_channel_access_record
from utils import (
    format_ist,
    format_manual_duration_label,
    parse_manual_duration,
    parse_positive_user_id,
    safe_text,
)

log = logging.getLogger("miko")

_STAFF_ONLY_ALERT = "ᴛʜɪs ᴄᴏᴍᴍᴀɴᴅ ɪs ғᴏʀ sᴛᴀғғ ᴏɴʟʏ."
_EXPIRED_ALERT = "ᴛʜɪs ᴀᴄᴛɪᴏɴ ʜᴀs ᴇxᴘɪʀᴇᴅ ᴏʀ ᴡᴀs ᴀʟʀᴇᴀᴅʏ ᴘʀᴏᴄᴇssᴇᴅ."
_PAGE_SIZE = 4


def _duration_label_from_input(raw: str, duration_days, is_lifetime: bool) -> str:
    """Keep the exact unit the staff typed for user-facing messages."""
    if is_lifetime:
        return "Lifetime"
    cleaned = re.sub(r"\s+", "", (raw or "").strip().lower())
    match = re.match(r"^(\d+)([a-z]+)$", cleaned)
    if not match:
        return format_manual_duration_label(duration_days, is_lifetime)
    amount = int(match.group(1))
    unit = match.group(2)
    if unit in {"h", "hr", "hrs", "hour", "hours"}:
        name = "Hour" if amount == 1 else "Hours"
    elif unit in {"d", "day", "days"}:
        name = "Day" if amount == 1 else "Days"
    elif unit in {"w", "week", "weeks"}:
        name = "Week" if amount == 1 else "Weeks"
    elif unit in {"m", "mo", "mon", "month", "months"}:
        name = "Month" if amount == 1 else "Months"
    elif unit in {"y", "yr", "yrs", "year", "years"}:
        name = "Year" if amount == 1 else "Years"
    else:
        return format_manual_duration_label(duration_days, is_lifetime)
    return f"{amount} {name}"


def _cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="premium:flow:cancel")]])


async def _notify_user(client: Client, user_id: int, text: str) -> tuple[bool, Optional[str]]:
    """Best-effort notification. Never raises -- returns (delivered, error_label)."""
    try:
        await client.send_message(user_id, text)
        return True, None
    except Exception as error:  # noqa: BLE001 -- notification delivery must never propagate
        log.warning("premium_manual: notification to %s failed (%s).", user_id, type(error).__name__)
        return False, type(error).__name__


# ---------------------------------------------------------------------------
# /addpremium -- entry point
# ---------------------------------------------------------------------------

@Client.on_message(filters.private & filters.command(["addpremium"], prefixes=config.COMMAND_PREFIXES))
async def cmd_addpremium(client: Client, message: Message) -> None:
    user = message.from_user
    if user is None:
        return
    if not await is_staff(user.id):
        await message.reply_text(f"<b>{_STAFF_ONLY_ALERT}</b>")
        return

    # Fast staff syntax:
    #   /addpremium 6466077957 12 h
    #   /addpremium 6466077957 30 d
    #   /addpremium 6466077957 2 w
    #   /addpremium 6466077957 6 m
    #   /addpremium 6466077957 1 y
    #   /addpremium 6466077957 lifetime
    #
    # With the fast syntax the duration is already known, so the bot shows
    # every enabled Settings > Premium product immediately. Tapping a product
    # grants it in that same click and runs the normal channel-delivery helper.
    # The old no-argument guided flow is preserved unchanged.
    args = list(message.command or [])[1:]
    if args:
        if len(args) < 2:
            await message.reply_text(
                "<b>ᴜsᴀɢᴇ</b>\n\n"
                "<code>/addpremium USER_ID 12 h</code>\n"
                "<code>/addpremium USER_ID 30 d</code>\n"
                "<code>/addpremium USER_ID 2 w</code>\n"
                "<code>/addpremium USER_ID 6 m</code>\n"
                "<code>/addpremium USER_ID 1 y</code>\n"
                "<code>/addpremium USER_ID lifetime</code>"
            )
            return

        target_user_id = parse_positive_user_id(args[0])
        # Joining the remaining tokens deliberately supports both `30 d` and
        # `30d` without weakening the canonical duration parser.
        raw_duration = "".join(args[1:])
        parsed = parse_manual_duration(raw_duration)
        if target_user_id is None or parsed is None:
            await message.reply_text(
                "<b>ɪɴᴠᴀʟɪᴅ ᴜsᴇʀ ɪᴅ ᴏʀ ᴅᴜʀᴀᴛɪᴏɴ.</b>\n\n"
                "ᴜsᴇ <code>12 h</code>, <code>30 d</code>, <code>2 w</code>, "
                "<code>6 m</code>, <code>1 y</code>, ᴏʀ <code>lifetime</code>."
            )
            return

        duration_days, is_lifetime = parsed
        duration_label = _duration_label_from_input(raw_duration, duration_days, is_lifetime)
        products = await _catalog.list_enabled_products()
        if not products:
            await message.reply_text(
                "<b>ɴᴏ ᴇɴᴀʙʟᴇᴅ ᴘʀᴏᴅᴜᴄᴛs ᴀᴠᴀɪʟᴀʙʟᴇ.</b>\n\n"
                "ᴀᴅᴅ ᴀ ᴘʀᴏᴅᴜᴄᴛ ɪɴ sᴇᴛᴛɪɴɢs ғɪʀsᴛ."
            )
            return

        rows = [
            [InlineKeyboardButton(product["name"], callback_data=f"premium:add:pick:{product['code']}")]
            for product in products
        ]
        rows.append([InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="premium:flow:cancel")])

        sent = await message.reply_text(
            "<b>ᴀᴅᴅ ᴘʀᴇᴍɪᴜᴍ</b>\n\n"
            f"<b>ᴜsᴇʀ:</b> <code>{target_user_id}</code>\n"
            f"<b>ᴅᴜʀᴀᴛɪᴏɴ:</b> {safe_text(duration_label)}\n\n"
            "sᴇʟᴇᴄᴛ ᴛʜᴇ ᴘʀᴏᴅᴜᴄᴛ ᴛᴏ ɢʀᴀɴᴛ:",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        await start_session(
            user.id,
            flow="addpremium",
            step="awaiting_product",
            menu_chat_id=sent.chat.id,
            menu_message_id=sent.id,
            return_view="premium_manual_cancel",
            data={
                "target_user_id": target_user_id,
                "duration_days": duration_days,
                "is_lifetime": is_lifetime,
                "duration_label": duration_label,
                "fast_mode": True,
            },
        )
        return

    sent = await message.reply_text(
        "<b>ᴀᴅᴅ ᴘʀᴇᴍɪᴜᴍ</b>\n\n"
        "sᴇɴᴅ ᴛʜᴇ ᴛᴇʟᴇɢʀᴀᴍ ᴜsᴇʀ ɪᴅ ᴏғ ᴛʜᴇ ᴘᴇʀsᴏɴ ᴛᴏ ɢʀᴀɴᴛ ᴘʀᴇᴍɪᴜᴍ ᴛᴏ, ᴏʀ /cancel.",
        reply_markup=_cancel_keyboard(),
    )
    await start_session(
        user.id,
        flow="addpremium",
        step="awaiting_user_id",
        menu_chat_id=sent.chat.id,
        menu_message_id=sent.id,
        return_view="premium_manual_cancel",
        data={},
    )


async def handle_addpremium_text_input(client: Client, message: Message, session: dict[str, Any]) -> None:
    """Dispatched by ``plugins/settings_input.py``'s central FSM router for
    the ``addpremium`` flow. Branches on ``session["step"]``."""
    staff_id = message.from_user.id
    if not await is_staff(staff_id):
        await clear_session(staff_id)
        return

    step = session.get("step")

    if step == "awaiting_user_id":
        target_user_id = parse_positive_user_id(message.text or "")
        await delete_user_input(message)
        if target_user_id is None:
            await edit_session_menu(
                client,
                session,
                caption_or_text=(
                    "<b>ᴀᴅᴅ ᴘʀᴇᴍɪᴜᴍ</b>\n\n"
                    "ɪɴᴠᴀʟɪᴅ ɪᴅ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍᴇʀɪᴄ ᴜsᴇʀ ɪᴅ, ᴏʀ /cancel."
                ),
                keyboard=_cancel_keyboard(),
                fallback_user_id=staff_id,
            )
            return

        products = await _catalog.list_enabled_products()
        if not products:
            await edit_session_menu(
                client,
                session,
                caption_or_text="<b>ɴᴏ ᴇɴᴀʙʟᴇᴅ ᴘʀᴏᴅᴜᴄᴛs ᴀᴠᴀɪʟᴀʙʟᴇ.</b>\n\nᴀᴅᴅ ᴀ ᴘʀᴏᴅᴜᴄᴛ ɪɴ sᴇᴛᴛɪɴɢs ғɪʀsᴛ.",
                keyboard=_cancel_keyboard(),
                fallback_user_id=staff_id,
            )
            await clear_session(staff_id)
            return

        rows = [
            [InlineKeyboardButton(product["name"], callback_data=f"premium:add:pick:{product['code']}")]
            for product in products
        ]
        rows.append([InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="premium:flow:cancel")])

        await update_session(staff_id, step="awaiting_product", data={"target_user_id": target_user_id})
        await edit_session_menu(
            client,
            session,
            caption_or_text=f"<b>ᴀᴅᴅ ᴘʀᴇᴍɪᴜᴍ ғᴏʀ</b> <code>{target_user_id}</code>\n\nsᴇʟᴇᴄᴛ ᴀ ᴘʀᴏᴅᴜᴄᴛ:",
            keyboard=InlineKeyboardMarkup(rows),
            fallback_user_id=staff_id,
        )
        return

    if step == "awaiting_duration":
        raw_duration = message.text or ""
        parsed = parse_manual_duration(raw_duration)
        await delete_user_input(message)
        if parsed is None:
            await edit_session_menu(
                client,
                session,
                caption_or_text=(
                    "<b>ɪɴᴠᴀʟɪᴅ ᴅᴜʀᴀᴛɪᴏɴ.</b>\n\n"
                    "sᴇɴᴅ ᴇ.ɢ. <code>12h</code>, <code>30d</code>, <code>2w</code>, "
                    "<code>6m</code>, <code>1y</code>, ᴏʀ <code>lifetime</code>, ᴏʀ /cancel."
                ),
                keyboard=_cancel_keyboard(),
                fallback_user_id=staff_id,
            )
            return

        duration_days, is_lifetime = parsed
        duration_label = _duration_label_from_input(raw_duration, duration_days, is_lifetime)
        data = dict(session.get("data") or {})
        data["duration_days"] = duration_days
        data["is_lifetime"] = is_lifetime
        data["duration_label"] = duration_label
        action_id = secrets.token_hex(4)
        data["action_id"] = action_id

        await update_session(staff_id, step="confirm", data=data)

        duration_label = data.get("duration_label") or format_manual_duration_label(duration_days, is_lifetime)
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                "<b>ᴄᴏɴғɪʀᴍ ᴍᴀɴᴜᴀʟ ᴘʀᴇᴍɪᴜᴍ ɢʀᴀɴᴛ</b>\n\n"
                f"<b>User:</b> <code>{data.get('target_user_id')}</code>\n"
                f"<b>Product:</b> {safe_text(data.get('product_name', '?'))}\n"
                f"<b>Duration:</b> {safe_text(duration_label)}"
            ),
            keyboard=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("ᴄᴏɴғɪʀᴍ", callback_data=f"premium:add:confirm:{action_id}")],
                    [InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="premium:flow:cancel")],
                ]
            ),
            fallback_user_id=staff_id,
        )
        return

    # awaiting_product / confirm are driven entirely by inline buttons -- a
    # stray text message here must not touch the session, or a legitimate
    # pending Confirm/product-list would be silently invalidated by a typo.
    await delete_user_input(message)
    try:
        await client.send_message(staff_id, "<b>ᴘʟᴇᴀsᴇ ᴜsᴇ ᴛʜᴇ ʙᴜᴛᴛᴏɴs ᴀʙᴏᴠᴇ, ᴏʀ /cancel.</b>")
    except (RPCError, ValueError, TypeError, OSError):
        pass


@Client.on_callback_query(filters.regex(r"^premium:add:pick:([0-9a-f]{6})$"))
async def premium_add_pick_callback(client: Client, callback_query: CallbackQuery) -> None:
    staff_id = callback_query.from_user.id
    if not await is_staff(staff_id):
        await safe_answer_callback(callback_query, _STAFF_ONLY_ALERT, show_alert=True)
        return

    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, _EXPIRED_ALERT, show_alert=True)
        return

    session = await get_session(staff_id)
    if (
        session is None
        or session.get("flow") != "addpremium"
        or session.get("step") != "awaiting_product"
        or session.get("menu_chat_id") != message.chat.id
        or session.get("menu_message_id") != message.id
    ):
        await safe_answer_callback(callback_query, _EXPIRED_ALERT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _catalog.get_product_by_code(code)
    if product is None or not product.get("enabled") or product.get("deleted"):
        await safe_answer_callback(callback_query, "ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴀᴠᴀɪʟᴀʙʟᴇ.", show_alert=True)
        return

    data = dict(session.get("data") or {})
    data["product_id"] = product["_id"]
    data["product_code"] = product["code"]
    data["product_name"] = product["name"]

    # Fast `/addpremium USER_ID DURATION` mode: the duration came from the
    # command already, so selecting a product is the final grant action.
    # Clear the session before mutating for replay/double-click safety, then
    # reuse the exact same grant + channel-delivery implementation below.
    if data.get("fast_mode") and "duration_days" in data:
        action_id = secrets.token_hex(4)
        data["action_id"] = action_id
        await clear_session(staff_id)
        await safe_answer_callback(callback_query, "ᴘʀᴏᴄᴇssɪɴɢ…")
        await _execute_addpremium(client, message, staff_id, data)
        return

    await update_session(staff_id, step="awaiting_duration", data=data)
    await safe_answer_callback(callback_query)
    try:
        await message.edit_text(
            f"<b>ᴀᴅᴅ ᴘʀᴇᴍɪᴜᴍ — {safe_text(product['name'])}</b>\n\n"
            "sᴇɴᴅ ᴛʜᴇ ᴅᴜʀᴀᴛɪᴏɴ, ᴇ.ɢ. <code>12h</code>, <code>30d</code>, <code>2w</code>, "
            "<code>6m</code>, <code>1y</code>, ᴏʀ <code>lifetime</code>, ᴏʀ /cancel.",
            reply_markup=_cancel_keyboard(),
        )
    except RPCError:
        pass


@Client.on_callback_query(filters.regex(r"^premium:add:confirm:([0-9a-f]{8})$"))
async def premium_add_confirm_callback(client: Client, callback_query: CallbackQuery) -> None:
    staff_id = callback_query.from_user.id
    if not await is_staff(staff_id):
        await safe_answer_callback(callback_query, _STAFF_ONLY_ALERT, show_alert=True)
        return

    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, _EXPIRED_ALERT, show_alert=True)
        return

    token = callback_query.matches[0].group(1)
    session = await get_session(staff_id)
    if (
        session is None
        or session.get("flow") != "addpremium"
        or session.get("step") != "confirm"
        or (session.get("data") or {}).get("action_id") != token
        or session.get("menu_chat_id") != message.chat.id
        or session.get("menu_message_id") != message.id
    ):
        await safe_answer_callback(callback_query, _EXPIRED_ALERT, show_alert=True)
        return

    data = dict(session.get("data") or {})
    # Clear before mutating: a stale/replayed/double-clicked Confirm's second
    # attempt fails the session-lookup checks above. add_manual_grant()'s own
    # action_id-keyed idempotency is a second, DB-level line of defense.
    await clear_session(staff_id)

    await safe_answer_callback(callback_query, "ᴘʀᴏᴄᴇssɪɴɢ…")
    await _execute_addpremium(client, message, staff_id, data)


async def _execute_addpremium(client: Client, message: Message, staff_id: int, data: dict[str, Any]) -> None:
    target_user_id = data["target_user_id"]
    product_id = data["product_id"]
    duration_days = data.get("duration_days")
    is_lifetime = bool(data.get("is_lifetime"))
    action_id = data["action_id"]

    product = await _catalog.get_product_by_id(product_id)
    if product is None or not product.get("enabled") or product.get("deleted"):
        try:
            await message.edit_text("<b>ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴀᴠᴀɪʟᴀʙʟᴇ. ɴᴏ ᴄʜᴀɴɢᴇs ᴡᴇʀᴇ ᴍᴀᴅᴇ.</b>")
        except RPCError:
            pass
        return

    try:
        membership = await _memberships.add_manual_grant(
            user_id=target_user_id,
            product=product,
            duration_days=duration_days,
            is_lifetime=is_lifetime,
            action_id=action_id,
            added_by=staff_id,
        )
    except RuntimeError:
        log.exception("premium_manual: failed to add manual grant.")
        try:
            await message.edit_text("<b>ᴅᴀᴛᴀʙᴀsᴇ ᴇʀʀᴏʀ. ɴᴏ ᴄʜᴀɴɢᴇs ᴡᴇʀᴇ ᴍᴀᴅᴇ.</b>")
        except RPCError:
            pass
        return

    duration_label = data.get("duration_label") or format_manual_duration_label(duration_days, is_lifetime)
    expiry_label = "ʟɪғᴇᴛɪᴍᴇ" if membership.get("is_lifetime") else format_ist(membership.get("expires_at"))

    channel_status = "ɴᴏ ᴄʜᴀɴɴᴇʟ ᴄᴏɴғɪɢᴜʀᴇᴅ ғᴏʀ ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ."
    channel_specs = []
    main_channel = await _catalog.get_product_access_channel(product_id)
    backup_channel = await _catalog.get_product_backup_channel(product_id)
    if main_channel:
        channel_specs.append(("main", main_channel))
    if backup_channel and (not main_channel or backup_channel.get("channel_id") != main_channel.get("channel_id")):
        channel_specs.append(("backup", backup_channel))

    if channel_specs:
        try:
            settings_doc = await _settings_db.get_settings()
            delivered_count = 0
            for channel_role, channel_data in channel_specs:
                delivered = await deliver_product_channel_access(
                    client,
                    membership=membership,
                    product_name=product["name"],
                    plan_name=f"Manual ({duration_label})",
                    channel_data=channel_data,
                    settings_doc=settings_doc,
                    order_id=f"manual:{action_id}",
                    channel_role=channel_role,
                )
                delivered_count += int(bool(delivered))
            channel_status = (
                "ᴍᴀɪɴ + ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss ᴘʀᴏᴄᴇssᴇᴅ."
                if len(channel_specs) > 1
                else "ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ᴘʀᴏᴄᴇssᴇᴅ."
            )
            if delivered_count == 0:
                channel_status += " ᴅᴇʟɪᴠᴇʀʏ ɪs ǫᴜᴇᴜᴇᴅ/ᴀʟʀᴇᴀᴅʏ ᴀᴄᴛɪᴠᴇ."
        except Exception:  # noqa: BLE001
            log.exception("premium_manual: channel delivery failed for manual grant.")
            channel_status = "ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ᴅᴇʟɪᴠᴇʀʏ ғᴀɪʟᴇᴅ (ᴍᴇᴍʙᴇʀsʜɪᴘ ᴡᴀs sᴛɪʟʟ ɢʀᴀɴᴛᴇᴅ)."

    user_notified, user_error = await _notify_user(
        client,
        target_user_id,
        "<b>ᴘʀᴇᴍɪᴜᴍ ɢʀᴀɴᴛᴇᴅ</b>\n\n"
        f"<b>Product:</b> {safe_text(product['name'])}\n"
        f"<b>Duration:</b> {safe_text(duration_label)}\n"
        f"<b>Valid until:</b> {expiry_label}\n\n"
        "Your premium access has been activated by staff.",
    )

    owner_notified, owner_error = True, None
    if not is_owner(staff_id):
        owner_notified, owner_error = await _notify_user(
            client,
            config.OWNER_ID,
            "<b>ᴍᴀɴᴜᴀʟ ᴘʀᴇᴍɪᴜᴍ ᴀᴅᴅᴇᴅ</b>\n\n"
            f"<b>Staff:</b> <code>{staff_id}</code>\n"
            f"<b>Target user:</b> <code>{target_user_id}</code>\n"
            f"<b>Product:</b> {safe_text(product['name'])}\n"
            f"<b>Duration:</b> {safe_text(duration_label)}\n"
            f"<b>Valid until:</b> {expiry_label}",
        )

    lines = [
        "<b>ᴘʀᴇᴍɪᴜᴍ ᴀᴅᴅᴇᴅ</b>",
        "",
        f"<b>User:</b> <code>{target_user_id}</code>",
        f"<b>Product:</b> {safe_text(product['name'])}",
        f"<b>Duration:</b> {safe_text(duration_label)}",
        f"<b>Valid until:</b> {expiry_label}",
        f"<b>Channel:</b> {channel_status}",
    ]
    if not user_notified:
        lines.append(f"<b>⚠ ɴᴏᴛɪғɪᴄᴀᴛɪᴏɴ ᴛᴏ ᴜsᴇʀ ғᴀɪʟᴇᴅ:</b> {safe_text(user_error or 'unknown error')}")
    if not owner_notified:
        lines.append(f"<b>⚠ ᴏᴡɴᴇʀ ᴀᴜᴅɪᴛ ɴᴏᴛɪғɪᴄᴀᴛɪᴏɴ ғᴀɪʟᴇᴅ:</b> {safe_text(owner_error or 'unknown error')}")

    try:
        await message.edit_text("\n".join(lines))
    except RPCError:
        pass


# ---------------------------------------------------------------------------
# /removepremium -- entry point
# ---------------------------------------------------------------------------

@Client.on_message(filters.private & filters.command(["removepremium"], prefixes=config.COMMAND_PREFIXES))
async def cmd_removepremium(client: Client, message: Message) -> None:
    user = message.from_user
    if user is None:
        return
    if not await is_staff(user.id):
        await message.reply_text(f"<b>{_STAFF_ONLY_ALERT}</b>")
        return

    # Fast staff syntax: `/removepremium USER_ID`. It shows only that user's
    # currently-active products; tapping one immediately removes that product
    # and runs the normal channel-revoke path. The old guided flow remains.
    args = list(message.command or [])[1:]
    if args:
        if len(args) != 1:
            await message.reply_text("<b>ᴜsᴀɢᴇ:</b> <code>/removepremium USER_ID</code>")
            return
        target_user_id = parse_positive_user_id(args[0])
        if target_user_id is None:
            await message.reply_text("<b>ɪɴᴠᴀʟɪᴅ ᴜsᴇʀ ɪᴅ.</b>\n\n<code>/removepremium USER_ID</code>")
            return

        memberships = await _memberships.list_memberships(target_user_id)
        active = [m for m in memberships if _memberships.is_active(m)]
        if not active:
            await message.reply_text(
                f"<b>ᴜsᴇʀ</b> <code>{target_user_id}</code> <b>ʜᴀs ɴᴏ ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴍᴇᴍʙᴇʀsʜɪᴘs.</b>"
            )
            return

        rows: list[list[InlineKeyboardButton]] = []
        for membership in active:
            product = await _catalog.get_product_by_id(membership["product_id"])
            code = product["code"] if product else ""
            if not code:
                continue
            name = product["name"] if product else "?"
            expiry_label = "Lifetime" if membership.get("is_lifetime") else format_ist(membership.get("expires_at"))
            rows.append([
                InlineKeyboardButton(
                    f"{name} — {expiry_label}",
                    callback_data=f"premium:remove:pick:{code}",
                )
            ])

        if not rows:
            await message.reply_text(
                f"<b>ᴜsᴇʀ</b> <code>{target_user_id}</code> <b>ʜᴀs ɴᴏ ʀᴇᴍᴏᴠᴀʙʟᴇ ᴘʀᴇᴍɪᴜᴍ ᴍᴇᴍʙᴇʀsʜɪᴘs.</b>"
            )
            return

        rows.append([InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="premium:flow:cancel")])
        sent = await message.reply_text(
            f"<b>ʀᴇᴍᴏᴠᴇ ᴘʀᴇᴍɪᴜᴍ ғᴏʀ</b> <code>{target_user_id}</code>\n\n"
            "sᴇʟᴇᴄᴛ ᴛʜᴇ ᴘʀᴏᴅᴜᴄᴛ ᴛᴏ ʀᴇᴍᴏᴠᴇ:",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        await start_session(
            user.id,
            flow="removepremium",
            step="awaiting_product",
            menu_chat_id=sent.chat.id,
            menu_message_id=sent.id,
            return_view="premium_manual_cancel",
            data={"target_user_id": target_user_id, "fast_mode": True},
        )
        return

    sent = await message.reply_text(
        "<b>ʀᴇᴍᴏᴠᴇ ᴘʀᴇᴍɪᴜᴍ</b>\n\n"
        "sᴇɴᴅ ᴛʜᴇ ᴛᴇʟᴇɢʀᴀᴍ ᴜsᴇʀ ɪᴅ ᴏғ ᴛʜᴇ ᴘᴇʀsᴏɴ ᴛᴏ ʀᴇᴍᴏᴠᴇ ᴘʀᴇᴍɪᴜᴍ ғʀᴏᴍ, ᴏʀ /cancel.",
        reply_markup=_cancel_keyboard(),
    )
    await start_session(
        user.id,
        flow="removepremium",
        step="awaiting_user_id",
        menu_chat_id=sent.chat.id,
        menu_message_id=sent.id,
        return_view="premium_manual_cancel",
        data={},
    )


async def handle_removepremium_text_input(client: Client, message: Message, session: dict[str, Any]) -> None:
    staff_id = message.from_user.id
    if not await is_staff(staff_id):
        await clear_session(staff_id)
        return

    if session.get("step") != "awaiting_user_id":
        await delete_user_input(message)
        try:
            await client.send_message(staff_id, "<b>ᴘʟᴇᴀsᴇ ᴜsᴇ ᴛʜᴇ ʙᴜᴛᴛᴏɴs ᴀʙᴏᴠᴇ, ᴏʀ /cancel.</b>")
        except (RPCError, ValueError, TypeError, OSError):
            pass
        return

    target_user_id = parse_positive_user_id(message.text or "")
    await delete_user_input(message)
    if target_user_id is None:
        await edit_session_menu(
            client,
            session,
            caption_or_text=(
                "<b>ʀᴇᴍᴏᴠᴇ ᴘʀᴇᴍɪᴜᴍ</b>\n\n"
                "ɪɴᴠᴀʟɪᴅ ɪᴅ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍᴇʀɪᴄ ᴜsᴇʀ ɪᴅ, ᴏʀ /cancel."
            ),
            keyboard=_cancel_keyboard(),
            fallback_user_id=staff_id,
        )
        return

    memberships = await _memberships.list_memberships(target_user_id)
    active = [m for m in memberships if _memberships.is_active(m)]
    if not active:
        await edit_session_menu(
            client,
            session,
            caption_or_text=f"<b>ᴜsᴇʀ</b> <code>{target_user_id}</code> <b>ʜᴀs ɴᴏ ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴍᴇᴍʙᴇʀsʜɪᴘs.</b>",
            keyboard=_cancel_keyboard(),
            fallback_user_id=staff_id,
        )
        await clear_session(staff_id)
        return

    rows: list[list[InlineKeyboardButton]] = []
    for membership in active:
        product = await _catalog.get_product_by_id(membership["product_id"])
        code = product["code"] if product else ""
        if not code:
            continue
        name = product["name"] if product else "?"
        expiry_label = "Lifetime" if membership.get("is_lifetime") else format_ist(membership.get("expires_at"))
        rows.append([InlineKeyboardButton(f"{name} — {expiry_label}", callback_data=f"premium:remove:pick:{code}")])

    if not rows:
        await edit_session_menu(
            client,
            session,
            caption_or_text=f"<b>ᴜsᴇʀ</b> <code>{target_user_id}</code> <b>ʜᴀs ɴᴏ ʀᴇᴍᴏᴠᴀʙʟᴇ ᴘʀᴇᴍɪᴜᴍ ᴍᴇᴍʙᴇʀsʜɪᴘs.</b>",
            keyboard=_cancel_keyboard(),
            fallback_user_id=staff_id,
        )
        await clear_session(staff_id)
        return

    rows.append([InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="premium:flow:cancel")])
    await update_session(staff_id, step="awaiting_product", data={"target_user_id": target_user_id})
    await edit_session_menu(
        client,
        session,
        caption_or_text=f"<b>ʀᴇᴍᴏᴠᴇ ᴘʀᴇᴍɪᴜᴍ ғᴏʀ</b> <code>{target_user_id}</code>\n\nsᴇʟᴇᴄᴛ ᴀ ᴘʀᴏᴅᴜᴄᴛ:",
        keyboard=InlineKeyboardMarkup(rows),
        fallback_user_id=staff_id,
    )


@Client.on_callback_query(filters.regex(r"^premium:remove:pick:([0-9a-f]{6})$"))
async def premium_remove_pick_callback(client: Client, callback_query: CallbackQuery) -> None:
    staff_id = callback_query.from_user.id
    if not await is_staff(staff_id):
        await safe_answer_callback(callback_query, _STAFF_ONLY_ALERT, show_alert=True)
        return

    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, _EXPIRED_ALERT, show_alert=True)
        return

    session = await get_session(staff_id)
    if (
        session is None
        or session.get("flow") != "removepremium"
        or session.get("step") != "awaiting_product"
        or session.get("menu_chat_id") != message.chat.id
        or session.get("menu_message_id") != message.id
    ):
        await safe_answer_callback(callback_query, _EXPIRED_ALERT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    product = await _catalog.get_product_by_code(code)
    if product is None:
        await safe_answer_callback(callback_query, "ᴘʀᴏᴅᴜᴄᴛ ɴᴏᴛ ғᴏᴜɴᴅ.", show_alert=True)
        return

    data = dict(session.get("data") or {})
    target_user_id = data.get("target_user_id")
    membership = await _memberships.get_membership(target_user_id, product["_id"])
    if membership is None or not _memberships.is_active(membership):
        await safe_answer_callback(callback_query, "ᴛʜɪs ᴍᴇᴍʙᴇʀsʜɪᴘ ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴀᴄᴛɪᴠᴇ.", show_alert=True)
        return

    data["product_id"] = product["_id"]
    data["product_code"] = product["code"]
    data["product_name"] = product["name"]
    action_id = secrets.token_hex(4)
    data["action_id"] = action_id

    # Fast `/removepremium USER_ID` mode: selecting an active product is the
    # requested removal action. Reuse the same idempotent membership removal
    # and channel-revoke implementation used by the confirmed guided flow.
    if data.get("fast_mode"):
        await clear_session(staff_id)
        await safe_answer_callback(callback_query, "ᴘʀᴏᴄᴇssɪɴɢ…")
        await _execute_removepremium(client, message, staff_id, data)
        return

    await update_session(staff_id, step="confirm", data=data)

    expiry_label = "Lifetime" if membership.get("is_lifetime") else format_ist(membership.get("expires_at"))
    warning = ""
    if membership.get("is_lifetime"):
        warning = "\n\n<b>⚠ ᴛʜɪs ɪs ᴀ ʟɪғᴇᴛɪᴍᴇ ᴍᴇᴍʙᴇʀsʜɪᴘ. ʀᴇᴍᴏᴠɪɴɢ ɪᴛ ɪs ɪʀʀᴇᴠᴇʀsɪʙʟᴇ.</b>"

    await safe_answer_callback(callback_query)
    try:
        await message.edit_text(
            "<b>ᴄᴏɴғɪʀᴍ ᴘʀᴇᴍɪᴜᴍ ʀᴇᴍᴏᴠᴀʟ</b>\n\n"
            f"<b>User:</b> <code>{target_user_id}</code>\n"
            f"<b>Product:</b> {safe_text(product['name'])}\n"
            f"<b>Valid until:</b> {expiry_label}"
            f"{warning}",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("ᴄᴏɴғɪʀᴍ ʀᴇᴍᴏᴠᴀʟ", callback_data=f"premium:remove:confirm:{action_id}")],
                    [InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="premium:flow:cancel")],
                ]
            ),
        )
    except RPCError:
        pass


@Client.on_callback_query(filters.regex(r"^premium:remove:confirm:([0-9a-f]{8})$"))
async def premium_remove_confirm_callback(client: Client, callback_query: CallbackQuery) -> None:
    staff_id = callback_query.from_user.id
    if not await is_staff(staff_id):
        await safe_answer_callback(callback_query, _STAFF_ONLY_ALERT, show_alert=True)
        return

    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, _EXPIRED_ALERT, show_alert=True)
        return

    token = callback_query.matches[0].group(1)
    session = await get_session(staff_id)
    if (
        session is None
        or session.get("flow") != "removepremium"
        or session.get("step") != "confirm"
        or (session.get("data") or {}).get("action_id") != token
        or session.get("menu_chat_id") != message.chat.id
        or session.get("menu_message_id") != message.id
    ):
        await safe_answer_callback(callback_query, _EXPIRED_ALERT, show_alert=True)
        return

    data = dict(session.get("data") or {})
    await clear_session(staff_id)

    await safe_answer_callback(callback_query, "ᴘʀᴏᴄᴇssɪɴɢ…")
    await _execute_removepremium(client, message, staff_id, data)


async def _execute_removepremium(client: Client, message: Message, staff_id: int, data: dict[str, Any]) -> None:
    target_user_id = data["target_user_id"]
    product_id = data["product_id"]
    action_id = data["action_id"]
    product_name = data.get("product_name", "?")

    membership = await _memberships.remove_manual_grant(
        user_id=target_user_id,
        product_id=product_id,
        action_id=action_id,
        removed_by=staff_id,
    )
    if membership is None:
        # Already removed by an earlier (possibly replayed/double-clicked)
        # Confirm -- idempotent no-op, not an error.
        try:
            await message.edit_text(
                "<b>ɴᴏᴛʜɪɴɢ ᴛᴏ ʀᴇᴍᴏᴠᴇ</b> — ᴛʜɪs ᴍᴇᴍʙᴇʀsʜɪᴘ ᴡᴀs ᴀʟʀᴇᴀᴅʏ ɪɴᴀᴄᴛɪᴠᴇ ᴏʀ ᴀʟʀᴇᴀᴅʏ ʀᴇᴍᴏᴠᴇᴅ."
            )
        except RPCError:
            pass
        return

    channel_status = "ɴᴏ ᴄʜᴀɴɴᴇʟ ᴄᴏɴғɪɢᴜʀᴇᴅ ғᴏʀ ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ."
    channel_specs = []
    main_channel = await _catalog.get_product_access_channel(product_id)
    backup_channel = await _catalog.get_product_backup_channel(product_id)
    if main_channel:
        channel_specs.append(main_channel)
    if backup_channel and (not main_channel or backup_channel.get("channel_id") != main_channel.get("channel_id")):
        channel_specs.append(backup_channel)

    if channel_specs:
        try:
            revoked_count = 0
            already_count = 0
            for channel_data in channel_specs:
                record = await _ca.get_access_by_membership_and_channel(
                    membership["_id"], channel_data["channel_id"]
                )
                if record is not None and record.get("status") != "revoked":
                    await revoke_channel_access_record(client, record)
                    revoked_count += 1
                elif record is not None:
                    already_count += 1
            if revoked_count:
                channel_status = f"{revoked_count} ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ʀᴇᴄᴏʀᴅ(s) ʀᴇᴠᴏᴋᴇᴅ."
            elif already_count:
                channel_status = "ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ᴡᴀs ᴀʟʀᴇᴀᴅʏ ʀᴇᴠᴏᴋᴇᴅ."
        except Exception:  # noqa: BLE001
            log.exception("premium_manual: channel revoke failed for manual removal.")
            channel_status = "ᴄʜᴀɴɴᴇʟ ᴀᴄᴄᴇss ʀᴇᴍᴏᴠᴀʟ ғᴀɪʟᴇᴅ (ᴍᴇᴍʙᴇʀsʜɪᴘ ᴡᴀs sᴛɪʟʟ ʀᴇᴍᴏᴠᴇᴅ)."

    user_notified, user_error = await _notify_user(
        client,
        target_user_id,
        "<b>ᴘʀᴇᴍɪᴜᴍ ʀᴇᴍᴏᴠᴇᴅ</b>\n\n"
        f"<b>Product:</b> {safe_text(product_name)}\n\n"
        "Your premium access has been removed by staff.",
    )

    owner_notified, owner_error = True, None
    if not is_owner(staff_id):
        owner_notified, owner_error = await _notify_user(
            client,
            config.OWNER_ID,
            "<b>ᴍᴀɴᴜᴀʟ ᴘʀᴇᴍɪᴜᴍ ʀᴇᴍᴏᴠᴇᴅ</b>\n\n"
            f"<b>Staff:</b> <code>{staff_id}</code>\n"
            f"<b>Target user:</b> <code>{target_user_id}</code>\n"
            f"<b>Product:</b> {safe_text(product_name)}",
        )

    lines = [
        "<b>ᴘʀᴇᴍɪᴜᴍ ʀᴇᴍᴏᴠᴇᴅ</b>",
        "",
        f"<b>User:</b> <code>{target_user_id}</code>",
        f"<b>Product:</b> {safe_text(product_name)}",
        f"<b>Channel:</b> {channel_status}",
    ]
    if not user_notified:
        lines.append(f"<b>⚠ ɴᴏᴛɪғɪᴄᴀᴛɪᴏɴ ᴛᴏ ᴜsᴇʀ ғᴀɪʟᴇᴅ:</b> {safe_text(user_error or 'unknown error')}")
    if not owner_notified:
        lines.append(f"<b>⚠ ᴏᴡɴᴇʀ ᴀᴜᴅɪᴛ ɴᴏᴛɪғɪᴄᴀᴛɪᴏɴ ғᴀɪʟᴇᴅ:</b> {safe_text(owner_error or 'unknown error')}")

    try:
        await message.edit_text("\n".join(lines))
    except RPCError:
        pass


# ---------------------------------------------------------------------------
# Shared Cancel button
# ---------------------------------------------------------------------------

@Client.on_callback_query(filters.regex("^premium:flow:cancel$"))
async def premium_flow_cancel_callback(client: Client, callback_query: CallbackQuery) -> None:
    staff_id = callback_query.from_user.id
    if not await is_staff(staff_id):
        await safe_answer_callback(callback_query, _STAFF_ONLY_ALERT, show_alert=True)
        return

    await clear_session(staff_id)
    await safe_answer_callback(callback_query)

    message = callback_query.message
    if message is not None:
        try:
            await message.edit_text("<b>ᴄᴀɴᴄᴇʟʟᴇᴅ.</b>")
        except RPCError:
            pass


# ---------------------------------------------------------------------------
# /premiumlist (+ /listpremium alias) -- detailed active premium report
# ---------------------------------------------------------------------------

def _display_name(profile: Optional[dict[str, Any]]) -> str:
    if not profile:
        return "ɴᴏᴛ sᴀᴠᴇᴅ"
    parts = [str(profile.get("first_name") or "").strip(), str(profile.get("last_name") or "").strip()]
    name = " ".join(part for part in parts if part).strip()
    return name or "ɴᴏᴛ sᴀᴠᴇᴅ"


def _display_username(profile: Optional[dict[str, Any]]) -> str:
    username = str((profile or {}).get("username") or "").strip().lstrip("@")
    return f"@{username}" if username else "ɴᴏᴛ sᴇᴛ"


def _membership_source(record: dict[str, Any]) -> str:
    last_order = str(record.get("last_order_id") or record.get("source_order_id") or "")
    if last_order.startswith("manual:") or record.get("last_manual_added_at"):
        return "ᴍᴀɴᴜᴀʟ ɢʀᴀɴᴛ"
    if last_order:
        return "ᴜᴘɪ ᴘᴀʏᴍᴇɴᴛ"
    return "ᴜɴᴋɴᴏᴡɴ"


async def _build_list_page(page: int) -> tuple[str, InlineKeyboardMarkup]:
    total_memberships = await _memberships.count_active_memberships()
    total_users = await _memberships.get_active_membership_user_count()

    if total_memberships == 0:
        text = (
            "<b>ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴜsᴇʀs</b>\n\n"
            "<blockquote>ɴᴏ ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴍᴇᴍʙᴇʀsʜɪᴘs.</blockquote>"
        )
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄʟᴏsᴇ", callback_data="premium:list:close")]]
        )
        return text, keyboard

    total_pages = max((total_memberships + _PAGE_SIZE - 1) // _PAGE_SIZE, 1)
    page = min(max(page, 0), total_pages - 1)
    skip = page * _PAGE_SIZE
    records = await _memberships.list_active_memberships_paginated(skip=skip, limit=_PAGE_SIZE)

    lines = [
        "<b>ᴀᴄᴛɪᴠᴇ ᴘʀᴇᴍɪᴜᴍ ᴜsᴇʀs</b>",
        "",
        (
            f"<blockquote><b>ᴀᴄᴛɪᴠᴇ ᴜsᴇʀs:</b> {total_users}\n"
            f"<b>ᴀᴄᴛɪᴠᴇ ᴍᴇᴍʙᴇʀsʜɪᴘs:</b> {total_memberships}\n"
            f"<b>ᴘᴀɢᴇ:</b> {page + 1}/{total_pages}</blockquote>"
        ),
        "",
    ]

    for index, record in enumerate(records, start=skip + 1):
        user_id = int(record.get("user_id") or 0)
        profile = await _users.get_user(user_id) if user_id else None
        product = await _catalog.get_product_by_id(record["product_id"])

        name = _display_name(profile)
        username = _display_username(profile)
        product_name = (product or {}).get("name") or record.get("product_name") or "?"
        plan_name = record.get("plan_name") or "?"
        membership_type = "ʟɪғᴇᴛɪᴍᴇ" if record.get("is_lifetime") else "ᴛɪᴍᴇᴅ"
        started = format_ist(record.get("started_at") or record.get("created_at"))
        expiry = "ʟɪғᴇᴛɪᴍᴇ" if record.get("is_lifetime") else format_ist(record.get("expires_at"))
        source = _membership_source(record)
        updated = format_ist(record.get("updated_at"))

        details = "\n".join(
            [
                f"<b>ɴᴀᴍᴇ:</b> {safe_text(name)}",
                f"<b>ᴜsᴇʀɴᴀᴍᴇ:</b> {safe_text(username)}",
                f"<b>ᴜsᴇʀ ɪᴅ:</b> <code>{user_id}</code>",
                f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {safe_text(product_name)}",
                f"<b>ᴘʟᴀɴ:</b> {safe_text(plan_name)}",
                f"<b>ᴛʏᴘᴇ:</b> {membership_type}",
                f"<b>sᴛᴀʀᴛᴇᴅ:</b> {safe_text(started)}",
                f"<b>ᴇxᴘɪʀᴇs:</b> {safe_text(expiry)}",
                f"<b>sᴏᴜʀᴄᴇ:</b> {source}",
                f"<b>ʟᴀsᴛ ᴜᴘᴅᴀᴛᴇ:</b> {safe_text(updated)}",
            ]
        )
        lines.append(f"<b>#{index}</b>\n<blockquote>{details}</blockquote>")

    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("« ᴘʀᴇᴠ", callback_data=f"premium:list:page:{page - 1}"))
    nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="premium:list:noop"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("ɴᴇxᴛ »", callback_data=f"premium:list:page:{page + 1}"))

    keyboard = InlineKeyboardMarkup(
        [
            nav_row,
            [
                InlineKeyboardButton("ʀᴇғʀᴇsʜ", callback_data=f"premium:list:page:{page}"),
                InlineKeyboardButton("ᴄʟᴏsᴇ", callback_data="premium:list:close"),
            ],
        ]
    )
    return "\n".join(lines), keyboard


@Client.on_message(
    filters.private & filters.command(["premiumlist", "listpremium"], prefixes=config.COMMAND_PREFIXES)
)
async def cmd_premiumlist(client: Client, message: Message) -> None:
    user = message.from_user
    if user is None:
        return
    if not await is_staff(user.id):
        await message.reply_text(f"<b>{_STAFF_ONLY_ALERT}</b>")
        return

    text, keyboard = await _build_list_page(0)
    await message.reply_text(text, reply_markup=keyboard)


@Client.on_callback_query(filters.regex(r"^premium:list:page:(\d+)$"))
async def premium_list_page_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await is_staff(callback_query.from_user.id):
        await safe_answer_callback(callback_query, _STAFF_ONLY_ALERT, show_alert=True)
        return

    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, _EXPIRED_ALERT, show_alert=True)
        return

    page = int(callback_query.matches[0].group(1))
    text, keyboard = await _build_list_page(page)
    await safe_answer_callback(callback_query)
    try:
        await message.edit_text(text, reply_markup=keyboard)
    except RPCError:
        pass


@Client.on_callback_query(filters.regex("^premium:list:noop$"))
async def premium_list_noop_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await is_staff(callback_query.from_user.id):
        await safe_answer_callback(callback_query, _STAFF_ONLY_ALERT, show_alert=True)
        return
    await safe_answer_callback(callback_query)


@Client.on_callback_query(filters.regex("^premium:list:close$"))
async def premium_list_close_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await is_staff(callback_query.from_user.id):
        await safe_answer_callback(callback_query, _STAFF_ONLY_ALERT, show_alert=True)
        return

    await safe_answer_callback(callback_query)
    message = callback_query.message
    if message is not None:
        try:
            await message.delete()
        except RPCError:
            pass
