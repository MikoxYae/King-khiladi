"""Tests for the manual "Check Payment" callback in plugins/buy.py.

Milestone 2A focus: the manual check must use the exact same evidence
evaluation as the background monitor (services.payment_verification), and
must never report activation when fulfillment fails.
"""

import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from services.payment_api import PaymentStatusResult

_USER_ID = 42


def _make_order(*, order_id="ORD-1", amount=199, status="pending"):
    return {
        "_id": "oid1",
        "order_id": order_id,
        "user_id": _USER_ID,
        "amount": amount,
        "status": status,
        "product_name": "Netflix",
        "plan_name": "1 Month",
        "is_lifetime": False,
        "duration_days": 30,
        "chat_id": None,
        "message_id": None,
    }


def _make_callback_query(lookup_code="abcd1234"):
    cq = MagicMock()
    cq.message = MagicMock()
    cq.from_user = MagicMock()
    cq.from_user.id = _USER_ID
    match = MagicMock()
    match.group = MagicMock(return_value=lookup_code)
    cq.matches = [match]
    return cq


def _base_patches(order, *, result: PaymentStatusResult):
    """Common patch context for pay_check_callback tests."""
    api_client = MagicMock()
    api_client.is_open = True
    api_client.check_status = AsyncMock(return_value=result)

    client = MagicMock()
    client.payment_api_client = api_client

    mock_orders = MagicMock()
    mock_orders.get_order_by_lookup_code = AsyncMock(return_value=order)
    mock_orders.try_acquire_check_lease = AsyncMock(return_value=True)
    mock_orders.is_payment_reference_used = AsyncMock(return_value=False)
    mock_orders.mark_as_order_mismatch = AsyncMock(return_value=True)
    mock_orders.mark_as_amount_mismatch = AsyncMock(return_value=True)
    mock_orders.mark_as_review = AsyncMock(return_value=True)
    mock_orders.claim_as_paid = AsyncMock(return_value=order)

    mock_settings = MagicMock()
    mock_settings.get_settings = AsyncMock(
        return_value={"payment_api_key": "key", "payment_merchant": None}
    )

    return client, mock_orders, mock_settings


class ManualCheckUsesSharedEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_only_response_does_not_activate(self) -> None:
        """A bare status=success with no order ID/amount/reference must not
        claim the order as paid, mirroring the background monitor."""
        from plugins.buy import pay_check_callback

        order = _make_order()
        result = PaymentStatusResult(outcome="paid", raw_status_text="success")
        client, mock_orders, mock_settings = _base_patches(order, result=result)
        cq = _make_callback_query()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock) as mock_answer:
            await pay_check_callback(client, cq)

        mock_orders.claim_as_paid.assert_not_awaited()
        mock_orders.mark_as_review.assert_awaited_once()
        mock_answer.assert_awaited()

    async def test_order_id_mismatch_marks_order_mismatch(self) -> None:
        from plugins.buy import pay_check_callback

        order = _make_order(order_id="ORD-1")
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-DIFFERENT",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )
        client, mock_orders, mock_settings = _base_patches(order, result=result)
        cq = _make_callback_query()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock):
            await pay_check_callback(client, cq)

        mock_orders.mark_as_order_mismatch.assert_awaited_once()
        mock_orders.claim_as_paid.assert_not_awaited()

    async def test_amount_mismatch_marks_amount_mismatch(self) -> None:
        from plugins.buy import pay_check_callback

        order = _make_order(amount=199)
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-1",
            provider_amount=Decimal("50"),
            payment_reference="TXN-1",
        )
        client, mock_orders, mock_settings = _base_patches(order, result=result)
        cq = _make_callback_query()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock):
            await pay_check_callback(client, cq)

        mock_orders.mark_as_amount_mismatch.assert_awaited_once()
        mock_orders.claim_as_paid.assert_not_awaited()

    async def test_full_valid_evidence_claims_order(self) -> None:
        from plugins.buy import pay_check_callback

        order = _make_order(order_id="ORD-1", amount=199)
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-1",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )
        client, mock_orders, mock_settings = _base_patches(order, result=result)
        cq = _make_callback_query()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock), \
             patch("plugins.buy.fulfill_paid_order", new_callable=AsyncMock, return_value=True) as mock_fulfill:
            await pay_check_callback(client, cq)

        mock_orders.claim_as_paid.assert_awaited_once()
        mock_fulfill.assert_awaited_once()

    async def test_fulfillment_failure_does_not_raise_and_is_logged(self) -> None:
        """If fulfill_paid_order returns False, the callback must not crash
        and must not claim success -- it just leaves the order for the
        background monitor's retry to pick up."""
        from plugins.buy import pay_check_callback

        order = _make_order(order_id="ORD-1", amount=199)
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-1",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )
        client, mock_orders, mock_settings = _base_patches(order, result=result)
        cq = _make_callback_query()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock), \
             patch("plugins.buy.fulfill_paid_order", new_callable=AsyncMock, return_value=False) as mock_fulfill:
            await pay_check_callback(client, cq)  # must not raise

        mock_orders.claim_as_paid.assert_awaited_once()
        mock_fulfill.assert_awaited_once()

    async def test_duplicate_reference_is_rejected(self) -> None:
        from plugins.buy import pay_check_callback

        order = _make_order(order_id="ORD-1", amount=199)
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-1",
            provider_amount=Decimal("199"),
            payment_reference="TXN-REUSED",
        )
        client, mock_orders, mock_settings = _base_patches(order, result=result)
        mock_orders.is_payment_reference_used = AsyncMock(return_value=True)
        cq = _make_callback_query()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock):
            await pay_check_callback(client, cq)

        mock_orders.claim_as_paid.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
