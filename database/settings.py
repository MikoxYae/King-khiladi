"""Global dynamic settings singleton: support contact + payment configuration.

Stored as one singleton document (``_id: "global"``). Updates always use a
targeted ``$set`` so unrelated fields are never overwritten.
"""

from datetime import datetime, timezone
from typing import Any, Optional

from pymongo.errors import PyMongoError

from database.db import get_collection

_SETTINGS_ID = "global"


_DEFAULTS: dict[str, Any] = {
    "_id": _SETTINGS_ID,
    "support_user_id": None,
    "support_username": None,
    "support_name": None,
    "upi_id": None,
    "payee_name": "Payee",
    "payment_api_key": None,
    "payments_enabled": False,
    "payment_mode": "automatic",
    "buy_poster_file_id": None,
    "buy_poster_file_unique_id": None,
    "updated_by": None,
    "updated_at": None,
}


def _settings():
    return get_collection("settings")


async def get_settings() -> dict[str, Any]:
    """Fetch the singleton settings document, creating it with defaults if missing."""
    try:
        doc = await _settings().find_one({"_id": _SETTINGS_ID})
        if doc is None:
            seed = dict(_DEFAULTS)
            seed["updated_at"] = datetime.now(timezone.utc)
            await _settings().update_one(
                {"_id": _SETTINGS_ID},
                {"$setOnInsert": seed},
                upsert=True,
            )
            doc = await _settings().find_one({"_id": _SETTINGS_ID})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch settings from the database.") from error

    return doc or dict(_DEFAULTS)


async def update_settings(fields: dict[str, Any], *, updated_by: int) -> None:
    """Targeted update of one or more settings fields. Never overwrites the
    whole document, so unrelated fields (e.g. the payment API key) are
    preserved when only the support contact changes, and vice versa."""
    fields = dict(fields)
    fields["updated_by"] = updated_by
    fields["updated_at"] = datetime.now(timezone.utc)

    try:
        await _settings().update_one(
            {"_id": _SETTINGS_ID},
            {"$set": fields},
            upsert=True,
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to update settings in the database.") from error


async def clear_support(*, updated_by: int) -> None:
    await update_settings(
        {"support_user_id": None, "support_username": None, "support_name": None},
        updated_by=updated_by,
    )


def is_payment_configured(settings_doc: dict[str, Any]) -> bool:
    """True once the VC Gateway API key and receiving UPI ID are set."""
    return bool(settings_doc.get("upi_id") and (settings_doc.get("payment_mode", "automatic") == "manual" or settings_doc.get("payment_api_key")))


def build_support_url(settings_doc: dict[str, Any]) -> Optional[str]:
    """Build the buyer-facing Telegram support link.

    A public username is preferred because ``https://t.me/<username>`` works
    reliably from inline-keyboard URL buttons across Telegram clients.  The
    numeric user ID is kept as a backwards-compatible fallback for existing
    installations and accounts without a public username.

    Importantly, a username no longer depends on ``support_user_id`` being
    populated.  Older code checked the ID first, which made a perfectly valid
    username-only support configuration look "not configured".
    """
    username = str(settings_doc.get("support_username") or "").strip().lstrip("@")
    if username:
        return f"https://t.me/{username}"

    support_user_id = settings_doc.get("support_user_id")
    if support_user_id:
        return f"tg://user?id={int(support_user_id)}"

    return None
