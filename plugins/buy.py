"""Buy flow: product catalog -> plan selection -> UPI QR checkout."""

import logging

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

import config
from database import catalog, orders, settings
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, safe_answer_callback
from services.qr_service import make_qr
from utils import html_to_plain_text, is_maintenance_blocked, safe_text

log = logging.getLogger("miko")

MAINTENANCE_ALERT_TEXT = html_to_plain_text(config.MAINTENANCE_TEXT)
NO_PRODUCTS_ALERT_TEXT = "ɴᴏ ᴘʀᴏᴅᴜᴄᴛs ᴀʀᴇ ᴀᴠᴀɪʟᴀʙʟᴇ ʀɪɢʜᴛ ɴᴏᴡ."
NO_PLANS_ALERT_TEXT = "ɴᴏ ᴘʟᴀɴs ᴀʀᴇ ᴀᴠᴀɪʟᴀʙʟᴇ ғᴏʀ ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ʀɪɢʜᴛ ɴᴏᴡ."
PAYMENTS_DISABLED_ALERT_TEXT = "ᴘᴀʏᴍᴇɴᴛs ᴀʀᴇ ᴄᴜʀʀᴇɴᴛʟʏ ᴜɴᴀᴠᴀɪʟᴀʙʟᴇ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ ʟᴀᴛᴇʀ."
NOT_FOUND_ALERT_TEXT = "ᴛʜɪs ɪᴛᴇᴍ ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴀᴠᴀɪʟᴀʙʟᴇ."
ORDER_STILL_PENDING_ALERT_TEXT = "ᴘᴀʏᴍᴇɴᴛ ɴᴏᴛ ᴅᴇᴛᴇᴄᴛᴇᴅ ʏᴇᴛ. ᴘʟᴇᴀsᴇ ᴡᴀɪᴛ ᴀ ᴍᴏᴍᴇɴᴛ ᴀɴᴅ ᴛʀʏ ᴀɢᴀɪɴ."
ORDER_ALREADY_PAID_ALERT_TEXT = "ᴛʜɪs ᴏʀᴅᴇʀ ɪs ᴀʟʀᴇᴀᴅʏ ᴘᴀɪᴅ."
ORDER_EXPIRED_ALERT_TEXT = "ᴛʜɪs ᴏʀᴅᴇʀ ʜᴀs ᴇxᴘɪʀᴇᴅ. ᴘʟᴇᴀsᴇ sᴛᴀʀᴛ ᴀ ɴᴇᴡ ᴏʀᴅᴇʀ."


def _plan_label(plan: dict) -> str:
    if plan["is_lifetime"]:
        duration = "ʟɪғᴇᴛɪᴍᴇ"
    else:
        duration = f"{plan['duration_days']}ᴅ"
    return f"{plan['name']} · {duration} · ₹{plan['price']}"


async def _guarded(callback_query: CallbackQuery) -> bool:
    """Shared maintenance-mode + missing-message guard for every buy: callback."""
    if is_maintenance_blocked(callback_query.from_user.id):
        await safe_answer_callback(callback_query, MAINTENANCE_ALERT_TEXT, show_alert=True)
        return False
    if callback_query.message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return False
    return True


@Client.on_callback_query(filters.regex("^buy:home$"))
async def buy_home_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await _guarded(callback_query):
        return

    products = await catalog.list_enabled_products()
    if not products:
        await safe_answer_callback(callback_query, NO_PRODUCTS_ALERT_TEXT, show_alert=True)
        return

    rows = [
        [InlineKeyboardButton(product["button_text"], callback_data=f"buy:product:{product['code']}")]
        for product in products
    ]
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="back_start")])

    await safe_answer_callback(callback_query)
    await edit_menu_message(
        callback_query.message,
        caption_or_text="<b>ᴄʜᴏᴏsᴇ ᴀ ᴘʀᴏᴅᴜᴄᴛ</b>",
        keyboard=InlineKeyboardMarkup(rows),
    )


@Client.on_callback_query(filters.regex(r"^buy:product:([0-9a-f]{6})$"))
async def buy_product_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await _guarded(callback_query):
        return

    code = callback_query.matches[0].group(1)
    product = await catalog.get_product_by_code(code)
    if product is None or not product.get("enabled") or product.get("deleted"):
        await safe_answer_callback(callback_query, NOT_FOUND_ALERT_TEXT, show_alert=True)
        return

    plans = await catalog.list_enabled_plans(product["_id"])
    if not plans:
        await safe_answer_callback(callback_query, NO_PLANS_ALERT_TEXT, show_alert=True)
        return

    rows = [
        [InlineKeyboardButton(_plan_label(plan), callback_data=f"buy:plan:{plan['code']}")]
        for plan in plans
    ]
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="buy:home")])

    await safe_answer_callback(callback_query)
    await edit_menu_message(
        callback_query.message,
        caption_or_text=f"<b>{safe_text(product['name'])}</b>\n\n<b>ᴄʜᴏᴏsᴇ ᴀ ᴘʟᴀɴ</b>",
        keyboard=InlineKeyboardMarkup(rows),
    )


@Client.on_callback_query(filters.regex(r"^buy:plan:([0-9a-f]{6})$"))
async def buy_plan_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await _guarded(callback_query):
        return

    current_settings = await settings.get_settings()
    if not current_settings.get("payments_enabled") or not settings.is_payment_configured(current_settings):
        await safe_answer_callback(callback_query, PAYMENTS_DISABLED_ALERT_TEXT, show_alert=True)
        return

    code = callback_query.matches[0].group(1)
    plan = await catalog.get_plan_by_code(code)
    if plan is None or not plan.get("enabled") or plan.get("deleted"):
        await safe_answer_callback(callback_query, NOT_FOUND_ALERT_TEXT, show_alert=True)
        return

    product = await catalog.get_product_by_id(plan["product_id"])
    if product is None or not product.get("enabled") or product.get("deleted"):
        await safe_answer_callback(callback_query, NOT_FOUND_ALERT_TEXT, show_alert=True)
        return

    await safe_answer_callback(callback_query)

    user_id = callback_query.from_user.id
    order = await orders.get_active_pending_order(user_id, product["_id"], plan["_id"])
    if order is None:
        order = await orders.create_order(user_id=user_id, product=product, plan=plan)

    await _send_payment_qr(client, callback_query, order=order, upi_id=current_settings["upi_id"], payee_name=current_settings["payee_name"])


async def _send_payment_qr(client: Client, callback_query: CallbackQuery, *, order: dict, upi_id: str, payee_name: str) -> None:
    qr_image = make_qr(amount=order["amount"], order_id=order["order_id"], upi_id=upi_id, payee_name=payee_name)

    caption = (
        "<b>ᴘᴀʏᴍᴇɴᴛ ᴏʀᴅᴇʀ</b>\n\n"
        f"<b>ᴏʀᴅᴇʀ ɪᴅ: {safe_text(order['order_id'])}</b>\n"
        f"<b>ᴘʀᴏᴅᴜᴄᴛ: {safe_text(order['product_name'])}</b>\n"
        f"<b>ᴘʟᴀɴ: {safe_text(order['plan_name'])}</b>\n"
        f"<b>ᴀᴍᴏᴜɴᴛ: ₹{order['amount']}</b>\n\n"
        "<b>sᴄᴀɴ ᴛʜᴇ QR ᴄᴏᴅᴇ ᴡɪᴛʜ ᴀɴʏ UPI ᴀᴘᴘ ᴛᴏ ᴘᴀʏ. ᴛʜɪs ᴡɪʟʟ ʙᴇ ᴠᴇʀɪғɪᴇᴅ ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ.</b>"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("ᴄʜᴇᴄᴋ ᴘᴀʏᴍᴇɴᴛ", callback_data=f"pay:check:{order['lookup_code']}")],
            [InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", callback_data="buy:support")],
        ]
    )

    try:
        sent = await client.send_photo(
            callback_query.from_user.id,
            photo=qr_image,
            caption=caption,
            reply_markup=keyboard,
        )
        await orders.set_qr_message(order["_id"], chat_id=sent.chat.id, message_id=sent.id)
    except (RPCError, ValueError, TypeError, OSError) as error:
        log.warning("Could not send payment QR to user %s (%s).", callback_query.from_user.id, type(error).__name__)
        await safe_answer_callback(
            callback_query,
            "ᴄᴏᴜʟᴅ ɴᴏᴛ sᴇɴᴅ ᴛʜᴇ ᴘᴀʏᴍᴇɴᴛ QR. ᴘʟᴇᴀsᴇ sᴛᴀʀᴛ ᴀ ᴘʀɪᴠᴀᴛᴇ ᴄʜᴀᴛ ᴡɪᴛʜ ᴛʜᴇ ʙᴏᴛ ᴀɴᴅ ᴛʀʏ ᴀɢᴀɪɴ.",
            show_alert=True,
        )


@Client.on_callback_query(filters.regex(r"^pay:check:([0-9a-f]{8})$"))
async def pay_check_callback(client: Client, callback_query: CallbackQuery) -> None:
    if callback_query.message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    lookup_code = callback_query.matches[0].group(1)
    order = await orders.get_order_by_lookup_code(lookup_code)
    if order is None or order["user_id"] != callback_query.from_user.id:
        await safe_answer_callback(callback_query, NOT_FOUND_ALERT_TEXT, show_alert=True)
        return

    if order["status"] == "paid":
        await safe_answer_callback(callback_query, ORDER_ALREADY_PAID_ALERT_TEXT, show_alert=True)
        return
    if order["status"] in ("expired", "failed"):
        await safe_answer_callback(callback_query, ORDER_EXPIRED_ALERT_TEXT, show_alert=True)
        return

    # The background payment monitor is the sole source of truth for status
    # transitions -- this button never checks the provider itself, it only
    # reports whatever the monitor has already recorded, avoiding duplicate
    # concurrent status checks against the same order.
    await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)


@Client.on_callback_query(filters.regex("^buy:support$"))
async def buy_support_callback(client: Client, callback_query: CallbackQuery) -> None:
    current_settings = await settings.get_settings()
    support_url = settings.build_support_url(current_settings)
    if support_url is None:
        await safe_answer_callback(
            callback_query, "sᴜᴘᴘᴏʀᴛ ɪs ɴᴏᴛ ᴄᴏɴғɪɢᴜʀᴇᴅ ʏᴇᴛ.", show_alert=True
        )
        return

    try:
        await callback_query.answer(url=support_url)
    except RPCError as error:
        log.warning("Could not open support link (%s).", type(error).__name__)
        await safe_answer_callback(callback_query)
