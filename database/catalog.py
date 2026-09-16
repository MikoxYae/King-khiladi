"""Product & plan catalog repository -- the Buy menu managed via Settings.

Products and plans are soft-deleted only (``deleted: True``) so historical
orders and memberships keep valid references. Each product/plan gets a
short, random, callback-safe ``code`` used inside ``callback_data`` instead
of the raw ObjectId.
"""

import re
import secrets
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

from bson import ObjectId
from pymongo.errors import DuplicateKeyError, PyMongoError

from database.db import get_collection

_CODE_ATTEMPTS = 5

# ---------------------------------------------------------------- demo --

DEMO_TYPE_TEXT = "text"
DEMO_TYPE_URL = "url"
VALID_DEMO_TYPES = frozenset({DEMO_TYPE_TEXT, DEMO_TYPE_URL})

# Telegram caption limit is 1024 chars; the demo preview may be shown inside
# a photo caption (Settings card or buyer plan screen), so the same cap is
# used regardless of which message type ends up rendering it.
DEMO_MAX_TEXT_LENGTH = 1024
DEMO_MAX_LABEL_LENGTH = 64
DEMO_DEFAULT_BUTTON_TEXT = "ᴅᴇᴍᴏ"

# Buyer-facing product description shown below the product poster. It is
# stored as plain text and rendered through HTML-escaped blockquotes.
PRODUCT_DETAILS_MAX_LENGTH = 550

# http/https cover normal links; tg:// covers Telegram deep links (e.g. a
# t.me-style resolve link opened natively inside the client), matching the
# reference behaviour of a Demo button that opens a Telegram deep link.
_VALID_DEMO_URL_SCHEMES = frozenset({"http", "https", "tg"})


def validate_demo_text(text: str) -> tuple[bool, str]:
    """Validate demo text/instructions content.

    Returns ``(True, "")`` on success, ``(False, error_message)`` on failure.
    """
    if text is None or not text.strip():
        return False, "Demo text cannot be empty."
    if len(text) > DEMO_MAX_TEXT_LENGTH:
        return False, f"Demo text exceeds {DEMO_MAX_TEXT_LENGTH} characters."
    return True, ""


def validate_demo_url(url: str) -> tuple[bool, str]:
    """Validate a demo URL (http/https link or ``tg://`` deep link).

    Returns ``(True, "")`` on success, ``(False, error_message)`` on failure.
    """
    if url is None:
        return False, "URL cannot be empty."
    url = url.strip()
    if not url:
        return False, "URL cannot be empty."
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Invalid URL."
    if parsed.scheme not in _VALID_DEMO_URL_SCHEMES:
        return False, "URL must start with http://, https://, or tg://."
    if not parsed.netloc:
        return False, "Invalid URL: missing domain."
    return True, ""


def validate_demo_button_label(label: str) -> tuple[bool, str]:
    """Validate a demo button label.

    Returns ``(True, "")`` on success, ``(False, error_message)`` on failure.
    """
    if label is None or not label.strip():
        return False, "Button label cannot be empty."
    label = label.strip()
    if len(label) > DEMO_MAX_LABEL_LENGTH:
        return False, f"Button label exceeds {DEMO_MAX_LABEL_LENGTH} characters."
    return True, ""


def has_valid_enabled_demo(product: Optional[dict[str, Any]]) -> bool:
    """True when ``product`` has an enabled demo with non-empty content of a
    recognized type. Pure/synchronous -- safe to call on an already-fetched
    product document (e.g. from ``list_enabled_products``)."""
    if not product:
        return False
    demo = product.get("demo")
    if not demo or not demo.get("enabled"):
        return False
    if demo.get("type") not in VALID_DEMO_TYPES:
        return False
    return bool(demo.get("content"))


def _products():
    return get_collection("products")


def _plans():
    return get_collection("plans")


def _new_code() -> str:
    return secrets.token_hex(3)  # 6 lowercase hex chars -- short + callback-safe


async def _unique_code(collection) -> str:
    for _ in range(_CODE_ATTEMPTS):
        code = _new_code()
        existing = await collection.find_one({"code": code}, {"_id": 1})
        if existing is None:
            return code
    raise RuntimeError("Could not generate a unique code. Please try again.")


def _escape_regex(value: str) -> str:
    return re.escape(value)


# ---------------------------------------------------------------- products --

async def create_product(name: str, button_text: str, created_by: int) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    code = await _unique_code(_products())
    last = await _products().find_one(sort=[("sort_order", -1)])
    sort_order = (last["sort_order"] + 1) if last else 0

    document = {
        "code": code,
        "name": name,
        "button_text": button_text,
        "details_text": "",
        "details_html": "",
        "details_format": "plain",
        "poster_file_id": None,
        "poster_file_unique_id": None,
        "enabled": True,
        "deleted": False,
        "sort_order": sort_order,
        "created_by": created_by,
        "updated_by": created_by,
        "created_at": now,
        "updated_at": now,
    }
    try:
        result = await _products().insert_one(document)
    except DuplicateKeyError:
        raise RuntimeError("Product code collision. Please try again.") from None
    except PyMongoError as error:
        raise RuntimeError("Failed to create product.") from error

    document["_id"] = result.inserted_id
    return document


async def get_product_by_code(code: str) -> Optional[dict[str, Any]]:
    try:
        return await _products().find_one({"code": code})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch product.") from error


async def get_product_by_id(product_id: ObjectId) -> Optional[dict[str, Any]]:
    try:
        return await _products().find_one({"_id": product_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch product.") from error


async def find_active_product_by_name(name: str) -> Optional[dict[str, Any]]:
    """Case-insensitive lookup among non-deleted products, used to reject duplicates."""
    try:
        return await _products().find_one(
            {"deleted": False, "name": {"$regex": f"^{_escape_regex(name)}$", "$options": "i"}}
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to check for duplicate products.") from error


async def list_enabled_products() -> list[dict[str, Any]]:
    try:
        cursor = _products().find({"enabled": True, "deleted": False}).sort("sort_order", 1)
        return await cursor.to_list(length=200)
    except PyMongoError as error:
        raise RuntimeError("Failed to list products.") from error


async def list_all_products() -> list[dict[str, Any]]:
    try:
        cursor = _products().find({"deleted": False}).sort("sort_order", 1)
        return await cursor.to_list(length=500)
    except PyMongoError as error:
        raise RuntimeError("Failed to list products.") from error


async def count_enabled_products() -> int:
    try:
        return await _products().count_documents({"enabled": True, "deleted": False})
    except PyMongoError as error:
        raise RuntimeError("Failed to count products.") from error


async def update_product(product_id: ObjectId, fields: dict[str, Any], *, updated_by: int) -> None:
    fields = dict(fields)
    fields["updated_by"] = updated_by
    fields["updated_at"] = datetime.now(timezone.utc)
    try:
        await _products().update_one({"_id": product_id}, {"$set": fields})
    except PyMongoError as error:
        raise RuntimeError("Failed to update product.") from error


async def soft_delete_product(product_id: ObjectId, *, updated_by: int) -> None:
    await update_product(product_id, {"enabled": False, "deleted": True}, updated_by=updated_by)
    now = datetime.now(timezone.utc)
    try:
        await _plans().update_many(
            {"product_id": product_id},
            {"$set": {"enabled": False, "updated_by": updated_by, "updated_at": now}},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to disable plans for the removed product.") from error


# -------------------------------------------------------------------- plans --

async def create_plan(
    *,
    product_id: ObjectId,
    name: str,
    duration_days: int,
    is_lifetime: bool,
    price: int,
    created_by: int,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    code = await _unique_code(_plans())
    last = await _plans().find_one({"product_id": product_id}, sort=[("sort_order", -1)])
    sort_order = (last["sort_order"] + 1) if last else 0

    document = {
        "code": code,
        "product_id": product_id,
        "name": name,
        "duration_days": duration_days,
        "is_lifetime": is_lifetime,
        "price": price,
        "currency": "INR",
        # Backup protection is a PLAN-level entitlement.  Two plans under the
        # same product may therefore have different backup behaviour.
        "backup_enabled": False,
        "backup_channel": None,
        "enabled": True,
        "deleted": False,
        "sort_order": sort_order,
        "created_by": created_by,
        "updated_by": created_by,
        "created_at": now,
        "updated_at": now,
    }
    try:
        result = await _plans().insert_one(document)
    except DuplicateKeyError:
        raise RuntimeError("Plan code collision. Please try again.") from None
    except PyMongoError as error:
        raise RuntimeError("Failed to create plan.") from error

    document["_id"] = result.inserted_id
    return document


async def get_plan_by_code(code: str) -> Optional[dict[str, Any]]:
    try:
        return await _plans().find_one({"code": code})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch plan.") from error


async def get_plan_by_id(plan_id: ObjectId) -> Optional[dict[str, Any]]:
    try:
        return await _plans().find_one({"_id": plan_id})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch plan.") from error


async def list_enabled_plans(product_id: ObjectId) -> list[dict[str, Any]]:
    try:
        cursor = _plans().find(
            {"product_id": product_id, "enabled": True, "deleted": False}
        ).sort("sort_order", 1)
        return await cursor.to_list(length=200)
    except PyMongoError as error:
        raise RuntimeError("Failed to list plans.") from error


async def list_all_plans(product_id: ObjectId) -> list[dict[str, Any]]:
    try:
        cursor = _plans().find({"product_id": product_id, "deleted": False}).sort("sort_order", 1)
        return await cursor.to_list(length=500)
    except PyMongoError as error:
        raise RuntimeError("Failed to list plans.") from error


async def count_enabled_plans() -> int:
    """Count of enabled, non-deleted plans across all products."""
    try:
        return await _plans().count_documents({"enabled": True, "deleted": False})
    except PyMongoError as error:
        raise RuntimeError("Failed to count enabled plans.") from error


async def update_plan(plan_id: ObjectId, fields: dict[str, Any], *, updated_by: int) -> None:
    fields = dict(fields)
    fields["updated_by"] = updated_by
    fields["updated_at"] = datetime.now(timezone.utc)
    try:
        await _plans().update_one({"_id": plan_id}, {"$set": fields})
    except PyMongoError as error:
        raise RuntimeError("Failed to update plan.") from error


async def soft_delete_plan(plan_id: ObjectId, *, updated_by: int) -> None:
    await update_plan(plan_id, {"enabled": False, "deleted": True}, updated_by=updated_by)


async def set_plan_backup_channel(
    plan_id: ObjectId,
    channel_data: dict[str, Any],
    *,
    updated_by: int,
) -> None:
    """Enable backup access for one plan and save its backup channel.

    Backup configuration intentionally lives on ``plans`` rather than
    ``products`` so sibling plans can offer different entitlements.
    """
    plan = await get_plan_by_id(plan_id)
    if plan is None or plan.get("deleted"):
        raise RuntimeError("Plan not found.")
    await update_plan(
        plan_id,
        {"backup_enabled": True, "backup_channel": channel_data},
        updated_by=updated_by,
    )


async def remove_plan_backup_channel(plan_id: ObjectId, *, updated_by: int) -> None:
    """Disable future backup entitlement for one plan.

    Existing channel-access records are not revoked here.  A buyer who
    already received paid backup access keeps it until the membership/access
    lifecycle expires or staff removes the membership.
    """
    plan = await get_plan_by_id(plan_id)
    if plan is None or plan.get("deleted"):
        raise RuntimeError("Plan not found.")
    await update_plan(
        plan_id,
        {"backup_enabled": False, "backup_channel": None},
        updated_by=updated_by,
    )


# -------------------------------------------------------- product channel --

async def get_product_access_channel(product_id: ObjectId) -> Optional[dict[str, Any]]:
    """Return the ``access_channel`` sub-document for a product, or ``None``."""
    try:
        doc = await _products().find_one({"_id": product_id}, {"access_channel": 1})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch product access channel.") from error
    if doc is None:
        return None
    return doc.get("access_channel")


async def set_product_access_channel(
    product_id: ObjectId,
    channel_data: dict[str, Any],
    actor_id: int,
) -> None:
    """Set or replace the ``access_channel`` on a product.

    Verifies the product exists and is not deleted before saving.
    Uses an atomic ``$set`` so unrelated product fields are untouched.
    """
    product = await get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        raise RuntimeError("Product not found.")
    now = datetime.now(timezone.utc)
    try:
        await _products().update_one(
            {"_id": product_id},
            {"$set": {
                "access_channel": channel_data,
                "updated_by": actor_id,
                "updated_at": now,
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to set product access channel.") from error


async def remove_product_access_channel(product_id: ObjectId, actor_id: int) -> None:
    """Remove the ``access_channel`` from a product.

    Verifies the product exists and is not deleted before removing.
    Existing memberships that already snapshotted this channel are unaffected.
    """
    product = await get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        raise RuntimeError("Product not found.")
    now = datetime.now(timezone.utc)
    try:
        await _products().update_one(
            {"_id": product_id},
            {
                "$unset": {"access_channel": ""},
                "$set": {"updated_by": actor_id, "updated_at": now},
            },
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to remove product access channel.") from error


# --------------------------------------------------------- backup channel --

async def get_product_backup_channel(product_id: ObjectId) -> Optional[dict[str, Any]]:
    """Return the optional ``backup_channel`` sub-document for a product."""
    try:
        doc = await _products().find_one({"_id": product_id}, {"backup_channel": 1})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch product backup channel.") from error
    if doc is None:
        return None
    return doc.get("backup_channel")


async def set_product_backup_channel(
    product_id: ObjectId,
    channel_data: dict[str, Any],
    actor_id: int,
) -> None:
    """Set or replace a product's optional backup premium channel."""
    product = await get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        raise RuntimeError("Product not found.")
    now = datetime.now(timezone.utc)
    try:
        await _products().update_one(
            {"_id": product_id},
            {"$set": {
                "backup_channel": channel_data,
                "updated_by": actor_id,
                "updated_at": now,
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to set product backup channel.") from error


async def remove_product_backup_channel(product_id: ObjectId, actor_id: int) -> None:
    """Remove the optional ``backup_channel`` configuration from a product.

    Existing paid-user access records are intentionally retained until their
    memberships expire, so removing/reconfiguring Settings never destroys a
    buyer's already-paid entitlement unexpectedly.
    """
    product = await get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        raise RuntimeError("Product not found.")
    now = datetime.now(timezone.utc)
    try:
        await _products().update_one(
            {"_id": product_id},
            {
                "$unset": {"backup_channel": ""},
                "$set": {"updated_by": actor_id, "updated_at": now},
            },
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to remove product backup channel.") from error


# ------------------------------------------------------------ product demo --

async def get_product_demo(product_id: ObjectId) -> Optional[dict[str, Any]]:
    """Return the ``demo`` sub-document for a product, or ``None``.

    Isolated per product: a demo stored under one product's ``_id`` is never
    visible to, or affected by changes on, another product.
    """
    try:
        doc = await _products().find_one({"_id": product_id}, {"demo": 1})
    except PyMongoError as error:
        raise RuntimeError("Failed to fetch product demo.") from error
    if doc is None:
        return None
    return doc.get("demo")


async def set_product_demo(
    product_id: ObjectId,
    demo_data: dict[str, Any],
    actor_id: int,
) -> None:
    """Set or replace the ``demo`` sub-document on a product.

    Verifies the product exists and is not deleted before saving. Uses an
    atomic ``$set`` scoped to this product's ``_id`` only, so unrelated
    products and unrelated fields on this product are untouched.
    """
    product = await get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        raise RuntimeError("Product not found.")
    now = datetime.now(timezone.utc)
    try:
        await _products().update_one(
            {"_id": product_id},
            {"$set": {
                "demo": demo_data,
                "updated_by": actor_id,
                "updated_at": now,
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to set product demo.") from error


async def set_product_demo_enabled(product_id: ObjectId, enabled: bool, actor_id: int) -> None:
    """Toggle ``demo.enabled`` without touching the rest of the demo content."""
    product = await get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        raise RuntimeError("Product not found.")
    if not product.get("demo"):
        raise RuntimeError("No demo configured for this product.")
    now = datetime.now(timezone.utc)
    try:
        await _products().update_one(
            {"_id": product_id},
            {"$set": {
                "demo.enabled": enabled,
                "updated_by": actor_id,
                "updated_at": now,
            }},
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to update product demo status.") from error


async def remove_product_demo(product_id: ObjectId, actor_id: int) -> None:
    """Remove the ``demo`` sub-document from a product.

    Verifies the product exists and is not deleted before removing. Only the
    ``demo`` field is unset -- the product, its plans, access channel,
    orders, memberships, and historical snapshots are never touched.
    """
    product = await get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        raise RuntimeError("Product not found.")
    now = datetime.now(timezone.utc)
    try:
        await _products().update_one(
            {"_id": product_id},
            {
                "$unset": {"demo": ""},
                "$set": {"updated_by": actor_id, "updated_at": now},
            },
        )
    except PyMongoError as error:
        raise RuntimeError("Failed to remove product demo.") from error
