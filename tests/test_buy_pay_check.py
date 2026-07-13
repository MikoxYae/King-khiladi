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

    async def test_success_answers_callback_exactly_once(self) -> None:
        """Every outcome path, including success, must answer the callback
        exactly once -- never an early unconditional answer plus a second
        per-branch answer."""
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
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock) as mock_answer, \
             patch("plugins.buy.fulfill_paid_order", new_callable=AsyncMock, return_value=True):
            await pay_check_callback(client, cq)

        self.assertEqual(mock_answer.await_count, 1)

    async def test_fulfillment_failure_answers_callback_exactly_once(self) -> None:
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
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock) as mock_answer, \
             patch("plugins.buy.fulfill_paid_order", new_callable=AsyncMock, return_value=False):
            await pay_check_callback(client, cq)

        self.assertEqual(mock_answer.await_count, 1)

    async def test_success_edits_qr_message_in_place_with_verified_ui(self) -> None:
        """Manual success must edit the existing QR message rather than
        sending a brand-new DM, and never leave a "Check Payment" button."""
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
        cq.message.photo = None
        cq.message.edit_text = AsyncMock()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock), \
             patch("plugins.buy.fulfill_paid_order", new_callable=AsyncMock, return_value=True):
            await pay_check_callback(client, cq)

        cq.message.edit_text.assert_awaited_once()
        client.send_message.assert_not_called()
        _, kwargs = cq.message.edit_text.call_args
        keyboard = kwargs.get("reply_markup")
        # No "Check Payment" button in the verified keyboard.
        if keyboard is not None:
            for row in keyboard.inline_keyboard:
                for button in row:
                    self.assertNotIn("check", (button.text or "").lower())

    async def test_success_edit_failure_falls_back_to_single_new_message(self) -> None:
        """If editing the QR message genuinely fails, exactly one fallback
        DM must be sent -- never a duplicate on top of a successful edit."""
        from plugins.buy import pay_check_callback

        order = _make_order(order_id="ORD-1", amount=199)
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-1",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )
        client, mock_orders, mock_settings = _base_patches(order, result=result)
        client.send_message = AsyncMock()
        cq = _make_callback_query()
        cq.message.photo = None
        cq.message.edit_text = AsyncMock(side_effect=TimeoutError("boom"))

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock), \
             patch("plugins.buy.fulfill_paid_order", new_callable=AsyncMock, return_value=True):
            await pay_check_callback(client, cq)

        cq.message.edit_text.assert_awaited_once()
        client.send_message.assert_awaited_once()

    async def test_expired_order_edits_terminal_ui_and_answers_once(self) -> None:
        from plugins.buy import pay_check_callback

        order = _make_order(order_id="ORD-1", status="expired")
        client, mock_orders, mock_settings = _base_patches(
            order, result=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )
        cq = _make_callback_query()
        cq.message.photo = None
        cq.message.edit_text = AsyncMock()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock) as mock_answer:
            await pay_check_callback(client, cq)

        cq.message.edit_text.assert_awaited_once()
        self.assertEqual(mock_answer.await_count, 1)
        mock_orders.try_acquire_check_lease.assert_not_awaited()

    async def test_review_order_past_deadline_stops_polling_and_edits_ui(self) -> None:
        """A review order whose immutable review_deadline_at has passed must
        never call the provider again, must clear polling, and must edit the
        message to a terminal state with a single alert."""
        from plugins.buy import pay_check_callback

        order = _make_order(order_id="ORD-1", status="review")
        order["review_deadline_at"] = __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ) - __import__("datetime").timedelta(minutes=1)
        client, mock_orders, mock_settings = _base_patches(
            order, result=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )
        mock_orders.clear_review_polling = AsyncMock(return_value=True)
        cq = _make_callback_query()
        cq.message.photo = None
        cq.message.edit_text = AsyncMock()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock) as mock_answer:
            await pay_check_callback(client, cq)

        mock_orders.clear_review_polling.assert_awaited_once_with(order["_id"])
        client.payment_api_client.check_status.assert_not_called()
        cq.message.edit_text.assert_awaited_once()
        self.assertEqual(mock_answer.await_count, 1)

    async def test_review_order_within_deadline_still_checks_provider(self) -> None:
        """A review order still inside its grace window must behave as
        before -- provider check still runs."""
        from plugins.buy import pay_check_callback

        order = _make_order(order_id="ORD-1", status="review")
        order["review_deadline_at"] = __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ) + __import__("datetime").timedelta(minutes=30)
        client, mock_orders, mock_settings = _base_patches(
            order, result=PaymentStatusResult(outcome="pending", raw_status_text="pending")
        )
        cq = _make_callback_query()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock):
            await pay_check_callback(client, cq)

        client.payment_api_client.check_status.assert_awaited_once()

    async def test_fulfillment_failure_log_does_not_contain_full_order_id(self) -> None:
        from plugins.buy import pay_check_callback

        order = _make_order(order_id="PR-199-42-1737000000-a1b2", amount=199)
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="PR-199-42-1737000000-a1b2",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )
        client, mock_orders, mock_settings = _base_patches(order, result=result)
        cq = _make_callback_query()

        with patch("plugins.buy.orders", mock_orders), \
             patch("plugins.buy.settings", mock_settings), \
             patch("plugins.buy.safe_answer_callback", new_callable=AsyncMock), \
             patch("plugins.buy.fulfill_paid_order", new_callable=AsyncMock, return_value=False), \
             self.assertLogs("miko", level="ERROR") as captured:
            await pay_check_callback(client, cq)

        joined = "\n".join(captured.output)
        self.assertNotIn("PR-199-42-1737000000-a1b2", joined)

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
