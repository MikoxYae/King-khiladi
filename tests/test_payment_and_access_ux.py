"""Tests for Prompt-4 payment & access UX changes.

Covers:
- ``format_ist``: UTC → Indian Standard Time display string
- ``_build_qr_caption``: sectioned layout, IST expiry, no raw "UTC" label
- ``_build_activated_caption``: thank-you heading, no "Payment Verified"
- ``FulfillmentResult``: structured dataclass from ``fulfill_paid_order``
- ``_send_activated_message``: deletes QR when ``channel_delivered``,
  edits/sends activation card otherwise
- Channel delivery message: contains ᴛʜᴀɴᴋ ʏᴏᴜ, small-caps labels, IST
- Delivery returning False on RPC failure (not raising)
- Support button: shown only when configured
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional
from unittest.mock import MagicMock

import pytest
from bson import ObjectId
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import RPCError

import config
from utils import format_ist
from database import catalog
from plugins.buy import (
    NO_PRODUCTS_ALERT_TEXT,
    _build_activated_caption,
    _build_qr_caption,
    _build_qr_keyboard,
    _build_verified_keyboard,
    _finalize_terminal_ui,
    buy_command,
)
from services.premium_service import FulfillmentResult


# ---------------------------------------------------------------------------
# format_ist
# ---------------------------------------------------------------------------

class TestFormatIst:
    def test_noon_utc_converts_to_ist(self):
        # 12:00 UTC = 17:30 IST (UTC+5:30)
        dt = datetime(2026, 7, 14, 12, 0, 0, tzinfo=timezone.utc)
        result = format_ist(dt)
        assert "17:30 IST" in result
        assert "14 Jul 2026" in result

    def test_midnight_utc_is_early_morning_ist(self):
        # 00:00 UTC = 05:30 IST
        dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        result = format_ist(dt)
        assert "05:30 IST" in result
        assert "01 Jan 2026" in result

    def test_none_returns_na(self):
        assert format_ist(None) == "N/A"

    def test_naive_datetime_treated_as_utc(self):
        # Naive datetime must produce the same result as the UTC-aware equivalent.
        naive = datetime(2026, 7, 14, 6, 30, 0)
        aware = datetime(2026, 7, 14, 6, 30, 0, tzinfo=timezone.utc)
        assert format_ist(naive) == format_ist(aware)

    def test_result_contains_no_raw_utc_label(self):
        dt = datetime(2026, 7, 14, 12, 0, 0, tzinfo=timezone.utc)
        assert "UTC" not in format_ist(dt)


# ---------------------------------------------------------------------------
# _build_qr_caption — sectioned layout
# ---------------------------------------------------------------------------

def _sample_order(*, lifetime: bool = False, with_expiry: bool = True) -> dict:
    return {
        "order_id": "PR-299-777-20260714-test",
        "product_name": "VIP Access",
        "plan_name": "1 Month",
        "is_lifetime": lifetime,
        "duration_days": 30,
        "amount": 299,
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=1) if with_expiry else None,
    }


class TestBuildQrCaption:
    def test_heading_appears_first(self):
        caption = _build_qr_caption(_sample_order())
        sections = caption.split("\n\n")
        assert "ᴘᴀʏᴍᴇɴᴛ ᴏʀᴅᴇʀ" in sections[0]

    def test_details_block_has_all_fields(self):
        caption = _build_qr_caption(_sample_order())
        sections = caption.split("\n\n")
        # Details are the second section (index 1)
        details = sections[1]
        assert "ᴏʀᴅᴇʀ ɪᴅ" in details
        assert "ᴘʀᴏᴅᴜᴄᴛ" in details
        assert "ᴘʟᴀɴ" in details
        assert "ᴀᴍᴏᴜɴᴛ" in details

    def test_expiry_shown_in_ist_not_utc(self):
        caption = _build_qr_caption(_sample_order(with_expiry=True))
        assert "IST" in caption
        assert "UTC" not in caption

    def test_no_expiry_omits_expiry_section(self):
        caption = _build_qr_caption(_sample_order(with_expiry=False))
        assert "ᴇxᴘɪʀᴇs" not in caption

    def test_lifetime_shows_lifetime_no_expiry_block(self):
        caption = _build_qr_caption(_sample_order(lifetime=True, with_expiry=False))
        assert "ʟɪғᴇᴛɪᴍᴇ" in caption
        assert "ᴇxᴘɪʀᴇs" not in caption

    def test_instruction_block_is_last_section(self):
        caption = _build_qr_caption(_sample_order())
        sections = caption.split("\n\n")
        last = sections[-1]
        # Payment instruction is last
        assert "UPI" in last or "sᴄᴀɴ" in last.lower() or "ᴠᴇʀɪғɪᴇᴅ" in last

    def test_at_least_three_sections_separated_by_blank_lines(self):
        caption = _build_qr_caption(_sample_order(with_expiry=True))
        # heading + details + expiry + instruction = 4 sections
        sections = [s for s in caption.split("\n\n") if s.strip()]
        assert len(sections) >= 3

    def test_no_raw_utc_in_any_case(self):
        for order in [_sample_order(), _sample_order(lifetime=True, with_expiry=False)]:
            assert "UTC" not in _build_qr_caption(order)


# ---------------------------------------------------------------------------
# _build_activated_caption
# ---------------------------------------------------------------------------

def _sample_claimed(*, lifetime: bool = False) -> dict:
    return {
        "order_id": "PR-299-777-20260714-claim",
        "product_name": "VIP Access",
        "plan_name": "1 Month",
        "is_lifetime": lifetime,
        "duration_days": 30,
        "amount": 299,
    }


class TestBuildActivatedCaption:
    def test_has_thank_you_heading(self):
        assert "ᴛʜᴀɴᴋ ʏᴏᴜ" in _build_activated_caption(_sample_claimed())

    def test_has_premium_activated_heading(self):
        assert "ᴘʀᴇᴍɪᴜᴍ ᴀᴄᴛɪᴠᴀᴛᴇᴅ" in _build_activated_caption(_sample_claimed())

    def test_no_payment_verified_heading(self):
        # The old heading must be gone
        assert "ᴘᴀʏᴍᴇɴᴛ ᴠᴇʀɪғɪᴇᴅ" not in _build_activated_caption(_sample_claimed())

    def test_activation_time_in_ist_not_utc(self):
        caption = _build_activated_caption(_sample_claimed())
        assert "IST" in caption
        assert "UTC" not in caption

    def test_lifetime_shows_lifetime(self):
        assert "ʟɪғᴇᴛɪᴍᴇ" in _build_activated_caption(_sample_claimed(lifetime=True))

    def test_has_at_least_three_sections(self):
        sections = [s for s in _build_activated_caption(_sample_claimed()).split("\n\n") if s.strip()]
        assert len(sections) >= 3

    def test_contains_product_and_order_details(self):
        caption = _build_activated_caption(_sample_claimed())
        assert "VIP Access" in caption
        assert "1 Month" in caption


# ---------------------------------------------------------------------------
# FulfillmentResult dataclass
# ---------------------------------------------------------------------------

class TestFulfillmentResult:
    def test_failure_defaults_both_channel_fields(self):
        r = FulfillmentResult(success=False)
        assert not r.has_channel
        assert not r.channel_delivered

    def test_success_with_channel_delivered(self):
        r = FulfillmentResult(success=True, has_channel=True, channel_delivered=True)
        assert r.success and r.has_channel and r.channel_delivered

    def test_success_no_channel(self):
        r = FulfillmentResult(success=True, has_channel=False, channel_delivered=False)
        assert r.success
        assert not r.has_channel

    def test_success_channel_but_not_delivered(self):
        r = FulfillmentResult(success=True, has_channel=True, channel_delivered=False)
        assert r.has_channel and not r.channel_delivered


# ---------------------------------------------------------------------------
# _send_activated_message: delete-or-edit logic
# ---------------------------------------------------------------------------

class _MonitorClient:
    """Minimal fake Pyrogram client for PaymentMonitor notification tests."""

    def __init__(self, *, delete_raises: Optional[Exception] = None):
        self.deleted: list[tuple] = []
        self.edited_captions: list[tuple] = []
        self.sent_messages: list[tuple] = []
        self._delete_raises = delete_raises

    async def delete_messages(self, *, chat_id, message_ids):
        if self._delete_raises:
            raise self._delete_raises
        self.deleted.append((chat_id, message_ids))

    async def edit_message_caption(self, *, chat_id, message_id, caption, reply_markup=None):
        self.edited_captions.append((chat_id, message_id, caption))

    async def send_message(self, user_id, text, reply_markup=None):
        self.sent_messages.append((user_id, text))

        class _Msg:
            class chat:
                id = user_id
            id = 99
        return _Msg()


def _claimed_order(**overrides) -> dict:
    base = {
        "_id": ObjectId(),
        "order_id": "PR-299-777-20260714-clm",
        "user_id": 777,
        "chat_id": 777,
        "message_id": 42,
        "product_name": "VIP",
        "plan_name": "1 Month",
        "is_lifetime": False,
        "duration_days": 30,
        "amount": 299,
    }
    base.update(overrides)
    return base


def _make_monitor(client):
    from services.payment_monitor import PaymentMonitor
    return PaymentMonitor(client, MagicMock())


@pytest.mark.asyncio
async def test_notification_deletes_qr_when_channel_delivered():
    """channel_delivered=True → QR is deleted, not edited, not DM-sent."""
    client = _MonitorClient()
    monitor = _make_monitor(client)
    result = FulfillmentResult(success=True, has_channel=True, channel_delivered=True)

    await monitor._send_activated_message(_claimed_order(), result)

    assert len(client.deleted) == 1
    assert client.deleted[0] == (777, 42)
    assert not client.edited_captions
    assert not client.sent_messages


@pytest.mark.asyncio
async def test_notification_edits_qr_when_no_channel():
    """has_channel=False → QR is edited with thank-you activation card."""
    client = _MonitorClient()
    monitor = _make_monitor(client)
    result = FulfillmentResult(success=True, has_channel=False, channel_delivered=False)

    await monitor._send_activated_message(_claimed_order(), result)

    assert not client.deleted
    assert len(client.edited_captions) == 1
    _, _, caption = client.edited_captions[0]
    assert "ᴛʜᴀɴᴋ ʏᴏᴜ" in caption
    assert "ᴘʀᴇᴍɪᴜᴍ ᴀᴄᴛɪᴠᴀᴛᴇᴅ" in caption
    assert "ᴘᴀʏᴍᴇɴᴛ ᴠᴇʀɪғɪᴇᴅ" not in caption
    assert "IST" in caption
    assert "UTC" not in caption


@pytest.mark.asyncio
async def test_notification_edits_qr_when_channel_delivery_failed():
    """has_channel=True but channel_delivered=False → still edits the QR card."""
    client = _MonitorClient()
    monitor = _make_monitor(client)
    result = FulfillmentResult(success=True, has_channel=True, channel_delivered=False)

    await monitor._send_activated_message(_claimed_order(), result)

    assert not client.deleted
    assert len(client.edited_captions) == 1
    _, _, caption = client.edited_captions[0]
    assert "ᴛʜᴀɴᴋ ʏᴏᴜ" in caption


@pytest.mark.asyncio
async def test_notification_sends_dm_when_no_stored_qr_reference():
    """No chat_id/message_id → fallback DM is sent with activation card."""
    client = _MonitorClient()
    monitor = _make_monitor(client)
    result = FulfillmentResult(success=True, has_channel=False, channel_delivered=False)

    await monitor._send_activated_message(
        _claimed_order(chat_id=None, message_id=None), result
    )

    assert not client.deleted
    assert not client.edited_captions
    assert len(client.sent_messages) == 1
    _, text = client.sent_messages[0]
    assert "ᴛʜᴀɴᴋ ʏᴏᴜ" in text


@pytest.mark.asyncio
async def test_notification_channel_delivered_delete_rpc_error_is_swallowed():
    """A delete_messages RPCError must not propagate; it is best-effort."""
    client = _MonitorClient(delete_raises=RPCError("MESSAGE_DELETE_FORBIDDEN"))
    monitor = _make_monitor(client)
    result = FulfillmentResult(success=True, has_channel=True, channel_delivered=True)

    # Must not raise
    await monitor._send_activated_message(_claimed_order(), result)


@pytest.mark.asyncio
async def test_notification_lifetime_activation_card():
    """Lifetime orders show 'ʟɪғᴇᴛɪᴍᴇ' in the edited activation card."""
    client = _MonitorClient()
    monitor = _make_monitor(client)
    result = FulfillmentResult(success=True, has_channel=False, channel_delivered=False)
    order = _claimed_order(is_lifetime=True, duration_days=None)

    await monitor._send_activated_message(order, result)

    assert client.edited_captions
    _, _, caption = client.edited_captions[0]
    assert "ʟɪғᴇᴛɪᴍᴇ" in caption


# ---------------------------------------------------------------------------
# QR expiry: delete-and-notify (5 minute TTL, restart via /start)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_expiry_deletes_qr_and_sends_start_again_message():
    """Full expiry deletes the stored QR message (never just edits it in
    place) and sends exactly one fresh DM telling the buyer to /start."""
    client = _MonitorClient()
    monitor = _make_monitor(client)
    order = _claimed_order(order_id="PR-299-777-20260714-exp")

    await monitor._delete_and_notify_expired(order)

    assert client.deleted == [(777, 42)]
    assert client.edited_captions == []
    assert len(client.sent_messages) == 1
    user_id, text = client.sent_messages[0]
    assert user_id == 777
    assert "/start" in text
    assert "ᴇxᴘɪʀᴇᴅ" in text


@pytest.mark.asyncio
async def test_expiry_notification_still_sent_when_delete_fails():
    """A delete_messages failure (e.g. already deleted) must not prevent the
    buyer from receiving the "start again" notification."""
    client = _MonitorClient(delete_raises=RPCError("MESSAGE_DELETE_FORBIDDEN"))
    monitor = _make_monitor(client)
    order = _claimed_order()

    await monitor._delete_and_notify_expired(order)

    assert len(client.sent_messages) == 1
    assert "/start" in client.sent_messages[0][1]


@pytest.mark.asyncio
async def test_expiry_notification_sent_even_without_stored_qr_reference():
    """No chat_id/message_id on the order → skip delete, still notify."""
    client = _MonitorClient()
    monitor = _make_monitor(client)
    order = _claimed_order(chat_id=None, message_id=None)

    await monitor._delete_and_notify_expired(order)

    assert client.deleted == []
    assert len(client.sent_messages) == 1


class _ManualCheckClient(_MonitorClient):
    """Same fake shape, reused for the manual "Check Payment" callback path
    (``plugins.buy._finalize_terminal_ui``) so background-monitor and
    manual-check expiry behavior are tested against the same fake."""


class _FakeQrMessage:
    """Minimal stand-in for the Pyrogram message the manual callback holds."""

    class chat:
        id = 777

    id = 42

    async def edit_caption(self, *, caption, reply_markup=None):
        raise AssertionError("expired QR must be deleted, not caption-edited")

    async def edit_text(self, *args, **kwargs):
        raise AssertionError("expired QR must be deleted, not text-edited")


@pytest.mark.asyncio
async def test_manual_check_expiry_deletes_qr_and_sends_start_again_message():
    """Manual "Check Payment" tap on an already-expired order must match the
    background monitor exactly: delete the QR, never edit it in place, and
    send one "/start" notification."""
    client = _ManualCheckClient()
    order = _claimed_order(order_id="PR-299-777-20260714-man")

    await _finalize_terminal_ui(client, _FakeQrMessage(), order, "expired")

    assert client.deleted == [(777, 42)]
    assert client.edited_captions == []
    assert len(client.sent_messages) == 1
    user_id, text = client.sent_messages[0]
    assert user_id == 777
    assert "/start" in text


# ---------------------------------------------------------------------------
# /buy command (opens the same product-selection screen as the ʙᴜʏ button)
# ---------------------------------------------------------------------------

class _FakeUser:
    id = 555


class _FakeCommandMessage:
    """Minimal stand-in for a Pyrogram ``Message`` used by ``buy_command``."""

    def __init__(self):
        self.from_user = _FakeUser()
        self.replies: list[tuple[str, object]] = []
        self.photo_replies: list[tuple[str, str, object]] = []

    async def reply_text(self, text, reply_markup=None):
        self.replies.append((text, reply_markup))

    async def reply_photo(self, photo, caption=None, reply_markup=None):
        self.photo_replies.append((photo, caption, reply_markup))


@pytest.mark.asyncio
async def test_buy_command_opens_product_selection_screen(mock_db):
    """``/buy`` must render the same product list as the ʙᴜʏ button, as a
    fresh photo message (matching /start) rather than an edit."""
    await catalog.create_product("Course A", "ᴄᴏᴜʀsᴇ ᴀ", created_by=1)
    message = _FakeCommandMessage()

    await buy_command(client=None, message=message)

    assert message.replies == []
    assert len(message.photo_replies) == 1
    photo, text, keyboard = message.photo_replies[0]
    assert photo == config.BUY_PIC
    assert "ᴄʜᴏᴏsᴇ ᴀ ᴘʀᴏᴅᴜᴄᴛ" in text
    button_texts = [button.text for row in keyboard.inline_keyboard for button in row]
    assert "ᴄᴏᴜʀsᴇ ᴀ" in button_texts


@pytest.mark.asyncio
async def test_buy_command_with_no_products_sends_alert_text(mock_db):
    """No enabled products -> a plain text alert, not a broken/empty menu."""
    message = _FakeCommandMessage()

    await buy_command(client=None, message=message)

    assert message.replies == [(NO_PRODUCTS_ALERT_TEXT, None)]


# ---------------------------------------------------------------------------
# Channel delivery message content
# ---------------------------------------------------------------------------

class _DeliveryClient:
    """Fake Pyrogram client for channel_service delivery-message tests."""

    def __init__(self, *, send_raises: Optional[Exception] = None):
        self.messages_sent: list[str] = []
        self._send_raises = send_raises

    async def get_chat_member(self, *a, **kw):
        class _M:
            status = ChatMemberStatus.MEMBER
        return _M()

    async def create_chat_invite_link(self, *a, **kw):
        class _L:
            invite_link = "https://t.me/joinchat/test-delivery"
        return _L()

    async def send_message(self, user_id, text, reply_markup=None):
        if self._send_raises:
            raise self._send_raises
        self.messages_sent.append(text)

        class _Msg:
            class chat:
                id = user_id
            id = 5
        return _Msg()


def _delivery_membership(user_id: int = 888, days: int = 30, lifetime: bool = False) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "_id": ObjectId(),
        "user_id": user_id,
        "product_id": ObjectId(),
        "plan_id": ObjectId(),
        "expires_at": now + timedelta(days=days),
        "is_lifetime": lifetime,
        "created_at": now,
    }


@pytest.mark.asyncio
async def test_delivery_message_starts_with_thank_you(mock_db):
    import services.channel_service as cs

    client = _DeliveryClient()
    delivered = await cs.deliver_product_channel_access(
        client,
        membership=_delivery_membership(),
        product_name="VIP",
        plan_name="1 Month",
        channel_data={"channel_id": -100111, "channel_title": "VIP"},
        settings_doc={},
        order_id="order-ty-1",
    )
    assert delivered is True
    assert len(client.messages_sent) == 1
    assert "ᴛʜᴀɴᴋ ʏᴏᴜ" in client.messages_sent[0]


@pytest.mark.asyncio
async def test_delivery_message_uses_ist_not_utc(mock_db):
    import services.channel_service as cs

    client = _DeliveryClient()
    await cs.deliver_product_channel_access(
        client,
        membership=_delivery_membership(user_id=889),
        product_name="VIP",
        plan_name="1 Month",
        channel_data={"channel_id": -100222, "channel_title": "VIP"},
        settings_doc={},
        order_id="order-ist-1",
    )
    assert len(client.messages_sent) == 1
    text = client.messages_sent[0]
    assert "IST" in text
    assert "UTC" not in text


@pytest.mark.asyncio
async def test_delivery_message_uses_small_caps_labels(mock_db):
    import services.channel_service as cs

    client = _DeliveryClient()
    await cs.deliver_product_channel_access(
        client,
        membership=_delivery_membership(user_id=890),
        product_name="VIP",
        plan_name="1 Month",
        channel_data={"channel_id": -100333, "channel_title": "VIP"},
        settings_doc={},
        order_id="order-sc-1",
    )
    assert len(client.messages_sent) == 1
    text = client.messages_sent[0]
    # Plain ASCII labels must be gone
    assert "Product:" not in text
    assert "Plan:" not in text
    assert "Valid Until:" not in text
    # Small-caps equivalents must be present
    assert "ᴘʀᴏᴅᴜᴄᴛ" in text
    assert "ᴘʟᴀɴ" in text
    assert "ᴠᴀʟɪᴅ ᴜɴᴛɪʟ" in text


@pytest.mark.asyncio
async def test_delivery_message_lifetime_shows_no_date(mock_db):
    import services.channel_service as cs

    client = _DeliveryClient()
    await cs.deliver_product_channel_access(
        client,
        membership=_delivery_membership(user_id=891, lifetime=True),
        product_name="VIP",
        plan_name="Lifetime",
        channel_data={"channel_id": -100444, "channel_title": "VIP"},
        settings_doc={},
        order_id="order-lft-1",
    )
    assert len(client.messages_sent) == 1
    text = client.messages_sent[0]
    assert "ʟɪғᴇᴛɪᴍᴇ" in text


@pytest.mark.asyncio
async def test_delivery_returns_false_on_send_rpc_error(mock_db):
    """If send_message raises RPCError, deliver_product_channel_access must
    return False (not raise) so premium activation is never rolled back."""
    import services.channel_service as cs

    client = _DeliveryClient(send_raises=RPCError("USER_IS_BLOCKED"))
    delivered = await cs.deliver_product_channel_access(
        client,
        membership=_delivery_membership(user_id=892),
        product_name="VIP",
        plan_name="1 Month",
        channel_data={"channel_id": -100555, "channel_title": "VIP"},
        settings_doc={},
        order_id="order-rpc-fail",
    )
    assert delivered is False


@pytest.mark.asyncio
async def test_delivery_with_support_url_includes_support_button(mock_db):
    """Support button is included when settings_doc has a support URL."""
    import services.channel_service as cs
    from database import settings as _settings_db

    captured_markups = []

    class _CapturingClient(_DeliveryClient):
        async def send_message(self, user_id, text, reply_markup=None):
            captured_markups.append(reply_markup)
            self.messages_sent.append(text)

            class _Msg:
                class chat:
                    id = user_id
                id = 6
            return _Msg()

    # Patch build_support_url to return a configured URL
    import unittest.mock as _mock
    with _mock.patch.object(_settings_db, "build_support_url", return_value="https://t.me/support"):
        client = _CapturingClient()
        await cs.deliver_product_channel_access(
            client,
            membership=_delivery_membership(user_id=893),
            product_name="VIP",
            plan_name="1 Month",
            channel_data={"channel_id": -100666, "channel_title": "VIP"},
            settings_doc={"support_username": "support"},
            order_id="order-supp-1",
        )

    assert captured_markups
    markup = captured_markups[0]
    all_buttons = [btn for row in markup.inline_keyboard for btn in row]
    support_buttons = [b for b in all_buttons if getattr(b, "url", None) == "https://t.me/support"]
    assert len(support_buttons) == 1


@pytest.mark.asyncio
async def test_delivery_without_support_url_omits_support_button(mock_db):
    """Support button is omitted when settings_doc has no support URL."""
    import services.channel_service as cs
    from database import settings as _settings_db
    import unittest.mock as _mock

    captured_markups = []

    class _CapturingClient(_DeliveryClient):
        async def send_message(self, user_id, text, reply_markup=None):
            captured_markups.append(reply_markup)
            self.messages_sent.append(text)

            class _Msg:
                class chat:
                    id = user_id
                id = 7
            return _Msg()

    with _mock.patch.object(_settings_db, "build_support_url", return_value=None):
        client = _CapturingClient()
        await cs.deliver_product_channel_access(
            client,
            membership=_delivery_membership(user_id=894),
            product_name="VIP",
            plan_name="1 Month",
            channel_data={"channel_id": -100777, "channel_title": "VIP"},
            settings_doc={},
            order_id="order-nosupp-1",
        )

    assert captured_markups
    markup = captured_markups[0]
    all_buttons = [btn for row in markup.inline_keyboard for btn in row]
    support_buttons = [b for b in all_buttons if getattr(b, "url", None) and "support" in getattr(b, "url", "")]
    assert len(support_buttons) == 0


# ---------------------------------------------------------------------------
# QR / verified keyboard: conditional support
# ---------------------------------------------------------------------------

class TestSupportButtonConditional:
    def test_qr_keyboard_includes_support_when_url_provided(self):
        order = {"lookup_code": "abcd1234"}
        kb = _build_qr_keyboard(order, support_url="https://t.me/support")
        urls = [btn.url for row in kb.inline_keyboard for btn in row if getattr(btn, "url", None)]
        assert any("support" in u for u in urls)

    def test_qr_keyboard_omits_support_when_none(self):
        order = {"lookup_code": "abcd1234"}
        kb = _build_qr_keyboard(order, support_url=None)
        urls = [btn.url for row in kb.inline_keyboard for btn in row if getattr(btn, "url", None)]
        assert not any("support" in u for u in urls)

    def test_verified_keyboard_has_support_when_configured(self):
        kb = _build_verified_keyboard(support_url="https://t.me/sup")
        assert kb is not None
        all_btns = [btn for row in kb.inline_keyboard for btn in row]
        assert any(getattr(b, "url", None) for b in all_btns)

    def test_verified_keyboard_is_none_when_unconfigured(self):
        assert _build_verified_keyboard(support_url=None) is None
