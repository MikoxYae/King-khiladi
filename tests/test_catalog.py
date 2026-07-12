import unittest

from database import catalog
from tests.fake_mongo import FakeDatabase


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._db = FakeDatabase()
        self._original_get_collection = catalog.get_collection
        catalog.get_collection = self._db.get_collection

    def tearDown(self) -> None:
        catalog.get_collection = self._original_get_collection

    async def test_product_code_is_six_lowercase_hex_chars(self) -> None:
        product = await catalog.create_product("Netflix", "Netflix", created_by=1)
        self.assertRegex(product["code"], r"^[0-9a-f]{6}$")

    async def test_product_codes_are_unique(self) -> None:
        codes = set()
        for i in range(20):
            product = await catalog.create_product(f"Product {i}", f"Product {i}", created_by=1)
            codes.add(product["code"])
        self.assertEqual(len(codes), 20)

    async def test_duplicate_name_lookup_is_case_insensitive(self) -> None:
        await catalog.create_product("Netflix", "Netflix", created_by=1)
        found = await catalog.find_active_product_by_name("NETFLIX")
        self.assertIsNotNone(found)

    async def test_soft_delete_product_disables_its_plans(self) -> None:
        product = await catalog.create_product("Spotify", "Spotify", created_by=1)
        plan = await catalog.create_plan(
            product_id=product["_id"], name="1 Month", duration_days=30, is_lifetime=False, price=99, created_by=1
        )
        self.assertTrue(plan["enabled"])

        await catalog.soft_delete_product(product["_id"], updated_by=1)

        deleted_product = await catalog.get_product_by_id(product["_id"])
        self.assertTrue(deleted_product["deleted"])
        self.assertFalse(deleted_product["enabled"])

        reloaded_plan = await catalog.get_plan_by_id(plan["_id"])
        self.assertFalse(reloaded_plan["enabled"])

    async def test_deleted_products_excluded_from_enabled_listing(self) -> None:
        product = await catalog.create_product("Product A", "Product A", created_by=1)
        await catalog.soft_delete_product(product["_id"], updated_by=1)
        enabled = await catalog.list_enabled_products()
        self.assertEqual(enabled, [])

    async def test_count_enabled_plans_across_products(self) -> None:
        product = await catalog.create_product("Product A", "Product A", created_by=1)
        await catalog.create_plan(
            product_id=product["_id"], name="Lifetime", duration_days=0, is_lifetime=True, price=999, created_by=1
        )
        self.assertEqual(await catalog.count_enabled_plans(), 1)


if __name__ == "__main__":
    unittest.main()
