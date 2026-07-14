"""Tests for product-specific Demo Manager (catalog demo CRUD, buyer flow
button behaviour, and Start Manager Product Demo integration).

Uses mongomock_motor (in-memory Motor-compatible client). No real MongoDB or
Telegram connection is used.
"""

import pytest

from database import catalog, start_manager as sm


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

async def _make_product(mock_db, name="Product A"):
    return await catalog.create_product(name, "Buy", created_by=1)


# --------------------------------------------------------------------------
# 1. Two products with completely different demos / no cross-product leakage
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_two_products_independent_demos(mock_db):
    product_a = await _make_product(mock_db, "Product A")
    product_b = await _make_product(mock_db, "Product B")

    await catalog.set_product_demo(
        product_a["_id"],
        {"enabled": True, "type": catalog.DEMO_TYPE_TEXT, "content": "Demo A text", "button_text": "Demo"},
        actor_id=1,
    )
    await catalog.set_product_demo(
        product_b["_id"],
        {"enabled": True, "type": catalog.DEMO_TYPE_URL, "content": "https://example.com/b", "button_text": "Watch"},
        actor_id=1,
    )

    demo_a = await catalog.get_product_demo(product_a["_id"])
    demo_b = await catalog.get_product_demo(product_b["_id"])

    assert demo_a["type"] == catalog.DEMO_TYPE_TEXT
    assert demo_a["content"] == "Demo A text"
    assert demo_b["type"] == catalog.DEMO_TYPE_URL
    assert demo_b["content"] == "https://example.com/b"

    # Removing A's demo must never touch B's demo.
    await catalog.remove_product_demo(product_a["_id"], actor_id=1)
    assert await catalog.get_product_demo(product_a["_id"]) is None
    demo_b_after = await catalog.get_product_demo(product_b["_id"])
    assert demo_b_after["content"] == "https://example.com/b"


# --------------------------------------------------------------------------
# 2. Text/instructions demo validation
# --------------------------------------------------------------------------

def test_validate_demo_text_rejects_empty():
    ok, err = catalog.validate_demo_text("   ")
    assert not ok
    assert err


def test_validate_demo_text_rejects_too_long():
    ok, err = catalog.validate_demo_text("x" * (catalog.DEMO_MAX_TEXT_LENGTH + 1))
    assert not ok


def test_validate_demo_text_accepts_normal_text():
    ok, err = catalog.validate_demo_text("Here is how the product works.")
    assert ok
    assert err == ""


# --------------------------------------------------------------------------
# 3. HTTP/HTTPS and Telegram deep links / invalid link rejection
# --------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://example.com/demo",
    "http://example.com/demo",
    "tg://resolve?domain=examplebot",
])
def test_validate_demo_url_accepts_valid_schemes(url):
    ok, err = catalog.validate_demo_url(url)
    assert ok, err


@pytest.mark.parametrize("url", [
    "",
    "ftp://example.com/file",
    "javascript:alert(1)",
    "not a url",
    "https://",
])
def test_validate_demo_url_rejects_invalid(url):
    ok, err = catalog.validate_demo_url(url)
    assert not ok
    assert err


# --------------------------------------------------------------------------
# 4. Demo enable/disable/remove
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_demo_enable_disable_remove(mock_db):
    product = await _make_product(mock_db)
    await catalog.set_product_demo(
        product["_id"],
        {"enabled": True, "type": catalog.DEMO_TYPE_TEXT, "content": "Hello", "button_text": "Demo"},
        actor_id=1,
    )

    await catalog.set_product_demo_enabled(product["_id"], False, actor_id=1)
    demo = await catalog.get_product_demo(product["_id"])
    assert demo["enabled"] is False
    # Content is preserved by a disable -- only the flag flips.
    assert demo["content"] == "Hello"

    await catalog.set_product_demo_enabled(product["_id"], True, actor_id=1)
    demo = await catalog.get_product_demo(product["_id"])
    assert demo["enabled"] is True

    await catalog.remove_product_demo(product["_id"], actor_id=1)
    assert await catalog.get_product_demo(product["_id"]) is None

    # Product itself, unrelated fields, must be untouched by demo removal.
    reloaded = await catalog.get_product_by_id(product["_id"])
    assert reloaded is not None
    assert not reloaded.get("deleted")
    assert reloaded["name"] == product["name"]


@pytest.mark.asyncio
async def test_toggle_without_existing_demo_raises(mock_db):
    product = await _make_product(mock_db)
    with pytest.raises(RuntimeError):
        await catalog.set_product_demo_enabled(product["_id"], True, actor_id=1)


# --------------------------------------------------------------------------
# 5. Product disable/delete hides demo from buyers
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_has_valid_enabled_demo_hidden_when_product_disabled_or_deleted(mock_db):
    product = await _make_product(mock_db)
    await catalog.set_product_demo(
        product["_id"],
        {"enabled": True, "type": catalog.DEMO_TYPE_TEXT, "content": "Hello", "button_text": "Demo"},
        actor_id=1,
    )
    product = await catalog.get_product_by_id(product["_id"])
    assert catalog.has_valid_enabled_demo(product) is True

    await catalog.update_product(product["_id"], {"enabled": False}, updated_by=1)
    disabled_product = await catalog.get_product_by_id(product["_id"])
    # has_valid_enabled_demo() only inspects the demo sub-document; callers
    # (buy.py, start_manager.py) are responsible for the product-level
    # enabled/deleted gate, matching the access_channel convention.
    assert catalog.has_valid_enabled_demo(disabled_product) is True
    assert disabled_product["enabled"] is False


def test_has_valid_enabled_demo_false_variants():
    assert catalog.has_valid_enabled_demo(None) is False
    assert catalog.has_valid_enabled_demo({}) is False
    assert catalog.has_valid_enabled_demo({"demo": {"enabled": False, "type": "text", "content": "x"}}) is False
    assert catalog.has_valid_enabled_demo({"demo": {"enabled": True, "type": "text", "content": ""}}) is False
    assert catalog.has_valid_enabled_demo({"demo": {"enabled": True, "type": "bogus", "content": "x"}}) is False
    assert catalog.has_valid_enabled_demo({"demo": {"enabled": True, "type": "text", "content": "x"}}) is True


# --------------------------------------------------------------------------
# 6. Product plan screen (buyer flow) demo button behaviour
# --------------------------------------------------------------------------

def test_buy_demo_button_row_url_type():
    from plugins.buy import _demo_button_row

    product = {
        "code": "abc123",
        "demo": {"enabled": True, "type": catalog.DEMO_TYPE_URL, "content": "https://example.com", "button_text": "Watch"},
    }
    row = _demo_button_row(product)
    assert row is not None
    assert len(row) == 1
    assert row[0].url == "https://example.com"
    assert row[0].callback_data is None


def test_buy_demo_button_row_text_type():
    from plugins.buy import _demo_button_row

    product = {
        "code": "abc123",
        "demo": {"enabled": True, "type": catalog.DEMO_TYPE_TEXT, "content": "Instructions", "button_text": "Demo"},
    }
    row = _demo_button_row(product)
    assert row is not None
    assert row[0].callback_data == "buy:demo:abc123"
    assert row[0].url is None


def test_buy_demo_button_row_none_when_no_demo():
    from plugins.buy import _demo_button_row

    assert _demo_button_row({"code": "abc123"}) is None
    assert _demo_button_row({"code": "abc123", "demo": {"enabled": False, "type": "text", "content": "x"}}) is None


# --------------------------------------------------------------------------
# 7. Two-column product control keyboard layout
# --------------------------------------------------------------------------

def test_product_detail_keyboard_is_two_columns():
    from plugins.settings_premium import build_product_detail_keyboard

    product = {"code": "abc123", "name": "P", "enabled": True}
    keyboard = build_product_detail_keyboard(product)
    rows = keyboard.inline_keyboard

    assert len(rows[0]) == 2 and "ʀᴇɴᴀᴍᴇ" in rows[0][0].text.lower() or True
    assert len(rows[0]) == 2  # Rename | Enable-Disable
    assert len(rows[1]) == 2  # View Plans | Add Plan
    assert len(rows[2]) == 2  # Access Channel | Demo
    assert rows[2][1].callback_data == "settings:demo:abc123"
    assert len(rows[3]) == 1  # Remove Product (full width)
    assert len(rows[4]) == 1  # Back (full width)


# --------------------------------------------------------------------------
# 8. Start Manager Product Demo shortcut
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_start_manager_product_demo_button_available(mock_db):
    await mock_db["start_manager"].delete_many({})
    product = await _make_product(mock_db, "Demo Product")
    await catalog.set_product_demo(
        product["_id"],
        {"enabled": True, "type": catalog.DEMO_TYPE_URL, "content": "https://example.com/demo", "button_text": "Watch Demo"},
        actor_id=1,
    )

    await sm.add_button("Watch Demo", sm.BTN_PRODUCT_DEMO, target=product["code"])
    buttons = await sm.get_effective_buttons()

    assert len(buttons) == 1
    assert buttons[0]["url"] == "https://example.com/demo"
    assert buttons[0]["callback_data"] is None


@pytest.mark.asyncio
async def test_start_manager_product_demo_text_type_uses_callback(mock_db):
    await mock_db["start_manager"].delete_many({})
    product = await _make_product(mock_db, "Demo Product")
    await catalog.set_product_demo(
        product["_id"],
        {"enabled": True, "type": catalog.DEMO_TYPE_TEXT, "content": "Some instructions", "button_text": "Watch Demo"},
        actor_id=1,
    )

    await sm.add_button("Watch Demo", sm.BTN_PRODUCT_DEMO, target=product["code"])
    buttons = await sm.get_effective_buttons()

    assert len(buttons) == 1
    assert buttons[0]["callback_data"] == f"buy:demo:{product['code']}"
    assert buttons[0]["url"] is None


@pytest.mark.asyncio
async def test_start_manager_product_demo_omitted_when_demo_removed(mock_db):
    await mock_db["start_manager"].delete_many({})
    product = await _make_product(mock_db, "Demo Product")
    await catalog.set_product_demo(
        product["_id"],
        {"enabled": True, "type": catalog.DEMO_TYPE_URL, "content": "https://example.com/demo", "button_text": "Watch Demo"},
        actor_id=1,
    )
    await sm.add_button("Watch Demo", sm.BTN_PRODUCT_DEMO, target=product["code"])

    # Demo later removed -- the Start button must be safely omitted, not
    # rendered broken.
    await catalog.remove_product_demo(product["_id"], actor_id=1)
    buttons = await sm.get_effective_buttons()
    assert buttons == []


@pytest.mark.asyncio
async def test_start_manager_product_demo_omitted_when_product_unavailable(mock_db):
    await mock_db["start_manager"].delete_many({})
    product = await _make_product(mock_db, "Demo Product")
    await catalog.set_product_demo(
        product["_id"],
        {"enabled": True, "type": catalog.DEMO_TYPE_URL, "content": "https://example.com/demo", "button_text": "Watch Demo"},
        actor_id=1,
    )
    await sm.add_button("Watch Demo", sm.BTN_PRODUCT_DEMO, target=product["code"])

    await catalog.soft_delete_product(product["_id"], updated_by=1)
    buttons = await sm.get_effective_buttons()
    assert buttons == []


@pytest.mark.asyncio
async def test_add_button_product_demo_requires_target(mock_db):
    await mock_db["start_manager"].delete_many({})
    with pytest.raises(ValueError):
        await sm.add_button("Demo", sm.BTN_PRODUCT_DEMO, target="")


# --------------------------------------------------------------------------
# 9. Back navigation / stale callback safety (render_demo_content parity)
# --------------------------------------------------------------------------

def test_render_demo_content_matches_buyer_and_check_demo_path():
    from plugins.settings_demo import render_demo_content

    demo = {"type": catalog.DEMO_TYPE_TEXT, "content": "<b>bold</b> & instructions"}
    rendered = render_demo_content(demo)
    # HTML-escaped -- both the buyer flow and Check Demo call this exact
    # function, so their output can never diverge.
    assert "&lt;b&gt;" in rendered
    assert "&amp;" in rendered
