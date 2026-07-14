"""Start Manager repository — MongoDB-backed configuration for /start.

Stores a single configuration document (singleton) that controls:
  - The start photo (custom file_id/URL, removed, or default config.START_PIC)
  - The start message template (custom or default hardcoded greeting)
  - An ordered list of custom buyer-facing start buttons

The Settings UI and /start renderer consult this module.  Pyrogram objects
are never constructed here -- callers receive plain dicts.
"""

import re
import secrets
from datetime import datetime, timezone
from html import escape
from typing import Any, Optional
from urllib.parse import urlparse

from pymongo.errors import PyMongoError

from database.db import get_collection

# ---------------------------------------------------------------- constants --

COLLECTION = "start_manager"
_SINGLETON_FILTER: dict[str, Any] = {"_id": "start_manager_config"}

# Photo states
PHOTO_DEFAULT = "default"   # no dynamic decision → use config.START_PIC
PHOTO_CUSTOM = "custom"     # use photo_value (file_id or validated URL)
PHOTO_REMOVED = "removed"   # admin explicitly removed photo → text-only

# Button types
BTN_BUY = "buy"
BTN_HELP = "help"
BTN_PRODUCT = "product"
BTN_URL = "url"
BTN_PRODUCT_DEMO = "product_demo"

VALID_BTN_TYPES = frozenset({BTN_BUY, BTN_HELP, BTN_PRODUCT, BTN_URL, BTN_PRODUCT_DEMO})

# Allowed placeholder names inside the custom message template
ALLOWED_PLACEHOLDERS = frozenset({"mention", "first_name", "bot_name"})

MAX_BUTTONS = 12
MAX_LABEL_LENGTH = 64
# Telegram caption limit is 1024 chars; text message limit is 4096.
# We cap at 1024 so the same template works regardless of whether a photo is shown.
MAX_MESSAGE_LENGTH = 1024

# Reproduces the current hardcoded /start greeting exactly; used when no
# custom message is configured.
DEFAULT_MESSAGE_TEMPLATE = (
    "<b>ʜᴇʟʟᴏ {mention}</b>\n\n"
    "<b>ɪ ᴀᴍ {bot_name}.</b>\n\n"
    "<b>ᴜsᴇ ᴛʜᴇ ʙᴜᴛᴛᴏɴs ʙᴇʟᴏᴡ ᴛᴏ ʙʀᴏᴡsᴇ ᴘʀᴇᴍɪᴜᴍ ᴘʟᴀɴs ᴏʀ ᴠɪᴇᴡ ʜᴇʟᴘ.</b>"
)

_PLACEHOLDER_RE = re.compile(r"\{([^}]+)\}")
_VALID_URL_SCHEMES = frozenset({"http", "https"})


# ------------------------------------------------------------------ helpers --

def _col():
    return get_collection(COLLECTION)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_btn_id() -> str:
    """6 lowercase hex chars — callback-safe, never a raw ObjectId."""
    return secrets.token_hex(3)


# ------------------------------------------------------------- validation --

def validate_url(url: str) -> tuple[bool, str]:
    """Validate a URL for use as a photo source or URL button target.

    Returns ``(True, "")`` on success, ``(False, error_message)`` on failure.
    """
    url = url.strip()
    if not url:
        return False, "URL cannot be empty."
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Invalid URL."
    if parsed.scheme not in _VALID_URL_SCHEMES:
        return False, "URL must start with http:// or https://."
    if not parsed.netloc:
        return False, "Invalid URL: missing domain."
    return True, ""


def validate_message_template(template: str) -> tuple[bool, str]:
    """Validate a custom start message template.

    Rules:
      - Must not be empty.
      - Must not exceed MAX_MESSAGE_LENGTH.
      - May only contain allowed placeholders: {mention}, {first_name}, {bot_name}.

    Returns ``(True, "")`` on success, ``(False, error_message)`` on failure.
    """
    if not template or not template.strip():
        return False, "Message cannot be empty."
    if len(template) > MAX_MESSAGE_LENGTH:
        return False, f"Message exceeds {MAX_MESSAGE_LENGTH} characters."
    unknown = [
        p for p in _PLACEHOLDER_RE.findall(template) if p not in ALLOWED_PLACEHOLDERS
    ]
    if unknown:
        bad = ", ".join(f"{{{p}}}" for p in unknown)
        return False, f"Unknown placeholder(s): {bad}. Allowed: {{mention}}, {{first_name}}, {{bot_name}}."
    return True, ""


def validate_button_label(label: str) -> tuple[bool, str]:
    """Validate a button label string.

    Returns ``(True, "")`` on success, ``(False, error_message)`` on failure.
    """
    if not label or not label.strip():
        return False, "Label cannot be empty."
    label = label.strip()
    if len(label) > MAX_LABEL_LENGTH:
        return False, f"Label exceeds {MAX_LABEL_LENGTH} characters."
    return True, ""


# ----------------------------------------------------------------- rendering --

def render_message_template(
    template: Optional[str],
    *,
    mention_html: str,
    first_name: str,
    bot_name: str,
) -> str:
    """Render the effective start message for a Telegram user.

    ``template`` is the raw custom template (may contain Telegram HTML tags).
    Pass ``None`` to use the default greeting.

    Dynamic values are substituted safely:
      - ``{mention}``    → already-safe HTML mention link (not re-escaped)
      - ``{first_name}`` → HTML-escaped first name
      - ``{bot_name}``   → HTML-escaped bot name
    """
    t = template if template is not None else DEFAULT_MESSAGE_TEMPLATE
    return (
        t.replace("{mention}", mention_html)
         .replace("{first_name}", escape(first_name))
         .replace("{bot_name}", escape(bot_name))
    )


# -------------------------------------------- config fetch / defaults --

async def get_start_config() -> dict[str, Any]:
    """Fetch the effective start configuration, applying defaults.

    Returns a dict with keys:
      - ``photo_state``  : PHOTO_DEFAULT | PHOTO_CUSTOM | PHOTO_REMOVED
      - ``photo_value``  : str | None  (file_id or URL when PHOTO_CUSTOM)
      - ``message``      : str | None  (None → use DEFAULT_MESSAGE_TEMPLATE)
      - ``buttons``      : list[dict]  (may be empty)
    """
    try:
        doc = await _col().find_one(_SINGLETON_FILTER)
    except PyMongoError as exc:
        raise RuntimeError("Failed to fetch start config.") from exc
    if doc is None:
        return {
            "photo_state": PHOTO_DEFAULT,
            "photo_value": None,
            "message": None,
            "buttons": [],
        }
    return {
        "photo_state": doc.get("photo_state", PHOTO_DEFAULT),
        "photo_value": doc.get("photo_value"),
        "message": doc.get("message"),
        "buttons": doc.get("buttons", []),
    }


# ------------------------------------------------------------ photo --

async def set_photo(value: str) -> None:
    """Set a custom start photo.

    ``value`` may be a Telegram ``file_id`` (opaque string) or a validated
    HTTP/HTTPS image URL.  Validation of URLs is the caller's responsibility;
    this function stores the value verbatim.
    """
    now = _now()
    try:
        await _col().update_one(
            _SINGLETON_FILTER,
            {"$set": {"photo_state": PHOTO_CUSTOM, "photo_value": value, "updated_at": now}},
            upsert=True,
        )
    except PyMongoError as exc:
        raise RuntimeError("Failed to set start photo.") from exc


async def remove_photo() -> None:
    """Explicitly remove the start photo (text-only mode).

    This is distinct from resetting to default: a removed photo makes /start
    send a text message; a default photo uses config.START_PIC.
    """
    now = _now()
    try:
        await _col().update_one(
            _SINGLETON_FILTER,
            {"$set": {"photo_state": PHOTO_REMOVED, "photo_value": None, "updated_at": now}},
            upsert=True,
        )
    except PyMongoError as exc:
        raise RuntimeError("Failed to remove start photo.") from exc


async def reset_photo() -> None:
    """Reset the photo to the default (config.START_PIC)."""
    now = _now()
    try:
        await _col().update_one(
            _SINGLETON_FILTER,
            {"$set": {"photo_state": PHOTO_DEFAULT, "photo_value": None, "updated_at": now}},
            upsert=True,
        )
    except PyMongoError as exc:
        raise RuntimeError("Failed to reset start photo.") from exc


# ----------------------------------------------------------- message --

async def set_message(template: str) -> None:
    """Store a custom start message template.

    The template must already be validated via ``validate_message_template``
    before calling this function.
    """
    now = _now()
    try:
        await _col().update_one(
            _SINGLETON_FILTER,
            {"$set": {"message": template, "updated_at": now}},
            upsert=True,
        )
    except PyMongoError as exc:
        raise RuntimeError("Failed to set start message.") from exc


async def reset_message() -> None:
    """Remove the custom message template, reverting to the default greeting."""
    now = _now()
    try:
        await _col().update_one(
            _SINGLETON_FILTER,
            {"$set": {"message": None, "updated_at": now}},
            upsert=True,
        )
    except PyMongoError as exc:
        raise RuntimeError("Failed to reset start message.") from exc


# -------------------------------------------------------------- buttons --

def _next_sort_order(buttons: list[dict]) -> int:
    if not buttons:
        return 0
    return max(b.get("sort_order", 0) for b in buttons) + 1


async def _get_buttons() -> list[dict]:
    config = await get_start_config()
    return config["buttons"]


async def add_button(
    label: str,
    btn_type: str,
    target: Optional[str] = None,
) -> dict[str, Any]:
    """Add a new custom start button and return its data dict.

    Validates:
      - ``label`` via ``validate_button_label``
      - ``btn_type`` against VALID_BTN_TYPES
      - ``target`` is required for ``product`` and ``url`` types
      - URL targets are validated via ``validate_url``
      - Maximum button count (MAX_BUTTONS)
    Raises ``ValueError`` on any validation failure.
    Raises ``RuntimeError`` on database failure.
    """
    ok, msg = validate_button_label(label)
    if not ok:
        raise ValueError(msg)
    label = label.strip()

    if btn_type not in VALID_BTN_TYPES:
        raise ValueError(f"Invalid button type: {btn_type!r}.")

    if btn_type in (BTN_PRODUCT, BTN_URL, BTN_PRODUCT_DEMO) and not target:
        raise ValueError(f"A target is required for type {btn_type!r}.")

    if btn_type == BTN_URL:
        ok, msg = validate_url(target)  # type: ignore[arg-type]
        if not ok:
            raise ValueError(msg)

    if btn_type in (BTN_BUY, BTN_HELP):
        target = None  # these types have no target

    buttons = await _get_buttons()
    if len(buttons) >= MAX_BUTTONS:
        raise ValueError(f"Maximum of {MAX_BUTTONS} buttons allowed.")

    # Generate a unique button ID
    existing_ids = {b["id"] for b in buttons}
    for _ in range(10):
        btn_id = _new_btn_id()
        if btn_id not in existing_ids:
            break
    else:
        raise RuntimeError("Could not generate a unique button ID.")

    btn: dict[str, Any] = {
        "id": btn_id,
        "label": label,
        "type": btn_type,
        "target": target,
        "enabled": True,
        "sort_order": _next_sort_order(buttons),
    }

    now = _now()
    try:
        await _col().update_one(
            _SINGLETON_FILTER,
            {"$push": {"buttons": btn}, "$set": {"updated_at": now}},
            upsert=True,
        )
    except PyMongoError as exc:
        raise RuntimeError("Failed to add button.") from exc

    return btn


def get_button_from_list(buttons: list[dict], button_id: str) -> Optional[dict]:
    """Find a button by its ID within an already-fetched buttons list."""
    for btn in buttons:
        if btn.get("id") == button_id:
            return btn
    return None


async def get_button(button_id: str) -> Optional[dict[str, Any]]:
    """Fetch a single button by ID from the config."""
    buttons = await _get_buttons()
    return get_button_from_list(buttons, button_id)


async def update_button_label(button_id: str, label: str) -> None:
    """Update a button's label. Validates label first."""
    ok, msg = validate_button_label(label)
    if not ok:
        raise ValueError(msg)
    label = label.strip()
    now = _now()
    try:
        result = await _col().update_one(
            {**_SINGLETON_FILTER, "buttons.id": button_id},
            {"$set": {"buttons.$.label": label, "updated_at": now}},
        )
    except PyMongoError as exc:
        raise RuntimeError("Failed to update button label.") from exc
    if result.matched_count == 0:
        raise ValueError(f"Button {button_id!r} not found.")


async def update_button_target(button_id: str, target: str) -> None:
    """Update a button's target (for product or url types). Validates URL targets."""
    btn = await get_button(button_id)
    if btn is None:
        raise ValueError(f"Button {button_id!r} not found.")
    if btn["type"] == BTN_URL:
        ok, msg = validate_url(target)
        if not ok:
            raise ValueError(msg)
    elif btn["type"] in (BTN_PRODUCT, BTN_PRODUCT_DEMO):
        if not target:
            raise ValueError("Product code cannot be empty.")
    else:
        raise ValueError(f"Button type {btn['type']!r} does not support a target.")
    now = _now()
    try:
        await _col().update_one(
            {**_SINGLETON_FILTER, "buttons.id": button_id},
            {"$set": {"buttons.$.target": target, "updated_at": now}},
        )
    except PyMongoError as exc:
        raise RuntimeError("Failed to update button target.") from exc


async def _set_button_field(button_id: str, field: str, value: Any) -> None:
    now = _now()
    try:
        result = await _col().update_one(
            {**_SINGLETON_FILTER, "buttons.id": button_id},
            {"$set": {f"buttons.$.{field}": value, "updated_at": now}},
        )
    except PyMongoError as exc:
        raise RuntimeError(f"Failed to update button {field}.") from exc
    if result.matched_count == 0:
        raise ValueError(f"Button {button_id!r} not found.")


async def enable_button(button_id: str) -> None:
    await _set_button_field(button_id, "enabled", True)


async def disable_button(button_id: str) -> None:
    await _set_button_field(button_id, "enabled", False)


async def remove_button(button_id: str) -> None:
    """Remove a button by ID."""
    now = _now()
    try:
        result = await _col().update_one(
            _SINGLETON_FILTER,
            {"$pull": {"buttons": {"id": button_id}}, "$set": {"updated_at": now}},
        )
    except PyMongoError as exc:
        raise RuntimeError("Failed to remove button.") from exc
    if result.matched_count == 0:
        raise ValueError(f"Button {button_id!r} not found.")


async def move_button_up(button_id: str) -> None:
    """Swap a button with the preceding one in sort_order."""
    buttons = await _get_buttons()
    sorted_btns = sorted(buttons, key=lambda b: b.get("sort_order", 0))
    idx = next((i for i, b in enumerate(sorted_btns) if b["id"] == button_id), None)
    if idx is None:
        raise ValueError(f"Button {button_id!r} not found.")
    if idx == 0:
        return  # already first
    _swap_sort_orders(sorted_btns, idx, idx - 1)
    await _save_buttons(sorted_btns)


async def move_button_down(button_id: str) -> None:
    """Swap a button with the following one in sort_order."""
    buttons = await _get_buttons()
    sorted_btns = sorted(buttons, key=lambda b: b.get("sort_order", 0))
    idx = next((i for i, b in enumerate(sorted_btns) if b["id"] == button_id), None)
    if idx is None:
        raise ValueError(f"Button {button_id!r} not found.")
    if idx == len(sorted_btns) - 1:
        return  # already last
    _swap_sort_orders(sorted_btns, idx, idx + 1)
    await _save_buttons(sorted_btns)


def _swap_sort_orders(buttons: list[dict], i: int, j: int) -> None:
    buttons[i]["sort_order"], buttons[j]["sort_order"] = (
        buttons[j]["sort_order"],
        buttons[i]["sort_order"],
    )


async def _save_buttons(buttons: list[dict]) -> None:
    now = _now()
    try:
        await _col().update_one(
            _SINGLETON_FILTER,
            {"$set": {"buttons": buttons, "updated_at": now}},
            upsert=True,
        )
    except PyMongoError as exc:
        raise RuntimeError("Failed to save button order.") from exc


# ------------------------------------------------- effective button data --

async def get_effective_buttons(*, check_products: bool = True) -> list[dict[str, Any]]:
    """Return normalized enabled buttons, omitting unavailable product targets.

    Each dict contains all stored button fields plus:
      ``callback_data``  : str | None  — for non-URL buttons
      ``url``            : str | None  — for URL buttons
      ``product_available`` : bool     — only meaningful for ``product`` type

    Buttons of type ``product`` whose target product is missing, deleted, or
    disabled are omitted from the result when ``check_products=True``.
    """
    buttons = await _get_buttons()
    enabled = sorted(
        [b for b in buttons if b.get("enabled", True)],
        key=lambda b: b.get("sort_order", 0),
    )

    result: list[dict[str, Any]] = []
    for btn in enabled:
        btn_type = btn.get("type", BTN_BUY)
        target = btn.get("target")
        entry = dict(btn)

        if btn_type == BTN_BUY:
            entry["callback_data"] = "buy:home"
            entry["url"] = None
            entry["product_available"] = True
        elif btn_type == BTN_HELP:
            entry["callback_data"] = "open_help"
            entry["url"] = None
            entry["product_available"] = True
        elif btn_type == BTN_URL:
            entry["callback_data"] = None
            entry["url"] = target
            entry["product_available"] = True
        elif btn_type == BTN_PRODUCT:
            if check_products and target:
                try:
                    from database.catalog import get_product_by_code
                    product = await get_product_by_code(target)
                    available = bool(
                        product and not product.get("deleted") and product.get("enabled")
                    )
                except Exception:
                    available = False
            else:
                available = bool(target)

            entry["product_available"] = available
            if not available:
                continue  # omit broken product buttons
            entry["callback_data"] = f"buy:product:{target}"
            entry["url"] = None
        elif btn_type == BTN_PRODUCT_DEMO:
            available = False
            if target:
                try:
                    from database.catalog import get_product_by_code, has_valid_enabled_demo
                    product = await get_product_by_code(target)
                    available = bool(
                        product
                        and not product.get("deleted")
                        and product.get("enabled")
                        and has_valid_enabled_demo(product)
                    )
                except Exception:
                    available = False

            entry["product_available"] = available
            if not available:
                continue  # omit broken/unavailable demo buttons

            demo = product["demo"]
            if demo["type"] == "url":
                entry["callback_data"] = None
                entry["url"] = demo["content"]
            else:
                entry["callback_data"] = f"buy:demo:{target}"
                entry["url"] = None
        else:
            continue  # unknown type — skip

        result.append(entry)

    return result
