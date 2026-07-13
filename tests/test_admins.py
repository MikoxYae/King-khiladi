"""Tests for database/admins.py."""

import unittest

from database import admins
from tests.fake_mongo import FakeDatabase


def _owner_id() -> int:
    """Return the configured OWNER_ID from config."""
    return admins.is_owner.__globals__["config"].OWNER_ID


class AdminsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._db = FakeDatabase()
        self._orig_get_collection = admins.get_collection
        admins.get_collection = self._db.get_collection

    def tearDown(self) -> None:
        admins.get_collection = self._orig_get_collection

    async def test_owner_is_always_staff_without_being_added(self) -> None:
        self.assertTrue(await admins.is_staff(_owner_id()))

    async def test_add_and_check_admin(self) -> None:
        await admins.add_admin(555, added_by=_owner_id())
        self.assertTrue(await admins.is_admin(555))
        self.assertTrue(await admins.is_staff(555))

    async def test_cannot_add_owner_as_admin(self) -> None:
        owner_id = _owner_id()
        with self.assertRaises(ValueError):
            await admins.add_admin(owner_id, added_by=owner_id)

    async def test_cannot_add_duplicate_admin(self) -> None:
        await admins.add_admin(555, added_by=_owner_id())
        with self.assertRaises(ValueError):
            await admins.add_admin(555, added_by=_owner_id())

    async def test_owner_cannot_be_removed(self) -> None:
        owner_id = _owner_id()
        with self.assertRaises(ValueError):
            await admins.remove_admin(owner_id, requested_by=owner_id)

    async def test_admin_cannot_remove_self(self) -> None:
        await admins.add_admin(555, added_by=_owner_id())
        with self.assertRaises(ValueError):
            await admins.remove_admin(555, requested_by=555)

    async def test_remove_nonexistent_admin_returns_false(self) -> None:
        removed = await admins.remove_admin(999999, requested_by=_owner_id())
        self.assertFalse(removed)

    async def test_random_user_is_not_staff(self) -> None:
        self.assertFalse(await admins.is_staff(123456789))

    # -----------------------------------------------------------------
    # Existing passing tests (adapted for owner-check requirement)
    # -----------------------------------------------------------------

    async def test_admin_is_staff(self) -> None:
        """An added admin is recognized as staff (is_staff returns True)."""
        await admins.add_admin(777, added_by=_owner_id())
        self.assertTrue(await admins.is_staff(777))
        self.assertFalse(admins.is_owner(777))

    async def test_admin_can_be_removed_by_another_user(self) -> None:
        """An admin may be removed by another staff member (DB allows it)."""
        owner_id = _owner_id()
        await admins.add_admin(888, added_by=owner_id)
        removed = await admins.remove_admin(888, requested_by=owner_id)
        self.assertTrue(removed)
        self.assertFalse(await admins.is_admin(888))

    async def test_removed_admin_is_no_longer_staff(self) -> None:
        """After removal, is_staff must return False for the ex-admin."""
        owner_id = _owner_id()
        await admins.add_admin(999, added_by=owner_id)
        await admins.remove_admin(999, requested_by=owner_id)
        self.assertFalse(await admins.is_staff(999))

    async def test_multiple_admins_can_be_added_independently(self) -> None:
        await admins.add_admin(100, added_by=_owner_id())
        await admins.add_admin(200, added_by=_owner_id())
        self.assertTrue(await admins.is_staff(100))
        self.assertTrue(await admins.is_staff(200))

    async def test_removing_one_admin_does_not_affect_another(self) -> None:
        owner_id = _owner_id()
        await admins.add_admin(300, added_by=owner_id)
        await admins.add_admin(400, added_by=owner_id)
        await admins.remove_admin(300, requested_by=owner_id)
        self.assertFalse(await admins.is_staff(300))
        self.assertTrue(await admins.is_staff(400))

    # -----------------------------------------------------------------
    # New Part 03 authorization tests
    # -----------------------------------------------------------------

    async def test_non_owner_cannot_add_admin_via_repository(self) -> None:
        """A normal user (not the owner) must not be able to add an admin
        through a direct repository call -- UI checks are not enough."""
        with self.assertRaises(ValueError):
            await admins.add_admin(555, added_by=123456)  # 123456 is not the owner

    async def test_admin_cannot_add_another_admin(self) -> None:
        """An existing admin (who is not the owner) may not add a new admin."""
        owner_id = _owner_id()
        await admins.add_admin(600, added_by=owner_id)  # 600 is now an admin
        with self.assertRaises(ValueError):
            await admins.add_admin(601, added_by=600)  # 600 is admin, not owner

    async def test_non_staff_cannot_remove_admin(self) -> None:
        """A user who is neither owner nor admin may not remove any admin."""
        owner_id = _owner_id()
        await admins.add_admin(700, added_by=owner_id)
        with self.assertRaises(ValueError):
            await admins.remove_admin(700, requested_by=99999)  # 99999 is not staff

    async def test_admin_can_remove_another_admin(self) -> None:
        """An admin may remove another (non-self, non-owner) admin."""
        owner_id = _owner_id()
        await admins.add_admin(800, added_by=owner_id)  # remover
        await admins.add_admin(801, added_by=owner_id)  # target
        removed = await admins.remove_admin(801, requested_by=800)
        self.assertTrue(removed)
        self.assertFalse(await admins.is_staff(801))

    async def test_owner_can_remove_any_admin(self) -> None:
        """The owner may remove any admin."""
        owner_id = _owner_id()
        await admins.add_admin(900, added_by=owner_id)
        removed = await admins.remove_admin(900, requested_by=owner_id)
        self.assertTrue(removed)

    async def test_add_admin_by_owner_is_recorded_in_db(self) -> None:
        """The added_by field in the DB must reflect who added the admin."""
        owner_id = _owner_id()
        await admins.add_admin(950, added_by=owner_id)
        doc = await admins.get_admin(950)
        self.assertIsNotNone(doc)
        self.assertEqual(doc["added_by"], owner_id)


if __name__ == "__main__":
    unittest.main()
