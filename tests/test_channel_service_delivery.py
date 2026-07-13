"""Tests for the restructured delivery flow in services/channel_service.py:
ban-check-before-unban semantics, same-order resume vs. new-cycle behavior,
and the canonical retry entry point used by channel_sweep.py."""

from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import ChatAdminRequired

from database import channel_access as ca
import services.channel_service as channel_service


class _Member:
    def __init__(self, status):
        self.status = status


class _FakeClient:
    """Minimal stand-in for pyrogram.Client covering only what the delivery
    path touches."""

    def __init__(self, *, member_status=ChatMemberStatus.MEMBER, unban_raises=None):
        self.member_status = member_status
        self.unban_raises = unban_raises
        self.unban_calls = 0
        self.invite_links_created = 0
        self.messages_sent = []
        self.revoked_links = []

    async def get_chat_member(self, channel_id, user_id):
        return _Member(self.member_status)

    async def unban_chat_member(self, channel_id, user_id):
        self.unban_calls += 1
        if self.unban_raises:
            raise self.unban_raises
        return True

    async def create_chat_invite_link(self, chat_id, creates_join_request, expire_date, name):
        self.invite_links_created += 1

        class _Link:
            invite_link = f"https://t.me/joinchat/fake-{chat_id}-{self.invite_links_created}"

        return _Link()

    async def revoke_chat_invite_link(self, chat_id, invite_link):
        self.revoked_links.append(invite_link)

    async def send_message(self, user_id, text, reply_markup=None):
        self.messages_sent.append((user_id, text))

        class _Msg:
            class chat:
                id = user_id
            id = 1

        return _Msg()


def _membership(*, expires_days=30):
    now = datetime.now(timezone.utc)
    return {
        "_id": ObjectId(),
        "user_id": 777,
        "product_id": ObjectId(),
        "plan_id": ObjectId(),
        "expires_at": now + timedelta(days=expires_days),
        "is_lifetime": False,
        "created_at": now,
    }


def _channel_data():
    return {"channel_id": -100999, "channel_title": "VIP"}


@pytest.mark.asyncio
async def test_permission_error_on_ban_check_blocks_delivery(mock_db):
    """A ChatAdminRequired while checking ban status must fail closed:
    no invite link, no message, and the record is marked permission_error."""
    client = _FakeClient(member_status=ChatMemberStatus.BANNED, unban_raises=ChatAdminRequired("x"))
    membership = _membership()
    settings_doc = {}

    await channel_service.deliver_product_channel_access(
        client,
        membership=membership,
        product_name="VIP",
        plan_name="1 Month",
        channel_data=_channel_data(),
        settings_doc=settings_doc,
        order_id="order-1",
    )

    assert client.invite_links_created == 0
    assert client.messages_sent == []
    record = await ca.get_access_by_membership_and_channel(membership["_id"], -100999)
    assert record["status"] == "permission_error"


@pytest.mark.asyncio
async def test_confirmed_not_banned_skips_unban_call_and_delivers(mock_db):
    client = _FakeClient(member_status=ChatMemberStatus.MEMBER)
    membership = _membership()

    await channel_service.deliver_product_channel_access(
        client,
        membership=membership,
        product_name="VIP",
        plan_name="1 Month",
        channel_data=_channel_data(),
        settings_doc={},
        order_id="order-1",
    )

    assert client.unban_calls == 0  # never actually banned -- no unban call needed
    assert client.invite_links_created == 1
    assert len(client.messages_sent) == 1


@pytest.mark.asyncio
async def test_confirmed_banned_user_is_unbanned_then_delivered(mock_db):
    client = _FakeClient(member_status=ChatMemberStatus.BANNED)
    membership = _membership()

    await channel_service.deliver_product_channel_access(
        client,
        membership=membership,
        product_name="VIP",
        plan_name="1 Month",
        channel_data=_channel_data(),
        settings_doc={},
        order_id="order-1",
    )

    assert client.unban_calls == 1
    assert client.invite_links_created == 1


@pytest.mark.asyncio
async def test_same_order_resume_redelivers_after_terminal_status(mock_db):
    """A record that ended in a terminal state (e.g. revoked by a racing
    expiry sweep) must be retried -- not treated as a no-op -- when the
    retry uses the SAME order_id (a resume, not a renewal)."""
    client = _FakeClient(member_status=ChatMemberStatus.MEMBER)
    membership = _membership()
    channel_data = _channel_data()

    # First attempt: record created, delivered, then something revokes it.
    await channel_service.deliver_product_channel_access(
        client, membership=membership, product_name="VIP", plan_name="1M",
        channel_data=channel_data, settings_doc={}, order_id="order-1",
    )
    record = await ca.get_access_by_membership_and_channel(membership["_id"], channel_data["channel_id"])
    await ca.mark_revoked(record["access_id"])

    # Retry with the SAME order_id must re-deliver (new invite link/message),
    # not silently no-op.
    await channel_service.deliver_product_channel_access(
        client, membership=membership, product_name="VIP", plan_name="1M",
        channel_data=channel_data, settings_doc={}, order_id="order-1",
    )

    assert client.invite_links_created == 2
    assert len(client.messages_sent) == 2
    record = await ca.get_access_by_membership_and_channel(membership["_id"], channel_data["channel_id"])
    assert record["status"] == "waiting_join_request"
    # access_id must be UNCHANGED for a same-order resume.
    assert record["cycle_order_id"] == "order-1"


@pytest.mark.asyncio
async def test_different_order_id_starts_new_cycle_and_rotates_access_id(mock_db):
    client = _FakeClient(member_status=ChatMemberStatus.MEMBER)
    membership = _membership()
    channel_data = _channel_data()

    await channel_service.deliver_product_channel_access(
        client, membership=membership, product_name="VIP", plan_name="1M",
        channel_data=channel_data, settings_doc={}, order_id="order-1",
    )
    first_record = await ca.get_access_by_membership_and_channel(membership["_id"], channel_data["channel_id"])
    old_access_id = first_record["access_id"]
    old_invite_link = first_record["invite_link"]
    assert old_invite_link  # sanity: first delivery actually created a link

    await channel_service.deliver_product_channel_access(
        client, membership=membership, product_name="VIP", plan_name="1M",
        channel_data=channel_data, settings_doc={}, order_id="order-2",
    )

    new_record = await ca.get_access_by_membership_and_channel(membership["_id"], channel_data["channel_id"])
    assert new_record["access_id"] != old_access_id
    assert new_record["cycle_order_id"] == "order-2"
    assert old_invite_link in client.revoked_links
    assert await ca.get_access_by_id(old_access_id) is None


@pytest.mark.asyncio
async def test_genuinely_delivered_same_order_is_a_true_noop(mock_db):
    """A record already in an active, non-terminal state for the SAME order
    must not be re-delivered (no duplicate invite link/message)."""
    client = _FakeClient(member_status=ChatMemberStatus.MEMBER)
    membership = _membership()
    channel_data = _channel_data()

    await channel_service.deliver_product_channel_access(
        client, membership=membership, product_name="VIP", plan_name="1M",
        channel_data=channel_data, settings_doc={}, order_id="order-1",
    )
    assert client.invite_links_created == 1

    await channel_service.deliver_product_channel_access(
        client, membership=membership, product_name="VIP", plan_name="1M",
        channel_data=channel_data, settings_doc={}, order_id="order-1",
    )
    # Still just one invite link / message -- the second call was a no-op.
    assert client.invite_links_created == 1
    assert len(client.messages_sent) == 1


@pytest.mark.asyncio
async def test_held_delivery_claim_prevents_concurrent_duplicate_delivery(mock_db):
    """If a delivery claim is already held (simulating a concurrent retry in
    flight), a second call for the same record must not proceed."""
    client = _FakeClient(member_status=ChatMemberStatus.MEMBER)
    membership = _membership()
    channel_data = _channel_data()

    # Pre-create the record and hold its claim, as if another delivery
    # attempt were already in progress.
    record = await ca.create_access_record(
        membership_id=membership["_id"], user_id=membership["user_id"],
        product_id=membership["product_id"], product_name="VIP",
        plan_id=membership["plan_id"], plan_name="1M",
        channel_id=channel_data["channel_id"], channel_title="VIP",
        membership_started_at=membership["created_at"],
        membership_expires_at=membership["expires_at"], is_lifetime=False,
        order_id="order-1",
    )
    held = await ca.acquire_delivery_claim(record["access_id"], ttl_seconds=60)
    assert held is True

    await channel_service.deliver_product_channel_access(
        client, membership=membership, product_name="VIP", plan_name="1M",
        channel_data=channel_data, settings_doc={}, order_id="order-1",
    )

    assert client.invite_links_created == 0
    assert client.messages_sent == []
