"""Tests for services/payment_verification.py.

Milestone 2A focus: a provider response that only carries a recognized
"paid" status string, with no order ID, amount, or payment reference, must
NEVER be treated as sufficient evidence of payment.
"""

import unittest
from decimal import Decimal

from services.payment_api import PaymentStatusResult
from services.payment_verification import (
    evaluate_payment_evidence,
    is_insufficient_evidence,
    is_mismatch,
)


def _order(*, order_id="ORD-1", amount=199):
    return {"_id": "oid", "order_id": order_id, "amount": amount}


class StatusOnlyResponseTests(unittest.TestCase):
    """The core Milestone 2A gap: bare status=success must not be enough."""

    def test_bare_status_only_response_is_insufficient(self) -> None:
        """A response with outcome=paid but no order ID, amount, or reference
        at all must never be treated as sufficient evidence."""
        order = _order()
        result = PaymentStatusResult(outcome="paid", raw_status_text="success")

        verdict = evaluate_payment_evidence(order, result)

        self.assertFalse(verdict.ok)
        self.assertTrue(is_insufficient_evidence(verdict.code))

    def test_success_true_alone_has_no_evidence_fields(self) -> None:
        """Even if the parser already rejects bare success=True upstream, the
        evidence layer independently refuses to activate on missing fields."""
        order = _order()
        result = PaymentStatusResult(outcome="paid", raw_status_text="success")

        verdict = evaluate_payment_evidence(order, result)

        self.assertEqual(verdict.code, "missing_order_id")


class MissingFieldTests(unittest.TestCase):
    def test_missing_order_id_is_insufficient_not_a_pass(self) -> None:
        order = _order()
        result = PaymentStatusResult(
            outcome="paid",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )

        verdict = evaluate_payment_evidence(order, result)

        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.code, "missing_order_id")

    def test_missing_amount_is_insufficient_not_a_pass(self) -> None:
        order = _order()
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-1",
            payment_reference="TXN-1",
        )

        verdict = evaluate_payment_evidence(order, result)

        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.code, "missing_amount")

    def test_missing_reference_is_insufficient_not_a_pass(self) -> None:
        order = _order()
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-1",
            provider_amount=Decimal("199"),
        )

        verdict = evaluate_payment_evidence(order, result)

        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.code, "missing_reference")
        self.assertTrue(is_insufficient_evidence(verdict.code))
        self.assertFalse(is_mismatch(verdict.code))


class MismatchTests(unittest.TestCase):
    def test_order_id_mismatch_is_rejected(self) -> None:
        order = _order(order_id="ORD-1")
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-DIFFERENT",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )

        verdict = evaluate_payment_evidence(order, result)

        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.code, "order_mismatch")
        self.assertTrue(is_mismatch(verdict.code))
        self.assertFalse(is_insufficient_evidence(verdict.code))

    def test_amount_mismatch_is_rejected(self) -> None:
        order = _order(amount=199)
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-1",
            provider_amount=Decimal("50"),
            payment_reference="TXN-1",
        )

        verdict = evaluate_payment_evidence(order, result)

        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.code, "amount_mismatch")

    def test_amount_decimal_normalization_is_not_a_mismatch(self) -> None:
        order = _order(amount=30)
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-1",
            provider_amount=Decimal("30.00"),
            payment_reference="TXN-1",
        )

        verdict = evaluate_payment_evidence(order, result)

        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.code, "ok")


class FullEvidenceTests(unittest.TestCase):
    def test_all_fields_present_and_matching_is_ok(self) -> None:
        order = _order(order_id="ORD-1", amount=199)
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-1",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )

        verdict = evaluate_payment_evidence(order, result)

        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.code, "ok")
        self.assertFalse(is_insufficient_evidence(verdict.code))
        self.assertFalse(is_mismatch(verdict.code))

    def test_non_paid_outcome_is_not_evaluated_as_evidence_pass(self) -> None:
        """Sanity check: callers must only invoke this after outcome == "paid",
        but even so, a "pending" result carrying no evidence still comes back
        as a clean rejection rather than silently passing."""
        order = _order()
        result = PaymentStatusResult(outcome="pending")

        verdict = evaluate_payment_evidence(order, result)

        self.assertFalse(verdict.ok)


class LogMaskingTests(unittest.TestCase):
    """Fix 6: evaluate_payment_evidence must never log a full order ID."""

    def test_missing_order_id_log_does_not_contain_full_order_id(self) -> None:
        order = _order(order_id="PR-199-42-1737000000-a1b2")
        result = PaymentStatusResult(outcome="paid", raw_status_text="success")

        with self.assertLogs("miko", level="WARNING") as captured:
            evaluate_payment_evidence(order, result)

        joined = "\n".join(captured.output)
        self.assertNotIn("PR-199-42-1737000000-a1b2", joined)

    def test_order_mismatch_log_does_not_contain_full_order_id(self) -> None:
        order = _order(order_id="PR-199-42-1737000000-a1b2")
        result = PaymentStatusResult(
            outcome="paid",
            provider_order_id="ORD-DIFFERENT",
            provider_amount=Decimal("199"),
            payment_reference="TXN-1",
        )

        with self.assertLogs("miko", level="ERROR") as captured:
            evaluate_payment_evidence(order, result)

        joined = "\n".join(captured.output)
        self.assertNotIn("PR-199-42-1737000000-a1b2", joined)
        self.assertNotIn("ORD-DIFFERENT", joined)


if __name__ == "__main__":
    unittest.main()
