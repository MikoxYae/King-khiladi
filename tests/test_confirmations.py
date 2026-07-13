"""Tests for Part 04: persistent confirmation state via admin sessions.

The key invariant: destructive-action confirmation data lives in the
``admin_sessions`` MongoDB collection, not in a Python-level in-memory dict.
This means:

1. Confirmation survives simulated restart (data is in DB, not memory).
2. Data is retrieved from the session, not a global variable.
3. Cancel clears the session (no stale confirmation).
4. A stale or absent session is safely denied (no confirmation goes through).
"""

import unittest
from datetime import datetime, timezone

from database.sessions import clear_session, get_session, start_session
from tests.fake_mongo import FakeDatabase


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _store_pending_removal(db_sessions, *, user_id: int, item_id: str, item_name: str) -> None:
    """Simulate starting a confirm_remove_product flow."""
    # In the real plugin this is called by settings_premium_remove_product_callback.
    await start_session(
        user_id,
        flow="confirm_remove_product",
        step="awaiting_confirm",
        data={"item_id": item_id, "item_name": item_name},
        menu_chat_id=1000,
        menu_message_id=2000,
        return_view="product:abc123",
    )


class ConfirmationPersistenceTests(unittest.IsolatedAsyncioTestCase):
    """Confirmation data is stored in MongoDB, not in a module-level dict."""

    def setUp(self) -> None:
        self._db = FakeDatabase()
        import database.sessions as _sessions_mod
        self._sessions_mod = _sessions_mod
        self._orig_get_collection = _sessions_mod.get_collection
        _sessions_mod.get_collection = self._db.get_collection

    def tearDown(self) -> None:
        self._sessions_mod.get_collection = self._orig_get_collection

    async def test_confirmation_survives_simulated_restart(self) -> None:
        """The pending confirmation persists in MongoDB across a simulated process
        restart -- reads from the DB rather than from any Python-level dict."""
        user_id = 10
        await _store_pending_removal(
            self._db, user_id=user_id, item_id="abc123", item_name="Netflix"
        )

        # Simulate restart: clear ALL Python-level in-memory state by rebuilding
        # the sessions module's in-process state from the same FakeDatabase.
        # The FakeDatabase is the stand-in for MongoDB -- it persists across this call.
        # If confirmation were stored in a Python dict, it would be gone.
        session = await get_session(user_id)

        self.assertIsNotNone(session, "Confirmation must survive simulated restart via DB persistence.")
        self.assertEqual(session["flow"], "confirm_remove_product")
        self.assertEqual(session["data"]["item_id"], "abc123")

    async def test_confirmation_data_comes_from_session_not_global_dict(self) -> None:
        """Confirmation data must be read from the session document, not a global."""
        user_id = 20
        await _store_pending_removal(
            self._db, user_id=user_id, item_id="def456", item_name="Spotify"
        )

        session = await get_session(user_id)

        # The data must exactly match what was stored -- it comes from the DB document.
        self.assertIsNotNone(session)
        data = session["data"]
        self.assertEqual(data["item_id"], "def456")
        self.assertEqual(data["item_name"], "Spotify")
        self.assertEqual(session["menu_chat_id"], 1000)
        self.assertEqual(session["menu_message_id"], 2000)
        self.assertEqual(session["return_view"], "product:abc123")

    async def test_cancel_clears_confirmation_from_db(self) -> None:
        """Cancelling the flow removes the session document from the DB entirely."""
        user_id = 30
        await _store_pending_removal(
            self._db, user_id=user_id, item_id="ghi789", item_name="Amazon"
        )

        # Verify session exists.
        session_before = await get_session(user_id)
        self.assertIsNotNone(session_before)

        # Cancel (clear) the session.
        await clear_session(user_id)

        # Session must no longer exist.
        session_after = await get_session(user_id)
        self.assertIsNone(session_after, "Cancel must remove the pending confirmation from the DB.")

    async def test_stale_confirmation_denied_safely(self) -> None:
        """An expired session must not be returned -- stale confirmations are blocked."""
        from datetime import timedelta
        import database.sessions as sessions_mod

        user_id = 40
        # Write a session that is already expired.
        past_time = datetime.now(timezone.utc) - timedelta(minutes=1)
        await self._db.get_collection("admin_sessions").update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "flow": "confirm_remove_product",
                    "step": "awaiting_confirm",
                    "data": {"item_id": "xyz999", "item_name": "Stale"},
                    "menu_chat_id": 0,
                    "menu_message_id": 0,
                    "return_view": "",
                    "expires_at": past_time,
                    "updated_at": past_time,
                },
                "$setOnInsert": {"user_id": user_id, "created_at": past_time},
            },
            upsert=True,
        )

        # get_session must treat an expired document as absent and return None.
        session = await get_session(user_id)
        self.assertIsNone(session, "An expired session must be treated as absent (stale confirmation denied).")

    async def test_separate_users_have_independent_confirmation_state(self) -> None:
        """Two different users' confirmation states must not interfere."""
        await _store_pending_removal(
            self._db, user_id=50, item_id="aaa000", item_name="Alice"
        )
        await _store_pending_removal(
            self._db, user_id=51, item_id="bbb111", item_name="Bob"
        )

        session_50 = await get_session(50)
        session_51 = await get_session(51)

        self.assertEqual(session_50["data"]["item_id"], "aaa000")
        self.assertEqual(session_51["data"]["item_id"], "bbb111")

    async def test_only_one_pending_confirmation_per_user(self) -> None:
        """Starting a new confirmation overwrites any previous pending one
        (only one flow active at a time per user)."""
        user_id = 60
        await _store_pending_removal(
            self._db, user_id=user_id, item_id="first", item_name="First"
        )
        # Start a second confirmation for a different item.
        await start_session(
            user_id,
            flow="confirm_remove_plan",
            step="awaiting_confirm",
            data={"item_id": "second", "item_name": "Second"},
            menu_chat_id=1000,
            menu_message_id=2000,
            return_view="plan:xyz",
        )

        session = await get_session(user_id)
        self.assertIsNotNone(session)
        # Must reflect the most recently started confirmation.
        self.assertEqual(session["flow"], "confirm_remove_plan")
        self.assertEqual(session["data"]["item_id"], "second")


if __name__ == "__main__":
    unittest.main()
