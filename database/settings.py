"""Global dynamic settings singleton: support contact + payment configuration.

Stored as one singleton document (``_id: "global"``). Updates always use a
targeted ``$set`` so unrelated fields are never overwritten.
"""

from datetime import datetime, timezone
from typing import Any, Optional

from pymongo.errors import PyMongoError

from database.db import get_collection

_SETTINGS_ID = "global"

SELLGRAM_UPI_ID = "paytm.s20gmbu@pty"
SELLGRAM_MERCHANT = "6ZTV7M"

_DEFAULTS: dict[str, Any] = {
    "_id": _SETTINGS_ID,
    "support_user_id": None,
    "support_username": None,
    "support_name": None,
    "upi_id": SELLGRAM_UPI_ID,
    "payee_name": None,
    "payment_api_key": None,
    # payment_merchant is optional -- only sent to the provider when configured.
    # Never shown to buyers; displayed masked in the Settings panel.
    "payment_merchant": SELLGRAM_MERCHANT,
    "payments_enabled": False,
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


async def apply_sellgram_profile(*, updated_by: int) -> None:
    """Apply the currently approved Sellgram UPI and merchant profile.

    Only these two fields are changed. Existing API key, payee name, payment
    enable state, users, plans and orders remain untouched.
    """
    await update_settings(
        {
            "upi_id": SELLGRAM_UPI_ID,
            "payment_merchant": SELLGRAM_MERCHANT,
        },
        updated_by=updated_by,
    )


async def clear_support(*, updated_by: int) -> None:
    await update_settings(
        {"support_user_id": None, "support_username": None, "support_name": None},
        updated_by=updated_by,
    )


def is_payment_configured(settings_doc: dict[str, Any]) -> bool:
    """True once UPI ID, payee name, and the payment API key are all set."""
    return bool(
        settings_doc.get("upi_id")
        and settings_doc.get("payee_name")
        and settings_doc.get("payment_api_key")
    )


def build_support_url(settings_doc: dict[str, Any]) -> Optional[str]:
    """Build a Telegram deep link to the configured support contact.

    Prefers a username link (works everywhere); falls back to a
    client-compatible ``tg://user?id=`` link when only the numeric ID is
    known. Returns ``None`` when support is not configured.
    """
    support_user_id = settings_doc.get("support_user_id")
    if not support_user_id:
        return None

    username = settings_doc.get("support_username")
    if username:
        return f"https://t.me/{username}"

    return f"tg://user?id={support_user_id}"
