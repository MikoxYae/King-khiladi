"""Tests for plugins/order_reports.py -- timezone day boundaries, page
clamping, and staff gating on the "noop" callback."""

from datetime import date, timedelta

import pytest

import plugins.order_reports as order_reports
from database import orders as orders_db
from bson import ObjectId


@pytest.mark.asyncio
async def test_day_boundaries_are_local_not_utc_calendar_day():
    """23:30 local time (Asia/Kolkata, UTC+5:30) on July 1st is still July 1st
    locally, even though in UTC it is already July 1st 18:00 -- but the
    reverse case (near local midnight) is what actually distinguishes UTC
    calendar days from local ones. A local midnight-to-midnight window must
    convert to a UTC start time that is *before* UTC midnight of the same
    date, because Asia/Kolkata is ahead of UTC."""
    d = date(2026, 7, 1)
    start_utc = order_reports._day_start(d)
    end_utc = order_reports._day_end_exclusive(d)

    # Local midnight (00:00 IST) is 18:30 UTC on the *previous* day.
    assert start_utc.date() == date(2026, 6, 30)
    assert start_utc.hour == 18
    assert start_utc.minute == 30

    # Range must be exactly 24 hours and half-open.
    assert end_utc - start_utc == timedelta(days=1)


@pytest.mark.asyncio
async def test_build_id_report_text_clamps_and_returns_page(mock_db):
    start = order_reports._day_start(date(2026, 7, 1))
    docs = []
    for i in range(3):
        docs.append({
            "order_id": f"ord-{i}",
            "user_id": 1,
            "product_id": ObjectId(),
            "product_name": "P",
            "plan_id": ObjectId(),
            "plan_name": "Plan",
            "duration_days": 30,
            "amount": 10,
            "is_lifetime": False,
            "status": "paid",
            "created_at": start,
            "paid_at": start,
        })
    await mock_db["orders"].insert_many(docs)

    # Only 1 page exists (3 orders, page size 8) -- requesting page 5 must
    # clamp down to page 0, and that clamped value must be RETURNED, not
    # just used internally.
    text, total, amount, total_pages, page = await order_reports._build_id_report_text(
        date(2026, 7, 1), date(2026, 7, 1), page=5
    )
    assert page == 0
    assert total == 3
    assert total_pages == 1


@pytest.mark.asyncio
async def test_rpt_noop_callback_requires_staff(monkeypatch):
    calls = {"staff_checked": False, "alerted": False}

    async def fake_is_staff(user_id):
        calls["staff_checked"] = True
        return False

    monkeypatch.setattr(order_reports, "is_staff", fake_is_staff)

    class FakeUser:
        id = 999

    class FakeCallbackQuery:
        from_user = FakeUser()
        message = None

        async def answer(self, text=None, show_alert=False):
            calls["alerted"] = True

    await order_reports.cb_report_noop(client=None, callback_query=FakeCallbackQuery())

    assert calls["staff_checked"] is True
    assert calls["alerted"] is True


@pytest.mark.asyncio
async def test_send_error_uses_passed_client_not_private_message_client(monkeypatch):
    """Regression test: _send_error must use the handler's `client` argument,
    never `callback_query.message._client` (a private Pyrogram attribute)."""
    sent = {}

    class FakeClient:
        async def send_message(self, chat_id, text):
            sent["chat_id"] = chat_id
            sent["text"] = text

    class ExplodingClient:
        """Stand-in for callback_query.message._client -- if _send_error ever
        touches this, the test fails loudly instead of silently passing."""
        async def send_message(self, *a, **kw):
            raise AssertionError("must not use message._client")

    class FakeMessage:
        class chat:
            id = 42
        _client = ExplodingClient()

    class FakeUser:
        id = 1

    class FakeCallbackQuery:
        message = FakeMessage()
        from_user = FakeUser()

    await order_reports._send_error(FakeClient(), FakeCallbackQuery(), "oops")
    assert sent["chat_id"] == 42
