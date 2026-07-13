"""Tests for services/payment_api.py -- the pure parse_status_response
function and the PaymentApiClient session management."""

import asyncio
import unittest
from decimal import Decimal

from services.payment_api import PaymentApiClient, parse_status_response


class ParseStatusResponseTests(unittest.TestCase):
    # -----------------------------------------------------------------
    # Existing baseline tests (preserved / updated for correct behaviour)
    # -----------------------------------------------------------------

    def test_recognized_success_status_is_paid(self) -> None:
        result = parse_status_response({"status": "SUCCESS", "txn_id": "T123", "amount": "199"})
        self.assertEqual(result.outcome, "paid")
        self.assertEqual(result.payment_reference, "T123")
        self.assertEqual(result.provider_amount, Decimal("199"))

    def test_recognized_failure_status_is_failed(self) -> None:
        result = parse_status_response({"status": "failed"})
        self.assertEqual(result.outcome, "failed")

    def test_recognized_pending_status_is_pending(self) -> None:
        result = parse_status_response({"status": "pending"})
        self.assertEqual(result.outcome, "pending")

    def test_unrecognized_status_text_fails_closed_to_pending(self) -> None:
        result = parse_status_response({"status": "some_new_status_value"})
        self.assertEqual(result.outcome, "pending")
        self.assertEqual(result.error_type, "ambiguous_status")

    def test_missing_status_field_fails_closed_to_pending(self) -> None:
        result = parse_status_response({"unrelated_field": "value"})
        self.assertEqual(result.outcome, "pending")

    def test_non_dict_payload_fails_closed_to_pending(self) -> None:
        result = parse_status_response(["not", "a", "dict"])
        self.assertEqual(result.outcome, "pending")
        self.assertEqual(result.error_type, "unrecognized_response_shape")

    def test_boolean_success_true_alone_is_NOT_paid_fail_closed(self) -> None:
        """boolean success=True alone must NOT be treated as proof of payment.

        The provider OpenAPI schema is completely empty -- no field names or
        value enumerations are defined.  A generic success flag without a
        recognized string status field is insufficient evidence of a completed
        transaction.  The parser must fail closed to "pending" and log a
        warning so the operator can provide a real response sample.
        Activating on ambiguous evidence would cause fraudulent activations.
        """
        result = parse_status_response({"success": True})
        # Must NOT be "paid" -- insufficient evidence.
        self.assertEqual(result.outcome, "pending")
        self.assertEqual(result.error_type, "success_bool_only_unconfirmed")

    def test_boolean_success_false_is_pending_not_failed(self) -> None:
        # A False "success" flag alone is not a recognized failure signal --
        # this must never resolve to "failed" without an explicit failure status.
        result = parse_status_response({"success": False})
        self.assertEqual(result.outcome, "pending")

    def test_unparseable_amount_is_ignored_not_raised(self) -> None:
        result = parse_status_response({"status": "success", "amount": "not-a-number"})
        self.assertEqual(result.outcome, "paid")
        self.assertIsNone(result.provider_amount)

    def test_malformed_amount_dict_is_ignored_not_raised(self) -> None:
        """A dict or list where an amount is expected must be silently ignored."""
        result = parse_status_response({"status": "success", "amount": {"nested": "dict"}})
        self.assertEqual(result.outcome, "paid")
        self.assertIsNone(result.provider_amount)

    def test_malformed_amount_list_is_ignored_not_raised(self) -> None:
        result = parse_status_response({"status": "success", "amount": [1, 2, 3]})
        self.assertEqual(result.outcome, "paid")
        self.assertIsNone(result.provider_amount)

    # -----------------------------------------------------------------
    # New tests
    # -----------------------------------------------------------------

    def test_amount_30_and_30_00_are_equal_after_normalization(self) -> None:
        """Req 4: Decimal comparison with normalization -- 30 == 30.00."""
        result_int = parse_status_response({"status": "success", "amount": 30})
        result_str = parse_status_response({"status": "success", "amount": "30.00"})
        self.assertIsNotNone(result_int.provider_amount)
        self.assertIsNotNone(result_str.provider_amount)
        self.assertEqual(
            result_int.provider_amount.normalize(),
            result_str.provider_amount.normalize(),
        )

    def test_provider_order_id_extracted_when_present(self) -> None:
        """Req 7: provider_order_id is extracted from the response."""
        result = parse_status_response({"status": "success", "order_id": "ORDER-100"})
        self.assertEqual(result.outcome, "paid")
        self.assertEqual(result.provider_order_id, "ORDER-100")

    def test_provider_order_id_is_none_when_absent(self) -> None:
        """When no order ID field is present, provider_order_id must be None
        (not raise, not default to a guessed value)."""
        result = parse_status_response({"status": "success"})
        self.assertEqual(result.outcome, "paid")
        self.assertIsNone(result.provider_order_id)

    def test_orderId_camel_case_is_recognized(self) -> None:
        """Secondary candidate field 'orderId' is also checked."""
        result = parse_status_response({"status": "success", "orderId": "ORDER-XYZ"})
        self.assertEqual(result.provider_order_id, "ORDER-XYZ")

    def test_txn_success_status_maps_to_paid(self) -> None:
        result = parse_status_response({"status": "txn_success"})
        self.assertEqual(result.outcome, "paid")

    def test_completed_status_maps_to_paid(self) -> None:
        result = parse_status_response({"status": "completed"})
        self.assertEqual(result.outcome, "paid")

    def test_cancelled_status_maps_to_failed(self) -> None:
        result = parse_status_response({"status": "cancelled"})
        self.assertEqual(result.outcome, "failed")

    def test_declined_status_maps_to_failed(self) -> None:
        result = parse_status_response({"status": "declined"})
        self.assertEqual(result.outcome, "failed")

    def test_processing_status_maps_to_pending(self) -> None:
        result = parse_status_response({"status": "processing"})
        self.assertEqual(result.outcome, "pending")

    def test_payment_status_field_candidate_recognized(self) -> None:
        """'payment_status' is a candidate field name (second in the list)."""
        result = parse_status_response({"payment_status": "paid"})
        self.assertEqual(result.outcome, "paid")

    def test_txn_status_field_candidate_recognized(self) -> None:
        result = parse_status_response({"txn_status": "failed"})
        self.assertEqual(result.outcome, "failed")

    def test_reference_extracted_from_transaction_id_field(self) -> None:
        result = parse_status_response({"status": "paid", "transaction_id": "TXN-999"})
        self.assertEqual(result.outcome, "paid")
        self.assertEqual(result.payment_reference, "TXN-999")

    def test_amount_integer_type_parsed_correctly(self) -> None:
        """Provider may return amount as a JSON integer, not a string."""
        result = parse_status_response({"status": "success", "amount": 499})
        self.assertIsNotNone(result.provider_amount)
        self.assertEqual(result.provider_amount, Decimal("499"))

    def test_null_payload_is_handled(self) -> None:
        result = parse_status_response(None)
        self.assertEqual(result.outcome, "pending")

    def test_empty_dict_fails_closed_to_pending(self) -> None:
        result = parse_status_response({})
        self.assertEqual(result.outcome, "pending")

    def test_boolean_success_with_explicit_status_field_uses_status_field(self) -> None:
        """When both a boolean 'success' and a string 'status' are present,
        the string 'status' field takes precedence."""
        result = parse_status_response({"success": True, "status": "pending"})
        self.assertEqual(result.outcome, "pending")

    def test_amount_whitespace_string_handled(self) -> None:
        result = parse_status_response({"status": "success", "amount": "  199.00  "})
        self.assertEqual(result.outcome, "paid")
        self.assertIsNotNone(result.provider_amount)
        self.assertEqual(result.provider_amount.normalize(), Decimal("199"))

    def test_txn_failure_status_maps_to_failed(self) -> None:
        """txn_failure (provider-confirmed failure) must map to outcome='failed'."""
        result = parse_status_response({"status": "txn_failure"})
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.raw_status_text, "txn_failure")

    def test_failed_outcome_includes_raw_status_text(self) -> None:
        """raw_status_text must be set on a failed outcome for streak records."""
        result = parse_status_response({"status": "failure"})
        self.assertEqual(result.outcome, "failed")
        self.assertIsNotNone(result.raw_status_text)

    # -----------------------------------------------------------------
    # Currency mismatch tests
    # -----------------------------------------------------------------

    def test_inr_currency_field_is_accepted(self) -> None:
        """A currency field containing INR must not block a paid result."""
        result = parse_status_response({"status": "success", "currency": "INR"})
        self.assertEqual(result.outcome, "paid")

    def test_currency_field_case_insensitive_inr_is_accepted(self) -> None:
        result = parse_status_response({"status": "success", "currency": "inr"})
        self.assertEqual(result.outcome, "paid")

    def test_non_inr_currency_fails_closed(self) -> None:
        """A currency field that is not INR must fail closed regardless of status."""
        result = parse_status_response({"status": "success", "currency": "USD"})
        self.assertEqual(result.outcome, "pending")
        self.assertEqual(result.error_type, "currency_mismatch")

    def test_non_inr_currency_fails_closed_even_if_status_paid(self) -> None:
        result = parse_status_response({"status": "paid", "currency": "EUR"})
        self.assertEqual(result.outcome, "pending")
        self.assertEqual(result.error_type, "currency_mismatch")

    def test_absent_currency_field_does_not_fail_closed(self) -> None:
        """When no currency field is present the check is skipped (fail open on absence)."""
        result = parse_status_response({"status": "success"})
        self.assertEqual(result.outcome, "paid")

    def test_txn_currency_field_candidate_recognized(self) -> None:
        result = parse_status_response({"status": "success", "txn_currency": "USD"})
        self.assertEqual(result.outcome, "pending")
        self.assertEqual(result.error_type, "currency_mismatch")

    def test_TXNCURRENCY_allcaps_field_candidate_recognized(self) -> None:
        result = parse_status_response({"status": "success", "TXNCURRENCY": "INR"})
        self.assertEqual(result.outcome, "paid")


class PaymentApiClientLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """Req 6: One shared aiohttp session -- no per-call session creation."""

    async def test_client_is_not_open_before_open_called(self) -> None:
        client = PaymentApiClient()
        self.assertFalse(client.is_open)

    async def test_open_marks_client_as_open(self) -> None:
        client = PaymentApiClient()
        await client.open()
        try:
            self.assertTrue(client.is_open)
        finally:
            await client.close()

    async def test_close_marks_client_as_not_open(self) -> None:
        client = PaymentApiClient()
        await client.open()
        await client.close()
        self.assertFalse(client.is_open)

    async def test_check_without_open_returns_error_not_raises(self) -> None:
        client = PaymentApiClient()
        result = await client.check_status("ORDER-1", api_key="fake-key")
        self.assertEqual(result.outcome, "error")
        self.assertEqual(result.error_type, "session_not_open")

    async def test_check_without_open_with_merchant_returns_error_not_raises(self) -> None:
        """merchant parameter must not affect the error path when session is closed."""
        client = PaymentApiClient()
        result = await client.check_status("ORDER-1", api_key="fake-key", merchant="merchant-id")
        self.assertEqual(result.outcome, "error")
        self.assertEqual(result.error_type, "session_not_open")

    async def test_double_open_does_not_create_second_session(self) -> None:
        """Calling open() twice must be idempotent -- only one session."""
        client = PaymentApiClient()
        await client.open()
        try:
            session1 = client._session
            await client.open()  # second call -- must be no-op
            self.assertIs(client._session, session1)
        finally:
            await client.close()

    async def test_close_after_close_does_not_raise(self) -> None:
        """Calling close() on an already-closed client must be safe."""
        client = PaymentApiClient()
        await client.open()
        await client.close()
        await client.close()  # should not raise


if __name__ == "__main__":
    unittest.main()
