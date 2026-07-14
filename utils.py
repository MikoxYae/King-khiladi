"""Small reusable helpers shared across plugins."""

import re
from datetime import datetime, timezone
from html import escape, unescape
from typing import Optional
from zoneinfo import ZoneInfo

from pyrogram.types import User

import config

_TAG_RE = re.compile(r"<[^>]+>")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def safe_mention(user: User) -> str:
    """Build a safe HTML mention link for a user.

    Never trusts first_name/last_name/username as raw HTML -- everything is
    escaped before being embedded in a tag. This escaped value is for
    display purposes only (e.g. captions) -- it must never be written back
    into the database as the user's stored profile fields.
    """
    name = escape(user.first_name or "there")
    return f'<a href="tg://user?id={user.id}">{name}</a>'


def safe_text(value: Optional[str]) -> str:
    """HTML-escape an arbitrary display string before embedding it in HTML
    output (e.g. a dynamically fetched bot name, or an admin-entered name)."""
    return escape(value or "")


def html_to_plain_text(html_text: str) -> str:
    """Convert an HTML-formatted string into plain text.

    Used for contexts that do not render HTML, such as
    ``callback_query.answer(..., show_alert=True)``, which would otherwise
    display raw ``<b>`` tags to the user.
    """
    without_tags = _TAG_RE.sub("", html_text)
    return unescape(without_tags).strip()


def is_owner(user_id: int) -> bool:
    """The configured OWNER_ID always has full access."""
    return user_id == config.OWNER_ID


def is_maintenance_blocked(user_id: int) -> bool:
    """True when maintenance mode is on and the user is not staff.

    Owner and currently authorized admins may use the bot (in particular,
    Settings) during maintenance mode -- only normal users are blocked. The
    admin check is async (MongoDB-backed), so callers that already know a
    user is not the owner should additionally check
    ``database.admins.is_staff`` before treating a user as blocked.
    """
    return config.MAINTENANCE_MODE and not is_owner(user_id)


def clean_display_text(value: Optional[str], *, max_length: int = 64) -> Optional[str]:
    """Normalize and validate a short admin-supplied display string.

    Returns the cleaned value, or ``None`` when the input is blank, contains
    control characters, or exceeds ``max_length``. Callers must still
    HTML-escape the cleaned value before embedding it in any caption.
    """
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_length:
        return None
    if _CONTROL_CHAR_RE.search(cleaned):
        return None
    return cleaned


def mask_secret(value: Optional[str]) -> str:
    """Mask a sensitive value (e.g. a payment API key) for display."""
    if not value:
        return "ɴᴏᴛ sᴇᴛ"
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * 8}{value[-4:]}"


def mask_upi_id(value: Optional[str]) -> str:
    """Mask a UPI ID for display, e.g. ``ab****yz@bank``."""
    if not value:
        return "ɴᴏᴛ sᴇᴛ"

    at_index = value.find("@")
    if at_index <= 0:
        return mask_secret(value)

    local, domain = value[:at_index], value[at_index:]
    if len(local) <= 4:
        masked_local = (local[0] + "*" * max(len(local) - 1, 0)) if local else ""
    else:
        masked_local = f"{local[:2]}{'*' * 4}{local[-2:]}"
    return f"{masked_local}{domain}"


def mask_order_id(value: Optional[str]) -> str:
    """Mask an order ID for logs, e.g. ``PR-****-A1B2``.

    Order IDs embed the amount, user ID, and a creation timestamp
    (``PREFIX-AMOUNT-USERID-TIMESTAMP-RANDOM``, see ``database.orders``) --
    the full value must never be written to logs. Keeps only the leading
    prefix and the trailing random suffix, which is enough to correlate a
    support report with a specific order without exposing amount, user ID,
    or timing in log output.
    """
    if not value:
        return "ᴜɴᴋɴᴏᴡɴ"
    parts = value.split("-")
    if len(parts) < 2:
        return mask_secret(value)
    return f"{parts[0]}-****-{parts[-1]}"


def parse_positive_user_id(value: str) -> Optional[int]:
    """Parse a strictly positive integer Telegram user ID from raw text."""
    cleaned = value.strip()
    if not cleaned.isdigit():
        return None
    parsed = int(cleaned)
    return parsed if parsed > 0 else None


# ---------------------------------------------------------------------------
# Manual premium grant duration parsing (staff /addpremium)
# ---------------------------------------------------------------------------

_MANUAL_DURATION_RE = re.compile(r"^(\d{1,4})([dwmy])$")
_MANUAL_DURATION_DAY_MULTIPLIERS = {"d": 1, "w": 7, "m": 30, "y": 365}
_MANUAL_DURATION_MAX_DAYS = 3650 * 10  # sanity cap: 100 years


def parse_manual_duration(value: str) -> Optional[tuple[Optional[int], bool]]:
    """Parse a staff-supplied manual-grant duration string.

    Accepts ``"lifetime"`` (case-insensitive) or ``"<N><unit>"`` where
    ``unit`` is one of ``d`` (days) / ``w`` (weeks, ×7) / ``m`` (months,
    ×30) / ``y`` (years, ×365) and ``N`` is a positive integer, e.g.
    ``"30d"``, ``"2w"``, ``"6m"``, ``"1y"``.

    Returns ``(duration_days, is_lifetime)`` where ``duration_days`` is
    ``None`` when ``is_lifetime`` is ``True``. Returns ``None`` when the
    input matches neither accepted form, is non-positive, or exceeds a
    100-year sanity cap.
    """
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if cleaned == "lifetime":
        return None, True

    match = _MANUAL_DURATION_RE.match(cleaned)
    if not match:
        return None

    amount = int(match.group(1))
    if amount <= 0:
        return None
    unit = match.group(2)
    days = amount * _MANUAL_DURATION_DAY_MULTIPLIERS[unit]
    if days <= 0 or days > _MANUAL_DURATION_MAX_DAYS:
        return None
    return days, False


def format_manual_duration_label(duration_days: Optional[int], is_lifetime: bool) -> str:
    """Human-readable label for a parsed manual-grant duration."""
    if is_lifetime:
        return "Lifetime"
    return f"{duration_days} day(s)"


# ---------------------------------------------------------------------------
# Timezone display helper
# ---------------------------------------------------------------------------

_IST = ZoneInfo("Asia/Kolkata")


def format_ist(dt: Optional[datetime]) -> str:
    """Format a UTC-aware datetime as Indian Standard Time for buyer-facing display.

    All timestamps remain stored as UTC in MongoDB — this converts only at
    render time so the stored value is never mutated.  Returns ``"N/A"`` when
    ``dt`` is ``None``.  Naive datetimes are assumed to be UTC (the bot only
    writes UTC-aware timestamps, so a naive value signals a data anomaly and
    is handled defensively rather than crashed on).
    """
    if dt is None:
        return "N/A"
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_IST).strftime("%d %b %Y, %H:%M IST")
