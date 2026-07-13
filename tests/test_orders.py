"""Tests for database/orders.py."""

import unittest
from datetime import datetime, timedelta, timezone

from database import catalog, orders
from tests.fake_mongo import FakeDatabase


class OrdersTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._db = FakeDatabase()
        self._orig_orders_get_collection = orders.get_collection
        self._orig_catalog_get_collection = catalog.get_collection
        orders.get_collection = self._db.get_collection
        catalog.get_collection = self._db.get_collection

    def tearDown(self) -> None:
        orders.get_collection = self._orig_orders_get_collection
        catalog.get_collection = self._orig_catalog_get_collection

    async def _make_product_and_plan(self, *, price=199, is_lifetime=False, duration_days=30):
        product = await catalog.create_product("Netflix", "Netflix", created_by=1)
        plan = await catalog.create_plan(
            product_id=product["_id"],
            name="1 Month",
            duration_days=duration_days,
            is_lifetime=is_lifetime,
            price=price,
            created_by=1,
        )
        return product, plan

    # -----------------------------------------------------------------
    # Existing baseline tests (preserved)
    # -----------------------------------------------------------------

    async def test_order_snapshots_product_and_plan_at_creation(self) -> None:
        product, plan = await self._make_product_and_plan(price=199)
        order = await orders.create_order(user_id=42, product=product, plan=plan)

        # Later catalog edits must never retroactively change an existing order.
        await catalog.update_plan(plan["_id"], {"price": 999, "name": "Renamed"}, updated_by=1)

        self.assertEqual(order["amount"], 199)
        self.assertEqual(order["plan_name"], "1 Month")

    async def test_active_pending_order_is_reused_not_duplicated(self) -> None:
        product, plan = await self._make_product_and_plan()
        first = await orders.create_order(user_id=1, product=product, plan=plan)
        reused = await orders.get_active_pending_order(1, product["_id"], plan["_id"])
        self.assertEqual(reused["_id"], first["_id"])

    async def test_claim_as_paid_is_atomic_second_call_returns_none(self) -> None:
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)

        first_claim = await orders.claim_as_paid(order["_id"], payment_reference="TXN1", provider_status="success")
        self.assertIsNotNone(first_claim)
        self.assertEqual(first_claim["status"], "paid")

        second_claim = await orders.claim_as_paid(order["_id"], payment_reference="TXN1", provider_status="success")
        self.assertIsNone(second_claim)

    async def test_mark_expired_fails_once_order_is_already_paid(self) -> None:
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)

        await orders.claim_as_paid(order["_id"], payment_reference="TXN1", provider_status="success")
        expired = await orders.mark_expired(order["_id"])
        self.assertFalse(expired)

    async def test_payment_reference_reuse_is_detected(self) -> None:
        product, plan = await self._make_product_and_plan()
        order_a = await orders.create_order(user_id=1, product=product, plan=plan)
        order_b = await orders.create_order(user_id=2, product=product, plan=plan)

        claimed_a = await orders.claim_as_paid(order_a["_id"], payment_reference="DUPTXN", provider_status="success")
        self.assertIsNotNone(claimed_a)

        reused = await orders.is_payment_reference_used("DUPTXN", exclude_order_id=order_b["_id"])
        self.assertTrue(reused)

        not_reused = await orders.is_payment_reference_used("DUPTXN", exclude_order_id=order_a["_id"])
        self.assertFalse(not_reused)

    async def test_multiple_pending_orders_without_payment_reference_do_not_collide(self) -> None:
        # Regression guard: payment_reference must be omitted (not set to
        # None) on creation, or a sparse-unique-index-style implementation
        # would collide every pending order against the same null value.
        product, plan = await self._make_product_and_plan()
        order_a = await orders.create_order(user_id=1, product=product, plan=plan)
        order_b = await orders.create_order(user_id=2, product=product, plan=plan)
        self.assertNotIn("payment_reference", order_a)
        self.assertNotIn("payment_reference", order_b)

    # -----------------------------------------------------------------
    # Existing newer tests (preserved)
    # -----------------------------------------------------------------

    async def test_consecutive_errors_starts_at_zero(self) -> None:
        """Req 10: new orders must have consecutive_errors=0."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        self.assertEqual(order.get("consecutive_errors", -1), 0)

    async def test_schedule_next_check_increments_consecutive_errors(self) -> None:
        """Req 10: transport/API errors must increment consecutive_errors."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        next_time = datetime.now(timezone.utc) + timedelta(seconds=10)

        await orders.schedule_next_check(
            order["_id"],
            next_check_at=next_time,
            increment_consecutive_errors=True,
        )

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["consecutive_errors"], 1)

    async def test_schedule_next_check_resets_consecutive_errors(self) -> None:
        """Req 10: valid provider responses must reset consecutive_errors to 0."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        next_time = datetime.now(timezone.utc) + timedelta(seconds=10)

        # Simulate two consecutive errors.
        await orders.schedule_next_check(order["_id"], next_check_at=next_time, increment_consecutive_errors=True)
        await orders.schedule_next_check(order["_id"], next_check_at=next_time, increment_consecutive_errors=True)

        # Then a valid response.
        await orders.schedule_next_check(order["_id"], next_check_at=next_time, reset_consecutive_errors=True)

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["consecutive_errors"], 0)

    async def test_mark_as_failed_transitions_pending_order(self) -> None:
        """Req 12: provider-confirmed failure must move order to 'failed'."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        moved = await orders.mark_as_failed(order["_id"], provider_status="failure")
        self.assertTrue(moved)
        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["status"], "failed")
        self.assertEqual(refreshed["provider_status"], "failure")

    async def test_mark_as_failed_does_not_affect_paid_order(self) -> None:
        """mark_as_failed must only affect pending orders."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        await orders.claim_as_paid(order["_id"], payment_reference="T1", provider_status="success")
        moved = await orders.mark_as_failed(order["_id"])
        self.assertFalse(moved)

    async def test_mark_as_review_transitions_pending_order(self) -> None:
        """Req 11: provider unavailable at expiry → order moves to 'review'."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        moved = await orders.mark_as_review(order["_id"], reason="provider_unavailable")
        self.assertTrue(moved)
        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["status"], "review")
        self.assertEqual(refreshed["last_error_type"], "provider_unavailable")

    async def test_mark_as_order_mismatch_transitions_pending_order(self) -> None:
        """Req 7: provider order ID mismatch → order moves to 'order_mismatch'."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        moved = await orders.mark_as_order_mismatch(order["_id"])
        self.assertTrue(moved)
        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["status"], "order_mismatch")

    async def test_mark_as_amount_mismatch_transitions_pending_order(self) -> None:
        """Req 4: provider amount mismatch → order moves to 'amount_mismatch'."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        moved = await orders.mark_as_amount_mismatch(order["_id"])
        self.assertTrue(moved)
        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["status"], "amount_mismatch")

    async def test_check_lease_acquired_for_unchecked_order(self) -> None:
        """Req 13: rate-limit check-lease acquired on first press."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        acquired = await orders.try_acquire_check_lease(order["_id"])
        self.assertTrue(acquired)

    async def test_check_lease_denied_within_rate_limit_window(self) -> None:
        """Req 13: second manual check within the rate-limit window is denied."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        first = await orders.try_acquire_check_lease(order["_id"])
        self.assertTrue(first)
        second = await orders.try_acquire_check_lease(order["_id"])
        self.assertFalse(second)

    async def test_order_fields_include_duration_and_is_lifetime(self) -> None:
        """Req 9: order snapshot must include duration_days and is_lifetime."""
        product, plan = await self._make_product_and_plan(duration_days=7, is_lifetime=False)
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        self.assertEqual(order["duration_days"], 7)
        self.assertFalse(order["is_lifetime"])

    async def test_order_snapshot_has_product_and_plan_codes(self) -> None:
        """Req 9: order snapshot contains product_code and plan_code for fulfillment."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        self.assertIn("product_code", order)
        self.assertIn("plan_code", order)
        self.assertIn("product_name", order)
        self.assertIn("plan_name", order)

    # -----------------------------------------------------------------
    # New tests: provider_failure_streak fields and related functions
    # -----------------------------------------------------------------

    async def test_new_order_has_provider_failure_streak_zero(self) -> None:
        """New orders must have provider_failure_streak=0."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        self.assertEqual(order.get("provider_failure_streak", -1), 0)

    async def test_new_order_has_first_provider_failure_at_none(self) -> None:
        """New orders must have first_provider_failure_at=None."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        self.assertIsNone(order.get("first_provider_failure_at"))

    async def test_new_order_has_last_provider_failure_at_none(self) -> None:
        """New orders must have last_provider_failure_at=None."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        self.assertIsNone(order.get("last_provider_failure_at"))

    async def test_record_provider_failure_increments_streak(self) -> None:
        """record_provider_failure must increment provider_failure_streak."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        next_check = datetime.now(timezone.utc) + timedelta(seconds=60)

        await orders.record_provider_failure(
            order["_id"],
            provider_status="txn_failure",
            next_check_at=next_check,
        )

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["provider_failure_streak"], 1)

    async def test_record_provider_failure_twice_increments_streak_twice(self) -> None:
        """Each call to record_provider_failure must increment the streak by 1."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        next_check = datetime.now(timezone.utc) + timedelta(seconds=60)

        await orders.record_provider_failure(
            order["_id"], provider_status="txn_failure", next_check_at=next_check
        )
        await orders.record_provider_failure(
            order["_id"], provider_status="txn_failure", next_check_at=next_check
        )

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["provider_failure_streak"], 2)

    async def test_record_provider_failure_sets_first_failure_at_once(self) -> None:
        """first_provider_failure_at must be set on the first failure and not
        overwritten by subsequent failures."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        next_check = datetime.now(timezone.utc) + timedelta(seconds=60)

        await orders.record_provider_failure(
            order["_id"], provider_status="txn_failure", next_check_at=next_check
        )
        after_first = await orders.get_order_by_order_id(order["order_id"])
        first_ts = after_first.get("first_provider_failure_at")
        self.assertIsNotNone(first_ts)

        await orders.record_provider_failure(
            order["_id"], provider_status="txn_failure", next_check_at=next_check
        )
        after_second = await orders.get_order_by_order_id(order["order_id"])
        # first_provider_failure_at must not have changed.
        self.assertEqual(after_second.get("first_provider_failure_at"), first_ts)

    async def test_record_provider_failure_sets_last_failure_at(self) -> None:
        """last_provider_failure_at must be updated on every failure."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        next_check = datetime.now(timezone.utc) + timedelta(seconds=60)

        await orders.record_provider_failure(
            order["_id"], provider_status="txn_failure", next_check_at=next_check
        )
        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertIsNotNone(refreshed.get("last_provider_failure_at"))

    async def test_record_provider_failure_updates_next_check_at(self) -> None:
        """record_provider_failure must set next_check_at to the provided value."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        next_check = datetime.now(timezone.utc) + timedelta(seconds=90)

        await orders.record_provider_failure(
            order["_id"], provider_status="txn_failure", next_check_at=next_check
        )
        refreshed = await orders.get_order_by_order_id(order["order_id"])
        # next_check_at should be approximately the value we passed.
        stored = refreshed.get("next_check_at")
        self.assertIsNotNone(stored)
        # Allow 1 second of tolerance.
        self.assertAlmostEqual(
            stored.timestamp(), next_check.timestamp(), delta=1
        )

    async def test_record_provider_failure_order_stays_pending(self) -> None:
        """After record_provider_failure the order must still be 'pending'."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        next_check = datetime.now(timezone.utc) + timedelta(seconds=60)

        await orders.record_provider_failure(
            order["_id"], provider_status="txn_failure", next_check_at=next_check
        )
        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["status"], "pending")

    async def test_record_provider_failure_does_not_affect_paid_order(self) -> None:
        """record_provider_failure must only affect pending orders -- not paid ones."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        await orders.claim_as_paid(order["_id"], payment_reference="T1", provider_status="success")

        next_check = datetime.now(timezone.utc) + timedelta(seconds=60)
        # Must not raise; just silently skip the paid order.
        await orders.record_provider_failure(
            order["_id"], provider_status="txn_failure", next_check_at=next_check
        )

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        # Streak must remain 0 (update didn't match because status != "pending").
        self.assertEqual(refreshed.get("provider_failure_streak", 0), 0)
        # Status must still be paid.
        self.assertEqual(refreshed["status"], "paid")

    # -----------------------------------------------------------------
    # New tests: claim_as_paid works from "review" status
    # -----------------------------------------------------------------

    async def test_claim_as_paid_works_from_review_status(self) -> None:
        """An order in 'review' status must be claimable as paid (background
        recheck found payment)."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)

        # Move to review.
        await orders.mark_as_review(order["_id"], reason="unresolved_at_expiry")

        # Claim as paid from review.
        claimed = await orders.claim_as_paid(
            order["_id"], payment_reference="TXN-REV", provider_status="success"
        )
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["status"], "paid")

    # -----------------------------------------------------------------
    # New tests: list_due_review_orders
    # -----------------------------------------------------------------

    async def test_list_due_review_orders_returns_overdue_review_orders(self) -> None:
        """list_due_review_orders must return review orders with next_check_at in the past."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)

        # Move to review with next_check_at in the past.
        past = datetime.now(timezone.utc) - timedelta(seconds=5)
        await orders.mark_as_review(order["_id"], reason="test", next_check_at=past)

        due = await orders.list_due_review_orders(limit=10)
        order_ids = [o["order_id"] for o in due]
        self.assertIn(order["order_id"], order_ids)

    async def test_list_due_review_orders_excludes_future_scheduled(self) -> None:
        """list_due_review_orders must not return orders whose next_check_at is in the future."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)

        future = datetime.now(timezone.utc) + timedelta(hours=1)
        await orders.mark_as_review(order["_id"], reason="test", next_check_at=future)

        due = await orders.list_due_review_orders(limit=10)
        order_ids = [o["order_id"] for o in due]
        self.assertNotIn(order["order_id"], order_ids)

    async def test_list_due_review_orders_excludes_pending_orders(self) -> None:
        """list_due_review_orders must only return review-status orders."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        # order is still pending

        due = await orders.list_due_review_orders(limit=10)
        order_ids = [o["order_id"] for o in due]
        self.assertNotIn(order["order_id"], order_ids)

    # -----------------------------------------------------------------
    # New tests: schedule_review_recheck
    # -----------------------------------------------------------------

    async def test_schedule_review_recheck_updates_next_check_at(self) -> None:
        """schedule_review_recheck must update next_check_at for a review order."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        await orders.mark_as_review(order["_id"], reason="test")

        new_check = datetime.now(timezone.utc) + timedelta(seconds=120)
        await orders.schedule_review_recheck(order["_id"], next_check_at=new_check)

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        stored = refreshed.get("next_check_at")
        self.assertIsNotNone(stored)
        self.assertAlmostEqual(stored.timestamp(), new_check.timestamp(), delta=1)

    async def test_schedule_review_recheck_does_not_affect_pending_order(self) -> None:
        """schedule_review_recheck must only match review status orders."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        original_next = order.get("next_check_at")

        new_check = datetime.now(timezone.utc) + timedelta(seconds=120)
        await orders.schedule_review_recheck(order["_id"], next_check_at=new_check)

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        # next_check_at must not have changed.
        self.assertEqual(refreshed.get("next_check_at"), original_next)

    # -----------------------------------------------------------------
    # New tests: move_failed_to_review_for_recheck (owner recovery)
    # -----------------------------------------------------------------

    async def test_move_failed_to_review_for_recheck_eligible_order(self) -> None:
        """Owner recovery: failed + txn_failure order must move to review."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)

        # Simulate permanent failure via mark_as_failed with txn_failure status.
        await orders.mark_as_failed(order["_id"], provider_status="txn_failure")

        moved = await orders.move_failed_to_review_for_recheck(order["_id"])
        self.assertTrue(moved)

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["status"], "review")

    async def test_move_failed_to_review_ineligible_other_provider_status(self) -> None:
        """Owner recovery must not apply to orders whose provider_status is not txn_failure."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)

        # Mark as failed with a different provider status.
        await orders.mark_as_failed(order["_id"], provider_status="cancelled")

        moved = await orders.move_failed_to_review_for_recheck(order["_id"])
        self.assertFalse(moved)

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        # Must remain failed.
        self.assertEqual(refreshed["status"], "failed")

    async def test_move_failed_to_review_ineligible_pending_order(self) -> None:
        """Owner recovery must not apply to pending orders (only failed)."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)

        moved = await orders.move_failed_to_review_for_recheck(order["_id"])
        self.assertFalse(moved)

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["status"], "pending")

    async def test_move_failed_to_review_schedules_immediate_recheck(self) -> None:
        """After owner recovery, next_check_at must be in the past (immediate)."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        await orders.mark_as_failed(order["_id"], provider_status="txn_failure")

        before = datetime.now(timezone.utc)
        await orders.move_failed_to_review_for_recheck(order["_id"])

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        next_check = refreshed.get("next_check_at")
        self.assertIsNotNone(next_check)
        # next_check_at should be <= now (set to now, queued for immediate check).
        self.assertLessEqual(next_check, datetime.now(timezone.utc))

    # -----------------------------------------------------------------
    # New tests: try_acquire_check_lease works for review orders
    # -----------------------------------------------------------------

    async def test_check_lease_acquired_for_review_order(self) -> None:
        """try_acquire_check_lease must work for review-status orders too."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        await orders.mark_as_review(order["_id"], reason="test")

        acquired = await orders.try_acquire_check_lease(order["_id"])
        self.assertTrue(acquired)

    async def test_check_lease_denied_for_review_order_within_window(self) -> None:
        """Rate-limit must apply to review orders the same as pending."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        await orders.mark_as_review(order["_id"], reason="test")

        first = await orders.try_acquire_check_lease(order["_id"])
        self.assertTrue(first)
        second = await orders.try_acquire_check_lease(order["_id"])
        self.assertFalse(second)

    # -----------------------------------------------------------------
    # New tests: mark_as_review sets next_check_at
    # -----------------------------------------------------------------

    async def test_mark_as_review_sets_next_check_at_to_now_by_default(self) -> None:
        """mark_as_review without explicit next_check_at must set it to now
        so the order is immediately eligible for background rechecking."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        before = datetime.now(timezone.utc)

        await orders.mark_as_review(order["_id"], reason="test")

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        next_check = refreshed.get("next_check_at")
        self.assertIsNotNone(next_check)
        after = datetime.now(timezone.utc)
        # next_check_at should be between before and after (approximately now).
        self.assertGreaterEqual(next_check, before - timedelta(seconds=1))
        self.assertLessEqual(next_check, after + timedelta(seconds=1))

    async def test_mark_as_review_uses_explicit_next_check_at_when_provided(self) -> None:
        """mark_as_review must use the provided next_check_at when given."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)

        future = datetime.now(timezone.utc) + timedelta(hours=2)
        await orders.mark_as_review(order["_id"], reason="test", next_check_at=future)

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        stored = refreshed.get("next_check_at")
        self.assertIsNotNone(stored)
        self.assertAlmostEqual(stored.timestamp(), future.timestamp(), delta=1)

    # -----------------------------------------------------------------
    # New tests: immutable review_started_at / review_deadline_at (Fix 4)
    # -----------------------------------------------------------------

    async def test_mark_as_review_sets_review_started_and_deadline(self) -> None:
        """mark_as_review must stamp both review_started_at and
        review_deadline_at exactly once, PAYMENT_REVIEW_GRACE_MINUTES apart."""
        import config

        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        before = datetime.now(timezone.utc)

        await orders.mark_as_review(order["_id"], reason="test")

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        started = refreshed.get("review_started_at")
        deadline = refreshed.get("review_deadline_at")
        self.assertIsNotNone(started)
        self.assertIsNotNone(deadline)
        self.assertGreaterEqual(started, before - timedelta(seconds=1))
        self.assertAlmostEqual(
            (deadline - started).total_seconds(),
            config.PAYMENT_REVIEW_GRACE_MINUTES * 60,
            delta=2,
        )

    async def test_schedule_review_recheck_does_not_move_deadline(self) -> None:
        """Rechecking a review order must never slide review_deadline_at
        forward -- the grace window is fixed at the pending -> review
        transition, not recomputed on every recheck."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        await orders.mark_as_review(order["_id"], reason="test")

        original = await orders.get_order_by_order_id(order["order_id"])
        original_deadline = original["review_deadline_at"]

        for _ in range(3):
            await orders.schedule_review_recheck(
                order["_id"],
                next_check_at=datetime.now(timezone.utc) + timedelta(seconds=30),
            )

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["review_deadline_at"], original_deadline)

    async def test_move_failed_to_review_for_recheck_grants_fresh_deadline(self) -> None:
        """Owner recovery must grant a brand-new review window, not inherit
        a stale/expired one from a prior review period."""
        import config

        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        await orders.mark_as_failed(order["_id"], provider_status="txn_failure")

        before = datetime.now(timezone.utc)
        await orders.move_failed_to_review_for_recheck(order["_id"])

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        started = refreshed.get("review_started_at")
        deadline = refreshed.get("review_deadline_at")
        self.assertIsNotNone(started)
        self.assertGreaterEqual(started, before - timedelta(seconds=1))
        self.assertAlmostEqual(
            (deadline - started).total_seconds(),
            config.PAYMENT_REVIEW_GRACE_MINUTES * 60,
            delta=2,
        )

    # -----------------------------------------------------------------
    # New tests: clear_review_polling (Fix 4)
    # -----------------------------------------------------------------

    async def test_clear_review_polling_clears_next_check_at(self) -> None:
        """clear_review_polling must null out next_check_at so the order is
        never re-selected by list_due_review_orders again."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        past = datetime.now(timezone.utc) - timedelta(seconds=5)
        await orders.mark_as_review(order["_id"], reason="test", next_check_at=past)

        cleared = await orders.clear_review_polling(order["_id"])
        self.assertTrue(cleared)

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertIsNone(refreshed.get("next_check_at"))
        self.assertIsNone(refreshed.get("last_checked_at"))

    async def test_clear_review_polling_excludes_order_from_due_list(self) -> None:
        """After clear_review_polling, list_due_review_orders must never
        select the order again, even though next_check_at was in the past."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        past = datetime.now(timezone.utc) - timedelta(seconds=5)
        await orders.mark_as_review(order["_id"], reason="test", next_check_at=past)

        await orders.clear_review_polling(order["_id"])

        due = await orders.list_due_review_orders(limit=10)
        order_ids = [o["order_id"] for o in due]
        self.assertNotIn(order["order_id"], order_ids)

    async def test_clear_review_polling_only_matches_review_status(self) -> None:
        """clear_review_polling must not touch orders that are not currently
        in 'review' status (e.g. already claimed as paid)."""
        product, plan = await self._make_product_and_plan()
        order = await orders.create_order(user_id=1, product=product, plan=plan)
        # order is still "pending", not "review".

        cleared = await orders.clear_review_polling(order["_id"])
        self.assertFalse(cleared)

        refreshed = await orders.get_order_by_order_id(order["order_id"])
        self.assertEqual(refreshed["status"], "pending")


if __name__ == "__main__":
    unittest.main()
