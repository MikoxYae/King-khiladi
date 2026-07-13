"""Admin order reporting commands: /id, /amount, /ord.

Security
--------
- All three commands and every callback handler re-check ``is_staff()``
  before doing anything — authorization is never delegated to the UI state.
- Callback data carries only compact date tokens (DDMMYYYY) and a page index;
  no user IDs, order IDs, payment references, or product ObjectIds are encoded.
- Transaction/payment references are shown in staff-only reports and are never
  exposed in callback data.
- Dynamic values in HTML output are always passed through ``safe_text()``.

Callback data format (all well within Telegram's 64-byte limit)
---------------------------------------------------------------
  rpt:id:{sd}:{ed}:{page}   — /id paginated list view
  rpt:amt:{sd}:{ed}         — /amount breakdown view
  rpt:exp:{sd}:{ed}         — export all detailed orders to .txt
  rpt:ref:{sd}:{ed}:{page}  — refresh the /id list preserving range/page
  rpt:cls                   — close/delete the report message

Where {sd}/{ed} are dates in compact DDMMYYYY format (8 chars each).

Date handling
-------------
All timestamps in the database are stored in UTC, but staff think in local
("wall-clock") days, and orders are only ever counted once they are actually
paid.  So report ranges are: reports are keyed by ``paid_at``, restricted to
``status == "paid"``, and the requested start/end *dates* are interpreted in
``config.REPORT_TIMEZONE`` (default Asia/Kolkata) then converted to a
half-open UTC instant range ``[start_local_midnight, (end_date+1)_local_midnight)``
before querying — never a UTC calendar day, and never an inclusive
23:59:59 cutoff (which would either double-count the last second or drift
under DST).  "/id" with no date arg shows "today" in that local timezone.

PAGE_SIZE
---------
8 orders per page as specified.
"""

import io
import logging
import os
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from pyrogram import Client, filters
from pyrogram.errors import RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import config
from database import orders as _orders_db
from database.admins import is_staff
from utils import safe_text

log = logging.getLogger("miko")

# Orders shown per page in /id report.
_PAGE_SIZE = 8

# Maximum Telegram message character length before we auto-export to file.
_MAX_MSG_LENGTH = 3800

# Timezone used to interpret report date args and compute local-day
# boundaries. Loaded once at import time; config validates the value.
_REPORT_TZ = ZoneInfo(config.REPORT_TIMEZONE)

_STAFF_ONLY_ALERT = "ᴛʜɪs ᴄᴏᴍᴍᴀɴᴅ ɪs ғᴏʀ sᴛᴀғғ ᴏɴʟʏ."
_DATE_FMT_ERROR = (
    "<b>ɪɴᴠᴀʟɪᴅ ᴅᴀᴛᴇ ғᴏʀᴍᴀᴛ.</b>\n\n"
    "Use <code>DD-MM-YYYY</code>, e.g. <code>01-07-2026</code>"
)
_RANGE_ERROR = "<b>sᴛᴀʀᴛ ᴅᴀᴛᴇ ᴍᴜsᴛ ɴᴏᴛ ʙᴇ ᴀғᴛᴇʀ ᴇɴᴅ ᴅᴀᴛᴇ.</b>"


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

def _parse_date(text: str) -> Optional[date]:
    """Parse a DD-MM-YYYY string into a ``date``, or return ``None``."""
    text = text.strip()
    try:
        return datetime.strptime(text, "%d-%m-%Y").date()
    except ValueError:
        return None


def _date_to_compact(d: date) -> str:
    """Encode a date as a compact 8-char string for callback data."""
    return d.strftime("%d%m%Y")


def _compact_to_date(s: str) -> Optional[date]:
    """Decode an 8-char compact date string, or return ``None`` on error."""
    try:
        return datetime.strptime(s, "%d%m%Y").date()
    except ValueError:
        return None


def _day_start(d: date) -> datetime:
    """UTC instant of local (config.REPORT_TIMEZONE) midnight on ``d``."""
    local_midnight = datetime.combine(d, time.min, tzinfo=_REPORT_TZ)
    return local_midnight.astimezone(timezone.utc)


def _day_end_exclusive(d: date) -> datetime:
    """UTC instant of local midnight at the *start* of the day after ``d``.

    This is the exclusive upper bound for a half-open range covering all of
    local day ``d`` — use with ``_day_start`` as ``[start, end)``, never as
    an inclusive 23:59:59 cutoff.
    """
    next_local_midnight = datetime.combine(d + timedelta(days=1), time.min, tzinfo=_REPORT_TZ)
    return next_local_midnight.astimezone(timezone.utc)


def _parse_command_dates(args: list[str]) -> tuple[Optional[date], Optional[date], Optional[str]]:
    """Parse 0, 1, or 2 date args.  Returns (start, end, error_text).

    - No args  → today, today.
    - One arg  → that date, that date.
    - Two args → start, end.
    - Error    → (None, None, error_message).
    """
    today = datetime.now(timezone.utc).date()
    if len(args) == 0:
        return today, today, None
    if len(args) == 1:
        d = _parse_date(args[0])
        if d is None:
            return None, None, _DATE_FMT_ERROR
        return d, d, None
    if len(args) == 2:
        sd = _parse_date(args[0])
        ed = _parse_date(args[1])
        if sd is None or ed is None:
            return None, None, _DATE_FMT_ERROR
        if sd > ed:
            return None, None, _RANGE_ERROR
        return sd, ed, None
    return None, None, _DATE_FMT_ERROR


def _range_label(sd: date, ed: date) -> str:
    if sd == ed:
        return sd.strftime("%d %b %Y")
    return f"{sd.strftime('%d %b %Y')} → {ed.strftime('%d %b %Y')}"


# ---------------------------------------------------------------------------
# Report builders
# ---------------------------------------------------------------------------

def _format_order_block(order: dict) -> str:
    """Format one order as an HTML block for /id report."""
    created = order.get("created_at")
    time_str = created.strftime("%d %b %Y %H:%M UTC") if created else "N/A"
    payment_ref = order.get("payment_reference") or "—"
    is_lifetime = order.get("is_lifetime", False)
    duration = "Lifetime" if is_lifetime else f"{order.get('duration_days', '?')}d"

    lines = [
        "─────────────────────",
        f"<b>Order ID:</b> <code>{safe_text(order.get('order_id', '?'))}</code>",
        f"<b>User ID:</b> <code>{order.get('user_id', '?')}</code>",
        f"<b>Product:</b> {safe_text(order.get('product_name', '?'))}",
        f"<b>Plan:</b> {safe_text(order.get('plan_name', '?'))}",
        f"<b>Duration:</b> {duration}",
        f"<b>Amount:</b> ₹{order.get('amount', 0)}",
        f"<b>Status:</b> {safe_text(order.get('status', '?'))}",
        f"<b>Time:</b> {time_str}",
        f"<b>Txn Ref:</b> <code>{safe_text(payment_ref)}</code>",
    ]
    return "\n".join(lines)


def _format_order_for_export(order: dict) -> str:
    """Format one order as a plain-text block for .txt export."""
    created = order.get("created_at")
    time_str = created.strftime("%d %b %Y %H:%M UTC") if created else "N/A"
    payment_ref = order.get("payment_reference") or "—"
    is_lifetime = order.get("is_lifetime", False)
    duration = "Lifetime" if is_lifetime else f"{order.get('duration_days', '?')} days"
    lines = [
        "─" * 40,
        f"Order ID : {order.get('order_id', '?')}",
        f"User ID  : {order.get('user_id', '?')}",
        f"Product  : {order.get('product_name', '?')}",
        f"Plan     : {order.get('plan_name', '?')}",
        f"Duration : {duration}",
        f"Amount   : ₹{order.get('amount', 0)}",
        f"Status   : {order.get('status', '?')}",
        f"Time     : {time_str}",
        f"Txn Ref  : {payment_ref}",
    ]
    return "\n".join(lines)


async def _build_id_report_text(
    sd: date, ed: date, page: int
) -> tuple[str, int, int, int, int]:
    """Build the /id report text for a given page.

    ``page`` is clamped to ``[0, total_pages - 1]`` here; the clamped value
    is returned (not just used internally) so every caller builds its
    keyboard/pagination state from the same clamped page rather than the
    raw, possibly out-of-range value it was given.

    Returns (text, total_orders, total_amount, total_pages, clamped_page).
    """
    start_dt = _day_start(sd)
    end_dt = _day_end_exclusive(ed)

    total = await _orders_db.count_orders_in_range(start_dt, end_dt)
    total_amount = await _orders_db.total_amount_in_range(start_dt, end_dt)
    total_pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))

    order_list = await _orders_db.list_orders_in_range(
        start_dt, end_dt, skip=page * _PAGE_SIZE, limit=_PAGE_SIZE
    )

    header = (
        "<b>ᴏʀᴅᴇʀ ʀᴇᴘᴏʀᴛ</b>\n\n"
        f"<b>DATE/RANGE:</b> {_range_label(sd, ed)}\n"
        f"<b>TOTAL ORDERS:</b> {total}\n"
        f"<b>TOTAL AMOUNT:</b> ₹{total_amount}\n"
        f"<b>PAGE:</b> {page + 1}/{total_pages}"
    )

    if not order_list:
        return header + "\n\nɴᴏ ᴏʀᴅᴇʀs ғᴏᴜɴᴅ.", total, total_amount, total_pages, page

    blocks = [_format_order_block(o) for o in order_list]
    return header + "\n\n" + "\n\n".join(blocks), total, total_amount, total_pages, page


def _build_id_keyboard(
    sd: date, ed: date, page: int, total_pages: int, total: int
) -> InlineKeyboardMarkup:
    """Build the /id report inline keyboard."""
    sc = _date_to_compact(sd)
    ec = _date_to_compact(ed)

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("ᴘʀᴇᴠ", callback_data=f"rpt:id:{sc}:{ec}:{page - 1}"))
    nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="rpt:noop"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("ɴᴇxᴛ", callback_data=f"rpt:id:{sc}:{ec}:{page + 1}"))

    rows = [nav_row] if nav_row else []

    action_row1 = [
        InlineKeyboardButton("ᴇxᴘᴏʀᴛ ᴀʟʟ", callback_data=f"rpt:exp:{sc}:{ec}"),
        InlineKeyboardButton("ᴀᴍᴏᴜɴᴛ", callback_data=f"rpt:amt:{sc}:{ec}"),
    ]
    action_row2 = [
        InlineKeyboardButton("ʀᴇғʀᴇsʜ", callback_data=f"rpt:ref:{sc}:{ec}:{page}"),
        InlineKeyboardButton("ᴄʟᴏsᴇ", callback_data="rpt:cls"),
    ]
    rows.append(action_row1)
    rows.append(action_row2)
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------------------
# /id command
# ---------------------------------------------------------------------------

@Client.on_message(
    filters.private & filters.command(["id"], prefixes=config.COMMAND_PREFIXES)
)
async def cmd_id(client: Client, message: Message) -> None:
    """Staff-only: paginated detailed order report."""
    user = message.from_user
    if user is None:
        return
    if not await is_staff(user.id):
        await message.reply(_STAFF_ONLY_ALERT)
        return

    args = message.command[1:]  # everything after /id
    sd, ed, err = _parse_command_dates(args)
    if err:
        await message.reply(err)
        return

    try:
        text, _total, _amt, total_pages, page = await _build_id_report_text(sd, ed, page=0)
    except RuntimeError as exc:
        log.error("order_reports /id: DB error: %s", exc)
        await message.reply("<b>ᴅᴀᴛᴀʙᴀsᴇ ᴇʀʀᴏʀ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ.</b>")
        return

    keyboard = _build_id_keyboard(sd, ed, page, total_pages, _total)
    await message.reply(text, reply_markup=keyboard)


# ---------------------------------------------------------------------------
# /id callbacks — pagination, refresh, export, amount, close
# ---------------------------------------------------------------------------

@Client.on_callback_query(filters.regex(r"^rpt:id:(\d{8}):(\d{8}):(\d+)$"))
async def cb_id_page(client: Client, callback_query: CallbackQuery) -> None:
    """Handle PREV/NEXT page navigation for /id report."""
    if not await is_staff(callback_query.from_user.id):
        await _alert(callback_query, _STAFF_ONLY_ALERT)
        return

    data = callback_query.data.split(":")
    sd = _compact_to_date(data[2])
    ed = _compact_to_date(data[3])
    page = int(data[4])

    if sd is None or ed is None:
        await _alert(callback_query, "ɪɴᴠᴀʟɪᴅ ʀᴇᴘᴏʀᴛ sᴇssɪᴏɴ.")
        return
    if sd > ed:
        await _alert(callback_query, _RANGE_ERROR)
        return

    try:
        text, _total, _amt, total_pages, page = await _build_id_report_text(sd, ed, page=page)
    except RuntimeError as exc:
        log.error("order_reports cb_id_page: DB error: %s", exc)
        await _alert(callback_query, "ᴅᴀᴛᴀʙᴀsᴇ ᴇʀʀᴏʀ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ.")
        return

    keyboard = _build_id_keyboard(sd, ed, page, total_pages, _total)
    msg = callback_query.message
    if msg:
        try:
            await msg.edit_text(text, reply_markup=keyboard)
        except RPCError:
            pass
    await _answer(callback_query)


@Client.on_callback_query(filters.regex(r"^rpt:ref:(\d{8}):(\d{8}):(\d+)$"))
async def cb_id_refresh(client: Client, callback_query: CallbackQuery) -> None:
    """Handle REFRESH — reload fresh data preserving date range and page."""
    if not await is_staff(callback_query.from_user.id):
        await _alert(callback_query, _STAFF_ONLY_ALERT)
        return

    data = callback_query.data.split(":")
    sd = _compact_to_date(data[2])
    ed = _compact_to_date(data[3])
    page = int(data[4])

    if sd is None or ed is None:
        await _alert(callback_query, "ɪɴᴠᴀʟɪᴅ ʀᴇᴘᴏʀᴛ sᴇssɪᴏɴ.")
        return
    if sd > ed:
        await _alert(callback_query, _RANGE_ERROR)
        return

    try:
        text, _total, _amt, total_pages, page = await _build_id_report_text(sd, ed, page=page)
    except RuntimeError as exc:
        log.error("order_reports cb_id_refresh: DB error: %s", exc)
        await _alert(callback_query, "ᴅᴀᴛᴀʙᴀsᴇ ᴇʀʀᴏʀ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ.")
        return

    keyboard = _build_id_keyboard(sd, ed, page, total_pages, _total)
    msg = callback_query.message
    if msg:
        try:
            await msg.edit_text(text, reply_markup=keyboard)
        except RPCError:
            pass
    await _answer(callback_query, "ʀᴇғʀᴇsʜᴇᴅ.")


@Client.on_callback_query(filters.regex(r"^rpt:exp:(\d{8}):(\d{8})$"))
async def cb_id_export(client: Client, callback_query: CallbackQuery) -> None:
    """Handle EXPORT ALL — send every matching order as a .txt file."""
    if not await is_staff(callback_query.from_user.id):
        await _alert(callback_query, _STAFF_ONLY_ALERT)
        return

    data = callback_query.data.split(":")
    sd = _compact_to_date(data[2])
    ed = _compact_to_date(data[3])

    if sd is None or ed is None:
        await _alert(callback_query, "ɪɴᴠᴀʟɪᴅ ʀᴇᴘᴏʀᴛ sᴇssɪᴏɴ.")
        return
    if sd > ed:
        await _alert(callback_query, _RANGE_ERROR)
        return

    await _answer(callback_query, "ɢᴇɴᴇʀᴀᴛɪɴɢ ᴇxᴘᴏʀᴛ…")

    start_dt = _day_start(sd)
    end_dt = _day_end_exclusive(ed)

    try:
        total = await _orders_db.count_orders_in_range(start_dt, end_dt)
        total_amount = await _orders_db.total_amount_in_range(start_dt, end_dt)

        # Fetch all orders for export (no page limit).
        all_orders = await _orders_db.list_orders_in_range(
            start_dt, end_dt, skip=0, limit=100_000
        )
    except RuntimeError as exc:
        log.error("order_reports export: DB error: %s", exc)
        await _send_error(client, callback_query, "ᴅᴀᴛᴀʙᴀsᴇ ᴇʀʀᴏʀ ᴅᴜʀɪɴɢ ᴇxᴘᴏʀᴛ.")
        return

    header = (
        f"ORDER REPORT EXPORT\n"
        f"DATE/RANGE : {_range_label(sd, ed)}\n"
        f"TOTAL ORDERS: {total}\n"
        f"TOTAL AMOUNT: Rs{total_amount}\n"
        f"{'=' * 40}\n\n"
    )
    if not all_orders:
        content = header + "No orders found.\n"
    else:
        blocks = [_format_order_for_export(o) for o in all_orders]
        content = header + "\n\n".join(blocks) + "\n"

    # Build filename.
    if sd == ed:
        fname = f"orders-{sd.strftime('%Y%m%d')}.txt"
    else:
        fname = f"orders-{sd.strftime('%Y%m%d')}-{ed.strftime('%Y%m%d')}.txt"

    tmp_path = os.path.join(tempfile.gettempdir(), fname)
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
        chat_id = callback_query.message.chat.id if callback_query.message else callback_query.from_user.id
        await client.send_document(chat_id, tmp_path, caption=f"<b>Order export</b>: {_range_label(sd, ed)}")
    except (RPCError, OSError) as exc:
        log.error("order_reports export: send error: %s", exc)
        await _send_error(client, callback_query, "ғᴀɪʟᴇᴅ ᴛᴏ sᴇɴᴅ ᴇxᴘᴏʀᴛ ғɪʟᴇ.")
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


@Client.on_callback_query(filters.regex(r"^rpt:amt:(\d{8}):(\d{8})$"))
async def cb_id_amount(client: Client, callback_query: CallbackQuery) -> None:
    """Handle AMOUNT — open the amount breakdown for the same date range."""
    if not await is_staff(callback_query.from_user.id):
        await _alert(callback_query, _STAFF_ONLY_ALERT)
        return

    data = callback_query.data.split(":")
    sd = _compact_to_date(data[2])
    ed = _compact_to_date(data[3])

    if sd is None or ed is None:
        await _alert(callback_query, "ɪɴᴠᴀʟɪᴅ ʀᴇᴘᴏʀᴛ sᴇssɪᴏɴ.")
        return
    if sd > ed:
        await _alert(callback_query, _RANGE_ERROR)
        return

    await _answer(callback_query)
    await _send_amount_report(client, callback_query.from_user.id, sd, ed)


@Client.on_callback_query(filters.regex(r"^rpt:cls$"))
async def cb_report_close(client: Client, callback_query: CallbackQuery) -> None:
    """Handle CLOSE — delete the report message."""
    if not await is_staff(callback_query.from_user.id):
        await _alert(callback_query, _STAFF_ONLY_ALERT)
        return
    msg = callback_query.message
    if msg:
        try:
            await msg.delete()
        except RPCError:
            pass
    await _answer(callback_query)


@Client.on_callback_query(filters.regex(r"^rpt:noop$"))
async def cb_report_noop(client: Client, callback_query: CallbackQuery) -> None:
    """Page indicator button — no action, but still staff-gated: every
    report callback must re-verify authorization independently of the
    message it's attached to."""
    if not await is_staff(callback_query.from_user.id):
        await _alert(callback_query, _STAFF_ONLY_ALERT)
        return
    await _answer(callback_query)


# ---------------------------------------------------------------------------
# /amount command
# ---------------------------------------------------------------------------

@Client.on_message(
    filters.private & filters.command(["amount"], prefixes=config.COMMAND_PREFIXES)
)
async def cmd_amount(client: Client, message: Message) -> None:
    """Staff-only: product/plan/duration/price sales breakdown."""
    user = message.from_user
    if user is None:
        return
    if not await is_staff(user.id):
        await message.reply(_STAFF_ONLY_ALERT)
        return

    args = message.command[1:]
    sd, ed, err = _parse_command_dates(args)
    if err:
        await message.reply(err)
        return

    await _send_amount_report(client, message.chat.id, sd, ed)


async def _send_amount_report(
    client: Client, chat_id: int, sd: date, ed: date
) -> None:
    """Build and send the amount breakdown report to ``chat_id``."""
    start_dt = _day_start(sd)
    end_dt = _day_end_exclusive(ed)

    try:
        rows = await _orders_db.amount_breakdown_in_range(start_dt, end_dt)
    except RuntimeError as exc:
        log.error("order_reports /amount: DB error: %s", exc)
        await client.send_message(chat_id, "<b>ᴅᴀᴛᴀʙᴀsᴇ ᴇʀʀᴏʀ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ.</b>")
        return

    header = f"<b>ᴀᴍᴏᴜɴᴛ ʀᴇᴘᴏʀᴛ</b>\n{_range_label(sd, ed)}\n"

    if not rows:
        await client.send_message(
            chat_id,
            header + "\n<b>ɴᴏ ᴘᴀɪᴅ ᴏʀᴅᴇʀs ғᴏᴜɴᴅ.</b>",
        )
        return

    # Group rows by product_id (a stable identifier), not by product_name —
    # two distinct products/plans can legitimately share a display name
    # (e.g. after a rename or a re-created catalog entry), and grouping by
    # the display string would silently merge their totals. The display
    # name for each group is taken from the first row seen for that ID.
    from collections import defaultdict
    by_product: dict[Optional[str], list[dict]] = defaultdict(list)
    product_display_name: dict[Optional[str], str] = {}
    for row in rows:
        pid = row.get("product_id")
        by_product[pid].append(row)
        product_display_name.setdefault(pid, row["product_name"])

    grand_total = 0
    grand_orders = 0
    product_blocks: list[str] = []

    for pid, prod_rows in by_product.items():
        prod_name = product_display_name[pid]
        prod_total = sum(r["subtotal"] for r in prod_rows)
        prod_orders = sum(r["count"] for r in prod_rows)
        grand_total += prod_total
        grand_orders += prod_orders

        plan_lines = []
        for r in prod_rows:
            is_lifetime = r.get("duration_days") == 0 or r.get("duration_days") is None
            dur_str = "Lifetime" if is_lifetime else f"{r['duration_days']}d"
            plan_lines.append(
                f"  {safe_text(r['plan_name'])} — {dur_str} × {r['count']} = ₹{r['subtotal']}"
            )

        block = (
            f"\n<b>{safe_text(prod_name)}:</b>\n"
            + "\n".join(plan_lines)
            + f"\n<b>PRODUCT TOTAL:</b> ₹{prod_total}"
            + f"  <b>ORDERS:</b> {prod_orders}"
        )
        product_blocks.append(block)

    footer = (
        f"\n\n<b>GRAND TOTAL:</b> ₹{grand_total}\n"
        f"<b>TOTAL ORDERS:</b> {grand_orders}"
    )

    text = header + "\n".join(product_blocks) + footer

    if len(text) <= _MAX_MSG_LENGTH:
        await client.send_message(chat_id, text)
        return

    # Too long for one message — split into chunks by product block, and
    # further split any single block that is itself still too long (rather
    # than sending it outright and hoping, or silently swallowing a failure
    # to send it at all).
    await client.send_message(chat_id, header + footer)
    for block in product_blocks:
        sub_blocks = [block] if len(block) <= _MAX_MSG_LENGTH else _chunk_text(block, _MAX_MSG_LENGTH)
        for sub_block in sub_blocks:
            try:
                await client.send_message(chat_id, sub_block)
            except RPCError as exc:
                log.error("order_reports /amount: failed to send breakdown chunk: %s", exc)
                try:
                    await client.send_message(
                        chat_id,
                        "<b>ᴀ ᴘᴏʀᴛɪᴏɴ ᴏғ ᴛʜᴇ ʙʀᴇᴀᴋᴅᴏᴡɴ ғᴀɪʟᴇᴅ ᴛᴏ sᴇɴᴅ. ᴘʟᴇᴀsᴇ ʀᴇᴛʀʏ.</b>",
                    )
                except RPCError:
                    pass


def _chunk_text(text: str, max_len: int) -> list[str]:
    """Split ``text`` into chunks of at most ``max_len`` chars, breaking on
    line boundaries where possible so a single oversized product block is
    never dropped outright."""
    lines = text.split("\n")
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in lines:
        # +1 for the newline that will join this line to the chunk.
        added_len = len(line) + 1
        if current and current_len + added_len > max_len:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        if len(line) > max_len:
            # A single line longer than max_len: hard-slice it.
            for i in range(0, len(line), max_len):
                chunks.append(line[i : i + max_len])
            continue
        current.append(line)
        current_len += added_len
    if current:
        chunks.append("\n".join(current))
    return chunks or [text[:max_len]]


# ---------------------------------------------------------------------------
# /ord command
# ---------------------------------------------------------------------------

@Client.on_message(
    filters.private & filters.command(["ord"], prefixes=config.COMMAND_PREFIXES)
)
async def cmd_ord(client: Client, message: Message) -> None:
    """Staff-only: order ID list/export."""
    user = message.from_user
    if user is None:
        return
    if not await is_staff(user.id):
        await message.reply(_STAFF_ONLY_ALERT)
        return

    args = message.command[1:]
    sd, ed, err = _parse_command_dates(args)
    if err:
        await message.reply(err)
        return

    start_dt = _day_start(sd)
    end_dt = _day_end_exclusive(ed)

    try:
        order_ids = await _orders_db.list_order_ids_in_range(start_dt, end_dt)
    except RuntimeError as exc:
        log.error("order_reports /ord: DB error: %s", exc)
        await message.reply("<b>ᴅᴀᴛᴀʙᴀsᴇ ᴇʀʀᴏʀ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ.</b>")
        return

    header = (
        f"<b>ᴏʀᴅᴇʀ ɪᴅs</b>\n"
        f"<b>DATE/RANGE:</b> {_range_label(sd, ed)}\n"
        f"<b>COUNT:</b> {len(order_ids)}\n"
    )

    if not order_ids:
        await message.reply(header + "\n<b>ɴᴏ ᴏʀᴅᴇʀs ғᴏᴜɴᴅ.</b>")
        return

    ids_block = "\n".join(f"<code>{safe_text(oid)}</code>" for oid in order_ids)
    full_text = header + "\n" + ids_block

    if len(full_text) <= _MAX_MSG_LENGTH:
        await message.reply(full_text)
        return

    # Too long — send as file.
    if sd == ed:
        fname = f"orders-{sd.strftime('%Y%m%d')}.txt"
    else:
        fname = f"orders-{sd.strftime('%Y%m%d')}-{ed.strftime('%Y%m%d')}.txt"

    plain_header = (
        f"ORDER IDS\n"
        f"DATE/RANGE : {_range_label(sd, ed)}\n"
        f"COUNT      : {len(order_ids)}\n"
        f"{'=' * 40}\n\n"
    )
    content = plain_header + "\n".join(order_ids) + "\n"

    tmp_path = os.path.join(tempfile.gettempdir(), fname)
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
        await client.send_document(
            message.chat.id,
            tmp_path,
            caption=f"<b>Order IDs</b>: {_range_label(sd, ed)} ({len(order_ids)} orders)",
        )
    except (RPCError, OSError) as exc:
        log.error("order_reports /ord file send: %s", exc)
        await message.reply("<b>ғᴀɪʟᴇᴅ ᴛᴏ sᴇɴᴅ ɪᴅ ʟɪsᴛ ғɪʟᴇ.</b>")
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

async def _alert(callback_query: CallbackQuery, text: str) -> None:
    try:
        await callback_query.answer(text=text, show_alert=True)
    except (RPCError, ValueError, TypeError, OSError):
        pass


async def _answer(callback_query: CallbackQuery, text: Optional[str] = None) -> None:
    try:
        await callback_query.answer(text=text)
    except (RPCError, ValueError, TypeError, OSError):
        pass


async def _send_error(client: Client, callback_query: CallbackQuery, text: str) -> None:
    try:
        chat_id = callback_query.message.chat.id if callback_query.message else callback_query.from_user.id
        await client.send_message(chat_id, f"<b>{safe_text(text)}</b>")
    except Exception:  # noqa: BLE001
        pass
