"""Buy flow: product catalog -> plan selection -> UPI QR checkout.

Manual payment check (Req 13)
------------------------------
The ``pay_check_callback`` now actually invokes the payment provider, with the
same validation pipeline as the background monitor (amount, order-ID, reference
reuse), instead of just re-reading the local status.  Rate-limiting via an
atomic check lease prevents concurrent manual + background checks on the same
order.

QR caption (Req 24)
-------------------
The QR message caption now includes a plan duration line and the order expiry
time (UTC) so the buyer knows how long they have to pay.

Support button (Req 23)
-----------------------
The Support button in the QR message is an ``InlineKeyboardButton`` with a
direct ``url=`` argument (no extra callback) when a support URL is configured.
If no support URL is configured, no Support button is shown.

QR buffer lifecycle (Req 25)
-----------------------------
The ``BytesIO`` buffer returned by ``make_qr()`` is always closed in a
``try/finally`` block, regardless of whether ``send_photo`` succeeds or fails.
"""

import logging
from decimal import Decimal

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

import config
from database import catalog, orders, settings
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, safe_answer_callback
from services.premium_service import fulfill_paid_order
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
CHECK_RATE_LIMITED_ALERT_TEXT = "ᴘʟᴇᴀsᴇ ᴡᴀɪᴛ ᴀ ᴍᴏᴍᴇɴᴛ ʙᴇғᴏʀᴇ ᴄʜᴇᴄᴋɪɴɢ ᴀɢᴀɪɴ."
ORDER_FAILED_ALERT_TEXT = "ᴘᴀʏᴍᴇɴᴛ ᴡᴀs ɴᴏᴛ ᴄᴏᴍᴘʟᴇᴛᴇᴅ. ᴘʟᴇᴀsᴇ sᴛᴀʀᴛ ᴀ ɴᴇᴡ ᴏʀᴅᴇʀ."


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

    support_url = settings.build_support_url(current_settings)
    await _send_payment_qr(
        client,
        callback_query,
        order=order,
        upi_id=current_settings["upi_id"],
        payee_name=current_settings["payee_name"],
        support_url=support_url,
    )


def _build_qr_caption(order: dict) -> str:
    """Build the full QR payment caption including duration and expiry time."""
    if order.get("is_lifetime"):
        duration_line = "<b>ᴅᴜʀᴀᴛɪᴏɴ: ʟɪғᴇᴛɪᴍᴇ</b>"
    else:
        duration_line = f"<b>ᴅᴜʀᴀᴛɪᴏɴ: {order['duration_days']} ᴅᴀʏs</b>"

    expires_at = order.get("expires_at")
    if expires_at is not None:
        expiry_str = expires_at.strftime("%H:%M UTC, %d %b %Y")
        expiry_line = f"<b>ᴇxᴘɪʀᴇs: {expiry_str}</b>"
    else:
        expiry_line = ""

    parts = [
        "<b>ᴘᴀʏᴍᴇɴᴛ ᴏʀᴅᴇʀ</b>\n",
        f"<b>ᴏʀᴅᴇʀ ɪᴅ: {safe_text(order['order_id'])}</b>",
        f"<b>ᴘʀᴏᴅᴜᴄᴛ: {safe_text(order['product_name'])}</b>",
        f"<b>ᴘʟᴀɴ: {safe_text(order['plan_name'])}</b>",
        duration_line,
        f"<b>ᴀᴍᴏᴜɴᴛ: ₹{order['amount']}</b>",
    ]
    if expiry_line:
        parts.append(expiry_line)
    parts.append("\n<b>sᴄᴀɴ ᴛʜᴇ QR ᴄᴏᴅᴇ ᴡɪᴛʜ ᴀɴʏ UPI ᴀᴘᴘ ᴛᴏ ᴘᴀʏ. ᴛʜɪs ᴡɪʟʟ ʙᴇ ᴠᴇʀɪғɪᴇᴅ ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ.</b>")
    return "\n".join(parts)


def _build_qr_keyboard(order: dict, *, support_url: str | None) -> InlineKeyboardMarkup:
    """Build the QR message keyboard.

    The Support button uses a direct URL when configured (Req 23), so clicking
    it opens the URL immediately without an extra callback round-trip.
    """
    rows = [
        [InlineKeyboardButton("ᴄʜᴇᴄᴋ ᴘᴀʏᴍᴇɴᴛ", callback_data=f"pay:check:{order['lookup_code']}")],
    ]
    if support_url:
        rows.append([InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", url=support_url)])
    return InlineKeyboardMarkup(rows)


async def _send_payment_qr(
    client: Client,
    callback_query: CallbackQuery,
    *,
    order: dict,
    upi_id: str,
    payee_name: str,
    support_url: str | None,
) -> None:
    caption = _build_qr_caption(order)
    keyboard = _build_qr_keyboard(order, support_url=support_url)

    # Always close the QR buffer regardless of whether send_photo succeeds.
    qr_image = make_qr(amount=order["amount"], order_id=order["order_id"], upi_id=upi_id, payee_name=payee_name)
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
    finally:
        qr_image.close()


@Client.on_callback_query(filters.regex(r"^pay:check:([0-9a-f]{8})$"))
async def pay_check_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Manual payment check: actually queries the provider, not just local state.

    Guards:
    - Owner check (callback_query.from_user.id == order.user_id).
    - Rate-limit via atomic check lease (15-second minimum between checks).
    - Same amount / order-ID / reference-reuse validation as the background monitor.
    - Uses the shared PaymentApiClient from client.payment_api_client.
    """
    if callback_query.message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    lookup_code = callback_query.matches[0].group(1)
    order = await orders.get_order_by_lookup_code(lookup_code)

    if order is None or order["user_id"] != callback_query.from_user.id:
        await safe_answer_callback(callback_query, NOT_FOUND_ALERT_TEXT, show_alert=True)
        return

    status = order["status"]
    if status == "paid":
        await safe_answer_callback(callback_query, ORDER_ALREADY_PAID_ALERT_TEXT, show_alert=True)
        return
    if status in ("expired", "failed", "order_mismatch", "amount_mismatch"):
        await safe_answer_callback(callback_query, ORDER_EXPIRED_ALERT_TEXT, show_alert=True)
        return
    if status != "pending":
        await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)
        return

    # Load settings for api_key + support URL.
    current_settings = await settings.get_settings()
    api_key = current_settings.get("payment_api_key")
    if not api_key:
        await safe_answer_callback(callback_query, PAYMENTS_DISABLED_ALERT_TEXT, show_alert=True)
        return

    # Get the shared HTTP client from the bot.
    api_client = getattr(client, "payment_api_client", None)
    if api_client is None or not api_client.is_open:
        await safe_answer_callback(callback_query, PAYMENTS_DISABLED_ALERT_TEXT, show_alert=True)
        return

    # Rate-limit: atomic lease prevents concurrent background + manual checks.
    lease_acquired = await orders.try_acquire_check_lease(order["_id"])
    if not lease_acquired:
        await safe_answer_callback(callback_query, CHECK_RATE_LIMITED_ALERT_TEXT, show_alert=True)
        return

    await safe_answer_callback(callback_query)

    result = await api_client.check_status(order["order_id"], api_key=api_key)

    if result.outcome == "failed":
        await orders.mark_as_failed(order["_id"], provider_status=result.raw_status_text)
        await safe_answer_callback(callback_query, ORDER_FAILED_ALERT_TEXT, show_alert=True)
        return

    if result.outcome != "paid":
        await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)
        return

    # Provider says paid -- run the same validation pipeline as the monitor.

    # 1. Provider order ID cross-check.
    if (
        result.provider_order_id is not None
        and result.provider_order_id != order["order_id"]
    ):
        await orders.mark_as_order_mismatch(order["_id"])
        await safe_answer_callback(
            callback_query,
            "ᴘᴀʏᴍᴇɴᴛ ᴅɪsᴄʀᴇᴘᴀɴᴄʏ ᴅᴇᴛᴇᴄᴛᴇᴅ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.",
            show_alert=True,
        )
        return

    # 2. Amount cross-check.
    if result.provider_amount is not None:
        expected = Decimal(str(order["amount"])).normalize()
        if result.provider_amount.normalize() != expected:
            await orders.mark_as_amount_mismatch(order["_id"])
            await safe_answer_callback(
                callback_query,
                "ᴘᴀɪᴅ ᴀᴍᴏᴜɴᴛ ᴅᴏᴇs ɴᴏᴛ ᴍᴀᴛᴄʜ ᴏʀᴅᴇʀ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.",
                show_alert=True,
            )
            return

    # 3. Payment reference reuse.
    if await orders.is_payment_reference_used(result.payment_reference, exclude_order_id=order["_id"]):
        await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)
        return

    # All checks passed -- atomically claim the order.
    claimed = await orders.claim_as_paid(
        order["_id"],
        payment_reference=result.payment_reference,
        provider_status=result.raw_status_text,
    )
    if claimed is None:
        # Already claimed by the background monitor between our check and now.
        await safe_answer_callback(callback_query, ORDER_ALREADY_PAID_ALERT_TEXT, show_alert=True)
        return

    await fulfill_paid_order(client, claimed)


@Client.on_callback_query(filters.regex("^buy:support$"))
async def buy_support_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Fallback handler for old QR messages that still use callback_data buttons."""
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
