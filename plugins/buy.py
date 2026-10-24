"""Buy flow: product catalog -> plan selection -> UPI QR checkout.

Manual payment check
---------------------
The ``pay_check_callback`` invokes the payment provider using the same
validation pipeline as the background monitor (amount + order-ID, with
transaction-reference reuse protection whenever the gateway provides one).  Rate-limiting via an atomic check lease prevents concurrent manual
+ background checks on the same order.

txn_failure policy
-------------------
A single ``failed`` provider response does NOT permanently fail the order.
The failure streak is incremented and the order stays pending.  Only at
expiry does a non-zero failure streak move the order to ``review``.
The manual check follows the same policy: a failed provider response yields
an "not detected yet" message to the buyer and reschedules the next check.

Review orders
-------------
Manual Check Payment works for both ``pending`` and ``review`` orders so
that buyers can trigger a fresh provider check on orders that are under
staff review.

QR caption
-----------
Includes plan duration and order expiry time so the buyer knows how long
they have to pay.

Support button
--------------
Uses a direct ``url=`` InlineKeyboardButton when a support URL is configured.

QR buffer lifecycle
--------------------
The ``BytesIO`` buffer is always closed in a ``try/finally`` block.

/recheckorder command
----------------------
Owner-only command to manually requeue a failed order (status=failed,
provider_status=txn_failure) for a fresh provider check by moving it to
review status.  Never marks an order as paid; all payment confirmation
goes through the provider.

The age check (``_is_recheck_order_age_within_limit``) is fail-closed: a
missing, malformed, non-datetime, unsafely-naive, future, or too-old
``created_at`` is always rejected. It never skips the check and never
raises on datetime arithmetic.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from pyrogram import Client, filters
from pyrogram.errors import MessageNotModified, RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from database import catalog, orders, settings
from database.admins import is_owner
from plugins._menu import (
    MENU_UNAVAILABLE_ALERT_TEXT,
    edit_menu_message,
    safe_answer_callback,
    send_menu_photo,
)
from services.payment_verification import evaluate_payment_evidence
from services.product_view import build_product_caption, plan_button_label, product_poster
from services.premium_service import FulfillmentResult, fulfill_paid_order
from services.qr_service import make_qr
from utils import format_ist, html_to_plain_text, is_maintenance_blocked, mask_order_id, safe_text

log = logging.getLogger("miko")

# Buyer explicitly pressed Verify: perform the first VC Gateway lookup now.
# A just-completed UPI transfer can still take a few seconds to be indexed, so
# non-paid responses stay recoverable and are retried quickly in background.
_VC_RETRY_SECONDS = 15

MAINTENANCE_ALERT_TEXT = html_to_plain_text(config.MAINTENANCE_TEXT)
NO_PRODUCTS_ALERT_TEXT = "ɴᴏ ᴘʀᴏᴅᴜᴄᴛs ᴀʀᴇ ᴀᴠᴀɪʟᴀʙʟᴇ ʀɪɢʜᴛ ɴᴏᴡ."
NO_PLANS_ALERT_TEXT = "ɴᴏ ᴘʟᴀɴs ᴀʀᴇ ᴀᴠᴀɪʟᴀʙʟᴇ ғᴏʀ ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ʀɪɢʜᴛ ɴᴏᴡ."
PAYMENTS_DISABLED_ALERT_TEXT = "ᴘᴀʏᴍᴇɴᴛs ᴀʀᴇ ᴄᴜʀʀᴇɴᴛʟʏ ᴜɴᴀᴠᴀɪʟᴀʙʟᴇ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ ʟᴀᴛᴇʀ."
NOT_FOUND_ALERT_TEXT = "ᴛʜɪs ɪᴛᴇᴍ ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴀᴠᴀɪʟᴀʙʟᴇ."
ORDER_STILL_PENDING_ALERT_TEXT = "ɢᴀᴛᴇᴡᴀʏ ʜᴀs ɴᴏᴛ ᴄᴏɴғɪʀᴍᴇᴅ ɪᴛ ʏᴇᴛ. ɪғ ʏᴏᴜ ᴀʟʀᴇᴀᴅʏ ᴘᴀɪᴅ, ᴅᴏ ɴᴏᴛ ᴘᴀʏ ᴀɢᴀɪɴ. ᴀᴜᴛᴏ-ᴄʜᴇᴄᴋ ɪs ᴄᴏɴᴛɪɴᴜɪɴɢ."
ORDER_CHECK_QUEUED_ALERT_TEXT = "ᴀ ʀᴇᴄʜᴇᴄᴋ ɪs ᴀʟʀᴇᴀᴅʏ sᴄʜᴇᴅᴜʟᴇᴅ. ɪғ ʏᴏᴜ ᴀʟʀᴇᴀᴅʏ ᴘᴀɪᴅ, ᴅᴏ ɴᴏᴛ ᴘᴀʏ ᴀɢᴀɪɴ."
ORDER_ALREADY_PAID_ALERT_TEXT = "ᴛʜɪs ᴏʀᴅᴇʀ ɪs ᴀʟʀᴇᴀᴅʏ ᴘᴀɪᴅ."
ORDER_EXPIRED_ALERT_TEXT = "ᴛʜɪs ᴏʀᴅᴇʀ ʜᴀs ᴇxᴘɪʀᴇᴅ. ᴘʟᴇᴀsᴇ sᴛᴀʀᴛ ᴀ ɴᴇᴡ ᴏʀᴅᴇʀ."
CHECK_RATE_LIMITED_ALERT_TEXT = "ᴀɴ ᴀᴜᴛᴏᴍᴀᴛɪᴄ ᴄʜᴇᴄᴋ ɪs ᴀʟʀᴇᴀᴅʏ ʀᴜɴɴɪɴɢ. ᴡᴀɪᴛ ᴀ ᴍᴏᴍᴇɴᴛ; ᴅᴏ ɴᴏᴛ ᴘᴀʏ ᴀɢᴀɪɴ."
ORDER_FAILED_ALERT_TEXT = "ᴘᴀʏᴍᴇɴᴛ ᴡᴀs ɴᴏᴛ ᴄᴏᴍᴘʟᴇᴛᴇᴅ. ᴘʟᴇᴀsᴇ sᴛᴀʀᴛ ᴀ ɴᴇᴡ ᴏʀᴅᴇʀ."
ORDER_UNDER_REVIEW_ALERT_TEXT = "ɢᴀᴛᴇᴡᴀʏ ᴄᴏɴғɪʀᴍᴀᴛɪᴏɴ ɪs ᴅᴇʟᴀʏᴇᴅ. ɪғ ʏᴏᴜ ᴀʟʀᴇᴀᴅʏ ᴘᴀɪᴅ, ᴅᴏ ɴᴏᴛ ᴘᴀʏ ᴀɢᴀɪɴ. ᴀᴜᴛᴏ-ᴄʜᴇᴄᴋ ɪs ᴄᴏɴᴛɪɴᴜɪɴɢ."
ORDER_DISCREPANCY_ALERT_TEXT = "ᴘᴀʏᴍᴇɴᴛ ᴅɪsᴄʀᴇᴘᴀɴᴄʏ ᴅᴇᴛᴇᴄᴛᴇᴅ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ."
ORDER_AMOUNT_MISMATCH_ALERT_TEXT = "ᴘᴀɪᴅ ᴀᴍᴏᴜɴᴛ ᴅᴏᴇs ɴᴏᴛ ᴍᴀᴛᴄʜ ᴏʀᴅᴇʀ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ."
ORDER_REVIEW_EXPIRED_ALERT_TEXT = "ᴏᴜʀ ᴛᴇᴀᴍ ɪs ʜᴀɴᴅʟɪɴɢ ᴛʜɪs ᴏʀᴅᴇʀ ᴅɪʀᴇᴄᴛʟʏ. ɴᴏ ғᴜʀᴛʜᴇʀ ᴀᴜᴛᴏᴍᴀᴛɪᴄ ᴄʜᴇᴄᴋs ᴡɪʟʟ ʀᴜɴ."

# Terminal/no-longer-pollable statuses: the QR message must have its "Check
# Payment" button removed exactly once, and the manual callback must never
# call the provider for these again.
_TERMINAL_UI_TEXT = {
    "expired": (
        "<b>ᴘᴀʏᴍᴇɴᴛ ᴡɪɴᴅᴏᴡ ᴇxᴘɪʀᴇᴅ</b>\n\n{order_line}\n\n"
        "<b>ᴛʜɪs qʀ ᴄᴏᴅᴇ ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴠᴀʟɪᴅ. sᴇɴᴅ /start ᴛᴏ ʙᴇɢɪɴ ᴀ ɴᴇᴡ ᴏʀᴅᴇʀ.</b>"
    ),
    "failed": (
        "<b>ᴘᴀʏᴍᴇɴᴛ ᴡᴀs ɴᴏᴛ ᴄᴏᴍᴘʟᴇᴛᴇᴅ</b>\n\n{order_line}\n\n"
        "<b>ᴘʟᴇᴀsᴇ sᴛᴀʀᴛ ᴀ ɴᴇᴡ ᴏʀᴅᴇʀ ғʀᴏᴍ ᴛʜᴇ ʙᴜʏ ᴍᴇɴᴜ.</b>"
    ),
    "order_mismatch": (
        "<b>ᴘᴀʏᴍᴇɴᴛ ᴅɪsᴄʀᴇᴘᴀɴᴄʏ</b>\n\n{order_line}\n\n"
        "<b>ᴀ ᴘᴀʏᴍᴇɴᴛ ᴅɪsᴄʀᴇᴘᴀɴᴄʏ ᴡᴀs ᴅᴇᴛᴇᴄᴛᴇᴅ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.</b>"
    ),
    "amount_mismatch": (
        "<b>ᴘᴀʏᴍᴇɴᴛ ᴀᴍᴏᴜɴᴛ ᴍɪsᴍᴀᴛᴄʜ</b>\n\n{order_line}\n\n"
        "<b>ᴛʜᴇ ᴘᴀɪᴅ ᴀᴍᴏᴜɴᴛ ᴅɪᴅ ɴᴏᴛ ᴍᴀᴛᴄʜ ᴛʜᴇ ᴏʀᴅᴇʀ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.</b>"
    ),
    "review_expired": (
        "<b>ʀᴇᴠɪᴇᴡ ᴡɪɴᴅᴏᴡ ᴇɴᴅᴇᴅ</b>\n\n{order_line}\n\n"
        "<b>ᴏᴜʀ ᴛᴇᴀᴍ ᴡɪʟʟ ᴄᴏɴᴛᴀᴄᴛ ʏᴏᴜ ᴅɪʀᴇᴄᴛʟʏ ᴛᴏ ʀᴇsᴏʟᴠᴇ ᴛʜɪs ᴏʀᴅᴇʀ. "
        "ɴᴏ ғᴜʀᴛʜᴇʀ ᴀᴜᴛᴏᴍᴀᴛɪᴄ ᴄʜᴇᴄᴋs ᴡɪʟʟ ʀᴜɴ.</b>"
    ),
}


# Small tolerance for clock skew between this process and whatever wrote
# ``created_at`` (e.g. a database server). A ``created_at`` slightly in the
# future due to skew should not be treated the same as a clearly-impossible
# future timestamp, but anything beyond this tolerance is rejected.
_RECHECK_FUTURE_CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)


def _is_recheck_order_age_within_limit(created_at: object) -> bool:
    """Fail-closed check: is ``created_at`` a valid, safely-normalizable,
    non-future timestamp no older than ``RECHECK_ORDER_MAX_AGE_HOURS``?

    Returns ``False`` (reject) for every unsafe or ambiguous case instead of
    raising or defaulting to "allow":
      - ``created_at`` is missing (``None``).
      - ``created_at`` is not a ``datetime`` instance.
      - ``created_at`` is timezone-naive and cannot be safely assumed to be
        UTC (this bot only ever writes UTC-aware timestamps for orders, so a
        naive value indicates a data problem, not a normal case -- it is
        treated as UTC-naive-but-suspect and still validated, never crashed
        on).
      - ``created_at`` is in the future beyond a small clock-skew tolerance.
      - ``created_at`` is older than ``RECHECK_ORDER_MAX_AGE_HOURS``.

    Never raises: any unexpected exception during comparison/normalization
    is treated as a rejection, not an "allow" or an unhandled crash.
    """
    if created_at is None:
        return False
    if not isinstance(created_at, datetime):
        return False

    try:
        if created_at.tzinfo is None or created_at.tzinfo.utcoffset(created_at) is None:
            # Timezone-naive. This codebase only ever writes UTC-aware
            # timestamps for orders, so a naive value is unexpected. It is
            # still safe to normalize by assuming UTC (rather than crashing
            # on a naive/aware subtraction), but only doing so explicitly and
            # deliberately -- never silently skipping the check.
            created_at_utc = created_at.replace(tzinfo=timezone.utc)
        else:
            created_at_utc = created_at.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        # Cannot be safely normalized (e.g. an out-of-range datetime) --
        # fail closed rather than crash.
        return False

    now = datetime.now(timezone.utc)

    try:
        if created_at_utc > now + _RECHECK_FUTURE_CLOCK_SKEW_TOLERANCE:
            return False
        order_age = now - created_at_utc
    except (OverflowError, TypeError):
        return False

    return order_age <= timedelta(hours=config.RECHECK_ORDER_MAX_AGE_HOURS)


def _plan_label(plan: dict) -> str:
    return plan_button_label(plan)


async def _guarded(callback_query: CallbackQuery) -> bool:
    """Shared maintenance-mode + missing-message guard for every buy: callback."""
    if is_maintenance_blocked(callback_query.from_user.id):
        await safe_answer_callback(callback_query, MAINTENANCE_ALERT_TEXT, show_alert=True)
        return False
    if callback_query.message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return False
    return True


async def _build_buy_home_keyboard(products: list[dict]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(product["button_text"], callback_data=f"buy:product:{product['code']}")]
        for product in products
    ]
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="back_start")])
    return InlineKeyboardMarkup(rows)


@Client.on_callback_query(filters.regex("^buy:home$"))
async def buy_home_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await _guarded(callback_query):
        return

    products = await catalog.list_enabled_products()
    if not products:
        await safe_answer_callback(callback_query, NO_PRODUCTS_ALERT_TEXT, show_alert=True)
        return

    current_settings = await settings.get_settings()
    buy_poster = current_settings.get("buy_poster_file_id") or config.BUY_PIC

    await safe_answer_callback(callback_query)
    await edit_menu_message(
        callback_query.message,
        caption_or_text="<b>sᴇʟᴇᴄᴛ ᴀ ᴄʜᴀɴɴᴇʟ</b>\n\n<blockquote>ᴄʜᴏᴏsᴇ ᴏɴᴇ ᴘʀᴇᴍɪᴜᴍ ᴄʜᴀɴɴᴇʟ ʙᴇʟᴏᴡ ᴛᴏ ᴠɪᴇᴡ ɪᴛs ᴅᴇᴛᴀɪʟs ᴀɴᴅ ᴘʟᴀɴs.</blockquote>",
        keyboard=await _build_buy_home_keyboard(products),
        photo=buy_poster,
        fallback_photo=config.BUY_PIC,
    )


@Client.on_message(
    filters.private & filters.command(["buy"], prefixes=config.COMMAND_PREFIXES),
)
async def buy_command(client: Client, message: Message) -> None:
    """``/buy`` opens the same product-selection screen as the ʙᴜʏ button,
    as a fresh message rather than an edit (there is no prior menu message
    to edit when the buyer types the command directly)."""
    if message.from_user is None:
        return

    if is_maintenance_blocked(message.from_user.id):
        await message.reply_text(config.MAINTENANCE_TEXT)
        return

    products = await catalog.list_enabled_products()
    if not products:
        await message.reply_text(NO_PRODUCTS_ALERT_TEXT)
        return

    current_settings = await settings.get_settings()
    buy_poster = current_settings.get("buy_poster_file_id") or config.BUY_PIC
    await send_menu_photo(
        message,
        photo=buy_poster,
        caption="<b>sᴇʟᴇᴄᴛ ᴀ ᴄʜᴀɴɴᴇʟ</b>\n\n<blockquote>ᴄʜᴏᴏsᴇ ᴏɴᴇ ᴘʀᴇᴍɪᴜᴍ ᴄʜᴀɴɴᴇʟ ʙᴇʟᴏᴡ ᴛᴏ ᴠɪᴇᴡ ɪᴛs ᴅᴇᴛᴀɪʟs ᴀɴᴅ ᴘʟᴀɴs.</blockquote>",
        keyboard=await _build_buy_home_keyboard(products),
    )


def _demo_button_row(product: dict) -> Optional[list[InlineKeyboardButton]]:
    """Build the buyer-facing Demo button row for a product's plan screen.

    Returns ``None`` (no row, never an empty row) when the product has no
    valid enabled demo. A product's demo is never shown for a different
    product's code.
    """
    if not catalog.has_valid_enabled_demo(product):
        return None
    demo = product["demo"]
    label = demo.get("button_text") or catalog.DEMO_DEFAULT_BUTTON_TEXT
    if demo["type"] == catalog.DEMO_TYPE_URL:
        return [InlineKeyboardButton(label, url=demo["content"])]
    return [InlineKeyboardButton(label, callback_data=f"buy:demo:{product['code']}")]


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
    demo_row = _demo_button_row(product)
    if demo_row is not None:
        rows.append(demo_row)
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="buy:home")])

    current_settings = await settings.get_settings()
    buy_poster = current_settings.get("buy_poster_file_id") or config.BUY_PIC
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        callback_query.message,
        caption_or_text=build_product_caption(product),
        keyboard=InlineKeyboardMarkup(rows),
        photo=product_poster(product, buy_poster),
        fallback_photo=buy_poster,
    )


@Client.on_callback_query(filters.regex(r"^buy:demo:([0-9a-f]{6})$"))
async def buy_demo_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Show a product's text/instructions demo inside the buyer's menu message.

    URL-type demos never reach this handler -- they use a direct ``url=``
    button on the plan screen instead. Only this product's own demo content
    is ever rendered; a stale/foreign product code yields the standard
    not-found alert rather than any other product's demo.
    """
    if not await _guarded(callback_query):
        return

    code = callback_query.matches[0].group(1)
    product = await catalog.get_product_by_code(code)
    if product is None or not product.get("enabled") or product.get("deleted"):
        await safe_answer_callback(callback_query, NOT_FOUND_ALERT_TEXT, show_alert=True)
        return

    if not catalog.has_valid_enabled_demo(product) or product["demo"]["type"] != catalog.DEMO_TYPE_TEXT:
        await safe_answer_callback(callback_query, NOT_FOUND_ALERT_TEXT, show_alert=True)
        return

    from plugins.settings_demo import render_demo_content

    current_settings = await settings.get_settings()
    buy_poster = current_settings.get("buy_poster_file_id") or config.BUY_PIC
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        callback_query.message,
        caption_or_text=(
            f"<b>{safe_text(product['name'])}</b>\n\n"
            f"{render_demo_content(product['demo'])}"
        ),
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"buy:product:{code}")]]
        ),
        photo=product_poster(product, buy_poster),
        fallback_photo=buy_poster,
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
    if order is not None and order.get("payment_mode", "automatic") != current_settings.get("payment_mode", "automatic"):
        order = None
    if order is None:
        order = await orders.create_order(user_id=user_id, product=product, plan=plan, payment_mode=current_settings.get("payment_mode", "automatic"))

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
    """Build the full QR payment caption including duration and expiry time.

    Caption is split into three visually distinct sections separated by blank
    lines: heading, order-details block, optional expiry block, and payment
    instruction block.
    """
    if order.get("is_lifetime"):
        duration_line = "<b>ᴅᴜʀᴀᴛɪᴏɴ:</b> ʟɪғᴇᴛɪᴍᴇ"
    else:
        duration_line = f"<b>ᴅᴜʀᴀᴛɪᴏɴ:</b> {order['duration_days']} ᴅᴀʏs"

    expires_at = order.get("expires_at")
    expiry_block = (
        f"<b>ᴇxᴘɪʀᴇs:</b> {format_ist(expires_at)}"
        if expires_at is not None
        else ""
    )

    details_block = "\n".join([
        f"<b>ᴏʀᴅᴇʀ ɪᴅ:</b> {safe_text(order['order_id'])}",
        f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {safe_text(order['product_name'])}",
        f"<b>ᴘʟᴀɴ:</b> {safe_text(order['plan_name'])}",
        f"<b>ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss:</b> {'ɪɴᴄʟᴜᴅᴇᴅ' if order.get('backup_enabled') else 'ɴᴏᴛ ɪɴᴄʟᴜᴅᴇᴅ'}",
        duration_line,
        f"<b>ᴀᴍᴏᴜɴᴛ:</b> ₹{order['amount']}",
    ])

    instruction_block = (
        "<b>sᴄᴀɴ ᴛʜᴇ QR ᴄᴏᴅᴇ ᴡɪᴛʜ ᴀɴʏ UPI ᴀᴘᴘ ᴛᴏ ᴘᴀʏ.</b>\n"
        "<b>ᴀғᴛᴇʀ ᴘᴀʏᴍᴇɴᴛ, ᴛᴀᴘ CHECK PAYMENT ғᴏʀ ɪɴsᴛᴀɴᴛ ᴠᴇʀɪғɪᴄᴀᴛɪᴏɴ.</b>\n"
        "<b>ɪғ ʏᴏᴜ ᴅᴏ ɴᴏᴛ ᴛᴀᴘ ɪᴛ, ᴛʜᴇ ʙᴏᴛ ᴡɪʟʟ ᴀᴜᴛᴏ-ᴄʜᴇᴄᴋ ᴀᴛ QR ᴇxᴘɪʀʏ.</b>"
    )

    sections = ["<b>ᴘᴀʏᴍᴇɴᴛ ᴏʀᴅᴇʀ</b>", details_block]
    if expiry_block:
        sections.append(expiry_block)
    sections.append(instruction_block)
    return "\n\n".join(sections)


def _build_qr_keyboard(order: dict, *, support_url: Optional[str]) -> InlineKeyboardMarkup:
    """Build the QR message keyboard."""
    rows = [
        [InlineKeyboardButton("ɪ ʜᴀᴠᴇ ᴘᴀɪᴅ • ᴠᴇʀɪғʏ", callback_data=f"pay:check:{order['lookup_code']}")],
    ]
    if support_url:
        rows.append([InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", url=support_url)])
    return InlineKeyboardMarkup(rows)


def _review_grace_expired(order: dict) -> bool:
    """True when a review order's immutable ``review_deadline_at`` has passed.

    Missing the field (legacy order, or an order that never entered review
    through the normal transition) is treated as "not expired" rather than
    guessed at -- guessing wrong here would prematurely cut off a buyer's
    legitimate recheck window.
    """
    deadline = order.get("review_deadline_at")
    if deadline is None:
        return False
    return datetime.now(timezone.utc) >= deadline


async def _edit_or_send_status(
    client: Client,
    message,
    order: dict,
    *,
    text: str,
    keyboard: Optional[InlineKeyboardMarkup],
) -> None:
    """Edit the QR message caption in place; fall back to sending exactly one
    new DM only when the edit genuinely fails or no message is available.

    Mirrors ``services.payment_monitor.PaymentMonitor._edit_or_send`` so the
    manual "Check Payment" callback and the background monitor never disagree
    about what the buyer sees for the same order. Kept as a parallel
    implementation (not a shared import) because the manual path always has
    the triggering ``message`` object on hand and can edit it directly,
    whereas the monitor never does and always edits by stored chat/message ID.
    """
    try:
        if message is not None and getattr(message, "photo", None):
            await message.edit_caption(caption=text, reply_markup=keyboard)
            return
        if message is not None:
            await message.edit_text(text, reply_markup=keyboard)
            return
    except MessageNotModified:
        return  # Already shows the right content -- not a duplicate send.
    except (RPCError, ValueError, TypeError, OSError, AttributeError) as error:
        log.warning(
            "Could not edit QR message for user %s (%s); falling back to new message.",
            order.get("user_id"),
            type(error).__name__,
        )

    try:
        await client.send_message(order["user_id"], text, reply_markup=keyboard)
    except (RPCError, ValueError, TypeError, OSError) as error:
        log.warning("Could not send status message to user %s (%s).", order.get("user_id"), type(error).__name__)


async def _delete_and_notify_expired_status(client: Client, message, order: dict, *, text: str) -> None:
    """QR fully expired: delete the QR message (best-effort) instead of
    editing it in place, then send exactly one fresh message telling the
    buyer to send ``/start``. Mirrors
    ``services.payment_monitor.PaymentMonitor._delete_and_notify_expired``
    so the manual "Check Payment" tap and the background monitor never
    disagree about what the buyer sees once an order is expired."""
    chat_id = order.get("chat_id")
    message_id = order.get("message_id")
    if message is not None:
        chat = getattr(message, "chat", None)
        chat_id = chat_id or (chat.id if chat is not None else None)
        message_id = message_id or getattr(message, "id", None)

    if chat_id and message_id:
        try:
            await client.delete_messages(chat_id=chat_id, message_ids=message_id)
        except (RPCError, ValueError, TypeError, OSError) as error:
            log.warning(
                "Could not delete expired QR message for user %s (%s); leaving stale.",
                order.get("user_id"),
                type(error).__name__,
            )

    try:
        await client.send_message(order["user_id"], text)
    except (RPCError, ValueError, TypeError, OSError) as error:
        log.warning(
            "Could not send expiry notification to user %s (%s).", order.get("user_id"), type(error).__name__
        )


async def _finalize_terminal_ui(client: Client, message, order: dict, ui_key: str) -> None:
    """Reach the final UI state for a terminal/no-longer-pollable outcome so
    the "Check Payment" button can never be pressed (and never trigger
    another provider call) again.

    ``expired`` is special-cased: the QR itself is deleted (not just edited)
    since it visually looks like an active, scannable code otherwise. Other
    terminal outcomes (failed / mismatch) still edit the existing message in
    place, since those need staff follow-up rather than a "start over" nudge.
    """
    order_line = f"<b>ᴏʀᴅᴇʀ ɪᴅ: {safe_text(order['order_id'])}</b>"
    text = _TERMINAL_UI_TEXT[ui_key].format(order_line=order_line)
    if ui_key == "expired":
        await _delete_and_notify_expired_status(client, message, order, text=text)
        return
    await _edit_or_send_status(client, message, order, text=text, keyboard=None)


def _build_activated_caption(order: dict) -> str:
    """Buyer-facing payment/premium confirmation shown on the QR message.

    Channel products also receive a separate Premium Access DM containing the
    channel details and channel button.  All values here come from the order's
    immutable snapshot fields.
    """
    if order.get("is_lifetime"):
        validity_line = "<b>ᴠᴀʟɪᴅɪᴛʏ:</b> ʟɪғᴇᴛɪᴍᴇ"
    else:
        validity_line = f"<b>ᴠᴀʟɪᴅɪᴛʏ:</b> {order.get('duration_days', '?')} ᴅᴀʏs"

    activated_str = format_ist(datetime.now(timezone.utc))
    details_block = "\n".join([
        f"<b>ᴏʀᴅᴇʀ ɪᴅ:</b> {safe_text(order['order_id'])}",
        f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {safe_text(order['product_name'])}",
        f"<b>ᴘʟᴀɴ:</b> {safe_text(order['plan_name'])}",
        f"<b>ᴀᴍᴏᴜɴᴛ:</b> ₹{order['amount']}",
        f"<b>ᴀᴄᴛɪᴠᴀᴛᴇᴅ:</b> {activated_str}",
        validity_line,
    ])
    return "\n\n".join([
        "<b>ᴛʜᴀɴᴋ ʏᴏᴜ</b>",
        "<b>ᴘʀᴇᴍɪᴜᴍ ᴀᴄᴛɪᴠᴀᴛᴇᴅ</b>",
        details_block,
        "<b>ʏᴏᴜʀ ᴘʀᴇᴍɪᴜᴍ ʜᴀs ʙᴇᴇɴ ᴀᴄᴛɪᴠᴀᴛᴇᴅ.</b>",
    ])


def _build_verified_keyboard(*, support_url: Optional[str]) -> Optional[InlineKeyboardMarkup]:
    """Only a Support button when configured -- never a "Check Payment"
    button once the order is verified."""
    if isinstance(support_url, str) and support_url:
        return InlineKeyboardMarkup([[InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", url=support_url)]])
    return None


async def _send_payment_qr(
    client: Client,
    callback_query: CallbackQuery,
    *,
    order: dict,
    upi_id: str,
    payee_name: str,
    support_url: Optional[str],
) -> None:
    caption = _build_qr_caption(order)
    keyboard = _build_qr_keyboard(order, support_url=support_url)
    if order.get("payment_mode") == "manual":
        from plugins.manual_payment import manual_qr_caption, manual_qr_keyboard
        caption = manual_qr_caption(order)
        keyboard = manual_qr_keyboard(order, support_url)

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
    """Manual payment check: queries the provider, not just local state.

    Guards:
    - Owner check (callback_query.from_user.id == order.user_id).
    - Rate-limit via atomic check lease (15-second minimum between checks).
    - Same amount / order-ID / reference-reuse validation as the background monitor.
    - txn_failure policy: a failed provider response records the streak and
      keeps the order pending, identical to the background monitor policy.
    - Works for both ``pending`` and ``review`` status orders.

    Single-answer guarantee
    ------------------------
    Every code path below answers the callback query exactly once, at its own
    single terminal point -- there is no early, unconditional answer followed
    by a second per-branch answer.

    Manual success UI
    ------------------
    On successful, fulfilled payment, this callback itself edits the QR
    message in place (verified details, "Check Payment" button removed,
    Support kept only if configured) instead of waiting for the background
    monitor -- the buyer sees the result immediately from the same tap.
    """
    existing = await orders.get_order_by_lookup_code(callback_query.matches[0].group(1))
    if existing and existing.get("payment_mode") == "manual":
        await safe_answer_callback(callback_query, "ᴍᴀɴᴜᴀʟ ᴀᴘᴘʀᴏᴠᴀʟ ʀᴇǫᴜɪʀᴇᴅ.", show_alert=True)
        return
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
        # The message was already edited to the verified state when this
        # order was claimed -- a stale button press needs only an alert.
        await safe_answer_callback(callback_query, ORDER_ALREADY_PAID_ALERT_TEXT, show_alert=True)
        return

    if status in ("failed", "order_mismatch", "amount_mismatch"):
        # Hard terminal provider/mismatch states stay closed.  ``expired`` is
        # intentionally recoverable: VC Gateway may index a genuine UPI
        # payment after the short QR timer has elapsed.
        await _finalize_terminal_ui(client, callback_query.message, order, status)
        await safe_answer_callback(callback_query, ORDER_EXPIRED_ALERT_TEXT, show_alert=True)
        return

    if status not in ("pending", "review", "expired"):
        await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)
        return

    # Review orders whose immutable grace deadline has already passed: stop
    # polling for good and reflect the terminal UI -- never call the
    # provider again for this order.
    if status == "review" and _review_grace_expired(order):
        await orders.clear_review_polling(order["_id"])
        await _finalize_terminal_ui(client, callback_query.message, order, "review_expired")
        await safe_answer_callback(callback_query, ORDER_REVIEW_EXPIRED_ALERT_TEXT, show_alert=True)
        return

    # The buyer explicitly pressed Verify, so arm verification and immediately
    # perform the first provider lookup in this same callback.  This restores
    # the expected button behaviour: the first tap actually checks VC Gateway
    # instead of only queueing a lookup several minutes later.
    if status == "pending" and not bool(order.get("verification_started")):
        armed = await orders.arm_verification_after_payment(
            order["_id"], next_check_at=datetime.now(timezone.utc)
        )
        if armed:
            order["verification_started"] = True
            order["next_check_at"] = datetime.now(timezone.utc)
            log.info(
                "Payment verification armed for %s; running first VC check now.",
                mask_order_id(order["order_id"]),
            )
        else:
            # Another concurrent tap/background path may have armed it. Refresh
            # before acquiring the lease so we keep one provider call at a time.
            refreshed = await orders.get_order_by_lookup_code(lookup_code)
            if refreshed is not None:
                order = refreshed
                status = order.get("status")

    # After a real provider attempt returns non-paid, next_check_at is moved a
    # few seconds into the future.  Repeated taps during that tiny retry window
    # should not hammer VC Gateway; the scheduled background recheck will run.
    next_check_at = order.get("next_check_at")
    if (
        status == "pending"
        and bool(order.get("verification_started"))
        and isinstance(next_check_at, datetime)
        and next_check_at > datetime.now(timezone.utc)
    ):
        await safe_answer_callback(
            callback_query, ORDER_CHECK_QUEUED_ALERT_TEXT, show_alert=True
        )
        return

    # Load settings for VC Gateway API key + support URL.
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

    result = await api_client.check_status(order["order_id"], amount=int(order["amount"]), api_key=api_key)

    if result.outcome == "failed":
        # txn_failure policy: record streak and stay pending.
        # Never permanently mark as failed on a single provider failure.
        # VC Gateway can initially report FAILED before a just-completed UPI
        # payment has been indexed.  Recheck quickly; never ask the buyer to
        # pay again on this response alone.
        next_check_at = (
            datetime.now(timezone.utc)
            + timedelta(seconds=_VC_RETRY_SECONDS)
        )
        if status == "pending":
            await orders.record_provider_failure(
                order["_id"],
                provider_status=result.raw_status_text,
                next_check_at=next_check_at,
            )
        # For review orders, the provider confirming failure still keeps them in review.
        await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)
        return

    if result.outcome == "error":
        # The buyer explicitly pressed Check Payment, so verification is now
        # armed.  Retry automatically instead of waiting until QR expiry.
        if status == "pending":
            await orders.schedule_next_check(
                order["_id"],
                next_check_at=datetime.now(timezone.utc) + timedelta(seconds=_VC_RETRY_SECONDS),
                provider_status=result.raw_status_text,
                last_error_type=result.error_type,
                increment_consecutive_errors=True,
            )
        await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)
        return

    if result.outcome != "paid":
        # "pending" or "not_found".  Because the buyer explicitly started
        # verification, keep checking in the background every ~15 seconds.
        # Fresh orders are never auto-queried before this point.
        if status == "pending":
            await orders.schedule_next_check(
                order["_id"],
                next_check_at=datetime.now(timezone.utc) + timedelta(seconds=_VC_RETRY_SECONDS),
                provider_status=result.raw_status_text,
                last_error_type=result.error_type,
                reset_consecutive_errors=True,
            )
        if status == "review":
            await safe_answer_callback(callback_query, ORDER_UNDER_REVIEW_ALERT_TEXT, show_alert=True)
        else:
            await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)
        return

    # Provider says paid -- run the exact same evidence check used by the
    # background monitor (services.payment_verification.evaluate_payment_evidence).
    # VC Gateway SUCCESS may omit echoed fields; the API client binds missing
    # order/amount values to the authenticated request. Explicit mismatches fail.
    evidence = evaluate_payment_evidence(order, result)

    if evidence.code == "order_mismatch":
        moved = await orders.mark_as_order_mismatch(order["_id"])
        if moved:
            await _finalize_terminal_ui(client, callback_query.message, order, "order_mismatch")
        await safe_answer_callback(callback_query, ORDER_DISCREPANCY_ALERT_TEXT, show_alert=True)
        return

    if evidence.code == "amount_mismatch":
        moved = await orders.mark_as_amount_mismatch(order["_id"])
        if moved:
            await _finalize_terminal_ui(client, callback_query.message, order, "amount_mismatch")
        await safe_answer_callback(callback_query, ORDER_AMOUNT_MISMATCH_ALERT_TEXT, show_alert=True)
        return

    if evidence.code in ("missing_order_id", "missing_amount"):
        # Insufficient evidence -- never activate on this alone. Move to
        # review (identical policy to the background monitor) so staff can
        # confirm manually; the buyer just sees "not detected yet". The
        # "Check Payment" button is deliberately left in place -- the order
        # is still within its (freshly started) review grace window.
        if status == "pending":
            await orders.mark_as_review(
                order["_id"], reason=f"insufficient_payment_evidence:{evidence.code}"
            )
        elif status == "expired":
            await orders.move_failed_to_review_for_recheck(
                order["_id"], reason=f"insufficient_payment_evidence:{evidence.code}"
            )
        await safe_answer_callback(callback_query, ORDER_UNDER_REVIEW_ALERT_TEXT, show_alert=True)
        return

    # A gateway UTR/transaction reference is optional; reject reuse when present.
    if result.payment_reference and await orders.is_payment_reference_used(result.payment_reference, exclude_order_id=order["_id"]):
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

    # The boolean result MUST be checked: a False/exception result means the
    # order is claimed (status=paid) but NOT fulfilled -- the verified UI must
    # never be shown, and the order stays recoverable (status=paid,
    # fulfilled=False) for the background monitor's per-tick retry
    # (``_retry_unfulfilled_orders``), which is idempotent via
    # ``fulfill_paid_order``'s own ``applied_order_ids`` guard and will send
    # the payment confirmation and (for channel products) the separate access
    # message once fulfillment actually succeeds.
    result = await fulfill_paid_order(client, claimed)
    if result.success:
        # Keep the payment/premium confirmation visible even when a protected
        # channel access message was delivered.  Channel access is a separate
        # follow-up message with its own single "YOUR CHANNEL" button.
        support_url = settings.build_support_url(current_settings)
        await _edit_or_send_status(
            client,
            callback_query.message,
            claimed,
            text=_build_activated_caption(claimed),
            keyboard=_build_verified_keyboard(support_url=support_url),
        )
        await safe_answer_callback(callback_query)
    else:
        log.error(
            "Manual check: order %s claimed as paid but membership fulfillment "
            "failed; will retry automatically via the background monitor.",
            mask_order_id(claimed["order_id"]),
        )
        await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)


@Client.on_callback_query(filters.regex("^buy:support$"))
async def buy_support_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Recover old callback-based Support buttons.

    Older QR messages used callback-data Support buttons. Clicking one now
    sends the buyer a normal URL button. New QR messages already use direct
    ``url=`` buttons.
    """
    current_settings = await settings.get_settings()
    support_url = settings.build_support_url(current_settings)
    if support_url is None:
        await safe_answer_callback(
            callback_query, "sᴜᴘᴘᴏʀᴛ ɪs ɴᴏᴛ ᴄᴏɴғɪɢᴜʀᴇᴅ ʏᴇᴛ.", show_alert=True
        )
        return

    try:
        await client.send_message(
            callback_query.from_user.id,
            "<b>sᴜᴘᴘᴏʀᴛ</b>\n\n<b>ᴛᴀᴘ ᴛʜᴇ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ ᴛᴏ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.</b>",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("sᴜᴘᴘᴏʀᴛ", url=support_url)]]
            ),
        )
        await safe_answer_callback(callback_query, "sᴜᴘᴘᴏʀᴛ ʟɪɴᴋ sᴇɴᴛ.")
    except (RPCError, ValueError, TypeError, OSError) as error:
        log.warning("Could not send support link (%s).", type(error).__name__)
        await safe_answer_callback(
            callback_query,
            "sᴜᴘᴘᴏʀᴛ ʟɪɴᴋ ᴄᴏᴜʟᴅ ɴᴏᴛ ʙᴇ ᴏᴘᴇɴᴇᴅ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ.",
            show_alert=True,
        )


@Client.on_message(
    filters.private & filters.command(["recheckorder"], prefixes=config.COMMAND_PREFIXES),
)
async def recheck_order_command(client: Client, message: Message) -> None:
    """Owner-only: requeue a failed order (txn_failure) for a fresh provider check.

    Moves status=failed + provider_status=txn_failure to review with
    next_check_at=now so the background monitor picks it up immediately.
    Never marks any order as paid -- all payment confirmation goes through
    the provider API.
    """
    if message.from_user is None:
        return

    # Owner only. is_owner() is synchronous -- do not await.
    if not is_owner(message.from_user.id):
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text(
            "<b>ᴜsᴀɢᴇ: /recheckorder &lt;order_id&gt;</b>\n\n"
            "<b>ᴇxᴘɪʀᴇᴅ ᴏʀᴅᴇʀs ᴀɴᴅ ғᴀɪʟᴇᴅ/ᴛxɴ_ғᴀɪʟᴜʀᴇ ᴏʀᴅᴇʀs ᴄᴀɴ ʙᴇ ʀᴇᴄʜᴇᴄᴋᴇᴅ.</b>"
        )
        return

    order_id = parts[1].strip()
    order = await orders.get_order_by_order_id(order_id)

    if order is None:
        await message.reply_text(f"<b>ᴏʀᴅᴇʀ ɴᴏᴛ ғᴏᴜɴᴅ: {safe_text(order_id)}</b>")
        return

    current_status = order.get("status")
    current_provider_status = order.get("provider_status")

    eligible = current_status == "expired" or (
        current_status == "failed" and current_provider_status == "txn_failure"
    )
    if not eligible:
        await message.reply_text(
            f"<b>ᴏʀᴅᴇʀ {safe_text(order_id)} ɪs ɴᴏᴛ ᴇʟɪɢɪʙʟᴇ ғᴏʀ ʀᴇᴄʜᴇᴄᴋ.</b>\n"
            f"<b>sᴛᴀᴛᴜs: {safe_text(current_status or 'unknown')}</b>\n"
            f"<b>ᴘʀᴏᴠɪᴅᴇʀ: {safe_text(current_provider_status or 'none')}</b>"
        )
        return

    # Age restriction: orders older than RECHECK_ORDER_MAX_AGE_HOURS cannot be
    # requeued.  Stale orders are unlikely to resolve and the window to dispute
    # them with the provider has typically closed.
    #
    # This check must FAIL CLOSED: any order whose age cannot be confidently
    # established (missing, wrong type, unsafe to normalize to UTC, or an
    # impossible future timestamp) is rejected rather than allowed through.
    # It must never raise -- a naive/aware datetime subtraction mismatch would
    # otherwise crash the whole command instead of just rejecting the order.
    order_created_at = order.get("created_at")
    if not _is_recheck_order_age_within_limit(order_created_at):
        await message.reply_text(
            f"<b>ᴏʀᴅᴇʀ {safe_text(order_id)} ɪs ɴᴏᴛ ᴇʟɪɢɪʙʟᴇ ғᴏʀ ʀᴇᴄʜᴇᴄᴋ (ᴀɢᴇ ᴄᴏᴜʟᴅ ɴᴏᴛ ʙᴇ ᴄᴏɴғɪʀᴍᴇᴅ ᴏʀ ɪs ᴛᴏᴏ ᴏʟᴅ).</b>\n\n"
            f"<b>ᴏɴʟʏ ᴏʀᴅᴇʀs ᴄʀᴇᴀᴛᴇᴅ ᴡɪᴛʜɪɴ ᴛʜᴇ ʟᴀsᴛ "
            f"{config.RECHECK_ORDER_MAX_AGE_HOURS} ʜ ᴀʀᴇ ᴇʟɪɢɪʙʟᴇ.</b>"
        )
        return

    moved = await orders.move_failed_to_review_for_recheck(order["_id"])
    if not moved:
        await message.reply_text(
            f"<b>ᴄᴏᴜʟᴅ ɴᴏᴛ ʀᴇϙᴜᴇᴜᴇ ᴏʀᴅᴇʀ {safe_text(order_id)}. ɪᴛ ᴍᴀʏ ʜᴀᴠᴇ ᴀʟʀᴇᴀᴅʏ ʙᴇᴇɴ ᴄʜᴀɴɢᴇᴅ.</b>"
        )
        return

    await message.reply_text(
        f"<b>ᴏʀᴅᴇʀ {safe_text(order_id)} ᴍᴏᴠᴇᴅ ᴛᴏ ʀᴇᴠɪᴇᴡ ᴀɴᴅ ϙᴜᴇᴜᴇᴅ ғᴏʀ ɪᴍᴍᴇᴅɪᴀᴛᴇ ʀᴇᴄʜᴇᴄᴋ.</b>\n\n"
        "<b>ᴛʜᴇ ʙᴀᴄᴋɢʀᴏᴜɴᴅ ᴍᴏɴɪᴛᴏʀ ᴡɪʟʟ ʀᴇ-ϙᴜᴇʀʏ ᴛʜᴇ ᴘʀᴏᴠɪᴅᴇʀ sʜᴏʀᴛʟʏ.\n"
        "ɴᴏ ᴏʀᴅᴇʀ ᴡᴀs ᴍᴀʀᴋᴇᴅ ᴀs ᴘᴀɪᴅ — ᴄᴏɴғɪʀᴍᴀᴛɪᴏɴ ʀᴇϙᴜɪʀᴇs ᴛʜᴇ ᴘʀᴏᴠɪᴅᴇʀ.</b>"
    )
