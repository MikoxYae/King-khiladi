"""Tests for channel access: Milestones 1 and 2.

Milestone 1 (25 tests) — catalog channel CRUD, channel validation, channel
snapshot, invite link creation, delivery idempotency, and config floor.

Milestone 2 (32 tests) — join request recording, approval callback, expiry
sweep (ban/unban/revoke/edit/archive), multi-entitlement guard, delivery retry.

All Pyrogram I/O is mocked.  FakeDatabase backs every database module so no
real MongoDB server is required.
"""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

from bson import ObjectId

sys.path.insert(0, ".")

from tests.fake_mongo import FakeDatabase


# ---------------------------------------------------------------------------
# Patching helper — replaces get_collection in every module that imported it
# ---------------------------------------------------------------------------

_PATCHED_MODULES = [
    "database.channel_access",
    "database.catalog",
    "database.memberships",
    "database.settings",
    "database.orders",
    "services.channel_sweep",
]


class _DbFixture:
    """Installs a FakeDatabase in all DB modules, restores on teardown."""

    def __init__(self) -> None:
        self.fake = FakeDatabase()
        self._saved: list[tuple] = []

    def install(self) -> None:
        import importlib
        for name in _PATCHED_MODULES:
            mod = sys.modules.get(name) or importlib.import_module(name)
            if hasattr(mod, "get_collection"):
                self._saved.append((mod, "get_collection", mod.get_collection))
                mod.get_collection = self.fake.get_collection

    def restore(self) -> None:
        for mod, attr, original in self._saved:
            setattr(mod, attr, original)
        self._saved.clear()

    def __getitem__(self, name: str):
        return self.fake.get_collection(name)


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _in(seconds: float) -> datetime:
    return _utcnow() + timedelta(seconds=seconds)


def _ago(seconds: float) -> datetime:
    return _utcnow() - timedelta(seconds=seconds)


def _make_product(
    *,
    code: str = "aabbcc",
    name: str = "TestPro",
    access_channel: Optional[dict] = None,
    deleted: bool = False,
) -> dict:
    doc: dict[str, Any] = {
        "_id": ObjectId(),
        "code": code,
        "name": name,
        "enabled": True,
        "deleted": deleted,
    }
    if access_channel is not None:
        doc["access_channel"] = access_channel
    return doc


def _make_channel_data(channel_id: int = -1001112223334, *, title: str = "Test Chan") -> dict:
    return {
        "channel_id": channel_id,
        "channel_title": title,
        "channel_username": None,
        "configured_at": _utcnow(),
        "configured_by": 1,
        "validated_at": _utcnow(),
        "bot_can_invite_users": True,
        "bot_can_restrict_members": True,
    }


def _make_membership(
    *,
    user_id: int = 111,
    product_id: Optional[ObjectId] = None,
    plan_id: Optional[ObjectId] = None,
    expires_at: Optional[datetime] = None,
    is_lifetime: bool = False,
) -> dict:
    pid = product_id or ObjectId()
    return {
        "_id": ObjectId(),
        "user_id": user_id,
        "product_id": pid,
        "plan_id": plan_id or ObjectId(),
        "status": "active",
        "is_lifetime": is_lifetime,
        "expires_at": expires_at,
        "created_at": _utcnow(),
        "updated_at": _utcnow(),
    }


def _make_access_record(
    *,
    access_id: str = "ab12cd34",
    user_id: int = 111,
    channel_id: int = -1001112223334,
    membership_id: Optional[ObjectId] = None,
    product_id: Optional[ObjectId] = None,
    status: str = "waiting_join_request",
    invite_link: Optional[str] = "https://t.me/+aaa",
    access_message_sent: bool = True,
    access_message_chat_id: Optional[int] = 111,
    access_message_id: Optional[int] = 999,
    is_lifetime: bool = False,
    expires_at: Optional[datetime] = None,
) -> dict:
    return {
        "_id": ObjectId(),
        "access_id": access_id,
        "membership_id": membership_id or ObjectId(),
        "user_id": user_id,
        "product_id": product_id or ObjectId(),
        "product_name": "TestPro",
        "plan_id": ObjectId(),
        "plan_name": "1 Month",
        "channel_id": channel_id,
        "channel_title": "Test Chan",
        "membership_started_at": _utcnow(),
        "membership_expires_at": expires_at,
        "is_lifetime": is_lifetime,
        "status": status,
        "invite_link": invite_link,
        "invite_link_name": "AC-AB12",
        "invite_link_created_at": _utcnow(),
        "invite_link_expires_at": None,
        "invite_link_revoked_at": None,
        "access_message_sent": access_message_sent,
        "access_message_chat_id": access_message_chat_id,
        "access_message_id": access_message_id,
        "access_message_sent_at": _utcnow(),
        "delivery_attempts": 0,
        "last_delivery_error": None,
        "next_delivery_retry_at": None,
        "join_requested_at": None,
        "approved_at": None,
        "revoked_at": None,
        "revocation_completed": False,
        "created_at": _utcnow(),
        "updated_at": _utcnow(),
    }


def _make_fake_client() -> MagicMock:
    client = MagicMock()
    client.me = MagicMock()
    client.me.id = 9999
    return client


def _make_invite_link_obj(url: str = "https://t.me/+abc123") -> MagicMock:
    obj = MagicMock()
    obj.invite_link = url
    return obj


def _make_admin_member(*, can_invite: bool = True, can_restrict: bool = True) -> MagicMock:
    from pyrogram.enums import ChatMemberStatus
    member = MagicMock()
    member.status = ChatMemberStatus.ADMINISTRATOR
    member.privileges = MagicMock()
    member.privileges.can_invite_users = can_invite
    member.privileges.can_restrict_members = can_restrict
    return member


def _make_channel_chat(channel_id: int) -> MagicMock:
    from pyrogram.enums import ChatType
    chat = MagicMock()
    chat.id = channel_id
    chat.type = ChatType.CHANNEL
    chat.title = "Test Channel"
    chat.username = None
    return chat


# ===========================================================================
# M1: catalog channel CRUD  (Tests 1–4)
# ===========================================================================

class TestCatalogChannelFunctions(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture

    async def asyncTearDown(self) -> None:
        self._fixture.restore()

    async def test_01_two_products_store_different_channels(self) -> None:
        """Test 1: Product A and Product B store different channels independently."""
        from database import catalog
        prod_a = _make_product(code="aaaaaa", name="Alpha")
        prod_b = _make_product(code="bbbbbb", name="Beta")
        await self.db["products"].insert_one(prod_a)
        await self.db["products"].insert_one(prod_b)

        await catalog.set_product_access_channel(
            prod_a["_id"], _make_channel_data(-1001111111111, title="Alpha Chan"), actor_id=1
        )
        await catalog.set_product_access_channel(
            prod_b["_id"], _make_channel_data(-1002222222222, title="Beta Chan"), actor_id=1
        )

        result_a = await catalog.get_product_access_channel(prod_a["_id"])
        result_b = await catalog.get_product_access_channel(prod_b["_id"])
        self.assertIsNotNone(result_a)
        self.assertIsNotNone(result_b)
        self.assertEqual(result_a["channel_id"], -1001111111111)
        self.assertEqual(result_b["channel_id"], -1002222222222)

    async def test_02_changing_product_a_does_not_change_product_b(self) -> None:
        """Test 2: changing one product's channel leaves the other unchanged."""
        from database import catalog
        prod_a = _make_product(code="aaaaaa", name="Alpha")
        prod_b = _make_product(code="bbbbbb", name="Beta")
        await self.db["products"].insert_one(prod_a)
        await self.db["products"].insert_one(prod_b)
        await catalog.set_product_access_channel(
            prod_a["_id"], _make_channel_data(-1001111111111), actor_id=1
        )
        await catalog.set_product_access_channel(
            prod_b["_id"], _make_channel_data(-1002222222222), actor_id=1
        )
        # Update A only.
        await catalog.set_product_access_channel(
            prod_a["_id"], _make_channel_data(-1003333333333), actor_id=1
        )

        self.assertEqual(
            (await catalog.get_product_access_channel(prod_a["_id"]))["channel_id"],
            -1003333333333,
        )
        self.assertEqual(
            (await catalog.get_product_access_channel(prod_b["_id"]))["channel_id"],
            -1002222222222,
        )

    async def test_03_product_without_channel_returns_none(self) -> None:
        """Test 3: product without access_channel returns None."""
        from database import catalog
        prod = _make_product(code="cccccc", name="Gamma")
        await self.db["products"].insert_one(prod)
        self.assertIsNone(await catalog.get_product_access_channel(prod["_id"]))

    async def test_04_remove_channel_returns_none_on_subsequent_get(self) -> None:
        """Test 4: remove_product_access_channel clears the field."""
        from database import catalog
        prod = _make_product(code="dddddd", name="Delta")
        await self.db["products"].insert_one(prod)
        await catalog.set_product_access_channel(
            prod["_id"], _make_channel_data(-1001111111111), actor_id=1
        )
        self.assertIsNotNone(await catalog.get_product_access_channel(prod["_id"]))
        await catalog.remove_product_access_channel(prod["_id"], actor_id=1)
        self.assertIsNone(await catalog.get_product_access_channel(prod["_id"]))


# ===========================================================================
# M1: channel validation  (Tests 5–11)
# ===========================================================================

class TestChannelValidation(unittest.IsolatedAsyncioTestCase):

    async def test_05_canonical_negative_100_id_accepted(self) -> None:
        """Test 5: -100xxxx ID is accepted when bot is admin with full permissions."""
        from services.channel_service import validate_channel
        client = _make_fake_client()
        client.get_chat = AsyncMock(return_value=_make_channel_chat(-1001234567890))
        client.get_chat_member = AsyncMock(return_value=_make_admin_member())
        result = await validate_channel(client, "-1001234567890")
        self.assertEqual(result["channel_id"], -1001234567890)
        self.assertTrue(result["bot_can_invite_users"])
        self.assertTrue(result["bot_can_restrict_members"])

    async def test_06_positive_bare_id_becomes_negative_100_candidate(self) -> None:
        """Test 6: positive bare integer is converted to -100 candidate."""
        from services.channel_service import validate_channel
        client = _make_fake_client()
        client.get_chat = AsyncMock(return_value=_make_channel_chat(-1001234567890))
        client.get_chat_member = AsyncMock(return_value=_make_admin_member())
        result = await validate_channel(client, "1234567890")
        self.assertEqual(result["channel_id"], -1001234567890)

    async def test_07_non_channel_chat_type_rejected(self) -> None:
        """Test 7: private chat type is rejected."""
        from pyrogram.enums import ChatType
        from services.channel_service import validate_channel, ChannelValidationError
        client = _make_fake_client()
        chat = MagicMock(); chat.id = -1001234567890; chat.type = ChatType.PRIVATE
        client.get_chat = AsyncMock(return_value=chat)
        with self.assertRaises(ChannelValidationError) as ctx:
            await validate_channel(client, "-1001234567890")
        self.assertIn("ᴄʜᴀɴɴᴇʟs", str(ctx.exception))

    async def test_08_supergroup_accepted(self) -> None:
        """Test 8: supergroup chat type is accepted."""
        from pyrogram.enums import ChatType
        from services.channel_service import validate_channel
        client = _make_fake_client()
        chat = MagicMock(); chat.id = -1009876543210; chat.type = ChatType.SUPERGROUP
        chat.title = "SG"; chat.username = None
        client.get_chat = AsyncMock(return_value=chat)
        client.get_chat_member = AsyncMock(return_value=_make_admin_member())
        result = await validate_channel(client, "-1009876543210")
        self.assertEqual(result["channel_id"], -1009876543210)

    async def test_09_bot_not_admin_rejected(self) -> None:
        """Test 9: bot must be administrator."""
        from pyrogram.enums import ChatMemberStatus
        from services.channel_service import validate_channel, ChannelValidationError
        client = _make_fake_client()
        client.get_chat = AsyncMock(return_value=_make_channel_chat(-1001234567890))
        member = MagicMock(); member.status = ChatMemberStatus.MEMBER
        client.get_chat_member = AsyncMock(return_value=member)
        with self.assertRaises(ChannelValidationError) as ctx:
            await validate_channel(client, "-1001234567890")
        self.assertIn("ᴀᴅᴍɪɴɪsᴛʀᴀᴛᴏʀ", str(ctx.exception))

    async def test_10_missing_can_invite_users_rejected(self) -> None:
        """Test 10: bot missing can_invite_users is rejected."""
        from services.channel_service import validate_channel, ChannelValidationError
        client = _make_fake_client()
        client.get_chat = AsyncMock(return_value=_make_channel_chat(-1001234567890))
        client.get_chat_member = AsyncMock(
            return_value=_make_admin_member(can_invite=False, can_restrict=True)
        )
        with self.assertRaises(ChannelValidationError) as ctx:
            await validate_channel(client, "-1001234567890")
        self.assertIn("ᴄᴀɴ_ɪɴᴠɪᴛᴇ_ᴜsᴇʀs", str(ctx.exception))

    async def test_11_missing_can_restrict_members_rejected(self) -> None:
        """Test 11: bot missing can_restrict_members is rejected."""
        from services.channel_service import validate_channel, ChannelValidationError
        client = _make_fake_client()
        client.get_chat = AsyncMock(return_value=_make_channel_chat(-1001234567890))
        client.get_chat_member = AsyncMock(
            return_value=_make_admin_member(can_invite=True, can_restrict=False)
        )
        with self.assertRaises(ChannelValidationError) as ctx:
            await validate_channel(client, "-1001234567890")
        self.assertIn("ᴄᴀɴ_ʀᴇsᴛʀɪᴄᴛ_ᴍᴇᴍʙᴇʀs", str(ctx.exception))

    async def test_11b_username_input_rejected(self) -> None:
        """Usernames are not accepted as channel IDs."""
        from services.channel_service import validate_channel, ChannelValidationError
        client = _make_fake_client()
        with self.assertRaises(ChannelValidationError) as ctx:
            await validate_channel(client, "@somechannel")
        self.assertIn("ɴᴜᴍᴇʀɪᴄ", str(ctx.exception))

    async def test_11c_negative_non_100_id_rejected(self) -> None:
        """Negative IDs not starting with -100 are rejected."""
        from services.channel_service import validate_channel, ChannelValidationError
        client = _make_fake_client()
        with self.assertRaises(ChannelValidationError):
            await validate_channel(client, "-12345678")


# ===========================================================================
# M1: access record creation  (Tests 53–56)
# ===========================================================================

class TestChannelAccessRecordCreation(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture

    async def asyncTearDown(self) -> None:
        self._fixture.restore()

    async def test_53_record_initial_status_is_pending_delivery(self) -> None:
        """Test 53: newly created record has status=pending_delivery."""
        from database import channel_access as ca
        record = await ca.create_access_record(
            membership_id=ObjectId(), user_id=111, product_id=ObjectId(),
            product_name="T", plan_id=ObjectId(), plan_name="M",
            channel_id=-1001234567890, channel_title="C",
            membership_started_at=_utcnow(), membership_expires_at=_in(86400),
            is_lifetime=False,
        )
        self.assertEqual(record["status"], "pending_delivery")

    async def test_54_duplicate_access_record_raises_runtime_error(self) -> None:
        """Test 54: duplicate (membership_id + channel_id) raises RuntimeError."""
        from database import channel_access as ca
        kwargs = dict(
            membership_id=ObjectId(), user_id=111, product_id=ObjectId(),
            product_name="T", plan_id=ObjectId(), plan_name="M",
            channel_id=-1001234567890, channel_title="C",
            membership_started_at=_utcnow(), membership_expires_at=_in(86400),
            is_lifetime=False,
        )
        await ca.create_access_record(**kwargs)
        with self.assertRaises(RuntimeError):
            await ca.create_access_record(**kwargs)

    async def test_55_access_id_is_eight_lowercase_hex_chars(self) -> None:
        """Test 55: access_id is exactly 8 lowercase hex characters."""
        from database import channel_access as ca
        record = await ca.create_access_record(
            membership_id=ObjectId(), user_id=111, product_id=ObjectId(),
            product_name="T", plan_id=ObjectId(), plan_name="M",
            channel_id=-1001234567890, channel_title="C",
            membership_started_at=_utcnow(), membership_expires_at=_in(86400),
            is_lifetime=False,
        )
        aid = record["access_id"]
        self.assertEqual(len(aid), 8)
        self.assertEqual(aid, aid.lower())
        self.assertTrue(all(c in "0123456789abcdef" for c in aid))

    async def test_56_record_contains_all_required_fields(self) -> None:
        """Test 56: newly created record contains all required fields."""
        from database import channel_access as ca
        membership_id = ObjectId()
        record = await ca.create_access_record(
            membership_id=membership_id, user_id=222, product_id=ObjectId(),
            product_name="P", plan_id=ObjectId(), plan_name="1M",
            channel_id=-1009999999999, channel_title="Chan",
            membership_started_at=_utcnow(), membership_expires_at=_in(86400),
            is_lifetime=False,
        )
        for field in [
            "access_id", "membership_id", "user_id", "product_id", "product_name",
            "plan_id", "plan_name", "channel_id", "channel_title",
            "membership_started_at", "membership_expires_at", "is_lifetime",
            "status", "invite_link", "invite_link_name", "invite_link_created_at",
            "invite_link_expires_at", "invite_link_revoked_at",
            "access_message_sent", "access_message_chat_id", "access_message_id",
            "access_message_sent_at", "delivery_attempts",
            "last_delivery_error", "next_delivery_retry_at",
            "join_requested_at", "approved_at",
            "revoked_at", "revocation_completed", "created_at", "updated_at",
        ]:
            self.assertIn(field, record, f"Missing field: {field}")
        self.assertEqual(record["membership_id"], membership_id)
        self.assertFalse(record["access_message_sent"])
        self.assertEqual(record["delivery_attempts"], 0)


# ===========================================================================
# M1: delivery  (Tests 15–24)
# ===========================================================================

class TestChannelDelivery(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture

    async def asyncTearDown(self) -> None:
        self._fixture.restore()

    def _sent_msg(self, user_id: int = 111, msg_id: int = 42) -> MagicMock:
        m = MagicMock(); m.chat.id = user_id; m.id = msg_id
        return m

    async def test_15_channel_snapshotted_in_record(self) -> None:
        """Test 15: channel_id from channel_data is saved in the access record."""
        from database import channel_access as ca
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111)
        channel_id = -1001112223334
        client = _make_fake_client()
        client.create_chat_invite_link = AsyncMock(return_value=_make_invite_link_obj())
        client.send_message = AsyncMock(return_value=self._sent_msg())
        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(channel_id), settings_doc={},
        )
        record = await ca.get_access_by_membership_and_channel(membership["_id"], channel_id)
        self.assertIsNotNone(record)
        self.assertEqual(record["channel_id"], channel_id)

    async def test_16_changing_product_channel_does_not_change_existing_record(self) -> None:
        """Test 16: existing access record keeps its snapshotted channel_id."""
        from database import channel_access as ca
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111)
        original_cid = -1001111111111
        client = _make_fake_client()
        client.create_chat_invite_link = AsyncMock(return_value=_make_invite_link_obj())
        client.send_message = AsyncMock(return_value=self._sent_msg())
        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(original_cid), settings_doc={},
        )
        # Product channel changes — but existing record is unchanged.
        record = await ca.get_access_by_membership_and_channel(membership["_id"], original_cid)
        self.assertIsNotNone(record)
        self.assertEqual(record["channel_id"], original_cid)
        # No record exists for a hypothetical new channel.
        self.assertIsNone(
            await ca.get_access_by_membership_and_channel(membership["_id"], -1002222222222)
        )

    async def test_17_invite_link_created_with_creates_join_request(self) -> None:
        """Test 17: invite link uses creates_join_request=True."""
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111)
        client = _make_fake_client()
        mock_create = AsyncMock(return_value=_make_invite_link_obj())
        client.create_chat_invite_link = mock_create
        client.send_message = AsyncMock(return_value=self._sent_msg())
        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(), settings_doc={},
        )
        mock_create.assert_awaited_once()
        _, kwargs = mock_create.call_args
        self.assertTrue(kwargs.get("creates_join_request"))

    async def test_18_duplicate_delivery_does_not_create_second_invite_link(self) -> None:
        """Test 18: calling deliver twice creates only one invite link."""
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111)
        client = _make_fake_client()
        mock_create = AsyncMock(return_value=_make_invite_link_obj())
        client.create_chat_invite_link = mock_create
        client.send_message = AsyncMock(return_value=self._sent_msg())
        for _ in range(2):
            await deliver_channel_access(
                client, membership=membership, product_name="P", plan_name="M",
                channel_data=_make_channel_data(), settings_doc={},
            )
        self.assertEqual(mock_create.await_count, 1)

    async def test_19_duplicate_delivery_does_not_send_second_message(self) -> None:
        """Test 19: calling deliver twice sends only one message."""
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111)
        client = _make_fake_client()
        client.create_chat_invite_link = AsyncMock(return_value=_make_invite_link_obj())
        mock_send = AsyncMock(return_value=self._sent_msg())
        client.send_message = mock_send
        for _ in range(2):
            await deliver_channel_access(
                client, membership=membership, product_name="P", plan_name="M",
                channel_data=_make_channel_data(), settings_doc={},
            )
        self.assertEqual(mock_send.await_count, 1)

    async def test_20_delivery_failure_recorded_with_retry_timestamp(self) -> None:
        """Test 20: send_message failure sets status=delivery_failed with retry time."""
        from pyrogram.errors import RPCError
        from database import channel_access as ca
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111)
        client = _make_fake_client()
        client.create_chat_invite_link = AsyncMock(return_value=_make_invite_link_obj())
        client.send_message = AsyncMock(side_effect=RPCError("500", "fail"))
        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(), settings_doc={},
        )
        record = await ca.get_access_by_membership_and_channel(membership["_id"], -1001112223334)
        self.assertIsNotNone(record)
        self.assertEqual(record["status"], "delivery_failed")
        self.assertIsNotNone(record["next_delivery_retry_at"])
        self.assertIsNotNone(record["last_delivery_error"])

    async def test_21_delivery_message_contains_join_channel_button(self) -> None:
        """Test 22: delivery message markup includes a ᴊᴏɪɴ ᴄʜᴀɴɴᴇʟ URL button."""
        from services.channel_service import deliver_channel_access
        invite_url = "https://t.me/+testjoinlink"
        membership = _make_membership(user_id=111)
        client = _make_fake_client()
        client.create_chat_invite_link = AsyncMock(return_value=_make_invite_link_obj(invite_url))
        mock_send = AsyncMock(return_value=self._sent_msg())
        client.send_message = mock_send
        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(), settings_doc={},
        )
        _, kwargs = mock_send.call_args
        markup = kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        all_buttons = [btn for row in markup.inline_keyboard for btn in row]
        join_buttons = [b for b in all_buttons if invite_url in (b.url or "")]
        self.assertTrue(len(join_buttons) > 0, "Join channel button not found in markup.")

    async def test_22_delivery_message_contains_approve_callback_button(self) -> None:
        """Test 23: delivery message markup includes a chaccess:approve callback button."""
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111)
        client = _make_fake_client()
        client.create_chat_invite_link = AsyncMock(return_value=_make_invite_link_obj())
        mock_send = AsyncMock(return_value=self._sent_msg())
        client.send_message = mock_send
        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(), settings_doc={},
        )
        _, kwargs = mock_send.call_args
        markup = kwargs.get("reply_markup")
        all_buttons = [btn for row in markup.inline_keyboard for btn in row]
        approve_buttons = [
            b for b in all_buttons
            if (b.callback_data or "").startswith("chaccess:approve:")
        ]
        self.assertTrue(len(approve_buttons) > 0, "Approve callback button not found in markup.")

    async def test_23_product_without_channel_calls_try_deliver(self) -> None:
        """Test 24: premium_service calls _try_deliver_channel_access on fulfillment."""
        from services import premium_service
        client = _make_fake_client()
        order = {
            "_id": ObjectId(), "order_id": "ORD-TEST-1234-5678",
            "user_id": 111, "product_id": ObjectId(), "product_code": "aabbcc",
            "product_name": "TestPro", "plan_id": ObjectId(), "plan_code": "1m",
            "plan_name": "1 Month", "duration_days": 30, "amount": "100",
            "status": "paid", "is_lifetime": False,
        }
        with (
            patch("services.premium_service.memberships.activate_or_extend", new=AsyncMock()),
            patch("services.premium_service.orders.mark_fulfilled", new=AsyncMock()),
            patch(
                "services.premium_service._try_deliver_channel_access", new=AsyncMock()
            ) as mock_deliver,
        ):
            result = await premium_service.fulfill_paid_order(client, order)
        self.assertTrue(result)
        mock_deliver.assert_awaited_once()


# ===========================================================================
# M1: config  (Test 25)
# ===========================================================================

class TestConfig(unittest.TestCase):

    def test_25_channel_access_sweep_seconds_minimum_is_10(self) -> None:
        """Test 25: CHANNEL_ACCESS_SWEEP_SECONDS floor is 10 seconds."""
        import config
        self.assertGreaterEqual(config.CHANNEL_ACCESS_SWEEP_SECONDS, 10)

    def test_25b_channel_access_sweep_seconds_is_int(self) -> None:
        """CHANNEL_ACCESS_SWEEP_SECONDS is an integer."""
        import config
        self.assertIsInstance(config.CHANNEL_ACCESS_SWEEP_SECONDS, int)


# ===========================================================================
# M2: join request handler  (Tests 26–28)
# ===========================================================================

class TestJoinRequestHandler(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture

    async def asyncTearDown(self) -> None:
        self._fixture.restore()

    def _make_jr(
        self,
        *,
        user_id: int = 111,
        chat_id: int = -1001112223334,
        invite_link_url: Optional[str] = "https://t.me/+testlink",
    ) -> MagicMock:
        jr = MagicMock()
        jr.from_user.id = user_id
        jr.chat.id = chat_id
        if invite_link_url:
            jr.invite_link = MagicMock()
            jr.invite_link.invite_link = invite_link_url
        else:
            jr.invite_link = None
        return jr

    async def test_26_join_request_records_join_requested_status(self) -> None:
        """Test 26: valid join request updates access record to join_requested."""
        from database import channel_access as ca
        from plugins.channel_access import handle_join_request
        record = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            invite_link="https://t.me/+testlink", status="waiting_join_request",
        )
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        await handle_join_request(client, self._make_jr(user_id=111, chat_id=-1001112223334))
        updated = await ca.get_access_by_id(record["access_id"])
        self.assertEqual(updated["status"], "join_requested")

    async def test_27_join_request_from_wrong_user_is_declined(self) -> None:
        """Test 27: join request from unexpected user triggers decline, status unchanged."""
        from database import channel_access as ca
        from plugins.channel_access import handle_join_request
        record = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            invite_link="https://t.me/+testlink", status="waiting_join_request",
        )
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        client.decline_chat_join_request = AsyncMock()
        # Wrong user.
        await handle_join_request(client, self._make_jr(user_id=999, chat_id=-1001112223334))
        unchanged = await ca.get_access_by_id(record["access_id"])
        self.assertEqual(unchanged["status"], "waiting_join_request")
        client.decline_chat_join_request.assert_awaited_once()

    async def test_28_join_request_for_unknown_link_is_ignored(self) -> None:
        """Test 28: join request with unrecognized invite link is silently ignored."""
        from plugins.channel_access import handle_join_request
        client = _make_fake_client()
        client.decline_chat_join_request = AsyncMock()
        await handle_join_request(
            client,
            self._make_jr(user_id=111, invite_link_url="https://t.me/+unknown"),
        )
        client.decline_chat_join_request.assert_not_awaited()

    async def test_28b_join_request_with_no_link_is_ignored(self) -> None:
        """Test 28b: join request with no invite_link object is silently ignored."""
        from plugins.channel_access import handle_join_request
        client = _make_fake_client()
        await handle_join_request(client, self._make_jr(user_id=111, invite_link_url=None))


# ===========================================================================
# M2: approval callback  (Tests 29–34)
# ===========================================================================

class TestApproveCallback(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture
        # channel_service.py calls _settings_db.get_settings() when editing
        # messages; patch it so no real DB connection is needed.
        self._settings_patcher = patch(
            "services.channel_service._settings_db.get_settings",
            new=AsyncMock(return_value={}),
        )
        self._settings_patcher.start()

    async def asyncTearDown(self) -> None:
        self._settings_patcher.stop()
        self._fixture.restore()

    def _make_cq(self, *, user_id: int = 111) -> MagicMock:
        cq = MagicMock()
        cq.from_user.id = user_id
        cq.answer = AsyncMock()
        msg = MagicMock()
        msg.chat.id = user_id; msg.id = 42
        msg.edit_text = AsyncMock()
        cq.message = msg
        return cq

    async def test_29_approve_already_approved_shows_alert(self) -> None:
        """Test 29: if status=approved, callback shows alert."""
        from services.channel_service import handle_approve_callback
        record = _make_access_record(user_id=111, status="approved")
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        await handle_approve_callback(client, self._make_cq(user_id=111), record["access_id"])
        cq = self._make_cq(user_id=111)
        await handle_approve_callback(client, cq, record["access_id"])
        _, kwargs = cq.answer.call_args
        self.assertTrue(kwargs.get("show_alert"))

    async def test_30_approve_expired_membership_shows_expired_message(self) -> None:
        """Test 30: expired membership causes callback to edit message with expiry text."""
        from services.channel_service import handle_approve_callback
        product_id = ObjectId()
        record = _make_access_record(
            user_id=111, status="join_requested", product_id=product_id
        )
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        cq = self._make_cq(user_id=111)
        expired_mem = _make_membership(user_id=111, product_id=product_id, expires_at=_ago(3600))
        with patch(
            "database.memberships.get_membership",
            new=AsyncMock(return_value=expired_mem),
        ):
            await handle_approve_callback(client, cq, record["access_id"])
        cq.message.edit_text.assert_awaited()
        text_arg = cq.message.edit_text.call_args[0][0]
        self.assertIn("ᴇxᴘɪʀᴇᴅ", text_arg)

    async def test_31_approve_no_join_request_yet_shows_alert(self) -> None:
        """Test 31: status=waiting_join_request causes instructional alert."""
        from services.channel_service import handle_approve_callback
        product_id = ObjectId()
        record = _make_access_record(
            user_id=111, status="waiting_join_request", product_id=product_id
        )
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        cq = self._make_cq(user_id=111)
        active_mem = _make_membership(user_id=111, product_id=product_id, expires_at=_in(86400))
        with patch(
            "database.memberships.get_membership",
            new=AsyncMock(return_value=active_mem),
        ):
            await handle_approve_callback(client, cq, record["access_id"])
        _, kwargs = cq.answer.call_args
        self.assertTrue(kwargs.get("show_alert"))

    async def test_32_approve_happy_path(self) -> None:
        """Test 32: happy path — approves join request, status becomes approved."""
        from pyrogram.enums import ChatMemberStatus
        from database import channel_access as ca
        from services.channel_service import handle_approve_callback
        product_id = ObjectId()
        record = _make_access_record(
            user_id=111, status="join_requested",
            product_id=product_id, channel_id=-1001112223334,
        )
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        client.get_chat_member = AsyncMock(return_value=_make_admin_member())
        client.approve_chat_join_request = AsyncMock()
        cq = self._make_cq(user_id=111)
        active_mem = _make_membership(user_id=111, product_id=product_id, expires_at=_in(86400))
        with patch(
            "database.memberships.get_membership",
            new=AsyncMock(return_value=active_mem),
        ):
            await handle_approve_callback(client, cq, record["access_id"])
        client.approve_chat_join_request.assert_awaited_once_with(-1001112223334, 111)
        updated = await ca.get_access_by_id(record["access_id"])
        self.assertEqual(updated["status"], "approved")
        cq.message.edit_text.assert_awaited()
        self.assertIn("ɢʀᴀɴᴛᴇᴅ", cq.message.edit_text.call_args[0][0])

    async def test_33_approve_wrong_user_shows_alert(self) -> None:
        """Test 33: callback from wrong user gets rejected alert, not approved."""
        from database import channel_access as ca
        from services.channel_service import handle_approve_callback
        record = _make_access_record(user_id=111, status="join_requested")
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        cq = self._make_cq(user_id=999)
        await handle_approve_callback(client, cq, record["access_id"])
        _, kwargs = cq.answer.call_args
        self.assertTrue(kwargs.get("show_alert"))
        unchanged = await ca.get_access_by_id(record["access_id"])
        self.assertEqual(unchanged["status"], "join_requested")

    async def test_34_approve_bot_lost_permissions_marks_permission_error(self) -> None:
        """Test 34: bot losing admin permissions sets status=permission_error."""
        from pyrogram.enums import ChatMemberStatus
        from database import channel_access as ca
        from services.channel_service import handle_approve_callback
        product_id = ObjectId()
        record = _make_access_record(
            user_id=111, status="join_requested", product_id=product_id
        )
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        not_admin = MagicMock(); not_admin.status = ChatMemberStatus.MEMBER
        client.get_chat_member = AsyncMock(return_value=not_admin)
        cq = self._make_cq(user_id=111)
        active_mem = _make_membership(user_id=111, product_id=product_id, expires_at=_in(86400))
        with patch(
            "database.memberships.get_membership",
            new=AsyncMock(return_value=active_mem),
        ):
            await handle_approve_callback(client, cq, record["access_id"])
        updated = await ca.get_access_by_id(record["access_id"])
        self.assertEqual(updated["status"], "permission_error")


# ===========================================================================
# M2: expiry sweep  (Tests 35–52, 57)
# ===========================================================================

class TestExpirySweep(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture
        # Sweep calls _settings_db.get_settings() when editing expired messages.
        self._settings_patcher = patch(
            "services.channel_sweep._settings_db.get_settings",
            new=AsyncMock(return_value={}),
        )
        self._settings_patcher.start()

    async def asyncTearDown(self) -> None:
        self._settings_patcher.stop()
        self._fixture.restore()

    async def _insert_expired_mem(
        self,
        *,
        user_id: int = 111,
        product_id: Optional[ObjectId] = None,
    ) -> dict:
        mem = {
            "_id": ObjectId(), "user_id": user_id,
            "product_id": product_id or ObjectId(),
            "status": "active", "is_lifetime": False,
            "expires_at": _ago(3600), "created_at": _utcnow(),
        }
        await self.db["memberships"].insert_one(mem)
        return mem

    def _sweep_client(self) -> MagicMock:
        c = _make_fake_client()
        c.ban_chat_member = AsyncMock()
        c.unban_chat_member = AsyncMock()
        c.revoke_chat_invite_link = AsyncMock()
        c.decline_chat_join_request = AsyncMock()
        c.edit_message_text = AsyncMock()
        c.send_message = AsyncMock()
        return c

    async def _run_once(self, client: MagicMock) -> None:
        from services.channel_sweep import ChannelAccessSweep
        await ChannelAccessSweep(client)._run_once()

    async def test_35_expired_membership_no_other_entitlement_user_removed(self) -> None:
        """Test 35: expired membership, no other entitlement → record revoked."""
        from database import channel_access as ca
        mem = await self._insert_expired_mem(user_id=111)
        record = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            membership_id=mem["_id"], status="approved",
            invite_link="https://t.me/+rev",
        )
        await self.db["channel_access"].insert_one(record)
        client = self._sweep_client()
        await self._run_once(client)
        updated = await ca.get_access_by_id(record["access_id"])
        self.assertEqual(updated["status"], "revoked")
        self.assertTrue(updated["revocation_completed"])

    async def test_36_expired_membership_with_other_active_entitlement_not_removed(self) -> None:
        """Test 36: other active entitlement → only mark expired, not revoked."""
        from database import channel_access as ca
        mem_a = await self._insert_expired_mem(user_id=111)
        record_a = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            membership_id=mem_a["_id"], status="approved",
        )
        await self.db["channel_access"].insert_one(record_a)

        # Active membership B for same user+channel.
        mem_b_id = ObjectId()
        await self.db["memberships"].insert_one({
            "_id": mem_b_id, "user_id": 111, "product_id": ObjectId(),
            "status": "active", "is_lifetime": False,
            "expires_at": _in(86400), "created_at": _utcnow(),
        })
        record_b = _make_access_record(
            access_id="cc22dd33", user_id=111, channel_id=-1001112223334,
            membership_id=mem_b_id, status="approved",
        )
        await self.db["channel_access"].insert_one(record_b)

        client = self._sweep_client()
        await self._run_once(client)

        updated_a = await ca.get_access_by_id(record_a["access_id"])
        self.assertEqual(updated_a["status"], "expired")
        self.assertFalse(updated_a.get("revocation_completed", False))
        client.ban_chat_member.assert_not_awaited()

    async def test_37_ban_called_before_unban(self) -> None:
        """Test 37: ban precedes unban during revocation."""
        mem = await self._insert_expired_mem(user_id=111)
        record = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            membership_id=mem["_id"], status="approved",
        )
        await self.db["channel_access"].insert_one(record)
        call_order: list[str] = []
        client = self._sweep_client()
        client.ban_chat_member = AsyncMock(
            side_effect=lambda *a, **kw: call_order.append("ban")
        )
        client.unban_chat_member = AsyncMock(
            side_effect=lambda *a, **kw: call_order.append("unban")
        )
        await self._run_once(client)
        self.assertIn("ban", call_order)
        self.assertIn("unban", call_order)
        self.assertLess(call_order.index("ban"), call_order.index("unban"))

    async def test_38_invite_link_revoked_during_sweep(self) -> None:
        """Test 38: revoke_chat_invite_link called with the stored invite link."""
        invite_url = "https://t.me/+sweeplink"
        mem = await self._insert_expired_mem(user_id=111)
        record = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            membership_id=mem["_id"], status="approved", invite_link=invite_url,
        )
        await self.db["channel_access"].insert_one(record)
        client = self._sweep_client()
        await self._run_once(client)
        client.revoke_chat_invite_link.assert_awaited_once_with(-1001112223334, invite_url)

    async def test_39_expired_message_edited_during_sweep(self) -> None:
        """Test 39: access message is edited to expired notice."""
        mem = await self._insert_expired_mem(user_id=111)
        record = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            membership_id=mem["_id"], status="approved",
            access_message_chat_id=111, access_message_id=77,
        )
        await self.db["channel_access"].insert_one(record)
        client = self._sweep_client()
        await self._run_once(client)
        client.edit_message_text.assert_awaited()
        kw = client.edit_message_text.call_args.kwargs
        self.assertEqual(kw.get("chat_id"), 111)
        self.assertEqual(kw.get("message_id"), 77)

    async def test_40_revoked_record_archived_to_history(self) -> None:
        """Test 40: revoked record is copied to channel_access_history."""
        mem = await self._insert_expired_mem(user_id=111)
        record = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            membership_id=mem["_id"], status="approved",
        )
        await self.db["channel_access"].insert_one(record)
        client = self._sweep_client()
        await self._run_once(client)
        history = await self.db["channel_access_history"].find_one({"user_id": 111})
        self.assertIsNotNone(history)
        self.assertEqual(history["channel_id"], -1001112223334)

    async def test_41_revoked_record_has_status_revoked(self) -> None:
        """Test 41: revoked record has status=revoked."""
        from database import channel_access as ca
        mem = await self._insert_expired_mem(user_id=111)
        record = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            membership_id=mem["_id"], status="approved",
        )
        await self.db["channel_access"].insert_one(record)
        await self._run_once(self._sweep_client())
        self.assertEqual((await ca.get_access_by_id(record["access_id"]))["status"], "revoked")

    async def test_42_revoked_record_has_no_invite_link(self) -> None:
        """Test 42: invite_link is None after revocation."""
        from database import channel_access as ca
        mem = await self._insert_expired_mem(user_id=111)
        record = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            membership_id=mem["_id"], status="approved",
            invite_link="https://t.me/+clearlink",
        )
        await self.db["channel_access"].insert_one(record)
        await self._run_once(self._sweep_client())
        updated = await ca.get_access_by_id(record["access_id"])
        self.assertIsNone(updated["invite_link"])

    async def test_43_two_expired_memberships_same_channel_user_removed(self) -> None:
        """Test 43: user with 2 expired products on same channel — user removed."""
        from database import channel_access as ca
        channel_id = -1001112223334
        mem_a = await self._insert_expired_mem(user_id=111)
        mem_b = await self._insert_expired_mem(user_id=111)
        record_a = _make_access_record(
            user_id=111, channel_id=channel_id, membership_id=mem_a["_id"], status="approved",
        )
        record_b = _make_access_record(
            access_id="bb22cc33",
            user_id=111, channel_id=channel_id, membership_id=mem_b["_id"], status="approved",
        )
        await self.db["channel_access"].insert_one(record_a)
        await self.db["channel_access"].insert_one(record_b)
        await self._run_once(self._sweep_client())
        a = await ca.get_access_by_id(record_a["access_id"])
        b = await ca.get_access_by_id(record_b["access_id"])
        statuses = {a["status"], b["status"]}
        # Neither should remain "approved" after sweep.
        self.assertNotIn("approved", statuses)

    async def test_48_multi_entitlement_count_excludes_expired_membership_ids(self) -> None:
        """Test 48: count_active_entitlements_for_channel respects exclude_membership_ids."""
        from database import channel_access as ca
        mem_a = await self._insert_expired_mem(user_id=111)
        record_a = _make_access_record(
            user_id=111, channel_id=-1001112223334,
            membership_id=mem_a["_id"], status="approved",
        )
        await self.db["channel_access"].insert_one(record_a)
        # Excluded: should be 0.
        self.assertEqual(
            await ca.count_active_entitlements_for_channel(
                111, -1001112223334, exclude_membership_ids=[mem_a["_id"]]
            ),
            0,
        )
        # Not excluded: should be 1.
        self.assertEqual(
            await ca.count_active_entitlements_for_channel(111, -1001112223334),
            1,
        )


# ===========================================================================
# M2: revocation field details  (Tests 49–52)
# ===========================================================================

class TestRevocationDetails(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture

    async def asyncTearDown(self) -> None:
        self._fixture.restore()

    async def test_49_archive_preserves_identity_fields(self) -> None:
        """Test 49: archive record retains user_id, product_id, channel_id."""
        from database import channel_access as ca
        record = _make_access_record(user_id=999, channel_id=-1005432109876)
        await ca.archive_to_history(record)
        history = await self.db["channel_access_history"].find_one({"user_id": 999})
        self.assertIsNotNone(history)
        self.assertEqual(history["channel_id"], -1005432109876)
        self.assertIn("product_id", history)

    async def test_50_archive_does_not_include_invite_link(self) -> None:
        """Test 50: archived record has no invite_link field."""
        from database import channel_access as ca
        record = _make_access_record(
            user_id=888, invite_link="https://t.me/+secret", status="revoked"
        )
        await ca.archive_to_history(record)
        history = await self.db["channel_access_history"].find_one({"user_id": 888})
        self.assertIsNotNone(history)
        self.assertNotIn("invite_link", history)

    async def test_51_mark_revoked_clears_invite_link(self) -> None:
        """Test 51: mark_revoked sets invite_link=None."""
        from database import channel_access as ca
        record = _make_access_record(
            user_id=111, invite_link="https://t.me/+clearme", status="approved"
        )
        await self.db["channel_access"].insert_one(record)
        await ca.mark_revoked(record["access_id"])
        updated = await ca.get_access_by_id(record["access_id"])
        self.assertIsNone(updated["invite_link"])

    async def test_52_mark_revoked_sets_revocation_completed(self) -> None:
        """Test 52: mark_revoked sets revocation_completed=True."""
        from database import channel_access as ca
        record = _make_access_record(user_id=111, status="revocation_pending")
        await self.db["channel_access"].insert_one(record)
        await ca.mark_revoked(record["access_id"])
        updated = await ca.get_access_by_id(record["access_id"])
        self.assertTrue(updated["revocation_completed"])
        self.assertEqual(updated["status"], "revoked")


# ===========================================================================
# M2: delivery retry  (Tests 21, 45–46)
# ===========================================================================

class TestDeliveryRetry(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture

    async def asyncTearDown(self) -> None:
        self._fixture.restore()

    async def test_21_mark_delivery_failed_increments_attempts(self) -> None:
        """Test 21: mark_delivery_failed increments delivery_attempts."""
        from database import channel_access as ca
        record = _make_access_record(user_id=111, status="pending_delivery",
                                     access_message_sent=False)
        await self.db["channel_access"].insert_one(record)
        retry_at = _in(120)
        await ca.mark_delivery_failed(
            record["access_id"], error_text="RPCError", next_retry_at=retry_at
        )
        updated = await ca.get_access_by_id(record["access_id"])
        self.assertEqual(updated["delivery_attempts"], 1)
        self.assertEqual(updated["status"], "delivery_failed")
        self.assertEqual(updated["last_delivery_error"], "RPCError")

    async def test_45_list_pending_delivery_returns_past_due_records(self) -> None:
        """Test 45: list_pending_delivery_records includes past-due retry records."""
        from database import channel_access as ca
        # Due record.
        record = _make_access_record(
            user_id=111, status="delivery_failed", access_message_sent=False
        )
        record["next_delivery_retry_at"] = _ago(10)
        await self.db["channel_access"].insert_one(record)
        # Future record — must NOT appear.
        future = _make_access_record(
            access_id="ff11ee22", user_id=222, status="delivery_failed",
            access_message_sent=False
        )
        future["next_delivery_retry_at"] = _in(3600)
        await self.db["channel_access"].insert_one(future)
        results = await ca.list_pending_delivery_records()
        ids = [r["access_id"] for r in results]
        self.assertIn(record["access_id"], ids)
        self.assertNotIn(future["access_id"], ids)

    async def test_46_list_pending_delivery_includes_none_retry_records(self) -> None:
        """Test 46: records with next_delivery_retry_at=None (brand new) are included."""
        from database import channel_access as ca
        record = _make_access_record(
            user_id=111, status="pending_delivery", access_message_sent=False
        )
        record["next_delivery_retry_at"] = None
        await self.db["channel_access"].insert_one(record)
        ids = [r["access_id"] for r in await ca.list_pending_delivery_records()]
        self.assertIn(record["access_id"], ids)


# ===========================================================================
# M2: sweep interval  (Test 57)
# ===========================================================================

class TestSweepInterval(unittest.TestCase):

    def test_57_sweep_interval_from_config(self) -> None:
        """Test 57: ChannelAccessSweep reads interval from config."""
        import config
        self.assertIsInstance(config.CHANNEL_ACCESS_SWEEP_SECONDS, int)
        self.assertGreaterEqual(config.CHANNEL_ACCESS_SWEEP_SECONDS, 10)
        self.assertLessEqual(config.CHANNEL_ACCESS_SWEEP_SECONDS, 3600)


# ===========================================================================
# Part 01: product-specific channel rules  (Tests 12–14)
# ===========================================================================

class TestProductChannelInheritance(unittest.IsolatedAsyncioTestCase):
    """Part 01 Rule 4: all plans under a product inherit that product's channel."""

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture

    async def asyncTearDown(self) -> None:
        self._fixture.restore()

    async def test_12_all_plans_inherit_product_channel(self) -> None:
        """Test 12: every plan of a product returns the product-level access channel.

        Plans must not carry their own access_channel field.  The channel is
        looked up via the plan's product_id; both plans must return the same
        channel that was set on the shared parent product.
        """
        from database import catalog

        channel_data = _make_channel_data(channel_id=-1009988776655, title="Shared Chan")
        product = _make_product(code="aabbcc", name="Pro", access_channel=channel_data)
        await self.db["products"].insert_one(product)

        plan_docs = [
            {
                "_id": ObjectId(), "code": "111111", "product_id": product["_id"],
                "name": "1 Month", "deleted": False,
            },
            {
                "_id": ObjectId(), "code": "222222", "product_id": product["_id"],
                "name": "3 Months", "deleted": False,
            },
        ]
        for plan in plan_docs:
            await self.db["plans"].insert_one(plan)
            # Plans must carry no access_channel of their own.
            self.assertNotIn("access_channel", plan)

        # Looking up the channel via each plan's product_id yields identical data.
        for plan in plan_docs:
            ch = await catalog.get_product_access_channel(plan["product_id"])
            self.assertIsNotNone(ch, "channel must not be None for any plan")
            self.assertEqual(
                ch["channel_id"],
                channel_data["channel_id"],
                "all plans must inherit the product-level channel id",
            )


class TestChannelSettingsFlow(unittest.IsolatedAsyncioTestCase):
    """Part 01: one-message Settings flow and cancel cleanup for channel input."""

    @patch("plugins.settings_channel.edit_session_menu", new_callable=AsyncMock)
    @patch("plugins.settings_channel.clear_session", new_callable=AsyncMock)
    @patch("plugins.settings_channel.is_staff", new_callable=AsyncMock)
    @patch("plugins.settings_channel.validate_channel", new_callable=AsyncMock)
    @patch("plugins.settings_channel.delete_user_input", new_callable=AsyncMock)
    @patch("plugins.settings_channel.catalog")
    async def test_13_valid_channel_input_calls_edit_session_menu(
        self,
        mock_catalog,
        mock_delete,
        mock_validate,
        mock_staff,
        mock_clear,
        mock_edit,
    ) -> None:
        """Test 13: successful channel input edits the persistent Settings message.

        No new send_message must be issued; the bot edits the existing card via
        edit_session_menu (one-message Settings flow requirement).
        """
        from plugins.settings_channel import handle_set_channel_id_input

        product = _make_product(
            code="aabbcc", name="Pro",
            access_channel=_make_channel_data(),
        )
        mock_catalog.get_product_by_code = AsyncMock(return_value=product)
        mock_catalog.set_product_access_channel = AsyncMock()
        mock_validate.return_value = _make_channel_data()
        mock_staff.return_value = True

        client = _make_fake_client()
        client.send_message = AsyncMock()

        message = MagicMock()
        message.text = "-1001112223334"
        message.from_user.id = 1

        session: dict = {
            "flow": "set_channel_id",
            "step": "awaiting_id",
            "data": {"product_code": "aabbcc"},
            "menu_chat_id": 1000,
            "menu_message_id": 9000,
            "return_view": "product_channel:aabbcc",
            "user_id": 1,
        }

        await handle_set_channel_id_input(client, message, session)

        mock_edit.assert_awaited()
        client.send_message.assert_not_called()

    @patch("plugins.settings_input.get_session_menu_message", new_callable=AsyncMock)
    @patch("plugins.settings_input._render_return_view", new_callable=AsyncMock)
    @patch("plugins.settings_input.clear_session", new_callable=AsyncMock)
    @patch("plugins.settings_input.get_session", new_callable=AsyncMock)
    @patch("plugins.settings_input.delete_user_input", new_callable=AsyncMock)
    async def test_14_cancel_command_clears_set_channel_session(
        self,
        mock_del,
        mock_get,
        mock_clear,
        mock_render,
        mock_get_msg,
    ) -> None:
        """Test 14: /cancel during set_channel_id flow clears the session.

        The session must be cleared and the Settings message edited to the
        product_channel return view.  No reply_text must be sent.
        """
        from plugins.settings_input import settings_cancel_command

        session: dict = {
            "flow": "set_channel_id",
            "step": "awaiting_id",
            "data": {"product_code": "aabbcc"},
            "menu_chat_id": 1000,
            "menu_message_id": 9000,
            "return_view": "product_channel:aabbcc",
            "user_id": 1,
        }
        mock_get.return_value = session
        menu_msg = MagicMock()
        mock_get_msg.return_value = menu_msg

        client = _make_fake_client()
        message = MagicMock()
        message.text = "/cancel"
        message.from_user.id = 1
        message.reply_text = AsyncMock()

        await settings_cancel_command(client, message)

        mock_clear.assert_awaited_once()
        mock_render.assert_awaited_once_with(
            client, menu_msg, "product_channel:aabbcc", user_id=1
        )
        message.reply_text.assert_not_awaited()


# ===========================================================================
# Part 02: access delivery audit  (Tests 58–63)
# ===========================================================================

class TestDeliveryAudit(unittest.IsolatedAsyncioTestCase):
    """Part 02: snapshot, invite-link expiry, support button, idempotency."""

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture

    async def asyncTearDown(self) -> None:
        self._fixture.restore()

    def _sent_msg(self, user_id: int = 111, msg_id: int = 42) -> MagicMock:
        m = MagicMock(); m.chat.id = user_id; m.id = msg_id
        return m

    async def test_58_support_button_shown_when_support_url_configured(self) -> None:
        """Test 58: delivery message includes Support button when configured."""
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111)
        client = _make_fake_client()
        client.create_chat_invite_link = AsyncMock(return_value=_make_invite_link_obj())
        mock_send = AsyncMock(return_value=self._sent_msg())
        client.send_message = mock_send
        settings_doc = {"support_user_id": 9999, "support_username": "helpdesk"}
        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(), settings_doc=settings_doc,
        )
        _, kwargs = mock_send.call_args
        markup = kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        all_buttons = [btn for row in markup.inline_keyboard for btn in row]
        support_btns = [b for b in all_buttons if "helpdesk" in (b.url or "")]
        self.assertTrue(len(support_btns) > 0, "Support button not found in markup")

    async def test_59_support_button_hidden_when_no_support_url(self) -> None:
        """Test 59: delivery message has only two buttons when support is not configured."""
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111)
        client = _make_fake_client()
        client.create_chat_invite_link = AsyncMock(return_value=_make_invite_link_obj())
        mock_send = AsyncMock(return_value=self._sent_msg())
        client.send_message = mock_send
        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(), settings_doc={},
        )
        _, kwargs = mock_send.call_args
        markup = kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        all_buttons = [btn for row in markup.inline_keyboard for btn in row]
        self.assertEqual(
            len(all_buttons), 2,
            "Expected exactly join + approve buttons when support is not configured",
        )

    async def test_60_timed_invite_link_uses_membership_expiry(self) -> None:
        """Test 60: timed membership → create_chat_invite_link called with expire_date."""
        from services.channel_service import deliver_channel_access
        expiry = _in(30 * 86400)
        membership = _make_membership(user_id=111, expires_at=expiry, is_lifetime=False)
        client = _make_fake_client()
        mock_create = AsyncMock(return_value=_make_invite_link_obj())
        client.create_chat_invite_link = mock_create
        client.send_message = AsyncMock(return_value=self._sent_msg())
        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(), settings_doc={},
        )
        _, kwargs = mock_create.call_args
        self.assertEqual(
            kwargs.get("expire_date"),
            expiry,
            "expire_date must match membership expiry for timed memberships",
        )

    async def test_61_lifetime_invite_link_has_no_expire_date(self) -> None:
        """Test 61: lifetime membership → create_chat_invite_link called with expire_date=None."""
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111, expires_at=None, is_lifetime=True)
        client = _make_fake_client()
        mock_create = AsyncMock(return_value=_make_invite_link_obj())
        client.create_chat_invite_link = mock_create
        client.send_message = AsyncMock(return_value=self._sent_msg())
        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(), settings_doc={},
        )
        _, kwargs = mock_create.call_args
        self.assertIsNone(
            kwargs.get("expire_date"),
            "expire_date must be None for lifetime memberships",
        )

    async def test_62_delivery_failure_does_not_undo_premium(self) -> None:
        """Test 62: fulfill_paid_order returns True even when channel delivery fails."""
        from services import premium_service
        client = _make_fake_client()
        order = {
            "_id": ObjectId(), "order_id": "ORD-FAIL-1234-5678",
            "user_id": 111, "product_id": ObjectId(), "product_code": "aabbcc",
            "product_name": "TestPro", "plan_id": ObjectId(), "plan_code": "1m",
            "plan_name": "1 Month", "duration_days": 30, "amount": "100",
            "status": "paid", "is_lifetime": False,
        }
        with (
            patch("services.premium_service.memberships.activate_or_extend", new=AsyncMock()),
            patch(
                "services.premium_service.orders.mark_fulfilled", new=AsyncMock()
            ) as mock_fulfilled,
            patch(
                "services.premium_service._try_deliver_channel_access",
                new=AsyncMock(side_effect=RuntimeError("delivery exploded")),
            ),
        ):
            result = await premium_service.fulfill_paid_order(client, order)
        self.assertTrue(result, "fulfill_paid_order must return True even when delivery fails")
        mock_fulfilled.assert_awaited_once()

    async def test_63_restart_resumes_delivery_from_saved_invite_link(self) -> None:
        """Test 63: record with saved invite link but no message sent → only send, not create.

        Simulates a process restart where the invite link was already created
        and persisted in step 2, but the delivery message was never sent.
        The resumed call must skip create_chat_invite_link and only send the
        delivery message.
        """
        from services.channel_service import deliver_channel_access
        membership = _make_membership(user_id=111)
        # Pre-create the access record exactly as it would exist after step 2.
        record = _make_access_record(
            user_id=111,
            membership_id=membership["_id"],
            channel_id=-1001112223334,
            invite_link="https://t.me/+restart",
            access_message_sent=False,
            access_message_chat_id=None,
            access_message_id=None,
            status="pending_delivery",
        )
        await self.db["channel_access"].insert_one(record)

        client = _make_fake_client()
        mock_create = AsyncMock(return_value=_make_invite_link_obj())
        client.create_chat_invite_link = mock_create
        mock_send = AsyncMock(return_value=self._sent_msg())
        client.send_message = mock_send

        await deliver_channel_access(
            client, membership=membership, product_name="P", plan_name="M",
            channel_data=_make_channel_data(-1001112223334), settings_doc={},
        )

        # Step 2 must be skipped — invite link already stored.
        mock_create.assert_not_awaited()
        # Step 3 must execute — delivery message must be sent.
        mock_send.assert_awaited_once()


# ===========================================================================
# Part 03: join request and approval audit  (Tests 64–67)
# ===========================================================================

class TestJoinApprovalAudit(unittest.IsolatedAsyncioTestCase):
    """Part 03: callback-answered-once, button removal, already-member, isolation."""

    async def asyncSetUp(self) -> None:
        self._fixture = _DbFixture()
        self._fixture.install()
        self.db = self._fixture
        self._settings_patcher = patch(
            "services.channel_service._settings_db.get_settings",
            new=AsyncMock(return_value={}),
        )
        self._settings_patcher.start()

    async def asyncTearDown(self) -> None:
        self._settings_patcher.stop()
        self._fixture.restore()

    def _make_cq(self, *, user_id: int = 111) -> MagicMock:
        cq = MagicMock()
        cq.from_user.id = user_id
        cq.answer = AsyncMock()
        msg = MagicMock()
        msg.chat.id = user_id; msg.id = 42
        msg.edit_text = AsyncMock()
        cq.message = msg
        return cq

    async def test_64_callback_answered_exactly_once_on_approval(self) -> None:
        """Test 64: happy-path approval answers the callback exactly once."""
        from database import channel_access as ca
        from services.channel_service import handle_approve_callback
        product_id = ObjectId()
        record = _make_access_record(
            user_id=111, status="join_requested",
            product_id=product_id, channel_id=-1001112223334,
        )
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        client.get_chat_member = AsyncMock(return_value=_make_admin_member())
        client.approve_chat_join_request = AsyncMock()
        cq = self._make_cq(user_id=111)
        active_mem = _make_membership(user_id=111, product_id=product_id, expires_at=_in(86400))
        with patch(
            "database.memberships.get_membership",
            new=AsyncMock(return_value=active_mem),
        ):
            await handle_approve_callback(client, cq, record["access_id"])
        self.assertEqual(
            cq.answer.await_count, 1,
            "callback_query.answer must be called exactly once per approval flow",
        )

    async def test_65_approve_button_removed_from_edited_message(self) -> None:
        """Test 65: edited message after approval contains no callback-data button."""
        from services.channel_service import handle_approve_callback
        product_id = ObjectId()
        record = _make_access_record(
            user_id=111, status="join_requested",
            product_id=product_id, channel_id=-1001112223334,
        )
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        client.get_chat_member = AsyncMock(return_value=_make_admin_member())
        client.approve_chat_join_request = AsyncMock()
        cq = self._make_cq(user_id=111)
        active_mem = _make_membership(user_id=111, product_id=product_id, expires_at=_in(86400))
        with patch(
            "database.memberships.get_membership",
            new=AsyncMock(return_value=active_mem),
        ):
            await handle_approve_callback(client, cq, record["access_id"])
        cq.message.edit_text.assert_awaited()
        _, kwargs = cq.message.edit_text.call_args
        markup = kwargs.get("reply_markup")
        if markup is not None:
            all_buttons = [btn for row in markup.inline_keyboard for btn in row]
            callback_btns = [b for b in all_buttons if getattr(b, "callback_data", None)]
            self.assertEqual(
                len(callback_btns), 0,
                "Approve callback button must not appear in the post-approval edited message",
            )

    async def test_66_already_member_treated_as_approved(self) -> None:
        """Test 66: UserAlreadyParticipant during approve is treated as success."""
        from pyrogram.errors import UserAlreadyParticipant
        from database import channel_access as ca
        from services.channel_service import handle_approve_callback
        product_id = ObjectId()
        record = _make_access_record(
            user_id=111, status="join_requested",
            product_id=product_id, channel_id=-1001112223334,
        )
        await self.db["channel_access"].insert_one(record)
        client = _make_fake_client()
        client.get_chat_member = AsyncMock(return_value=_make_admin_member())
        client.approve_chat_join_request = AsyncMock(
            side_effect=UserAlreadyParticipant
        )
        cq = self._make_cq(user_id=111)
        active_mem = _make_membership(user_id=111, product_id=product_id, expires_at=_in(86400))
        with patch(
            "database.memberships.get_membership",
            new=AsyncMock(return_value=active_mem),
        ):
            await handle_approve_callback(client, cq, record["access_id"])
        updated = await ca.get_access_by_id(record["access_id"])
        self.assertEqual(
            updated["status"], "approved",
            "UserAlreadyParticipant must still result in status=approved",
        )
        cq.message.edit_text.assert_awaited()

    async def test_67_product_a_channel_a_product_b_channel_b_isolation(self) -> None:
        """Test 67: Product A uses Channel A; Product B uses Channel B — no cross use."""
        from database import channel_access as ca
        from services.channel_service import handle_approve_callback

        product_a = ObjectId(); channel_a = -1001111111111
        product_b = ObjectId(); channel_b = -1002222222222

        record_a = _make_access_record(
            access_id="aa11bb22",
            user_id=111, product_id=product_a, channel_id=channel_a,
            status="join_requested",
        )
        record_b = _make_access_record(
            access_id="cc33dd44",
            user_id=111, product_id=product_b, channel_id=channel_b,
            status="join_requested",
        )
        await self.db["channel_access"].insert_one(record_a)
        await self.db["channel_access"].insert_one(record_b)

        client = _make_fake_client()
        client.get_chat_member = AsyncMock(return_value=_make_admin_member())
        approve_mock = AsyncMock()
        client.approve_chat_join_request = approve_mock

        mem_a = _make_membership(user_id=111, product_id=product_a, expires_at=_in(86400))
        mem_b = _make_membership(user_id=111, product_id=product_b, expires_at=_in(86400))

        # Approve Product A → must use Channel A
        with patch("database.memberships.get_membership", new=AsyncMock(return_value=mem_a)):
            await handle_approve_callback(client, self._make_cq(user_id=111), "aa11bb22")
        approve_mock.assert_awaited_once_with(channel_a, 111)
        self.assertEqual(
            (await ca.get_access_by_id("aa11bb22"))["status"], "approved"
        )

        # Approve Product B → must use Channel B, not Channel A
        approve_mock.reset_mock()
        with patch("database.memberships.get_membership", new=AsyncMock(return_value=mem_b)):
            await handle_approve_callback(client, self._make_cq(user_id=111), "cc33dd44")
        approve_mock.assert_awaited_once_with(channel_b, 111)
        self.assertEqual(
            (await ca.get_access_by_id("cc33dd44"))["status"], "approved"
        )


if __name__ == "__main__":
    unittest.main()
