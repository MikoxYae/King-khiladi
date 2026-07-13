"""Buy flow: product catalog -> plan selection -> UPI QR checkout.

Manual payment check
---------------------
The ``pay_check_callback`` invokes the payment provider using the same
validation pipeline as the background monitor (amount, order-ID, reference
reuse).  Rate-limiting via an atomic check lease prevents concurrent manual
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
from pyrogram.errors import RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from database import catalog, orders, settings
from database.admins import is_owner
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, safe_answer_callback
from services.payment_verification import evaluate_payment_evidence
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
ORDER_UNDER_REVIEW_ALERT_TEXT = "ᴘᴀʏᴍᴇɴᴛ ɴᴏᴛ ᴅᴇᴛᴇᴄᴛᴇᴅ ʏᴇᴛ. ᴏᴜʀ ᴛᴇᴀᴍ ɪs ʀᴇᴠɪᴇᴡɪɴɢ ʏᴏᴜʀ ᴏʀᴅᴇʀ."
ORDER_DISCREPANCY_ALERT_TEXT = "ᴘᴀʏᴍᴇɴᴛ ᴅɪsᴄʀᴇᴘᴀɴᴄʏ ᴅᴇᴛᴇᴄᴛᴇᴅ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ."
ORDER_AMOUNT_MISMATCH_ALERT_TEXT = "ᴘᴀɪᴅ ᴀᴍᴏᴜɴᴛ ᴅᴏᴇs ɴᴏᴛ ᴍᴀᴛᴄʜ ᴏʀᴅᴇʀ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ."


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


def _build_qr_keyboard(order: dict, *, support_url: Optional[str]) -> InlineKeyboardMarkup:
    """Build the QR message keyboard."""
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
    support_url: Optional[str],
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
    """Manual payment check: queries the provider, not just local state.

    Guards:
    - Owner check (callback_query.from_user.id == order.user_id).
    - Rate-limit via atomic check lease (15-second minimum between checks).
    - Same amount / order-ID / reference-reuse validation as the background monitor.
    - txn_failure policy: a failed provider response records the streak and
      keeps the order pending, identical to the background monitor policy.
    - Works for both ``pending`` and ``review`` status orders.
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
    if status not in ("pending", "review"):
        await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)
        return

    # Load settings for api_key + merchant + support URL.
    current_settings = await settings.get_settings()
    api_key = current_settings.get("payment_api_key")
    if not api_key:
        await safe_answer_callback(callback_query, PAYMENTS_DISABLED_ALERT_TEXT, show_alert=True)
        return

    merchant = current_settings.get("payment_merchant") or None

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

    result = await api_client.check_status(order["order_id"], api_key=api_key, merchant=merchant)

    if result.outcome == "failed":
        # txn_failure policy: record streak and stay pending.
        # Never permanently mark as failed on a single provider failure.
        next_check_at = (
            datetime.now(timezone.utc)
            + timedelta(seconds=config.PAYMENT_FAILURE_RETRY_SECONDS)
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
        await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)
        return

    if result.outcome != "paid":
        # "pending" or "not_found"
        if status == "review":
            await safe_answer_callback(callback_query, ORDER_UNDER_REVIEW_ALERT_TEXT, show_alert=True)
        else:
            await safe_answer_callback(callback_query, ORDER_STILL_PENDING_ALERT_TEXT, show_alert=True)
        return

    # Provider says paid -- run the exact same evidence check used by the
    # background monitor (services.payment_verification.evaluate_payment_evidence).
    # A bare recognized status with no order ID, amount, or reference is never
    # sufficient evidence on its own -- see that module for the full rationale.
    evidence = evaluate_payment_evidence(order, result)

    if evidence.code == "order_mismatch":
        await orders.mark_as_order_mismatch(order["_id"])
        await safe_answer_callback(callback_query, ORDER_DISCREPANCY_ALERT_TEXT, show_alert=True)
        return

    if evidence.code == "amount_mismatch":
        await orders.mark_as_amount_mismatch(order["_id"])
        await safe_answer_callback(callback_query, ORDER_AMOUNT_MISMATCH_ALERT_TEXT, show_alert=True)
        return

    if evidence.code in ("missing_order_id", "missing_amount", "missing_reference"):
        # Insufficient evidence -- never activate on this alone. Move to
        # review (identical policy to the background monitor) so staff can
        # confirm manually; the buyer just sees "not detected yet".
        if status != "review":
            await orders.mark_as_review(
                order["_id"], reason=f"insufficient_payment_evidence:{evidence.code}"
            )
        await safe_answer_callback(callback_query, ORDER_UNDER_REVIEW_ALERT_TEXT, show_alert=True)
        return

    # evidence.ok is True from here on -- reference is present; check reuse.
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

    # The boolean result MUST be checked: a False/exception result means the
    # order is claimed (status=paid) but NOT fulfilled. The background
    # monitor's per-tick retry (``_retry_unfulfilled_orders``) will pick this
    # order up automatically and send the single "activated" notification
    # once fulfillment actually succeeds -- this callback never claims
    # activation itself when fulfillment fails.
    fulfilled = await fulfill_paid_order(client, claimed)
    if not fulfilled:
        log.error(
            "Manual check: order %s claimed as paid but membership fulfillment "
            "failed; will retry automatically via the background monitor.",
            claimed["order_id"],
        )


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
            "<b>ᴏɴʟʏ ᴏʀᴅᴇʀs ᴡɪᴛʜ sᴛᴀᴛᴜs=ғᴀɪʟᴇᴅ ᴀɴᴅ ᴘʀᴏᴠɪᴅᴇʀ_sᴛᴀᴛᴜs=ᴛxɴ_ғᴀɪʟᴜʀᴇ ᴀʀᴇ ᴇʟɪɢɪʙʟᴇ.</b>"
        )
        return

    order_id = parts[1].strip()
    order = await orders.get_order_by_order_id(order_id)

    if order is None:
        await message.reply_text(f"<b>ᴏʀᴅᴇʀ ɴᴏᴛ ғᴏᴜɴᴅ: {safe_text(order_id)}</b>")
        return

    current_status = order.get("status")
    current_provider_status = order.get("provider_status")

    if current_status != "failed" or current_provider_status != "txn_failure":
        await message.reply_text(
            f"<b>ᴏʀᴅᴇʀ {safe_text(order_id)} ɪs ɴᴏᴛ ᴇʟɪɢɪʙʟᴇ ғᴏʀ ʀᴇᴄʜᴇᴄᴋ.</b>\n"
            f"<b>sᴛᴀᴛᴜs: {safe_text(current_status or 'unknown')}</b>\n"
            f"<b>ᴘʀᴏᴠɪᴅᴇʀ: {safe_text(current_provider_status or 'none')}</b>\n\n"
            "<b>ᴏɴʟʏ sᴛᴀᴛᴜs=ғᴀɪʟᴇᴅ ᴡɪᴛʜ ᴘʀᴏᴠɪᴅᴇʀ=ᴛxɴ_ғᴀɪʟᴜʀᴇ ɪs ᴇʟɪɢɪʙʟᴇ.</b>"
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
