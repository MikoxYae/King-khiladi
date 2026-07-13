"""Tests for services/payment_monitor.py.

Focus areas:
- Monitor lifecycle (start/stop idempotency, fresh _stopping event on restart).
- Consecutive errors and backoff in _reschedule.
- Per-order exception isolation (one bad order must not abort the tick).
- Final-check logic: provider unavailable → review, provider paid → fulfill.
"""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from services.payment_api import PaymentApiClient, PaymentStatusResult
from services.payment_monitor import PaymentMonitor, _BACKOFF_STEPS_SECONDS


def _make_monitor() -> tuple[PaymentMonitor, MagicMock, PaymentApiClient]:
    """Helper: build a PaymentMonitor with mocked client and api_client."""
    client = MagicMock()
    client.send_message = AsyncMock(return_value=None)
    client.edit_message_caption = AsyncMock(return_value=None)

    api_client = MagicMock(spec=PaymentApiClient)
    api_client.is_open = True
    api_client.check_status = AsyncMock()

    monitor = PaymentMonitor(client, api_client)
    return monitor, client, api_client


class MonitorLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """Req 16: monitor can be started, stopped, and restarted cleanly."""

    async def test_start_creates_task(self) -> None:
        monitor, _, _ = _make_monitor()
        # Replace _run_loop with a coroutine that just waits so the task
        # doesn't terminate immediately.
        monitor._run_loop = AsyncMock(side_effect=asyncio.sleep(999))
        monitor.start()
        try:
            self.assertIsNotNone(monitor._task)
            self.assertFalse(monitor._task.done())
        finally:
            await monitor.stop()

    async def test_start_twice_is_idempotent(self) -> None:
        monitor, _, _ = _make_monitor()
        monitor._run_loop = AsyncMock(side_effect=asyncio.sleep(999))
        monitor.start()
        task1 = monitor._task
        monitor.start()  # second call -- must be a no-op
        task2 = monitor._task
        try:
            self.assertIs(task1, task2)
        finally:
            await monitor.stop()

    async def test_stop_cancels_task(self) -> None:
        monitor, _, _ = _make_monitor()
        monitor._run_loop = AsyncMock(side_effect=asyncio.sleep(999))
        monitor.start()
        await monitor.stop()
        self.assertIsNone(monitor._task)

    async def test_stop_resets_stopping_event_for_next_start(self) -> None:
        """Req 16: after stop(), start() must work again on the same instance."""
        monitor, _, _ = _make_monitor()
        monitor._run_loop = AsyncMock(side_effect=asyncio.sleep(999))

        monitor.start()
        await monitor.stop()

        # _stopping must be a fresh (unset) event -- not the permanently-set one.
        self.assertFalse(monitor._stopping.is_set())

        # A second start() should work.
        monitor.start()
        try:
            self.assertIsNotNone(monitor._task)
            self.assertFalse(monitor._task.done())
        finally:
            await monitor.stop()

    async def test_stop_without_start_does_not_raise(self) -> None:
        monitor, _, _ = _make_monitor()
        await monitor.stop()  # must be a safe no-op


class BackoffTests(unittest.IsolatedAsyncioTestCase):
    """Req 10: consecutive_errors drives backoff; valid responses reset it."""

    async def test_reschedule_with_error_uses_backoff_table(self) -> None:
        monitor, _, _ = _make_monitor()

        scheduled_times = []

        async def _fake_schedule(order_id, *, next_check_at, **kwargs):
            scheduled_times.append(next_check_at)

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.schedule_next_check = AsyncMock(side_effect=_fake_schedule)
            now = datetime.now(timezone.utc)
            order = {"_id": "oid", "order_id": "ORD-1", "consecutive_errors": 0}
            await monitor._reschedule(
                order,
                error_type="timeout",
                increment_consecutive_errors=True,
            )

        # First error (consecutive_errors=0) → backoff = _BACKOFF_STEPS_SECONDS[0]
        expected_delay = _BACKOFF_STEPS_SECONDS[0]
        delta = (scheduled_times[0] - now).total_seconds()
        self.assertAlmostEqual(delta, expected_delay, delta=2)

    async def test_reschedule_with_valid_response_uses_poll_interval(self) -> None:
        import config
        monitor, _, _ = _make_monitor()

        scheduled_times = []

        async def _fake_schedule(order_id, *, next_check_at, **kwargs):
            scheduled_times.append(next_check_at)

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.schedule_next_check = AsyncMock(side_effect=_fake_schedule)
            now = datetime.now(timezone.utc)
            order = {"_id": "oid", "order_id": "ORD-1", "consecutive_errors": 5}
            await monitor._reschedule(
                order,
                reset_consecutive_errors=True,
            )

        delta = (scheduled_times[0] - now).total_seconds()
        self.assertAlmostEqual(delta, config.PAYMENT_POLL_INTERVAL, delta=2)

    async def test_backoff_is_capped_at_max_step(self) -> None:
        """consecutive_errors beyond the table length must be capped."""
        import config
        monitor, _, _ = _make_monitor()
        scheduled_times = []

        async def _fake_schedule(order_id, *, next_check_at, **kwargs):
            scheduled_times.append(next_check_at)

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.schedule_next_check = AsyncMock(side_effect=_fake_schedule)
            now = datetime.now(timezone.utc)
            order = {"_id": "oid", "order_id": "ORD-1", "consecutive_errors": 9999}
            await monitor._reschedule(
                order,
                error_type="transport_error",
                increment_consecutive_errors=True,
            )

        max_delay = _BACKOFF_STEPS_SECONDS[-1]
        delta = (scheduled_times[0] - now).total_seconds()
        self.assertAlmostEqual(delta, max_delay, delta=2)


class ValidationTests(unittest.IsolatedAsyncioTestCase):
    """Req 7: order-ID cross-check; Req 4: amount mismatch."""

    async def test_provider_order_id_mismatch_stops_polling(self) -> None:
        """Req 7: mismatched provider_order_id must mark order as order_mismatch."""
        monitor, client, api_client = _make_monitor()

        order = {
            "_id": "oid1",
            "order_id": "LOCAL-ORDER",
            "user_id": 1,
            "chat_id": None,
            "message_id": None,
        }
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="DIFFERENT-ORDER",  # mismatch
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.mark_as_order_mismatch = AsyncMock(return_value=True)
            accepted = await monitor._validate_and_claim(order, result)

        self.assertFalse(accepted)
        mock_orders.mark_as_order_mismatch.assert_awaited_once()

    async def test_provider_amount_mismatch_stops_polling(self) -> None:
        """Req 4: mismatched provider amount must mark order as amount_mismatch."""
        monitor, _, _ = _make_monitor()

        order = {
            "_id": "oid2",
            "order_id": "LOCAL-ORDER",
            "amount": 199,
            "user_id": 1,
            "chat_id": None,
            "message_id": None,
        }
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id=None,
            provider_amount=Decimal("299"),  # wrong amount
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.mark_as_amount_mismatch = AsyncMock(return_value=True)
            accepted = await monitor._validate_and_claim(order, result)

        self.assertFalse(accepted)
        mock_orders.mark_as_amount_mismatch.assert_awaited_once()

    async def test_correct_amount_decimal_normalization(self) -> None:
        """30 and 30.00 must be treated as equal amounts."""
        monitor, _, _ = _make_monitor()

        order = {
            "_id": "oid3",
            "order_id": "LOCAL-ORDER",
            "amount": 30,
            "user_id": 1,
            "product_name": "Product",
            "plan_name": "Plan",
            "is_lifetime": False,
            "duration_days": 30,
            "chat_id": None,
            "message_id": None,
        }
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id=None,
            provider_amount=Decimal("30.00"),  # same as 30 after normalization
            payment_reference="TXN-1",
        )

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock) as mock_fulfill:
            mock_orders.is_payment_reference_used = AsyncMock(return_value=False)
            mock_orders.claim_as_paid = AsyncMock(return_value=order)
            # mark_as_amount_mismatch should NOT be called.
            mock_orders.mark_as_amount_mismatch = AsyncMock(return_value=True)
            monitor.client = MagicMock()

            accepted = await monitor._validate_and_claim(order, result)

        self.assertTrue(accepted)
        mock_orders.mark_as_amount_mismatch.assert_not_awaited()


class PerOrderIsolationTests(unittest.IsolatedAsyncioTestCase):
    """Req 15: one bad order must not abort the monitoring tick."""

    async def test_exception_in_one_order_does_not_prevent_others(self) -> None:
        """gather(return_exceptions=True) means a raising check does not abort siblings."""
        monitor, _, api_client = _make_monitor()

        call_log = []

        async def _fake_check(order, *, api_key):
            if order["order_id"] == "BAD":
                raise RuntimeError("simulated crash")
            call_log.append(order["order_id"])

        monitor._check_one_order = _fake_check

        bad_order = {"order_id": "BAD", "_id": "b1", "consecutive_errors": 0, "user_id": 1}
        good_order = {"order_id": "GOOD", "_id": "g1", "consecutive_errors": 0, "user_id": 2}

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.settings") as mock_settings:
            mock_settings.get_settings = AsyncMock(return_value={"payment_api_key": "key"})
            mock_orders.list_expired_pending_orders = AsyncMock(return_value=[])
            mock_orders.list_due_pending_orders = AsyncMock(return_value=[bad_order, good_order])

            await monitor._run_once()

        # GOOD order must have been processed despite BAD order crashing.
        self.assertIn("GOOD", call_log)


if __name__ == "__main__":
    unittest.main()
