"""Tests for Part 04: single payment success notification.

Focus areas:
- Payment success edits the QR-code message and does NOT send a second DM.
- When the QR-message edit fails, exactly one fallback DM is sent.
- Payment success UI text contains no emoji (only small-caps unicode text).
- fulfill_paid_order does NOT call _notify_user (it has been removed).
"""

import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, call, patch

from pyrogram.errors import MessageNotModified, RPCError

from services.payment_api import PaymentStatusResult
from services.payment_monitor import PaymentMonitor


def _make_monitor():
    """Helper: build a PaymentMonitor with mocked client and api_client."""
    client = MagicMock()
    client.send_message = AsyncMock(return_value=None)
    client.edit_message_caption = AsyncMock(return_value=None)

    api_client = MagicMock()
    api_client.is_open = True
    api_client.check_status = AsyncMock()

    monitor = PaymentMonitor(client, api_client)
    return monitor, client, api_client


def _make_paid_order(*, chat_id=100, message_id=200) -> dict:
    """Build a realistic paid order suitable for _validate_and_claim."""
    return {
        "_id": "oid1",
        "order_id": "ORD-NOTIF-1",
        "user_id": 42,
        "amount": 99,
        "chat_id": chat_id,
        "message_id": message_id,
        "product_name": "Netflix",
        "plan_name": "Monthly",
        "is_lifetime": False,
        "duration_days": 30,
        "product_id": "prod-1",
        "product_code": "abc123",
        "plan_id": "plan-1",
        "plan_code": "p1",
        "plan_name": "Monthly",
    }


class SingleNotificationTests(unittest.IsolatedAsyncioTestCase):
    """Payment success produces exactly ONE user-facing notification."""

    async def test_success_edits_qr_and_sends_no_second_dm(self) -> None:
        """edit_message_caption must be called; send_message must NOT be called."""
        monitor, client, _ = _make_monitor()
        order = _make_paid_order()

        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-NOTIF-1",
            provider_amount=Decimal("99"),
            payment_reference="TXN-1",
        )

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock):
            mock_orders.is_payment_reference_used = AsyncMock(return_value=False)
            mock_orders.claim_as_paid = AsyncMock(return_value=order)

            accepted = await monitor._validate_and_claim(order, result)

        self.assertTrue(accepted)
        client.edit_message_caption.assert_awaited_once()
        client.send_message.assert_not_awaited()

    async def test_edit_failure_sends_exactly_one_fallback_dm(self) -> None:
        """When edit fails (RPCError), exactly one send_message call is made."""
        monitor, client, _ = _make_monitor()
        order = _make_paid_order()

        client.edit_message_caption = AsyncMock(side_effect=RPCError("MESSAGE_ID_INVALID"))

        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-NOTIF-1",
            provider_amount=Decimal("99"),
            payment_reference="TXN-2",
        )

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock):
            mock_orders.is_payment_reference_used = AsyncMock(return_value=False)
            mock_orders.claim_as_paid = AsyncMock(return_value=order)

            accepted = await monitor._validate_and_claim(order, result)

        self.assertTrue(accepted)
        client.edit_message_caption.assert_awaited_once()
        # Exactly ONE fallback DM sent.
        self.assertEqual(client.send_message.await_count, 1)

    async def test_message_not_modified_does_not_trigger_fallback(self) -> None:
        """MessageNotModified is a no-op, not an error -- no fallback DM sent."""
        monitor, client, _ = _make_monitor()
        order = _make_paid_order()

        client.edit_message_caption = AsyncMock(side_effect=MessageNotModified(""))

        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-NOTIF-1",
            provider_amount=Decimal("99"),
            payment_reference="TXN-3",
        )

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock):
            mock_orders.is_payment_reference_used = AsyncMock(return_value=False)
            mock_orders.claim_as_paid = AsyncMock(return_value=order)

            accepted = await monitor._validate_and_claim(order, result)

        self.assertTrue(accepted)
        client.send_message.assert_not_awaited()

    async def test_no_chat_id_sends_exactly_one_dm_not_edit(self) -> None:
        """When no QR-message reference exists (chat_id=None), one DM is sent."""
        monitor, client, _ = _make_monitor()
        order = _make_paid_order(chat_id=None, message_id=None)

        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-NOTIF-1",
            provider_amount=Decimal("99"),
            payment_reference="TXN-4",
        )

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock):
            mock_orders.is_payment_reference_used = AsyncMock(return_value=False)
            mock_orders.claim_as_paid = AsyncMock(return_value=order)

            accepted = await monitor._validate_and_claim(order, result)

        self.assertTrue(accepted)
        client.edit_message_caption.assert_not_awaited()
        self.assertEqual(client.send_message.await_count, 1)


class NoEmojiInSuccessTextTests(unittest.IsolatedAsyncioTestCase):
    """Payment success UI text must not contain emoji (Part 04, Fix 3)."""

    async def _capture_notification_text(self, chat_id=100, message_id=200) -> str:
        monitor, client, _ = _make_monitor()
        sent_texts: list[str] = []

        async def _capture_edit(**kwargs):
            sent_texts.append(kwargs.get("caption", ""))

        async def _capture_send(*args, **kwargs):
            sent_texts.append(args[1] if len(args) > 1 else kwargs.get("text", ""))

        client.edit_message_caption = AsyncMock(side_effect=lambda **kw: _capture_edit(**kw))
        client.send_message = AsyncMock(side_effect=lambda *a, **kw: _capture_send(*a, **kw))

        order = _make_paid_order(chat_id=chat_id, message_id=message_id)
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-NOTIF-1",
            provider_amount=Decimal("99"),
            payment_reference="TXN-EMOJI",
        )

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock):
            mock_orders.is_payment_reference_used = AsyncMock(return_value=False)
            mock_orders.claim_as_paid = AsyncMock(return_value=order)
            await monitor._validate_and_claim(order, result)

        return " ".join(sent_texts)

    async def test_no_emoji_in_payment_success_text(self) -> None:
        """All characters in the success notification must be non-emoji BMP characters
        (or HTML tags). Check specifically for common emoji Unicode ranges."""
        text = await self._capture_notification_text()
        # Check for common emoji blocks: Emoticons (1F600-1F64F), Misc Symbols (1F300-1F5FF),
        # Transport (1F680-1F6FF), Supplemental (1F900-1F9FF), Symbols (2600-26FF), etc.
        for char in text:
            code = ord(char)
            self.assertFalse(
                0x1F300 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF,
                f"Emoji character U+{code:04X} ({char!r}) found in success notification text.",
            )


class FulfillPaidOrderNoDMTests(unittest.IsolatedAsyncioTestCase):
    """fulfill_paid_order must not send any user notification."""

    async def test_fulfill_paid_order_does_not_send_message(self) -> None:
        """fulfill_paid_order must activate membership and mark fulfilled --
        it must NOT call client.send_message for any user notification."""
        from services.premium_service import fulfill_paid_order

        client = MagicMock()
        client.send_message = AsyncMock(return_value=None)

        order = {
            "_id": "oid1",
            "order_id": "ORD-FULFILL-1",
            "user_id": 42,
            "amount": 99,
            "product_id": "prod-1",
            "product_code": "abc",
            "product_name": "Netflix",
            "plan_id": "plan-1",
            "plan_code": "p1",
            "plan_name": "Monthly",
            "duration_days": 30,
            "is_lifetime": False,
        }

        with patch("services.premium_service.memberships") as mock_memberships, \
             patch("services.premium_service.orders") as mock_orders:
            mock_memberships.activate_or_extend = AsyncMock(return_value={"status": "active"})
            mock_orders.mark_fulfilled = AsyncMock()

            result = await fulfill_paid_order(client, order)

        self.assertTrue(result)
        # The critical assertion: premium_service must NOT send any DM.
        client.send_message.assert_not_called()


if __name__ == "__main__":
    unittest.main()
