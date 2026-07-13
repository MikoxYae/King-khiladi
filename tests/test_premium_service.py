"""Tests for services/premium_service.py.

Focus: fulfillment uses order snapshot fields (not catalog), and is idempotent
across crash-recovery replays.
"""

import unittest
from unittest.mock import AsyncMock, patch

from bson import ObjectId


def _make_order(*, order_id="ORD-TEST-1", user_id=42, amount=199, duration_days=30, is_lifetime=False):
    return {
        "_id": ObjectId(),
        "order_id": order_id,
        "user_id": user_id,
        "product_id": ObjectId(),
        "product_code": "abc123",
        "product_name": "Netflix",
        "plan_id": ObjectId(),
        "plan_code": "p001",
        "plan_name": "1 Month",
        "duration_days": duration_days,
        "is_lifetime": is_lifetime,
        "amount": amount,
        "status": "paid",
        "fulfilled": False,
        "chat_id": None,
        "message_id": None,
    }


class FulfillPaidOrderSnapshotTests(unittest.IsolatedAsyncioTestCase):
    """Req 9: fulfill_paid_order must use order snapshot fields, not catalog."""

    async def test_fulfill_uses_order_snapshot_not_catalog(self) -> None:
        """Product/plan fields come from the order, not from catalog.get_*."""
        from services.premium_service import fulfill_paid_order

        order = _make_order(duration_days=30, is_lifetime=False)

        with patch("services.premium_service.memberships") as mock_memberships, \
             patch("services.premium_service.orders") as mock_orders:
            mock_memberships.activate_or_extend = AsyncMock(return_value={"_id": "m1"})
            mock_orders.mark_fulfilled = AsyncMock()

            result = await fulfill_paid_order(None, order)

        self.assertTrue(result)
        # activate_or_extend must have been called with the plan dict built
        # from the order snapshot (not from catalog).
        call_kwargs = mock_memberships.activate_or_extend.call_args.kwargs
        self.assertEqual(call_kwargs["plan"]["name"], "1 Month")
        self.assertEqual(call_kwargs["plan"]["duration_days"], 30)
        self.assertFalse(call_kwargs["plan"]["is_lifetime"])
        self.assertEqual(call_kwargs["product"]["name"], "Netflix")
        self.assertEqual(call_kwargs["product"]["code"], "abc123")

    async def test_fulfill_passes_correct_order_id_to_activate(self) -> None:
        from services.premium_service import fulfill_paid_order

        order = _make_order(order_id="ORD-XYZ")

        with patch("services.premium_service.memberships") as mock_memberships, \
             patch("services.premium_service.orders") as mock_orders:
            mock_memberships.activate_or_extend = AsyncMock(return_value={"_id": "m1"})
            mock_orders.mark_fulfilled = AsyncMock()

            await fulfill_paid_order(None, order)

        call_kwargs = mock_memberships.activate_or_extend.call_args.kwargs
        self.assertEqual(call_kwargs["order_id"], "ORD-XYZ")

    async def test_fulfill_marks_order_fulfilled_after_activation(self) -> None:
        from services.premium_service import fulfill_paid_order

        order = _make_order()

        with patch("services.premium_service.memberships") as mock_memberships, \
             patch("services.premium_service.orders") as mock_orders:
            mock_memberships.activate_or_extend = AsyncMock(return_value={"_id": "m1"})
            mock_orders.mark_fulfilled = AsyncMock()

            await fulfill_paid_order(None, order)

        mock_orders.mark_fulfilled.assert_awaited_once_with(order["_id"])

    async def test_fulfill_returns_false_on_membership_error(self) -> None:
        """A database error during membership activation returns False, not raises."""
        from services.premium_service import fulfill_paid_order

        order = _make_order()

        with patch("services.premium_service.memberships") as mock_memberships, \
             patch("services.premium_service.orders"):
            mock_memberships.activate_or_extend = AsyncMock(
                side_effect=RuntimeError("DB error")
            )

            result = await fulfill_paid_order(None, order)

        self.assertFalse(result)

    async def test_fulfill_lifetime_order_uses_snapshot_is_lifetime_true(self) -> None:
        from services.premium_service import fulfill_paid_order

        order = _make_order(duration_days=0, is_lifetime=True)

        with patch("services.premium_service.memberships") as mock_memberships, \
             patch("services.premium_service.orders") as mock_orders:
            mock_memberships.activate_or_extend = AsyncMock(return_value={"_id": "m1"})
            mock_orders.mark_fulfilled = AsyncMock()

            await fulfill_paid_order(None, order)

        call_kwargs = mock_memberships.activate_or_extend.call_args.kwargs
        self.assertTrue(call_kwargs["plan"]["is_lifetime"])


if __name__ == "__main__":
    unittest.main()
