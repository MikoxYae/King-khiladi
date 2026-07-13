"""Shared, fail-closed payment-evidence evaluation.

Single source of truth for deciding whether a provider response that already
claims ``outcome == "paid"`` (see ``services.payment_api.parse_status_response``)
carries *enough* evidence to actually activate premium access. Both the
background payment monitor (``services/payment_monitor.py``) and the manual
"Check Payment" callback (``plugins/buy.py``) call ``evaluate_payment_evidence``
identically -- neither may re-implement or drift from this logic.

Why this exists
----------------
A recognized status string alone (e.g. ``"success"``) is NOT sufficient proof
that a specific order was paid. Before Milestone 2A, the order-ID, amount, and
payment-reference checks in both call sites only ran *when the corresponding
field was present* in the provider response -- a response with a bare
``{"status": "success"}`` and nothing else sailed through every check and
activated premium immediately. That is a critical fraud/error vector: any
response (or replay) carrying only a recognized status string, with no order
ID, no amount, and no reference to cross-check, was previously accepted.

This module fixes that gap by making all three fields REQUIRED (not merely
validated-when-present):

  1. Provider order ID must be present AND match the local order's ``order_id``.
  2. Provider amount must be present, parse to a valid ``Decimal``, and match
     the local order's amount exactly (after normalization).
  3. Payment reference must be present and non-empty. (Its *uniqueness* -- has
     this exact reference already been used by a different order? -- requires
     a database lookup and is intentionally left to the caller via
     ``database.orders.is_payment_reference_used``, so this function stays a
     pure, dependency-free function that is trivial to unit test.)

Any missing or mismatched field fails closed: it is never treated as "skip
this check", only ever as "insufficient evidence" or an explicit mismatch.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from services.payment_api import PaymentStatusResult
from utils import mask_order_id

log = logging.getLogger("miko")

# Verdict codes returned by evaluate_payment_evidence():
#   "ok"                -- order ID, amount, and reference are all present and match.
#   "missing_order_id"  -- provider response carried no order ID at all.
#   "order_mismatch"    -- provider order ID present but does not match.
#   "missing_amount"    -- provider response carried no amount at all.
#   "amount_mismatch"   -- provider amount present but does not match.
#   "missing_reference" -- provider response carried no payment reference at all.
#
# "missing_order_id", "missing_amount", and "missing_reference" are distinct
# from "order_mismatch"/"amount_mismatch": a *mismatch* means the provider
# actively contradicted the local order (an explicit fraud/error signal); a
# *missing* field means the provider gave no evidence at all for that field
# (an insufficient-evidence signal). Callers may choose different downstream
# handling for the two categories, but neither may ever result in activation.
_INSUFFICIENT_EVIDENCE_CODES = frozenset(
    {"missing_order_id", "missing_amount", "missing_reference"}
)
_MISMATCH_CODES = frozenset({"order_mismatch", "amount_mismatch"})


@dataclass(frozen=True)
class EvidenceVerdict:
    """Result of evaluating a "paid" provider response against a local order."""

    ok: bool
    code: str


def evaluate_payment_evidence(
    order: dict[str, Any], result: PaymentStatusResult
) -> EvidenceVerdict:
    """Check whether ``result`` (already ``outcome == "paid"``) carries the
    required order-ID, amount, and payment-reference evidence to match
    ``order``.  Pure function -- no I/O, never raises, safe to call from both
    the background monitor and the manual check callback.

    Callers MUST NOT claim an order as paid, nor treat ``ok=False`` as
    "skip and proceed anyway" -- every non-"ok" verdict means the order must
    NOT be activated by this response.
    """
    if not result.provider_order_id:
        log.warning(
            "Payment evidence: order %s -- provider response has no order ID; "
            "a bare status alone is not sufficient evidence of payment.",
            mask_order_id(order.get("order_id")),
        )
        return EvidenceVerdict(ok=False, code="missing_order_id")

    if result.provider_order_id != order["order_id"]:
        log.error(
            "Payment evidence: provider order ID does not match local order ID for order %s.",
            mask_order_id(order["order_id"]),
        )
        return EvidenceVerdict(ok=False, code="order_mismatch")

    if result.provider_amount is None:
        log.warning(
            "Payment evidence: order %s -- provider response has no amount; "
            "a bare status alone is not sufficient evidence of payment.",
            mask_order_id(order.get("order_id")),
        )
        return EvidenceVerdict(ok=False, code="missing_amount")

    expected_amount = Decimal(str(order["amount"])).normalize()
    if result.provider_amount.normalize() != expected_amount:
        log.error(
            "Payment evidence: provider amount %s does not match order amount %s for %s.",
            result.provider_amount,
            order["amount"],
            mask_order_id(order.get("order_id")),
        )
        return EvidenceVerdict(ok=False, code="amount_mismatch")

    if not result.payment_reference:
        log.warning(
            "Payment evidence: order %s -- provider response has no payment "
            "reference; a bare status alone is not sufficient evidence of payment.",
            mask_order_id(order.get("order_id")),
        )
        return EvidenceVerdict(ok=False, code="missing_reference")

    return EvidenceVerdict(ok=True, code="ok")


def is_insufficient_evidence(code: str) -> bool:
    """True for verdict codes meaning "no evidence at all for this field"
    (as opposed to an explicit mismatch)."""
    return code in _INSUFFICIENT_EVIDENCE_CODES


def is_mismatch(code: str) -> bool:
    """True for verdict codes meaning the provider actively contradicted the
    local order (as opposed to simply omitting the field)."""
    return code in _MISMATCH_CODES
