"""Tests for the persistent-menu Settings input flow.

Covers:
- Session fields (menu_chat_id, menu_message_id, return_view) stored & preserved
- Every input handler uses edit_session_menu, not reply_text/send_message
- delete_user_input called on every handler entry
- /cancel command edits the session menu (not reply_text)
- settings:flow:cancel callback clears session and calls render
- Validation errors keep the session alive and edit the menu
- Multi-step plan creation preserves menu_chat_id across update_session
- Stale cancel button (no session) falls back to settings_home
- Anti-regression: no reply_text / send_message in normal active-session paths
"""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from database import sessions
from tests.fake_mongo import FakeDatabase


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_message(text: str = "", user_id: int = 1) -> MagicMock:
    msg = MagicMock()
    msg.text = text
    msg.from_user.id = user_id
    msg.reply_text = AsyncMock()
    msg.delete = AsyncMock()
    msg.chat.id = 1000
    msg.id = 9000
    return msg


def _make_callback(user_id: int = 1, data: str = "") -> MagicMock:
    cq = MagicMock()
    cq.from_user.id = user_id
    cq.data = data
    cq.answer = AsyncMock()
    msg = MagicMock()
    msg.chat.id = 1000
    msg.id = 9000
    msg.edit_caption = AsyncMock()
    msg.edit_text = AsyncMock()
    msg.photo = None
    cq.message = msg
    return cq


def _make_client() -> MagicMock:
    client = MagicMock()
    client.get_messages = AsyncMock(return_value=MagicMock(empty=False))
    client.send_message = AsyncMock()
    return client


def _base_session(flow: str = "set_upi_id") -> dict:
    return {
        "flow": flow,
        "step": "awaiting_value",
        "data": {},
        "menu_chat_id": 1000,
        "menu_message_id": 9000,
        "return_view": "payment_home",
        "user_id": 1,
    }


# ---------------------------------------------------------------------------
# 1. Session layer: new fields persisted
# ---------------------------------------------------------------------------

class TestSessionFields(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._db = FakeDatabase()
        self._orig = sessions.get_collection
        sessions.get_collection = self._db.get_collection

    def tearDown(self) -> None:
        sessions.get_collection = self._orig

    async def test_start_session_stores_menu_chat_id(self) -> None:
        await sessions.start_session(1, flow="f", step="s", menu_chat_id=100, menu_message_id=200, return_view="rv")
        s = await sessions.get_session(1)
        self.assertEqual(s["menu_chat_id"], 100)

    async def test_start_session_stores_menu_message_id(self) -> None:
        await sessions.start_session(1, flow="f", step="s", menu_chat_id=100, menu_message_id=200, return_view="rv")
        s = await sessions.get_session(1)
        self.assertEqual(s["menu_message_id"], 200)

    async def test_start_session_stores_return_view(self) -> None:
        await sessions.start_session(1, flow="f", step="s", menu_chat_id=100, menu_message_id=200, return_view="payment_home")
        s = await sessions.get_session(1)
        self.assertEqual(s["return_view"], "payment_home")

    async def test_start_session_defaults_menu_fields_to_zero(self) -> None:
        await sessions.start_session(1, flow="f", step="s")
        s = await sessions.get_session(1)
        self.assertEqual(s["menu_chat_id"], 0)
        self.assertEqual(s["menu_message_id"], 0)

    async def test_start_session_defaults_return_view_to_empty(self) -> None:
        await sessions.start_session(1, flow="f", step="s")
        s = await sessions.get_session(1)
        self.assertEqual(s["return_view"], "")

    async def test_update_session_preserves_menu_chat_id(self) -> None:
        await sessions.start_session(1, flow="f", step="s", menu_chat_id=555, menu_message_id=666, return_view="rv")
        await sessions.update_session(1, step="s2")
        s = await sessions.get_session(1)
        self.assertEqual(s["menu_chat_id"], 555)

    async def test_update_session_preserves_menu_message_id(self) -> None:
        await sessions.start_session(1, flow="f", step="s", menu_chat_id=555, menu_message_id=666, return_view="rv")
        await sessions.update_session(1, step="s2")
        s = await sessions.get_session(1)
        self.assertEqual(s["menu_message_id"], 666)

    async def test_update_session_preserves_return_view(self) -> None:
        await sessions.start_session(1, flow="f", step="s", menu_chat_id=1, menu_message_id=2, return_view="plans:abc")
        await sessions.update_session(1, step="s2", data={"x": 1})
        s = await sessions.get_session(1)
        self.assertEqual(s["return_view"], "plans:abc")

    async def test_update_session_can_override_menu_message_id(self) -> None:
        await sessions.start_session(1, flow="f", step="s", menu_chat_id=1, menu_message_id=2, return_view="")
        await sessions.update_session(1, menu_message_id=99)
        s = await sessions.get_session(1)
        self.assertEqual(s["menu_message_id"], 99)

    async def test_start_session_replaces_old_menu_fields(self) -> None:
        await sessions.start_session(1, flow="f", step="s", menu_chat_id=1, menu_message_id=2, return_view="old")
        await sessions.start_session(1, flow="g", step="s2", menu_chat_id=10, menu_message_id=20, return_view="new")
        s = await sessions.get_session(1)
        self.assertEqual(s["return_view"], "new")
        self.assertEqual(s["menu_chat_id"], 10)


# ---------------------------------------------------------------------------
# 2. _settings_flow helpers
# ---------------------------------------------------------------------------

class TestSettingsFlowHelpers(unittest.IsolatedAsyncioTestCase):

    async def test_delete_user_input_calls_message_delete(self) -> None:
        from plugins._settings_flow import delete_user_input
        msg = _make_message()
        await delete_user_input(msg)
        msg.delete.assert_awaited_once()

    async def test_delete_user_input_swallows_exceptions(self) -> None:
        from plugins._settings_flow import delete_user_input
        from pyrogram.errors import RPCError

        msg = _make_message()
        msg.delete = AsyncMock(side_effect=RPCError(400, "MESSAGE_DELETE_FORBIDDEN"))
        await delete_user_input(msg)  # must not raise

    async def test_get_session_menu_message_returns_none_for_zero_chat_id(self) -> None:
        from plugins._settings_flow import get_session_menu_message
        client = _make_client()
        session = {"menu_chat_id": 0, "menu_message_id": 0}
        result = await get_session_menu_message(client, session)
        self.assertIsNone(result)
        client.get_messages.assert_not_called()

    async def test_get_session_menu_message_returns_none_when_empty(self) -> None:
        from plugins._settings_flow import get_session_menu_message
        empty_msg = MagicMock()
        empty_msg.empty = True
        client = _make_client()
        client.get_messages = AsyncMock(return_value=empty_msg)
        session = {"menu_chat_id": 100, "menu_message_id": 200}
        result = await get_session_menu_message(client, session)
        self.assertIsNone(result)

    async def test_edit_session_menu_edits_fetched_message(self) -> None:
        from plugins._settings_flow import edit_session_menu

        fetched_msg = MagicMock()
        fetched_msg.empty = False
        fetched_msg.photo = None
        fetched_msg.edit_text = AsyncMock()

        client = _make_client()
        client.get_messages = AsyncMock(return_value=fetched_msg)

        session = {"menu_chat_id": 100, "menu_message_id": 200}

        kb = InlineKeyboardMarkupStub()
        with patch("plugins._settings_flow.edit_menu_message", new_callable=AsyncMock) as mock_edit:
            await edit_session_menu(
                client, session,
                caption_or_text="hello",
                keyboard=kb,
                fallback_user_id=1,
            )
            mock_edit.assert_awaited_once_with(fetched_msg, caption_or_text="hello", keyboard=kb)

    async def test_edit_session_menu_sends_fallback_when_message_missing(self) -> None:
        from plugins._settings_flow import edit_session_menu

        empty_msg = MagicMock()
        empty_msg.empty = True

        client = _make_client()
        client.get_messages = AsyncMock(return_value=empty_msg)
        new_msg = MagicMock()
        new_msg.chat.id = 1
        new_msg.id = 999
        client.send_message = AsyncMock(return_value=new_msg)

        session = {"menu_chat_id": 100, "menu_message_id": 200}

        kb = InlineKeyboardMarkupStub()
        with patch("plugins._settings_flow.edit_menu_message", new_callable=AsyncMock):
            with patch("database.sessions.update_session", new_callable=AsyncMock) as mock_upd:
                await edit_session_menu(
                    client, session,
                    caption_or_text="hello",
                    keyboard=kb,
                    fallback_user_id=1,
                )
                client.send_message.assert_awaited_once()
                mock_upd.assert_awaited_once()


class InlineKeyboardMarkupStub:
    pass


# ---------------------------------------------------------------------------
# 3. Payment handlers edit menu, not reply_text
# ---------------------------------------------------------------------------

class TestPaymentHandlers(unittest.IsolatedAsyncioTestCase):

    @patch("plugins.settings_payment.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_payment.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_payment.update_settings", new_callable=AsyncMock)
    @patch("plugins.settings_payment.build_payment_caption", new_callable=AsyncMock)
    @patch("plugins.settings_payment.clear_session", new_callable=AsyncMock)
    async def test_set_upi_id_valid_calls_edit_session_menu(
        self, mock_clear, mock_caption, mock_update, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_payment import handle_set_upi_id_input

        mock_caption.return_value = ("caption", False)
        client = _make_client()
        message = _make_message("user@bank")
        session = _base_session("set_upi_id")

        await handle_set_upi_id_input(client, message, session)

        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_payment.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_payment.delete_user_input", new_callable=AsyncMock)
    async def test_set_upi_id_invalid_edits_menu_with_error(
        self, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_payment import handle_set_upi_id_input

        client = _make_client()
        message = _make_message("notaupiid")
        session = _base_session("set_upi_id")

        await handle_set_upi_id_input(client, message, session)

        mock_edit.assert_awaited_once()
        mock_delete.assert_awaited_once()

    @patch("plugins.settings_payment.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_payment.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_payment.update_settings", new_callable=AsyncMock)
    @patch("plugins.settings_payment.build_payment_caption", new_callable=AsyncMock)
    @patch("plugins.settings_payment.clear_session", new_callable=AsyncMock)
    async def test_set_payee_name_valid_calls_edit_session_menu(
        self, mock_clear, mock_caption, mock_update, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_payment import handle_set_payee_name_input

        mock_caption.return_value = ("caption", False)
        client = _make_client()
        message = _make_message("John Doe")
        session = _base_session("set_payee_name")

        await handle_set_payee_name_input(client, message, session)

        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_payment.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_payment.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_payment.update_settings", new_callable=AsyncMock)
    @patch("plugins.settings_payment.build_payment_caption", new_callable=AsyncMock)
    @patch("plugins.settings_payment.clear_session", new_callable=AsyncMock)
    async def test_set_api_key_valid_deletes_input_before_saving(
        self, mock_clear, mock_caption, mock_update, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_payment import handle_set_api_key_input

        mock_caption.return_value = ("caption", False)
        client = _make_client()
        message = _make_message("secretkey123")
        session = _base_session("set_api_key")

        await handle_set_api_key_input(client, message, session)

        mock_delete.assert_awaited_once()
        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()


# ---------------------------------------------------------------------------
# 4. Support handler
# ---------------------------------------------------------------------------

class TestSupportHandler(unittest.IsolatedAsyncioTestCase):

    @patch("plugins.settings_support.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_support.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_support.update_settings", new_callable=AsyncMock)
    @patch("plugins.settings_support.build_support_caption", new_callable=AsyncMock)
    @patch("plugins.settings_support.clear_session", new_callable=AsyncMock)
    async def test_set_support_id_valid_edits_menu(
        self, mock_clear, mock_caption, mock_update, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_support import handle_set_support_id_input

        mock_caption.return_value = "<b>sᴜᴘᴘᴏʀᴛ</b>"
        client = _make_client()
        client.get_chat = AsyncMock(return_value=MagicMock(username="testuser"))
        message = _make_message("12345678")
        session = {
            "flow": "set_support_id", "step": "awaiting_user_id", "data": {},
            "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "support_home", "user_id": 1,
        }

        await handle_set_support_id_input(client, message, session)

        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_support.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_support.delete_user_input", new_callable=AsyncMock)
    async def test_set_support_id_invalid_edits_menu_with_error(
        self, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_support import handle_set_support_id_input

        client = _make_client()
        message = _make_message("notanid")
        session = {
            "flow": "set_support_id", "step": "awaiting_user_id", "data": {},
            "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "support_home", "user_id": 1,
        }

        await handle_set_support_id_input(client, message, session)

        mock_edit.assert_awaited_once()
        mock_delete.assert_awaited_once()


# ---------------------------------------------------------------------------
# 5. Admin add handler
# ---------------------------------------------------------------------------

class TestAdminAddHandler(unittest.IsolatedAsyncioTestCase):

    @patch("plugins.settings_admins.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_admins.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_admins.is_owner", return_value=True)
    async def test_add_admin_invalid_id_edits_menu_with_error(
        self, mock_owner, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_admins import handle_add_admin_input

        client = _make_client()
        message = _make_message("notanid")
        session = {
            "flow": "add_admin", "step": "awaiting_user_id", "data": {},
            "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "admins_home", "user_id": 1,
        }

        await handle_add_admin_input(client, message, session)

        mock_edit.assert_awaited_once()
        mock_delete.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_admins.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_admins.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_admins.clear_session", new_callable=AsyncMock)
    @patch("plugins.settings_admins.is_owner", return_value=True)
    async def test_add_admin_valid_id_shows_confirmation(
        self, mock_owner, mock_clear, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_admins import handle_add_admin_input

        client = _make_client()
        resolved = MagicMock()
        resolved.first_name = "Alice"
        resolved.last_name = None
        resolved.username = "alice"
        client.get_users = AsyncMock(return_value=resolved)
        message = _make_message("12345678")
        session = {
            "flow": "add_admin", "step": "awaiting_user_id", "data": {},
            "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "admins_home", "user_id": 1,
        }

        await handle_add_admin_input(client, message, session)

        mock_clear.assert_awaited_once()
        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_admins.clear_session", new_callable=AsyncMock)
    @patch("plugins.settings_admins.is_owner", return_value=False)
    async def test_add_admin_non_owner_aborts(self, mock_owner, mock_clear) -> None:
        from plugins.settings_admins import handle_add_admin_input

        client = _make_client()
        message = _make_message("12345678")
        session = {
            "flow": "add_admin", "step": "awaiting_user_id", "data": {},
            "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "admins_home", "user_id": 2,
        }

        await handle_add_admin_input(client, message, session)

        mock_clear.assert_awaited_once()
        message.reply_text.assert_not_awaited()


# ---------------------------------------------------------------------------
# 6. Premium handlers
# ---------------------------------------------------------------------------

class TestPremiumHandlers(unittest.IsolatedAsyncioTestCase):

    @patch("plugins.settings_premium.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_premium.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.find_active_product_by_name", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.create_product", new_callable=AsyncMock)
    @patch("plugins.settings_premium.clear_session", new_callable=AsyncMock)
    async def test_add_product_name_valid_edits_menu(
        self, mock_clear, mock_create, mock_find, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_premium import handle_add_product_name_input

        mock_find.return_value = None
        mock_create.return_value = {"code": "abc123", "name": "TestProduct"}
        client = _make_client()
        message = _make_message("TestProduct")
        session = {"flow": "add_product_name", "step": "awaiting_name", "data": {},
                   "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "premium_home"}

        await handle_add_product_name_input(client, message, session)

        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_premium.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_premium.delete_user_input", new_callable=AsyncMock)
    async def test_add_product_name_invalid_edits_menu_with_error(
        self, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_premium import handle_add_product_name_input

        client = _make_client()
        message = _make_message("")
        session = {"flow": "add_product_name", "step": "awaiting_name", "data": {},
                   "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "premium_home"}

        await handle_add_product_name_input(client, message, session)

        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_premium.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_premium.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_premium.update_session", new_callable=AsyncMock)
    async def test_add_plan_name_valid_advances_step(
        self, mock_upd, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_premium import handle_add_plan_name_input

        client = _make_client()
        message = _make_message("Basic Plan")
        session = {"flow": "add_plan_name", "step": "awaiting_name",
                   "data": {"product_id": "507f1f77bcf86cd799439011"},
                   "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "plans:abc"}

        await handle_add_plan_name_input(client, message, session)

        mock_upd.assert_awaited_once()
        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_premium.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_premium.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_premium.update_session", new_callable=AsyncMock)
    async def test_add_plan_duration_lifetime_advances_step(
        self, mock_upd, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_premium import handle_add_plan_duration_input

        client = _make_client()
        message = _make_message("lifetime")
        session = {"flow": "add_plan_duration", "step": "awaiting_duration",
                   "data": {"product_id": "507f1f77bcf86cd799439011", "name": "Gold"},
                   "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "plans:abc"}

        await handle_add_plan_duration_input(client, message, session)

        mock_upd.assert_awaited_once()
        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_premium.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_premium.delete_user_input", new_callable=AsyncMock)
    async def test_add_plan_duration_invalid_edits_menu_with_error(
        self, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_premium import handle_add_plan_duration_input

        client = _make_client()
        message = _make_message("notanumber")
        session = {"flow": "add_plan_duration", "step": "awaiting_duration",
                   "data": {"product_id": "507f1f77bcf86cd799439011", "name": "Gold"},
                   "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "plans:abc"}

        await handle_add_plan_duration_input(client, message, session)

        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_premium.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_premium.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.get_product_by_id", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.create_plan", new_callable=AsyncMock)
    @patch("plugins.settings_premium.clear_session", new_callable=AsyncMock)
    async def test_add_plan_price_valid_edits_menu(
        self, mock_clear, mock_create, mock_get_product, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_premium import handle_add_plan_price_input

        mock_get_product.return_value = {"_id": "pid", "code": "abc123", "name": "Gold", "deleted": False}
        mock_create.return_value = {"code": "plnx", "name": "Gold Plan"}
        client = _make_client()
        message = _make_message("999")
        session = {"flow": "add_plan_rate", "step": "awaiting_price",
                   "data": {"product_id": "507f1f77bcf86cd799439011", "name": "Gold", "is_lifetime": False, "duration_days": 30},
                   "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "plans:abc"}

        await handle_add_plan_price_input(client, message, session)

        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_premium.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_premium.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.get_plan_by_id", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.update_plan", new_callable=AsyncMock)
    @patch("plugins.settings_premium.clear_session", new_callable=AsyncMock)
    async def test_edit_plan_name_valid_edits_menu(
        self, mock_clear, mock_update, mock_get_plan, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_premium import handle_edit_plan_name_input

        mock_get_plan.return_value = {"_id": "pid", "code": "plnabc", "name": "OldName", "deleted": False}
        client = _make_client()
        message = _make_message("NewName")
        session = {"flow": "edit_plan_name", "step": "awaiting_value",
                   "data": {"plan_id": "507f1f77bcf86cd799439011"},
                   "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "plan:plnabc"}

        await handle_edit_plan_name_input(client, message, session)

        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_premium.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_premium.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.get_plan_by_id", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.update_plan", new_callable=AsyncMock)
    @patch("plugins.settings_premium.clear_session", new_callable=AsyncMock)
    async def test_edit_plan_duration_valid_edits_menu(
        self, mock_clear, mock_update, mock_get_plan, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_premium import handle_edit_plan_duration_input

        mock_get_plan.return_value = {"_id": "pid", "code": "plnabc", "name": "Gold", "deleted": False}
        client = _make_client()
        message = _make_message("90")
        session = {"flow": "edit_plan_duration", "step": "awaiting_value",
                   "data": {"plan_id": "507f1f77bcf86cd799439011"},
                   "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "plan:plnabc"}

        await handle_edit_plan_duration_input(client, message, session)

        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_premium.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_premium.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.get_plan_by_id", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.update_plan", new_callable=AsyncMock)
    @patch("plugins.settings_premium.clear_session", new_callable=AsyncMock)
    async def test_edit_plan_rate_valid_edits_menu(
        self, mock_clear, mock_update, mock_get_plan, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_premium import handle_edit_plan_rate_input

        mock_get_plan.return_value = {"_id": "pid", "code": "plnabc", "name": "Gold", "deleted": False}
        client = _make_client()
        message = _make_message("500")
        session = {"flow": "edit_plan_rate", "step": "awaiting_value",
                   "data": {"plan_id": "507f1f77bcf86cd799439011"},
                   "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "plan:plnabc"}

        await handle_edit_plan_rate_input(client, message, session)

        mock_edit.assert_awaited_once()
        message.reply_text.assert_not_awaited()


# ---------------------------------------------------------------------------
# 7. Cancel command behaviour
# ---------------------------------------------------------------------------

class TestCancelCommand(unittest.IsolatedAsyncioTestCase):

    @patch("plugins.settings_input.get_session_menu_message", new_callable=AsyncMock)
    @patch("plugins.settings_input._render_return_view", new_callable=AsyncMock)
    @patch("plugins.settings_input.clear_session", new_callable=AsyncMock)
    @patch("plugins.settings_input.get_session", new_callable=AsyncMock)
    @patch("plugins.settings_input.delete_user_input", new_callable=AsyncMock)
    async def test_cancel_with_session_deletes_input_and_renders(
        self, mock_del, mock_get, mock_clear, mock_render, mock_get_msg
    ) -> None:
        from plugins.settings_input import settings_cancel_command

        session = _base_session()
        mock_get.return_value = session
        menu_msg = MagicMock()
        mock_get_msg.return_value = menu_msg

        client = _make_client()
        message = _make_message("/cancel")

        await settings_cancel_command(client, message)

        mock_del.assert_awaited_once()
        mock_clear.assert_awaited_once()
        mock_render.assert_awaited_once()
        message.reply_text.assert_not_awaited()

    @patch("plugins.settings_input.get_session", new_callable=AsyncMock)
    async def test_cancel_without_session_sends_reply(self, mock_get) -> None:
        from plugins.settings_input import settings_cancel_command

        mock_get.return_value = None
        client = _make_client()
        message = _make_message("/cancel")

        await settings_cancel_command(client, message)

        message.reply_text.assert_awaited_once()


# ---------------------------------------------------------------------------
# 8. settings:flow:cancel callback
# ---------------------------------------------------------------------------

class TestFlowCancelCallback(unittest.IsolatedAsyncioTestCase):

    @patch("plugins.settings_input._render_return_view", new_callable=AsyncMock)
    @patch("plugins.settings_input.clear_session", new_callable=AsyncMock)
    @patch("plugins.settings_input.get_session", new_callable=AsyncMock)
    @patch("plugins.settings_input.is_staff", new_callable=AsyncMock)
    @patch("plugins.settings_input.safe_answer_callback", new_callable=AsyncMock)
    async def test_flow_cancel_clears_session_and_renders(
        self, mock_answer, mock_staff, mock_get_sess, mock_clear, mock_render
    ) -> None:
        from plugins.settings_input import settings_flow_cancel_callback

        mock_staff.return_value = True
        session = _base_session()
        session["return_view"] = "payment_home"
        mock_get_sess.return_value = session

        client = _make_client()
        cq = _make_callback(data="settings:flow:cancel")

        await settings_flow_cancel_callback(client, cq)

        mock_clear.assert_awaited_once()
        mock_render.assert_awaited_once()

    @patch("plugins.settings_input._render_return_view", new_callable=AsyncMock)
    @patch("plugins.settings_input.clear_session", new_callable=AsyncMock)
    @patch("plugins.settings_input.get_session", new_callable=AsyncMock)
    @patch("plugins.settings_input.is_staff", new_callable=AsyncMock)
    @patch("plugins.settings_input.safe_answer_callback", new_callable=AsyncMock)
    async def test_flow_cancel_stale_button_still_renders(
        self, mock_answer, mock_staff, mock_get_sess, mock_clear, mock_render
    ) -> None:
        from plugins.settings_input import settings_flow_cancel_callback

        mock_staff.return_value = True
        mock_get_sess.return_value = None  # No active session

        client = _make_client()
        cq = _make_callback(data="settings:flow:cancel")

        await settings_flow_cancel_callback(client, cq)

        # Session was already gone -- clear_session should NOT be called
        mock_clear.assert_not_awaited()
        # But the parent view must still be rendered
        mock_render.assert_awaited_once()

    @patch("plugins.settings_input.safe_answer_callback", new_callable=AsyncMock)
    @patch("plugins.settings_input.is_staff", new_callable=AsyncMock)
    async def test_flow_cancel_unauthorized_user_gets_alert(
        self, mock_staff, mock_answer
    ) -> None:
        from plugins.settings_input import settings_flow_cancel_callback

        mock_staff.return_value = False
        client = _make_client()
        cq = _make_callback(data="settings:flow:cancel")

        await settings_flow_cancel_callback(client, cq)

        # alert sent, not rendered
        mock_answer.assert_awaited()


# ---------------------------------------------------------------------------
# 9. Anti-regression: no reply_text in normal paths
# ---------------------------------------------------------------------------

class TestAntiRegressionNoReplyText(unittest.IsolatedAsyncioTestCase):
    """Verify handler call signatures do not include reply_text invocations in
    the normal (non-error / non-cancel) paths by checking the patched
    edit_session_menu was invoked and reply_text was not."""

    @patch("plugins.settings_payment.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_payment.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_payment.update_settings", new_callable=AsyncMock)
    @patch("plugins.settings_payment.build_payment_caption", new_callable=AsyncMock)
    @patch("plugins.settings_payment.clear_session", new_callable=AsyncMock)
    async def test_no_reply_text_in_set_payee_name_success(
        self, mock_clear, mock_caption, mock_update, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_payment import handle_set_payee_name_input

        mock_caption.return_value = ("c", False)
        client = _make_client()
        message = _make_message("Merchant Name")
        session = _base_session("set_payee_name")

        await handle_set_payee_name_input(client, message, session)

        self.assertEqual(message.reply_text.await_count, 0)

    @patch("plugins.settings_premium.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_premium.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.get_plan_by_id", new_callable=AsyncMock)
    @patch("plugins.settings_premium.catalog.update_plan", new_callable=AsyncMock)
    @patch("plugins.settings_premium.clear_session", new_callable=AsyncMock)
    async def test_no_reply_text_in_edit_plan_rate_success(
        self, mock_clear, mock_update, mock_get_plan, mock_delete, mock_edit
    ) -> None:
        from plugins.settings_premium import handle_edit_plan_rate_input

        mock_get_plan.return_value = {"_id": "pid", "code": "pl1", "name": "G", "deleted": False}
        client = _make_client()
        message = _make_message("100")
        session = {"flow": "edit_plan_rate", "step": "awaiting_value",
                   "data": {"plan_id": "507f1f77bcf86cd799439011"},
                   "menu_chat_id": 1000, "menu_message_id": 9000, "return_view": "plan:pl1"}

        await handle_edit_plan_rate_input(client, message, session)

        self.assertEqual(message.reply_text.await_count, 0)


if __name__ == "__main__":
    unittest.main()
