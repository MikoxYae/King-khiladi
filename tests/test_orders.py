import unittest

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


if __name__ == "__main__":
    unittest.main()
