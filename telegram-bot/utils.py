"""Small reusable helpers shared across plugins."""

from html import escape
from typing import Optional

from pyrogram.types import User

import config


def safe_mention(user: User) -> str:
    """Build a safe HTML mention link for a user.

    Never trusts first_name/last_name/username as raw HTML -- everything is
    escaped before being embedded in a tag.
    """
    name = escape(user.first_name or "there")
    return f'<a href="tg://user?id={user.id}">{name}</a>'


def safe_first_name(user: User) -> str:
    return escape(user.first_name or "there")


def safe_last_name(user: User) -> Optional[str]:
    if not user.last_name:
        return None
    return escape(user.last_name)


def safe_username(user: User) -> Optional[str]:
    return user.username or None


def is_owner(user_id: int) -> bool:
    """Reusable owner check. There is no admin system -- only OWNER_ID."""
    return user_id == config.OWNER_ID


def is_maintenance_blocked(user_id: int) -> bool:
    """True when maintenance mode is on and the user is not the owner."""
    return config.MAINTENANCE_MODE and not is_owner(user_id)
