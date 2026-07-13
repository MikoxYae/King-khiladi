"""Test that channel_sweep's delivery retry uses the canonical helper and
passes the record's cycle_order_id through, per the fix for the retry path
bypassing unban/cycle logic."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from bson import ObjectId

import services.channel_sweep as channel_sweep


@pytest.mark.asyncio
async def test_retry_one_delivery_calls_canonical_helper_with_cycle_order_id(mock_db):
    sweep = channel_sweep.ChannelAccessSweep.__new__(channel_sweep.ChannelAccessSweep)
    sweep._client = object()

    membership = {
        "_id": ObjectId(),
        "user_id": 42,
        "product_id": ObjectId(),
        "expires_at": datetime.now(timezone.utc) + timedelta(days=10),
        "is_lifetime": False,
    }
    record = {
        "access_id": "abc123",
        "user_id": 42,
        "product_id": membership["product_id"],
        "product_name": "VIP",
        "plan_name": "1M",
        "channel_id": -100555,
        "channel_title": "VIP",
        "cycle_order_id": "order-xyz",
    }

    with patch("database.memberships.get_membership", new=AsyncMock(return_value=membership)), \
         patch("database.memberships.is_active", return_value=True), \
         patch("database.settings.get_settings", new=AsyncMock(return_value={})), \
         patch("services.channel_service.deliver_product_channel_access", new=AsyncMock()) as mocked_deliver:
        await sweep._retry_one_delivery(record)

    assert mocked_deliver.await_count == 1
    _, kwargs = mocked_deliver.await_args
    assert kwargs["order_id"] == "order-xyz"
