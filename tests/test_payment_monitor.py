"""Tests for services/payment_monitor.py.

Focus areas:
- Monitor lifecycle (start/stop idempotency, fresh _stopping event on restart).
- Consecutive errors and backoff in _reschedule.
- txn_failure streak policy: failures stay pending, not permanently failed.
- Review order rechecking: paid → fulfill; non-paid → reschedule.
- Per-order exception isolation (one bad order must not abort the tick).
- Final-check logic: provider unavailable/failed → review, provider paid → fulfill.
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
        # Use a callable side_effect so the coroutine is created on each call
        # (avoids "coroutine was never awaited" RuntimeWarning from eager creation).
        monitor._run_loop = AsyncMock(side_effect=lambda: asyncio.sleep(999))
        monitor.start()
        try:
            self.assertIsNotNone(monitor._task)
            self.assertFalse(monitor._task.done())
        finally:
            await monitor.stop()

    async def test_start_twice_is_idempotent(self) -> None:
        monitor, _, _ = _make_monitor()
        monitor._run_loop = AsyncMock(side_effect=lambda: asyncio.sleep(999))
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
        monitor._run_loop = AsyncMock(side_effect=lambda: asyncio.sleep(999))
        monitor.start()
        await monitor.stop()
        self.assertIsNone(monitor._task)

    async def test_stop_resets_stopping_event_for_next_start(self) -> None:
        """Req 16: after stop(), start() must work again on the same instance."""
        monitor, _, _ = _make_monitor()
        monitor._run_loop = AsyncMock(side_effect=lambda: asyncio.sleep(999))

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


class TxnFailureStreakTests(unittest.IsolatedAsyncioTestCase):
    """txn_failure policy: stay pending on first failure, do not mark as failed."""

    async def test_failed_outcome_calls_record_provider_failure_not_mark_as_failed(self) -> None:
        """A txn_failure provider response must record the streak and keep the order pending.
        mark_as_failed must never be called for a single txn_failure.
        """
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid1",
            "order_id": "ORD-1",
            "consecutive_errors": 0,
            "provider_failure_streak": 0,
            "user_id": 1,
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="failed", raw_status_text="txn_failure")
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.record_provider_failure = AsyncMock()
            mock_orders.mark_as_failed = AsyncMock()

            await monitor._check_one_order(order, api_key="key")

        mock_orders.record_provider_failure.assert_awaited_once()
        mock_orders.mark_as_failed.assert_not_awaited()

    async def test_failed_outcome_reschedules_at_failure_retry_interval(self) -> None:
        """record_provider_failure must receive a next_check_at approximately
        PAYMENT_FAILURE_RETRY_SECONDS in the future."""
        import config
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid2",
            "order_id": "ORD-2",
            "consecutive_errors": 0,
            "provider_failure_streak": 0,
            "user_id": 1,
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="failed", raw_status_text="txn_failure")
        )

        recorded_next_check = []

        async def _capture_record(order_id, *, provider_status=None, next_check_at):
            recorded_next_check.append(next_check_at)

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.record_provider_failure = AsyncMock(side_effect=_capture_record)
            now = datetime.now(timezone.utc)
            await monitor._check_one_order(order, api_key="key")

        self.assertEqual(len(recorded_next_check), 1)
        delta = (recorded_next_check[0] - now).total_seconds()
        self.assertAlmostEqual(delta, config.PAYMENT_FAILURE_RETRY_SECONDS, delta=5)

    async def test_pending_outcome_does_not_call_record_provider_failure(self) -> None:
        """A pending provider response must never touch the failure streak."""
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid3",
            "order_id": "ORD-3",
            "consecutive_errors": 0,
            "provider_failure_streak": 0,
            "user_id": 1,
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.record_provider_failure = AsyncMock()
            mock_orders.schedule_next_check = AsyncMock()

            await monitor._check_one_order(order, api_key="key")

        mock_orders.record_provider_failure.assert_not_awaited()

    async def test_expiry_with_provider_failed_moves_to_review_not_expired(self) -> None:
        """At expiry, if the final check returns failed, order goes to review.

        This covers the txn_failure at expiry case: even a fresh failure at
        expiry (no prior streak) moves to review because the payment is
        unresolved from the provider's perspective.
        """
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid4",
            "order_id": "ORD-4",
            "user_id": 1,
            "provider_failure_streak": 0,
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="failed", raw_status_text="txn_failure")
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.mark_as_review = AsyncMock(return_value=True)
            mock_orders.mark_expired = AsyncMock()

            await monitor._handle_expiry(order, api_key="key")

        mock_orders.mark_as_review.assert_awaited_once()
        mock_orders.mark_expired.assert_not_awaited()

    async def test_expiry_with_prior_streak_and_pending_response_moves_to_review(self) -> None:
        """At expiry, if provider returns pending but the order had prior
        txn_failures (streak > 0), move to review rather than expire."""
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid5",
            "order_id": "ORD-5",
            "user_id": 1,
            "provider_failure_streak": 3,  # had prior txn_failures
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.mark_as_review = AsyncMock(return_value=True)
            mock_orders.mark_expired = AsyncMock()

            await monitor._handle_expiry(order, api_key="key")

        mock_orders.mark_as_review.assert_awaited_once()
        mock_orders.mark_expired.assert_not_awaited()

    async def test_expiry_with_no_streak_and_pending_response_marks_expired(self) -> None:
        """At expiry, if provider returns pending with no prior streak, expire normally."""
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid6",
            "order_id": "ORD-6",
            "user_id": 1,
            "provider_failure_streak": 0,
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.mark_as_review = AsyncMock(return_value=True)
            mock_orders.mark_expired = AsyncMock(return_value=True)

            await monitor._handle_expiry(order, api_key="key")

        mock_orders.mark_expired.assert_awaited_once()
        mock_orders.mark_as_review.assert_not_awaited()


class ReviewOrderRecheckTests(unittest.IsolatedAsyncioTestCase):
    """Part 02: background rechecking of review orders."""

    async def test_review_order_paid_response_triggers_validate_and_claim(self) -> None:
        """A paid provider response for a review order must proceed through
        the normal fulfillment pipeline."""
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid_rev1",
            "order_id": "ORD-REV-1",
            "user_id": 1,
            "status": "review",
            "updated_at": datetime.now(timezone.utc) - timedelta(minutes=5),
            "amount": 199,
            "chat_id": None,
            "message_id": None,
            "product_name": "Product",
            "plan_name": "Plan",
            "is_lifetime": False,
            "duration_days": 30,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(
                outcome="paid",
                payment_reference="TXN-REV-1",
                provider_order_id="ORD-REV-1",
                provider_amount=Decimal("199"),
                raw_status_text="success",
            )
        )

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock):
            mock_orders.is_payment_reference_used = AsyncMock(return_value=False)
            mock_orders.claim_as_paid = AsyncMock(return_value=order)
            mock_orders.mark_as_order_mismatch = AsyncMock()
            mock_orders.mark_as_amount_mismatch = AsyncMock()

            await monitor._check_one_review_order(order, api_key="key")

        mock_orders.claim_as_paid.assert_awaited_once()

    async def test_review_order_pending_response_schedules_recheck(self) -> None:
        """A non-paid provider response for a review order within the grace period
        must schedule the next recheck, not mark as expired or failed."""
        import config
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid_rev2",
            "order_id": "ORD-REV-2",
            "user_id": 1,
            "status": "review",
            "updated_at": datetime.now(timezone.utc),  # just moved to review
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.schedule_review_recheck = AsyncMock()
            mock_orders.mark_expired = AsyncMock()
            mock_orders.mark_as_failed = AsyncMock()

            await monitor._check_one_review_order(order, api_key="key")

        mock_orders.schedule_review_recheck.assert_awaited_once()
        mock_orders.mark_expired.assert_not_awaited()
        mock_orders.mark_as_failed.assert_not_awaited()

    async def test_review_order_grace_period_exceeded_stops_rescheduling(self) -> None:
        """After PAYMENT_REVIEW_GRACE_MINUTES, review rechecking stops
        (leaves it for staff, does not reschedule)."""
        import config
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid_rev3",
            "order_id": "ORD-REV-3",
            "user_id": 1,
            "status": "review",
            # updated_at far in the past so grace period is definitely exceeded
            "updated_at": datetime.now(timezone.utc) - timedelta(hours=24),
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.schedule_review_recheck = AsyncMock()
            mock_orders.clear_review_polling = AsyncMock(return_value=True)

            await monitor._check_one_review_order(order, api_key="key")

        mock_orders.schedule_review_recheck.assert_not_awaited()
        mock_orders.clear_review_polling.assert_awaited_once_with(order["_id"])

    async def test_review_order_uses_immutable_review_deadline_at_field(self) -> None:
        """When review_deadline_at is present, it must be used directly and
        must NOT be recomputed from updated_at -- updated_at moving forward on
        every recheck must never extend the grace window."""
        monitor, _, api_client = _make_monitor()

        # updated_at is recent (looks "not expired" if recomputed), but the
        # immutable review_deadline_at set at the original review transition
        # has already passed -- the deadline field must win.
        order = {
            "_id": "oid_rev4",
            "order_id": "ORD-REV-4",
            "user_id": 1,
            "status": "review",
            "updated_at": datetime.now(timezone.utc),
            "review_started_at": datetime.now(timezone.utc) - timedelta(hours=2),
            "review_deadline_at": datetime.now(timezone.utc) - timedelta(minutes=1),
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.schedule_review_recheck = AsyncMock()
            mock_orders.clear_review_polling = AsyncMock(return_value=True)

            await monitor._check_one_review_order(order, api_key="key")

        mock_orders.schedule_review_recheck.assert_not_awaited()
        mock_orders.clear_review_polling.assert_awaited_once_with(order["_id"])

    async def test_review_order_within_immutable_deadline_still_reschedules(self) -> None:
        """A review order whose review_deadline_at is still in the future
        must keep rescheduling, even if updated_at is old (recomputing from
        updated_at would have incorrectly expired it)."""
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid_rev5",
            "order_id": "ORD-REV-5",
            "user_id": 1,
            "status": "review",
            "updated_at": datetime.now(timezone.utc) - timedelta(hours=5),
            "review_started_at": datetime.now(timezone.utc) - timedelta(minutes=5),
            "review_deadline_at": datetime.now(timezone.utc) + timedelta(minutes=55),
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.schedule_review_recheck = AsyncMock()
            mock_orders.clear_review_polling = AsyncMock(return_value=True)

            await monitor._check_one_review_order(order, api_key="key")

        mock_orders.schedule_review_recheck.assert_awaited_once()
        mock_orders.clear_review_polling.assert_not_awaited()

    async def test_run_once_queries_both_pending_and_review_orders(self) -> None:
        """_run_once must issue checks for both due pending and due review orders."""
        monitor, _, api_client = _make_monitor()

        pending_order = {"order_id": "PEND-1", "_id": "p1", "consecutive_errors": 0, "user_id": 1}
        review_order = {
            "order_id": "REV-1",
            "_id": "r1",
            "user_id": 2,
            "status": "review",
            "updated_at": datetime.now(timezone.utc),
        }

        check_pending_calls = []
        check_review_calls = []

        async def _fake_check_pending(order, *, api_key, merchant=None):
            check_pending_calls.append(order["order_id"])

        async def _fake_check_review(order, *, api_key, merchant=None):
            check_review_calls.append(order["order_id"])

        monitor._check_one_order = _fake_check_pending
        monitor._check_one_review_order = _fake_check_review

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.settings") as mock_settings:
            mock_settings.get_settings = AsyncMock(return_value={"payment_api_key": "key"})
            mock_orders.list_expired_pending_orders = AsyncMock(return_value=[])
            mock_orders.list_due_pending_orders = AsyncMock(return_value=[pending_order])
            mock_orders.list_due_review_orders = AsyncMock(return_value=[review_order])
            mock_orders.list_unfulfilled_paid_orders = AsyncMock(return_value=[])

            await monitor._run_once()

        self.assertIn("PEND-1", check_pending_calls)
        self.assertIn("REV-1", check_review_calls)

    async def test_merchant_passed_to_check_status(self) -> None:
        """When payment_merchant is configured, it must be passed to check_status."""
        monitor, _, api_client = _make_monitor()

        order = {
            "_id": "oid_merchant",
            "order_id": "ORD-MERCHANT-1",
            "consecutive_errors": 0,
            "provider_failure_streak": 0,
            "user_id": 1,
            "chat_id": None,
            "message_id": None,
        }
        api_client.check_status = AsyncMock(
            return_value=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.schedule_next_check = AsyncMock()

            await monitor._check_one_order(order, api_key="test-key", merchant="merchant-123")

        api_client.check_status.assert_awaited_once()
        call_kwargs = api_client.check_status.call_args
        self.assertEqual(call_kwargs.kwargs.get("merchant"), "merchant-123")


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
            provider_order_id="LOCAL-ORDER",  # matches -- isolates the amount check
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
            provider_order_id="LOCAL-ORDER",  # matches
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

    async def test_status_only_paid_response_is_rejected_not_activated(self) -> None:
        """Req: a bare recognized status (e.g. success) with no order ID,
        amount, or reference must never be sufficient to activate premium."""
        monitor, _, _ = _make_monitor()

        order = {
            "_id": "oid4",
            "order_id": "LOCAL-ORDER",
            "amount": 199,
            "user_id": 1,
            "status": "pending",
            "chat_id": None,
            "message_id": None,
        }
        result = PaymentStatusResult(outcome="paid", raw_status_text="success")

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock) as mock_fulfill:
            mock_orders.mark_as_review = AsyncMock(return_value=True)

            accepted = await monitor._validate_and_claim(order, result)

        self.assertFalse(accepted)
        mock_orders.mark_as_review.assert_awaited_once()
        mock_fulfill.assert_not_awaited()

    async def test_missing_amount_moves_pending_order_to_review(self) -> None:
        monitor, _, _ = _make_monitor()

        order = {
            "_id": "oid5",
            "order_id": "LOCAL-ORDER",
            "amount": 199,
            "user_id": 1,
            "status": "pending",
            "chat_id": None,
            "message_id": None,
        }
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="LOCAL-ORDER",
            payment_reference="TXN-1",
        )

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.mark_as_review = AsyncMock(return_value=True)

            accepted = await monitor._validate_and_claim(order, result)

        self.assertFalse(accepted)
        mock_orders.mark_as_review.assert_awaited_once()
        reason_kwarg = mock_orders.mark_as_review.call_args.kwargs.get("reason", "")
        self.assertIn("insufficient_payment_evidence", reason_kwarg)

    async def test_missing_evidence_on_review_order_reschedules_instead_of_remarking(self) -> None:
        """An order already under review should just be rescheduled, not
        re-marked as review again."""
        monitor, _, _ = _make_monitor()

        order = {
            "_id": "oid6",
            "order_id": "LOCAL-ORDER",
            "amount": 199,
            "user_id": 1,
            "status": "review",
            "chat_id": None,
            "message_id": None,
        }
        result = PaymentStatusResult(outcome="paid", raw_status_text="success")

        with patch("services.payment_monitor.orders") as mock_orders:
            mock_orders.mark_as_review = AsyncMock()
            mock_orders.schedule_review_recheck = AsyncMock()

            accepted = await monitor._validate_and_claim(order, result)

        self.assertFalse(accepted)
        mock_orders.mark_as_review.assert_not_awaited()
        mock_orders.schedule_review_recheck.assert_awaited_once()

    async def test_fulfillment_failure_does_not_send_activated_message(self) -> None:
        """If fulfill_paid_order returns False, the buyer must NOT see the
        activated/verified message -- the order stays recoverable for retry."""
        monitor, _, _ = _make_monitor()
        monitor._edit_or_send = AsyncMock()

        order = {
            "_id": "oid7",
            "order_id": "LOCAL-ORDER",
            "amount": 199,
            "user_id": 1,
            "status": "pending",
            "product_name": "Product",
            "plan_name": "Plan",
            "is_lifetime": False,
            "duration_days": 30,
            "chat_id": None,
            "message_id": None,
        }
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="LOCAL-ORDER",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock, return_value=False):
            mock_orders.is_payment_reference_used = AsyncMock(return_value=False)
            mock_orders.claim_as_paid = AsyncMock(return_value=order)

            accepted = await monitor._validate_and_claim(order, result)

        # The claim itself succeeded (payment was verified); only the
        # notification is withheld until fulfillment actually succeeds.
        self.assertTrue(accepted)
        monitor._edit_or_send.assert_not_awaited()

    async def test_fulfillment_success_sends_activated_message(self) -> None:
        monitor, _, _ = _make_monitor()
        monitor._edit_or_send = AsyncMock()

        order = {
            "_id": "oid8",
            "order_id": "LOCAL-ORDER",
            "amount": 199,
            "user_id": 1,
            "status": "pending",
            "product_name": "Product",
            "plan_name": "Plan",
            "is_lifetime": False,
            "duration_days": 30,
            "chat_id": None,
            "message_id": None,
        }
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="LOCAL-ORDER",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock, return_value=True):
            mock_orders.is_payment_reference_used = AsyncMock(return_value=False)
            mock_orders.claim_as_paid = AsyncMock(return_value=order)

            accepted = await monitor._validate_and_claim(order, result)

        self.assertTrue(accepted)
        monitor._edit_or_send.assert_awaited_once()


class UnfulfilledOrderRetryTests(unittest.IsolatedAsyncioTestCase):
    """The background monitor must retry fulfillment for orders stuck at
    status=paid, fulfilled=False -- not just once at startup."""

    async def test_retry_fulfills_and_sends_message_on_success(self) -> None:
        monitor, _, _ = _make_monitor()
        monitor._edit_or_send = AsyncMock()

        stuck_order = {
            "_id": "oid9",
            "order_id": "STUCK-1",
            "user_id": 1,
            "product_name": "Product",
            "plan_name": "Plan",
            "is_lifetime": False,
            "duration_days": 30,
            "chat_id": None,
            "message_id": None,
        }

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock, return_value=True):
            mock_orders.list_unfulfilled_paid_orders = AsyncMock(return_value=[stuck_order])

            await monitor._retry_unfulfilled_orders()

        monitor._edit_or_send.assert_awaited_once()

    async def test_retry_does_not_notify_when_still_unfulfilled(self) -> None:
        monitor, _, _ = _make_monitor()
        monitor._edit_or_send = AsyncMock()

        stuck_order = {
            "_id": "oid10",
            "order_id": "STUCK-2",
            "user_id": 1,
            "chat_id": None,
            "message_id": None,
        }

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", new_callable=AsyncMock, return_value=False):
            mock_orders.list_unfulfilled_paid_orders = AsyncMock(return_value=[stuck_order])

            await monitor._retry_unfulfilled_orders()

        monitor._edit_or_send.assert_not_awaited()

    async def test_one_bad_order_does_not_block_retry_of_others(self) -> None:
        monitor, _, _ = _make_monitor()
        monitor._edit_or_send = AsyncMock()

        bad_order = {"_id": "bad", "order_id": "BAD", "user_id": 1, "chat_id": None, "message_id": None}
        good_order = {
            "_id": "good",
            "order_id": "GOOD",
            "user_id": 2,
            "product_name": "Product",
            "plan_name": "Plan",
            "is_lifetime": False,
            "duration_days": 30,
            "chat_id": None,
            "message_id": None,
        }

        async def _fake_fulfill(client, order):
            if order["order_id"] == "BAD":
                raise RuntimeError("simulated crash")
            return True

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.fulfill_paid_order", side_effect=_fake_fulfill):
            mock_orders.list_unfulfilled_paid_orders = AsyncMock(return_value=[bad_order, good_order])

            await monitor._retry_unfulfilled_orders()  # must not raise

        monitor._edit_or_send.assert_awaited_once()


class PerOrderIsolationTests(unittest.IsolatedAsyncioTestCase):
    """Req 15: one bad order must not abort the monitoring tick."""

    async def test_exception_in_one_pending_order_does_not_prevent_others(self) -> None:
        """gather(return_exceptions=True) means a raising check does not abort siblings."""
        monitor, _, api_client = _make_monitor()

        call_log = []

        async def _fake_check(order, *, api_key, merchant=None):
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
            mock_orders.list_due_review_orders = AsyncMock(return_value=[])
            mock_orders.list_unfulfilled_paid_orders = AsyncMock(return_value=[])

            await monitor._run_once()

        # GOOD order must have been processed despite BAD order crashing.
        self.assertIn("GOOD", call_log)

    async def test_exception_in_one_review_order_does_not_prevent_pending(self) -> None:
        """Exception in a review order check must not abort pending order checks."""
        monitor, _, api_client = _make_monitor()

        call_log = []

        async def _fake_check_pending(order, *, api_key, merchant=None):
            call_log.append(("pending", order["order_id"]))

        async def _fake_check_review(order, *, api_key, merchant=None):
            if order["order_id"] == "BAD-REV":
                raise RuntimeError("simulated crash")
            call_log.append(("review", order["order_id"]))

        monitor._check_one_order = _fake_check_pending
        monitor._check_one_review_order = _fake_check_review

        pending_order = {"order_id": "PEND-GOOD", "_id": "p1", "consecutive_errors": 0, "user_id": 1}
        bad_review = {
            "order_id": "BAD-REV",
            "_id": "r1",
            "user_id": 3,
            "status": "review",
            "updated_at": datetime.now(timezone.utc),
        }
        good_review = {
            "order_id": "GOOD-REV",
            "_id": "r2",
            "user_id": 4,
            "status": "review",
            "updated_at": datetime.now(timezone.utc),
        }

        with patch("services.payment_monitor.orders") as mock_orders, \
             patch("services.payment_monitor.settings") as mock_settings:
            mock_settings.get_settings = AsyncMock(return_value={"payment_api_key": "key"})
            mock_orders.list_expired_pending_orders = AsyncMock(return_value=[])
            mock_orders.list_due_pending_orders = AsyncMock(return_value=[pending_order])
            mock_orders.list_due_review_orders = AsyncMock(return_value=[bad_review, good_review])
            mock_orders.list_unfulfilled_paid_orders = AsyncMock(return_value=[])

            await monitor._run_once()

        self.assertIn(("pending", "PEND-GOOD"), call_log)
        self.assertIn(("review", "GOOD-REV"), call_log)


if __name__ == "__main__":
    unittest.main()
