"""Tests for database/memberships.py."""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone

from database import memberships
from tests.fake_mongo import FakeDatabase

PRODUCT = {"_id": "prod-1", "code": "abc123", "name": "Netflix"}


def _plan(*, is_lifetime=False, duration_days=30, code="p1", name="Plan"):
    return {"_id": code, "code": code, "name": name, "is_lifetime": is_lifetime, "duration_days": duration_days}


class MembershipsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._db = FakeDatabase()
        self._orig_get_collection = memberships.get_collection
        memberships.get_collection = self._db.get_collection

    def tearDown(self) -> None:
        memberships.get_collection = self._orig_get_collection

    async def test_new_timed_membership_starts_from_now(self) -> None:
        plan = _plan(duration_days=30)
        membership = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        self.assertFalse(membership["is_lifetime"])
        self.assertTrue(memberships.is_active(membership))

    async def test_active_timed_membership_stacks_on_extension(self) -> None:
        plan = _plan(duration_days=30)
        first = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        second = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD2")
        self.assertGreater(second["expires_at"], first["expires_at"])

    async def test_expired_timed_membership_restarts_from_now_not_stacked(self) -> None:
        # Simulate an expired membership by inserting one directly with a
        # past expiry, then extending -- the new expiry must be based on
        # "now", not on the stale past expiry.
        collection = self._db.get_collection("memberships")
        past = datetime.now(timezone.utc) - timedelta(days=10)
        await collection.insert_one(
            {
                "user_id": 1,
                "product_id": PRODUCT["_id"],
                "status": "active",
                "is_lifetime": False,
                "started_at": past - timedelta(days=30),
                "expires_at": past,
                "applied_order_ids": [],
            }
        )

        plan = _plan(duration_days=30)
        updated = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD2")
        self.assertGreater(updated["expires_at"], datetime.now(timezone.utc) + timedelta(days=29))

    async def test_lifetime_plan_grants_lifetime_membership(self) -> None:
        plan = _plan(is_lifetime=True)
        membership = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        self.assertTrue(membership["is_lifetime"])
        self.assertIsNone(membership["expires_at"])
        self.assertTrue(memberships.is_active(membership))

    async def test_existing_lifetime_membership_is_never_downgraded(self) -> None:
        lifetime_plan = _plan(is_lifetime=True, code="lifetime")
        await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=lifetime_plan, order_id="ORD1")

        timed_plan = _plan(duration_days=30, code="timed")
        updated = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=timed_plan, order_id="ORD2")

        self.assertTrue(updated["is_lifetime"])
        self.assertIsNone(updated["expires_at"])

    async def test_is_active_false_for_missing_membership(self) -> None:
        self.assertFalse(memberships.is_active(None))

    # -----------------------------------------------------------------
    # Idempotency via applied_order_ids
    # -----------------------------------------------------------------

    async def test_same_order_id_does_not_double_extend(self) -> None:
        """Applying the same order_id twice must not extend twice."""
        plan = _plan(duration_days=30)
        first = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        second = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")

        # Expiry must be the same -- the second call was a no-op.
        self.assertEqual(first["expires_at"], second["expires_at"])

    async def test_different_order_ids_each_extend_once(self) -> None:
        """Each distinct order_id may extend the membership exactly once."""
        plan = _plan(duration_days=30)
        first = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        second = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD2")
        third = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD2")  # replay

        # ORD2 extends once, not twice.
        self.assertGreater(second["expires_at"], first["expires_at"])
        self.assertEqual(second["expires_at"], third["expires_at"])

    async def test_applied_order_ids_accumulates_across_renewals(self) -> None:
        """Every applied order_id is recorded in applied_order_ids."""
        plan = _plan(duration_days=30)
        await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD-A")
        membership = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD-B")
        applied = membership.get("applied_order_ids", [])
        self.assertIn("ORD-A", applied)
        self.assertIn("ORD-B", applied)

    async def test_idempotent_apply_does_not_create_duplicate_entry(self) -> None:
        """applied_order_ids must not contain duplicates after a replay."""
        plan = _plan(duration_days=30)
        await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        membership = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        applied = membership.get("applied_order_ids", [])
        self.assertEqual(applied.count("ORD1"), 1)

    async def test_lifetime_idempotent_second_call_returns_lifetime(self) -> None:
        """Replaying a lifetime order must not degrade the membership."""
        plan = _plan(is_lifetime=True)
        await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        second = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        self.assertTrue(second["is_lifetime"])
        self.assertIsNone(second["expires_at"])

    # -----------------------------------------------------------------
    # Crash recovery (Part 03 — Req 4)
    # -----------------------------------------------------------------

    async def test_crash_recovery_replay_does_not_double_extend(self) -> None:
        """Simulates crash after membership update but before order.fulfilled.

        On crash recovery the caller replays activate_or_extend for the same
        order. The applied_order_ids guard ensures no second extension occurs.
        """
        plan = _plan(duration_days=30)
        first = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="CRASH-ORD")
        # Simulate crash recovery: replay the same order.
        replayed = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="CRASH-ORD")

        # Membership unchanged -- no double extension.
        self.assertEqual(first["expires_at"], replayed["expires_at"])
        applied = replayed.get("applied_order_ids", [])
        self.assertEqual(applied.count("CRASH-ORD"), 1, "Order ID must not appear twice.")

    async def test_crash_recovery_does_not_affect_subsequent_new_order(self) -> None:
        """After a crash-recovery replay, a subsequent NEW order still extends correctly."""
        plan = _plan(duration_days=30)
        first = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        # Crash-recovery replay.
        await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD1")
        # New distinct order -- should still extend from first's expiry.
        second = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="ORD2")
        self.assertGreater(second["expires_at"], first["expires_at"])

    # -----------------------------------------------------------------
    # Concurrent distinct orders (Part 03 — Req 3 / no lost expiry)
    # -----------------------------------------------------------------

    async def test_two_concurrent_distinct_orders_both_extend(self) -> None:
        """Concurrent calls with different order_ids must each extend once.

        In asyncio (cooperative multitasking) the calls run sequentially,
        but the aggregate result must equal two full extensions stacked on top
        of the initial activation -- no extension is lost.
        """
        plan = _plan(duration_days=30)
        # Establish the initial membership.
        base = await memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="BASE")
        base_expires = base["expires_at"]

        # Two further distinct orders submitted concurrently.
        results = await asyncio.gather(
            memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="CONC-1"),
            memberships.activate_or_extend(user_id=1, product=PRODUCT, plan=plan, order_id="CONC-2"),
        )
        final_expires = max(r["expires_at"] for r in results)
        expected_min = base_expires + timedelta(days=59)  # 2 * 30 days
        self.assertGreaterEqual(
            final_expires,
            expected_min,
            "Both concurrent extensions must stack: no extension lost.",
        )

    async def test_no_lost_expiry_extension_with_sequential_distinct_orders(self) -> None:
        """Three distinct sequential orders must produce exactly 3 × duration extension."""
        plan = _plan(duration_days=10)
        r1 = await memberships.activate_or_extend(user_id=2, product=PRODUCT, plan=plan, order_id="S1")
        r2 = await memberships.activate_or_extend(user_id=2, product=PRODUCT, plan=plan, order_id="S2")
        r3 = await memberships.activate_or_extend(user_id=2, product=PRODUCT, plan=plan, order_id="S3")

        # Each extension stacks; total is 30 days beyond now.
        expected_min = r1["expires_at"] + timedelta(days=19)  # 2 more * 10
        self.assertGreaterEqual(r3["expires_at"], expected_min)
        self.assertGreater(r3["expires_at"], r2["expires_at"])
        self.assertGreater(r2["expires_at"], r1["expires_at"])

    async def test_lifetime_remains_lifetime_after_concurrent_timed_order(self) -> None:
        """An existing lifetime membership is not downgraded by any concurrent timed order."""
        lifetime_plan = _plan(is_lifetime=True, code="lt")
        timed_plan = _plan(duration_days=30, code="t30")

        await memberships.activate_or_extend(user_id=3, product=PRODUCT, plan=lifetime_plan, order_id="LT1")
        result = await memberships.activate_or_extend(user_id=3, product=PRODUCT, plan=timed_plan, order_id="T1")

        self.assertTrue(result["is_lifetime"])
        self.assertIsNone(result["expires_at"])


if __name__ == "__main__":
    unittest.main()
