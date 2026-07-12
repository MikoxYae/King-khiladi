import unittest

from services.payment_api import parse_status_response


class ParseStatusResponseTests(unittest.TestCase):
    def test_recognized_success_status_is_paid(self) -> None:
        result = parse_status_response({"status": "SUCCESS", "txn_id": "T123", "amount": "199"})
        self.assertEqual(result.outcome, "paid")
        self.assertEqual(result.payment_reference, "T123")
        self.assertEqual(result.provider_amount, 199)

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

    def test_boolean_success_field_is_paid(self) -> None:
        result = parse_status_response({"success": True})
        self.assertEqual(result.outcome, "paid")

    def test_boolean_success_false_is_pending_not_failed(self) -> None:
        # A False "success" flag alone is not a recognized failure signal --
        # this must never resolve to "failed" without an explicit failure status.
        result = parse_status_response({"success": False})
        self.assertEqual(result.outcome, "pending")

    def test_unparseable_amount_is_ignored_not_raised(self) -> None:
        result = parse_status_response({"status": "success", "amount": "not-a-number"})
        self.assertEqual(result.outcome, "paid")
        self.assertIsNone(result.provider_amount)


if __name__ == "__main__":
    unittest.main()
