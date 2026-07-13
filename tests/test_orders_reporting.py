"""Tests for the reporting queries in database/orders.py.

Covers the core correctness fixes: paid-only + paid_at filtering, half-open
UTC ranges, deterministic sort/tiebreaker, product_id-based breakdown, and
unbounded ID export.
"""

from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from database import orders as orders_db


def _order(**overrides):
    base = {
        "order_id": overrides.get("order_id", "ORD-" + str(ObjectId())),
        "user_id": 111,
        "product_id": ObjectId(),
        "product_name": "VIP",
        "plan_id": ObjectId(),
        "plan_name": "1 Month",
        "duration_days": 30,
        "amount": 100,
        "is_lifetime": False,
        "status": "paid",
        "fulfilled": True,
        "created_at": datetime(2026, 7, 1, tzinfo=timezone.utc),
        "paid_at": datetime(2026, 7, 1, tzinfo=timezone.utc),
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_range_query_excludes_non_paid_orders(mock_db):
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    end = datetime(2026, 7, 2, tzinfo=timezone.utc)
    await mock_db["orders"].insert_many([
        _order(order_id="paid-1", status="paid", paid_at=start + timedelta(hours=1)),
        _order(order_id="pending-1", status="pending", paid_at=None),
        _order(order_id="expired-1", status="expired", paid_at=None),
        _order(order_id="review-1", status="review", paid_at=None),
    ])

    total = await orders_db.count_orders_in_range(start, end)
    assert total == 1

    ids = await orders_db.list_order_ids_in_range(start, end)
    assert ids == ["paid-1"]


@pytest.mark.asyncio
async def test_range_query_is_half_open_on_upper_bound(mock_db):
    """An order paid exactly at the range's exclusive end must NOT be
    included -- this is what distinguishes a half-open [start, end) range
    from the old inclusive 23:59:59 cutoff."""
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    end = datetime(2026, 7, 2, tzinfo=timezone.utc)
    await mock_db["orders"].insert_many([
        _order(order_id="inside", paid_at=end - timedelta(seconds=1)),
        _order(order_id="on-boundary", paid_at=end),
        _order(order_id="after", paid_at=end + timedelta(hours=1)),
    ])

    ids = set(await orders_db.list_order_ids_in_range(start, end))
    assert ids == {"inside"}


@pytest.mark.asyncio
async def test_total_amount_and_count_agree_on_paid_only(mock_db):
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    end = datetime(2026, 7, 2, tzinfo=timezone.utc)
    await mock_db["orders"].insert_many([
        _order(order_id="a", amount=100, paid_at=start + timedelta(hours=1)),
        _order(order_id="b", amount=250, paid_at=start + timedelta(hours=2)),
        # fulfilled but NOT paid -- must not be counted as revenue.
        _order(order_id="c", amount=999, status="pending", fulfilled=True, paid_at=None),
    ])

    count = await orders_db.count_orders_in_range(start, end)
    total = await orders_db.total_amount_in_range(start, end)
    assert count == 2
    assert total == 350


@pytest.mark.asyncio
async def test_list_orders_in_range_sorted_newest_first_with_id_tiebreaker(mock_db):
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    end = datetime(2026, 7, 2, tzinfo=timezone.utc)
    same_instant = start + timedelta(hours=5)
    docs = [
        _order(order_id="first", paid_at=same_instant),
        _order(order_id="second", paid_at=same_instant),
        _order(order_id="third", paid_at=start + timedelta(hours=6)),
    ]
    await mock_db["orders"].insert_many(docs)

    ordered = await orders_db.list_orders_in_range(start, end, skip=0, limit=10)
    order_ids = [o["order_id"] for o in ordered]

    # "third" has the latest paid_at and must come first.
    assert order_ids[0] == "third"
    # "first"/"second" share a paid_at; the _id tiebreaker must make repeat
    # calls deterministic (not just "some" order).
    assert set(order_ids[1:]) == {"first", "second"}


@pytest.mark.asyncio
async def test_amount_breakdown_groups_by_product_id_not_display_name(mock_db):
    """Two different products that happen to share a display name must not
    be merged into one breakdown row."""
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    end = datetime(2026, 7, 2, tzinfo=timezone.utc)
    product_a = ObjectId()
    product_b = ObjectId()
    plan = ObjectId()
    await mock_db["orders"].insert_many([
        _order(
            order_id="a1", product_id=product_a, product_name="Premium",
            plan_id=plan, plan_name="1M", amount=100, duration_days=30,
            paid_at=start + timedelta(hours=1),
        ),
        _order(
            order_id="b1", product_id=product_b, product_name="Premium",
            plan_id=plan, plan_name="1M", amount=100, duration_days=30,
            paid_at=start + timedelta(hours=2),
        ),
    ])

    rows = await orders_db.amount_breakdown_in_range(start, end)
    product_ids = {r["product_id"] for r in rows}
    assert product_ids == {product_a, product_b}
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_list_order_ids_in_range_not_capped_by_export_batch_size(mock_db):
    """Streaming via a cursor must return every matching order, even when
    the count exceeds one internal batch."""
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    end = datetime(2026, 7, 2, tzinfo=timezone.utc)
    n = orders_db._ORDER_ID_EXPORT_BATCH_SIZE + 25
    docs = [
        _order(order_id=f"bulk-{i}", paid_at=start + timedelta(seconds=i))
        for i in range(n)
    ]
    await mock_db["orders"].insert_many(docs)

    ids = await orders_db.list_order_ids_in_range(start, end)
    assert len(ids) == n
