"""Unit tests for database.start_manager.

Uses mongomock_motor (in-memory Motor-compatible client) and
pytest-asyncio. No real MongoDB or Telegram connection is used.
"""

import pytest
from unittest.mock import AsyncMock, patch

from database import start_manager as sm


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

async def _reset(mock_db):
    """Remove any singleton doc so each test starts clean."""
    await mock_db["start_manager"].delete_many({})


# --------------------------------------------------------------------------
# 1. Default configuration when no record exists
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_default_config_no_record(mock_db):
    await _reset(mock_db)
    cfg = await sm.get_start_config()
    assert cfg["photo_state"] == sm.PHOTO_DEFAULT
    assert cfg["photo_value"] is None
    assert cfg["message"] is None
    assert cfg["buttons"] == []


# --------------------------------------------------------------------------
# 2. Photo management
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_set_photo_file_id(mock_db):
    await _reset(mock_db)
    await sm.set_photo("AgAC...")
    cfg = await sm.get_start_config()
    assert cfg["photo_state"] == sm.PHOTO_CUSTOM
    assert cfg["photo_value"] == "AgAC..."


@pytest.mark.asyncio
async def test_set_photo_url(mock_db):
    await _reset(mock_db)
    await sm.set_photo("https://example.com/img.jpg")
    cfg = await sm.get_start_config()
    assert cfg["photo_state"] == sm.PHOTO_CUSTOM
    assert cfg["photo_value"] == "https://example.com/img.jpg"


@pytest.mark.asyncio
async def test_remove_photo(mock_db):
    await _reset(mock_db)
    await sm.set_photo("AgAC...")
    await sm.remove_photo()
    cfg = await sm.get_start_config()
    assert cfg["photo_state"] == sm.PHOTO_REMOVED
    assert cfg["photo_value"] is None


@pytest.mark.asyncio
async def test_reset_photo_to_default(mock_db):
    await _reset(mock_db)
    await sm.set_photo("AgAC...")
    await sm.reset_photo()
    cfg = await sm.get_start_config()
    assert cfg["photo_state"] == sm.PHOTO_DEFAULT
    assert cfg["photo_value"] is None


@pytest.mark.asyncio
async def test_remove_photo_distinct_from_default(mock_db):
    await _reset(mock_db)
    await sm.remove_photo()
    cfg = await sm.get_start_config()
    # REMOVED and DEFAULT are explicitly distinct states
    assert cfg["photo_state"] == sm.PHOTO_REMOVED
    assert cfg["photo_state"] != sm.PHOTO_DEFAULT


# --------------------------------------------------------------------------
# 3. Message template validation
# --------------------------------------------------------------------------

def test_validate_message_empty():
    ok, _ = sm.validate_message_template("")
    assert not ok


def test_validate_message_too_long():
    ok, _ = sm.validate_message_template("x" * (sm.MAX_MESSAGE_LENGTH + 1))
    assert not ok


def test_validate_message_allowed_placeholders():
    ok, msg = sm.validate_message_template(
        "Hello {mention}, I am {bot_name}. Your name is {first_name}."
    )
    assert ok, msg


def test_validate_message_unknown_placeholder():
    ok, msg = sm.validate_message_template("Hello {username}!")
    assert not ok
    assert "username" in msg


def test_validate_message_multiple_unknown_placeholders():
    ok, msg = sm.validate_message_template("{mention} {foo} {bar}")
    assert not ok
    assert "foo" in msg or "bar" in msg


def test_validate_message_no_placeholders_ok():
    ok, msg = sm.validate_message_template("Welcome to the bot!")
    assert ok, msg


# --------------------------------------------------------------------------
# 4. HTML escaping in render_message_template
# --------------------------------------------------------------------------

def test_render_default_template():
    result = sm.render_message_template(
        None,
        mention_html='<a href="tg://user?id=1">Alice</a>',
        first_name="Alice",
        bot_name="MyBot",
    )
    assert "Alice" in result
    assert "MyBot" in result


def test_render_escapes_first_name():
    result = sm.render_message_template(
        "Hello {first_name}",
        mention_html="<a>X</a>",
        first_name="<script>",
        bot_name="Bot",
    )
    assert "&lt;script&gt;" in result
    assert "<script>" not in result


def test_render_escapes_bot_name():
    result = sm.render_message_template(
        "{bot_name}",
        mention_html="<a>X</a>",
        first_name="Alice",
        bot_name="<evil>",
    )
    assert "&lt;evil&gt;" in result
    assert "<evil>" not in result


def test_render_mention_not_double_escaped():
    """The mention is already safe HTML; it must not be escaped again."""
    mention = '<a href="tg://user?id=42">Alice &amp; Bob</a>'
    result = sm.render_message_template(
        "{mention}",
        mention_html=mention,
        first_name="X",
        bot_name="Y",
    )
    assert mention in result


def test_render_custom_template():
    result = sm.render_message_template(
        "<b>Hi {first_name}!</b> Bot: {bot_name}",
        mention_html="<a>X</a>",
        first_name="Alice",
        bot_name="TestBot",
    )
    assert "<b>Hi Alice!</b>" in result
    assert "TestBot" in result


# --------------------------------------------------------------------------
# 5. Button add / read / edit / remove / enable / disable / reorder
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_add_buy_button(mock_db):
    await _reset(mock_db)
    btn = await sm.add_button("ʙᴜʏ", sm.BTN_BUY)
    assert btn["type"] == sm.BTN_BUY
    assert btn["target"] is None
    assert btn["enabled"] is True
    assert len(btn["id"]) == 6


@pytest.mark.asyncio
async def test_add_help_button(mock_db):
    await _reset(mock_db)
    btn = await sm.add_button("ʜᴇʟᴘ", sm.BTN_HELP)
    assert btn["type"] == sm.BTN_HELP
    assert btn["target"] is None


@pytest.mark.asyncio
async def test_add_url_button(mock_db):
    await _reset(mock_db)
    btn = await sm.add_button("Website", sm.BTN_URL, target="https://example.com")
    assert btn["type"] == sm.BTN_URL
    assert btn["target"] == "https://example.com"


@pytest.mark.asyncio
async def test_add_product_button(mock_db):
    await _reset(mock_db)
    btn = await sm.add_button("Premium", sm.BTN_PRODUCT, target="abc123")
    assert btn["type"] == sm.BTN_PRODUCT
    assert btn["target"] == "abc123"


@pytest.mark.asyncio
async def test_add_button_persisted(mock_db):
    await _reset(mock_db)
    await sm.add_button("ʙᴜʏ", sm.BTN_BUY)
    cfg = await sm.get_start_config()
    assert len(cfg["buttons"]) == 1


@pytest.mark.asyncio
async def test_enable_disable_button(mock_db):
    await _reset(mock_db)
    btn = await sm.add_button("ʙᴜʏ", sm.BTN_BUY)
    bid = btn["id"]
    await sm.disable_button(bid)
    fetched = await sm.get_button(bid)
    assert fetched["enabled"] is False
    await sm.enable_button(bid)
    fetched = await sm.get_button(bid)
    assert fetched["enabled"] is True


@pytest.mark.asyncio
async def test_remove_button(mock_db):
    await _reset(mock_db)
    btn = await sm.add_button("ʙᴜʏ", sm.BTN_BUY)
    bid = btn["id"]
    await sm.remove_button(bid)
    cfg = await sm.get_start_config()
    assert all(b["id"] != bid for b in cfg["buttons"])


@pytest.mark.asyncio
async def test_update_button_label(mock_db):
    await _reset(mock_db)
    btn = await sm.add_button("Old", sm.BTN_BUY)
    await sm.update_button_label(btn["id"], "New Label")
    fetched = await sm.get_button(btn["id"])
    assert fetched["label"] == "New Label"


@pytest.mark.asyncio
async def test_update_url_button_target(mock_db):
    await _reset(mock_db)
    btn = await sm.add_button("Link", sm.BTN_URL, target="https://a.com")
    await sm.update_button_target(btn["id"], "https://b.com")
    fetched = await sm.get_button(btn["id"])
    assert fetched["target"] == "https://b.com"


@pytest.mark.asyncio
async def test_button_reorder_up(mock_db):
    await _reset(mock_db)
    b1 = await sm.add_button("First", sm.BTN_BUY)
    b2 = await sm.add_button("Second", sm.BTN_HELP)
    # Move b2 up: b2 should now come before b1
    await sm.move_button_up(b2["id"])
    cfg = await sm.get_start_config()
    ordered = sorted(cfg["buttons"], key=lambda b: b["sort_order"])
    assert ordered[0]["id"] == b2["id"]
    assert ordered[1]["id"] == b1["id"]


@pytest.mark.asyncio
async def test_button_reorder_down(mock_db):
    await _reset(mock_db)
    b1 = await sm.add_button("First", sm.BTN_BUY)
    b2 = await sm.add_button("Second", sm.BTN_HELP)
    # Move b1 down: b1 should now come after b2
    await sm.move_button_down(b1["id"])
    cfg = await sm.get_start_config()
    ordered = sorted(cfg["buttons"], key=lambda b: b["sort_order"])
    assert ordered[0]["id"] == b2["id"]
    assert ordered[1]["id"] == b1["id"]


@pytest.mark.asyncio
async def test_move_up_first_button_noop(mock_db):
    """Moving the first button up must not raise and must leave order unchanged."""
    await _reset(mock_db)
    b1 = await sm.add_button("Only", sm.BTN_BUY)
    await sm.move_button_up(b1["id"])  # should be a no-op
    cfg = await sm.get_start_config()
    assert len(cfg["buttons"]) == 1


@pytest.mark.asyncio
async def test_move_down_last_button_noop(mock_db):
    await _reset(mock_db)
    b1 = await sm.add_button("Only", sm.BTN_BUY)
    await sm.move_button_down(b1["id"])  # no-op
    cfg = await sm.get_start_config()
    assert len(cfg["buttons"]) == 1


# --------------------------------------------------------------------------
# 6. Validation: invalid URL, excessive label, excessive count
# --------------------------------------------------------------------------

def test_validate_url_ok():
    ok, _ = sm.validate_url("https://example.com/path?q=1")
    assert ok


def test_validate_url_http_ok():
    ok, _ = sm.validate_url("http://example.com")
    assert ok


def test_validate_url_missing_scheme():
    ok, _ = sm.validate_url("example.com")
    assert not ok


def test_validate_url_wrong_scheme():
    ok, _ = sm.validate_url("ftp://example.com")
    assert not ok


def test_validate_url_javascript():
    ok, _ = sm.validate_url("javascript:alert(1)")
    assert not ok


def test_validate_url_empty():
    ok, _ = sm.validate_url("")
    assert not ok


def test_validate_label_ok():
    ok, _ = sm.validate_button_label("ʙᴜʏ")
    assert ok


def test_validate_label_empty():
    ok, _ = sm.validate_button_label("")
    assert not ok


def test_validate_label_too_long():
    ok, _ = sm.validate_button_label("x" * (sm.MAX_LABEL_LENGTH + 1))
    assert not ok


@pytest.mark.asyncio
async def test_max_button_count(mock_db):
    await _reset(mock_db)
    for i in range(sm.MAX_BUTTONS):
        await sm.add_button(f"Btn{i}", sm.BTN_BUY)
    with pytest.raises(ValueError, match="Maximum"):
        await sm.add_button("One too many", sm.BTN_BUY)


@pytest.mark.asyncio
async def test_url_button_requires_valid_url(mock_db):
    await _reset(mock_db)
    with pytest.raises(ValueError):
        await sm.add_button("Bad", sm.BTN_URL, target="not-a-url")


@pytest.mark.asyncio
async def test_product_button_requires_target(mock_db):
    await _reset(mock_db)
    with pytest.raises(ValueError):
        await sm.add_button("Premium", sm.BTN_PRODUCT)  # no target


@pytest.mark.asyncio
async def test_invalid_button_type(mock_db):
    await _reset(mock_db)
    with pytest.raises(ValueError):
        await sm.add_button("X", "mystery_type")


@pytest.mark.asyncio
async def test_remove_nonexistent_button_raises(mock_db):
    await _reset(mock_db)
    with pytest.raises(ValueError):
        await sm.remove_button("zzzzzz")


@pytest.mark.asyncio
async def test_update_label_nonexistent_raises(mock_db):
    await _reset(mock_db)
    with pytest.raises(Exception):
        await sm.update_button_label("zzzzzz", "New")


# --------------------------------------------------------------------------
# 7. Disabled / deleted / missing product targets in effective buttons
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_effective_buttons_skips_missing_product(mock_db):
    """A product button whose product does not exist must be omitted."""
    await _reset(mock_db)
    await sm.add_button("Premium", sm.BTN_PRODUCT, target="zzzzzz")

    async def fake_get(code):
        return None  # product not found

    with patch("database.catalog.get_product_by_code", new=AsyncMock(side_effect=fake_get)):
        result = await sm.get_effective_buttons()
    assert result == []


@pytest.mark.asyncio
async def test_effective_buttons_skips_deleted_product(mock_db):
    await _reset(mock_db)
    await sm.add_button("Premium", sm.BTN_PRODUCT, target="aaaaaa")

    async def fake_get(code):
        return {"code": code, "deleted": True, "enabled": False}

    with patch("database.catalog.get_product_by_code", new=AsyncMock(side_effect=fake_get)):
        result = await sm.get_effective_buttons()
    assert result == []


@pytest.mark.asyncio
async def test_effective_buttons_skips_disabled_product(mock_db):
    await _reset(mock_db)
    await sm.add_button("Premium", sm.BTN_PRODUCT, target="bbbbbb")

    async def fake_get(code):
        return {"code": code, "deleted": False, "enabled": False}

    with patch("database.catalog.get_product_by_code", new=AsyncMock(side_effect=fake_get)):
        result = await sm.get_effective_buttons()
    assert result == []


@pytest.mark.asyncio
async def test_effective_buttons_includes_enabled_product(mock_db):
    await _reset(mock_db)
    await sm.add_button("Premium", sm.BTN_PRODUCT, target="cccccc")

    async def fake_get(code):
        return {"code": code, "deleted": False, "enabled": True}

    with patch("database.catalog.get_product_by_code", new=AsyncMock(side_effect=fake_get)):
        result = await sm.get_effective_buttons()
    assert len(result) == 1
    assert result[0]["callback_data"] == "buy:product:cccccc"


@pytest.mark.asyncio
async def test_effective_buttons_disabled_button_omitted(mock_db):
    """Disabled buttons must not appear in effective buttons."""
    await _reset(mock_db)
    btn = await sm.add_button("ʙᴜʏ", sm.BTN_BUY)
    await sm.disable_button(btn["id"])
    result = await sm.get_effective_buttons(check_products=False)
    assert result == []


# --------------------------------------------------------------------------
# 8. No raw ObjectId / long payload in callback-facing data
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_button_id_is_short_hex(mock_db):
    await _reset(mock_db)
    btn = await sm.add_button("ʙᴜʏ", sm.BTN_BUY)
    bid = btn["id"]
    # Must be 6 lowercase hex chars
    assert len(bid) == 6
    assert all(c in "0123456789abcdef" for c in bid)


@pytest.mark.asyncio
async def test_effective_button_callback_data_is_short(mock_db):
    """callback_data must be short and not contain a raw MongoDB ObjectId."""
    await _reset(mock_db)
    await sm.add_button("ʙᴜʏ", sm.BTN_BUY)
    await sm.add_button("ʜᴇʟᴘ", sm.BTN_HELP)

    result = await sm.get_effective_buttons(check_products=False)
    for entry in result:
        cd = entry.get("callback_data")
        if cd:
            # Must fit within Telegram's 64-byte callback_data limit
            assert len(cd.encode()) <= 64
            # Must not look like a raw 24-char ObjectId
            assert len(cd) != 24 or not all(c in "0123456789abcdef" for c in cd)


@pytest.mark.asyncio
async def test_url_button_effective_data(mock_db):
    await _reset(mock_db)
    await sm.add_button("Site", sm.BTN_URL, target="https://example.com")
    result = await sm.get_effective_buttons(check_products=False)
    assert len(result) == 1
    assert result[0]["callback_data"] is None
    assert result[0]["url"] == "https://example.com"


# --------------------------------------------------------------------------
# 9. set_message / reset_message
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_set_and_reset_message(mock_db):
    await _reset(mock_db)
    await sm.set_message("Hello {mention}!")
    cfg = await sm.get_start_config()
    assert cfg["message"] == "Hello {mention}!"

    await sm.reset_message()
    cfg = await sm.get_start_config()
    assert cfg["message"] is None


@pytest.mark.asyncio
async def test_multiple_configs_coexist(mock_db):
    """Setting photo and message independently must not overwrite each other."""
    await _reset(mock_db)
    await sm.set_photo("AgAC...")
    await sm.set_message("Hi {mention}!")
    cfg = await sm.get_start_config()
    assert cfg["photo_state"] == sm.PHOTO_CUSTOM
    assert cfg["message"] == "Hi {mention}!"
