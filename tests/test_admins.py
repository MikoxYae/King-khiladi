import unittest

from database import admins
from tests.fake_mongo import FakeDatabase


class AdminsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._db = FakeDatabase()
        self._orig_get_collection = admins.get_collection
        admins.get_collection = self._db.get_collection

    def tearDown(self) -> None:
        admins.get_collection = self._orig_get_collection

    async def test_owner_is_always_staff_without_being_added(self) -> None:
        self.assertTrue(await admins.is_staff(admins.is_owner.__globals__["config"].OWNER_ID))

    async def test_add_and_check_admin(self) -> None:
        await admins.add_admin(555, added_by=1)
        self.assertTrue(await admins.is_admin(555))
        self.assertTrue(await admins.is_staff(555))

    async def test_cannot_add_owner_as_admin(self) -> None:
        owner_id = admins.is_owner.__globals__["config"].OWNER_ID
        with self.assertRaises(ValueError):
            await admins.add_admin(owner_id, added_by=owner_id)

    async def test_cannot_add_duplicate_admin(self) -> None:
        await admins.add_admin(555, added_by=1)
        with self.assertRaises(ValueError):
            await admins.add_admin(555, added_by=1)

    async def test_owner_cannot_be_removed(self) -> None:
        owner_id = admins.is_owner.__globals__["config"].OWNER_ID
        with self.assertRaises(ValueError):
            await admins.remove_admin(owner_id, requested_by=999)

    async def test_admin_cannot_remove_self(self) -> None:
        await admins.add_admin(555, added_by=1)
        with self.assertRaises(ValueError):
            await admins.remove_admin(555, requested_by=555)

    async def test_remove_nonexistent_admin_returns_false(self) -> None:
        removed = await admins.remove_admin(999999, requested_by=1)
        self.assertFalse(removed)

    async def test_random_user_is_not_staff(self) -> None:
        self.assertFalse(await admins.is_staff(123456789))


if __name__ == "__main__":
    unittest.main()
