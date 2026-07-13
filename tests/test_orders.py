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
    # New tests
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


if __name__ == "__main__":
    unittest.main()
