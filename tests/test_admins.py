"""Tests for database/admins.py."""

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

    # -----------------------------------------------------------------
    # New tests (Req 17)
    # -----------------------------------------------------------------

    async def test_admin_is_staff(self) -> None:
        """An added admin is recognized as staff (is_staff returns True)."""
        await admins.add_admin(777, added_by=1)
        self.assertTrue(await admins.is_staff(777))
        # But is NOT the owner.
        self.assertFalse(admins.is_owner(777))

    async def test_admin_can_be_removed_by_another_user(self) -> None:
        """Req 17: an admin may be removed by another staff member (DB allows it)."""
        owner_id = admins.is_owner.__globals__["config"].OWNER_ID
        await admins.add_admin(888, added_by=owner_id)
        removed = await admins.remove_admin(888, requested_by=owner_id)
        self.assertTrue(removed)
        self.assertFalse(await admins.is_admin(888))

    async def test_removed_admin_is_no_longer_staff(self) -> None:
        """After removal, is_staff must return False for the ex-admin."""
        owner_id = admins.is_owner.__globals__["config"].OWNER_ID
        await admins.add_admin(999, added_by=owner_id)
        await admins.remove_admin(999, requested_by=owner_id)
        self.assertFalse(await admins.is_staff(999))

    async def test_multiple_admins_can_be_added_independently(self) -> None:
        await admins.add_admin(100, added_by=1)
        await admins.add_admin(200, added_by=1)
        self.assertTrue(await admins.is_staff(100))
        self.assertTrue(await admins.is_staff(200))

    async def test_removing_one_admin_does_not_affect_another(self) -> None:
        owner_id = admins.is_owner.__globals__["config"].OWNER_ID
        await admins.add_admin(300, added_by=owner_id)
        await admins.add_admin(400, added_by=owner_id)
        await admins.remove_admin(300, requested_by=owner_id)
        self.assertFalse(await admins.is_staff(300))
        self.assertTrue(await admins.is_staff(400))


if __name__ == "__main__":
    unittest.main()
