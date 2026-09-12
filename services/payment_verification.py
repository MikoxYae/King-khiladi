"""Shared VC Gateway payment-evidence evaluation.

VC Gateway's status request is authenticated with the configured API key and
scoped to one exact ``order_id`` + ``amount``. A SUCCESS response may omit
those values in its response body; ``PaymentApiClient`` binds missing echoes
back to the exact values used in the authenticated request. If the provider
does return order/amount, mismatches are preserved and rejected here.

A transaction/UTR reference is useful when present but VC Gateway does not
guarantee it in every SUCCESS response, so it is optional. Callers still run
the duplicate-reference check whenever a reference exists.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from services.payment_api import PaymentStatusResult

log = logging.getLogger("miko")


def _mask_order_id(value: object) -> str:
    text = str(value or "")
    return "***" + text[-6:] if len(text) > 6 else "***"

_INSUFFICIENT_EVIDENCE_CODES = frozenset({"missing_order_id", "missing_amount"})
_MISMATCH_CODES = frozenset({"order_mismatch", "amount_mismatch"})


@dataclass(frozen=True)
class EvidenceVerdict:
    ok: bool
    code: str


def evaluate_payment_evidence(order: dict[str, Any], result: PaymentStatusResult) -> EvidenceVerdict:
    if not result.provider_order_id:
        return EvidenceVerdict(ok=False, code="missing_order_id")
    if result.provider_order_id != order["order_id"]:
        log.error("VC Gateway order ID mismatch for %s.", _mask_order_id(order["order_id"]))
        return EvidenceVerdict(ok=False, code="order_mismatch")

    if result.provider_amount is None:
        return EvidenceVerdict(ok=False, code="missing_amount")
    expected = Decimal(str(order["amount"])).normalize()
    if result.provider_amount.normalize() != expected:
        log.error("VC Gateway amount mismatch for %s.", _mask_order_id(order["order_id"]))
        return EvidenceVerdict(ok=False, code="amount_mismatch")

    return EvidenceVerdict(ok=True, code="ok")


def is_insufficient_evidence(code: str) -> bool:
    return code in _INSUFFICIENT_EVIDENCE_CODES


def is_mismatch(code: str) -> bool:
    return code in _MISMATCH_CODES
