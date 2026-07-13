"""Tests for the delivery-cycle and concurrency-claim additions in
database/channel_access.py."""

from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from database import channel_access as ca


async def _make_record(mock_db, *, order_id="order-1"):
    return await ca.create_access_record(
        membership_id=ObjectId(),
        user_id=555,
        product_id=ObjectId(),
        product_name="VIP",
        plan_id=ObjectId(),
        plan_name="1 Month",
        channel_id=-100123,
        channel_title="VIP Channel",
        membership_started_at=datetime.now(timezone.utc),
        membership_expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        is_lifetime=False,
        order_id=order_id,
    )


@pytest.mark.asyncio
async def test_create_access_record_seeds_cycle_order_id(mock_db):
    record = await _make_record(mock_db, order_id="order-abc")
    assert record["cycle_order_id"] == "order-abc"
    assert record["cycle_started_at"] is not None
    assert record["delivery_claim_expires_at"] is None


@pytest.mark.asyncio
async def test_start_new_cycle_rotates_access_id_and_resets_state(mock_db):
    record = await _make_record(mock_db, order_id="order-1")
    old_access_id = record["access_id"]

    # Simulate a fully-delivered, later-revoked record from the old cycle.
    await ca.mark_invite_link_stored(
        old_access_id, invite_link="https://t.me/x", invite_link_name="n",
        invite_link_expires_at=None,
    )
    await ca.mark_delivery_sent(old_access_id, chat_id=555, message_id=1)
    await ca.mark_revoked(old_access_id)

    new_record = await ca.start_new_cycle(
        old_access_id,
        order_id="order-2",
        membership_expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        is_lifetime=False,
        membership_started_at=datetime.now(timezone.utc),
        plan_id=ObjectId(),
        plan_name="Renewed Plan",
    )

    assert new_record is not None
    assert new_record["access_id"] != old_access_id
    assert new_record["cycle_order_id"] == "order-2"
    assert new_record["status"] == "pending_delivery"
    assert new_record["invite_link"] is None
    assert new_record["access_message_sent"] is False
    assert new_record["revoked_at"] is None

    # The old access_id must no longer resolve -- this is how old
    # "Click Here To Approve" buttons naturally become invalid.
    assert await ca.get_access_by_id(old_access_id) is None

    # A history entry for the retired cycle must have been archived.
    history_count = await ca._history().count_documents({})
    assert history_count == 1


@pytest.mark.asyncio
async def test_acquire_delivery_claim_blocks_concurrent_holder(mock_db):
    record = await _make_record(mock_db)
    access_id = record["access_id"]

    first = await ca.acquire_delivery_claim(access_id, ttl_seconds=60)
    second = await ca.acquire_delivery_claim(access_id, ttl_seconds=60)

    assert first is True
    assert second is False  # already held -- concurrent attempt must lose


@pytest.mark.asyncio
async def test_release_delivery_claim_allows_reacquisition(mock_db):
    record = await _make_record(mock_db)
    access_id = record["access_id"]

    assert await ca.acquire_delivery_claim(access_id, ttl_seconds=60) is True
    await ca.release_delivery_claim(access_id)
    assert await ca.acquire_delivery_claim(access_id, ttl_seconds=60) is True


@pytest.mark.asyncio
async def test_expired_claim_can_be_reacquired_without_explicit_release(mock_db):
    record = await _make_record(mock_db)
    access_id = record["access_id"]

    # Force an already-expired claim (simulating a crashed holder).
    await ca._access().update_one(
        {"access_id": access_id},
        {"$set": {"delivery_claim_expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}},
    )
    assert await ca.acquire_delivery_claim(access_id, ttl_seconds=60) is True
