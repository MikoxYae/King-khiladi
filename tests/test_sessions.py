import unittest
from datetime import datetime, timedelta, timezone

from database import sessions
from tests.fake_mongo import FakeDatabase


class SessionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._db = FakeDatabase()
        self._orig_get_collection = sessions.get_collection
        sessions.get_collection = self._db.get_collection

    def tearDown(self) -> None:
        sessions.get_collection = self._orig_get_collection

    async def test_start_and_get_session_round_trip(self) -> None:
        await sessions.start_session(1, flow="add_admin", step="awaiting_user_id")
        session = await sessions.get_session(1)
        self.assertEqual(session["flow"], "add_admin")
        self.assertEqual(session["step"], "awaiting_user_id")

    async def test_starting_a_new_session_replaces_the_old_one(self) -> None:
        await sessions.start_session(1, flow="add_admin", step="awaiting_user_id")
        await sessions.start_session(1, flow="set_upi_id", step="awaiting_value")
        session = await sessions.get_session(1)
        self.assertEqual(session["flow"], "set_upi_id")

    async def test_update_session_can_change_flow_and_step(self) -> None:
        await sessions.start_session(1, flow="add_plan_name", step="awaiting_name", data={"product_id": "x"})
        await sessions.update_session(1, flow="add_plan_duration", step="awaiting_duration", data={"product_id": "x", "name": "Plan"})
        session = await sessions.get_session(1)
        self.assertEqual(session["flow"], "add_plan_duration")
        self.assertEqual(session["step"], "awaiting_duration")
        self.assertEqual(session["data"]["name"], "Plan")

    async def test_expired_session_is_treated_as_absent(self) -> None:
        await sessions.start_session(1, flow="add_admin", step="awaiting_user_id")
        collection = self._db.get_collection("admin_sessions")
        await collection.update_one(
            {"user_id": 1}, {"$set": {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}}
        )
        session = await sessions.get_session(1)
        self.assertIsNone(session)

    async def test_clear_session_removes_it(self) -> None:
        await sessions.start_session(1, flow="add_admin", step="awaiting_user_id")
        await sessions.clear_session(1)
        self.assertIsNone(await sessions.get_session(1))

    async def test_get_session_for_unknown_user_is_none(self) -> None:
        self.assertIsNone(await sessions.get_session(999))


if __name__ == "__main__":
    unittest.main()
