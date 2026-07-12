"""Small reusable helpers shared across plugins."""

import re
from html import escape, unescape
from typing import Optional

from pyrogram.types import User

import config

_TAG_RE = re.compile(r"<[^>]+>")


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
    output (e.g. a dynamically fetched bot name)."""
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
    """Reusable owner check. There is no admin system -- only OWNER_ID."""
    return user_id == config.OWNER_ID


def is_maintenance_blocked(user_id: int) -> bool:
    """True when maintenance mode is on and the user is not the owner."""
    return config.MAINTENANCE_MODE and not is_owner(user_id)
