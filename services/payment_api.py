"""Client for the external payment-status API (``PAYMENT_API_BASE_URL``).

IMPORTANT -- documented API ambiguity (read before changing this file):

The live Swagger/OpenAPI document at ``{PAYMENT_API_BASE_URL}/openapi.json``
(titled "Paytm Status API") defines exactly one endpoint::

    GET /status/{order_id}?api_key=...&merchant=...

Its 200 response schema is published as a completely empty JSON Schema
object (``"schema": {}``) -- the API's own documentation does not specify
*any* response field names or types. There is no way to resolve this
ambiguity from the documentation alone.

Given that, this module is deliberately written to FAIL CLOSED:

- It never guesses that a payment succeeded. A response is only treated as
  "paid" when it contains an explicit, unambiguous affirmative signal (see
  ``_SUCCESS_STATUS_VALUES`` below) under one of a small set of
  commonly-used field names for this class of UPI/Paytm status wrapper API.
- Any other shape (missing fields, unrecognized status text, unexpected
  types) is treated as "unknown" and mapped to ``pending`` -- i.e. keep
  polling, never activate premium on ambiguous data.
- Before relying on this in production, trigger one real payment and
  inspect the logged raw response shape (temporarily, at DEBUG level, never
  logging the api_key) to confirm the field names below match reality, and
  narrow ``_SUCCESS_STATUS_VALUES`` / the field candidate lists accordingly.
"""

import logging
from dataclasses import dataclass
from typing import Any, Optional

import aiohttp

import config

log = logging.getLogger("miko")

# Field names this wrapper API is *plausibly* using, based on common
# Paytm/UPI status-check API conventions -- NOT confirmed by the published
# schema (see module docstring). Checked in order; the first present field
# wins for each concern.
_STATUS_FIELD_CANDIDATES = ("status", "payment_status", "txn_status", "STATUS")
_SUCCESS_FIELD_CANDIDATES = ("success", "is_success", "paid")
_REFERENCE_FIELD_CANDIDATES = ("txn_id", "transaction_id", "utr", "reference_id", "payment_reference", "TXNID")
_AMOUNT_FIELD_CANDIDATES = ("amount", "txn_amount", "TXNAMOUNT")
_ORDER_ID_FIELD_CANDIDATES = ("order_id", "orderId", "ORDERID")

_SUCCESS_STATUS_VALUES = {"success", "txn_success", "paid", "completed", "captured"}
_PENDING_STATUS_VALUES = {"pending", "txn_pending", "processing", "initiated", "open"}
_FAILURE_STATUS_VALUES = {"failure", "failed", "txn_failure", "cancelled", "canceled", "declined"}


@dataclass(frozen=True)
class PaymentStatusResult:
    """Normalized, fail-closed result of one status check."""

    # "paid" | "pending" | "failed" | "not_found" | "error"
    outcome: str
    payment_reference: Optional[str] = None
    provider_amount: Optional[int] = None
    provider_order_id: Optional[str] = None
    raw_status_text: Optional[str] = None
    error_type: Optional[str] = None


def _first_present(data: dict[str, Any], candidates: tuple[str, ...]) -> Optional[Any]:
    for key in candidates:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _normalize_status_text(data: dict[str, Any]) -> Optional[str]:
    status_value = _first_present(data, _STATUS_FIELD_CANDIDATES)
    if isinstance(status_value, str):
        return status_value.strip().lower()

    success_value = _first_present(data, _SUCCESS_FIELD_CANDIDATES)
    if isinstance(success_value, bool):
        return "success" if success_value else "pending"

    return None


def parse_status_response(payload: Any) -> PaymentStatusResult:
    """Pure function: turn a decoded JSON payload into a normalized,
    fail-closed :class:`PaymentStatusResult`. Kept separate from the
    network call so it is directly unit-testable."""
    if not isinstance(payload, dict):
        return PaymentStatusResult(outcome="pending", error_type="unrecognized_response_shape")

    status_text = _normalize_status_text(payload)
    reference = _first_present(payload, _REFERENCE_FIELD_CANDIDATES)
    amount = _first_present(payload, _AMOUNT_FIELD_CANDIDATES)
    provider_order_id = _first_present(payload, _ORDER_ID_FIELD_CANDIDATES)

    try:
        amount_int = int(amount) if amount is not None else None
    except (TypeError, ValueError):
        amount_int = None

    reference_str = str(reference) if reference is not None else None
    provider_order_id_str = str(provider_order_id) if provider_order_id is not None else None

    if status_text in _SUCCESS_STATUS_VALUES:
        return PaymentStatusResult(
            outcome="paid",
            payment_reference=reference_str,
            provider_amount=amount_int,
            provider_order_id=provider_order_id_str,
            raw_status_text=status_text,
        )

    if status_text in _FAILURE_STATUS_VALUES:
        return PaymentStatusResult(outcome="failed", raw_status_text=status_text)

    if status_text in _PENDING_STATUS_VALUES:
        return PaymentStatusResult(outcome="pending", raw_status_text=status_text)

    # Unrecognized or absent status text -- fail closed to "pending" rather
    # than guessing. Keep polling; never activate premium on ambiguous data.
    return PaymentStatusResult(outcome="pending", raw_status_text=status_text, error_type="ambiguous_status")


async def check_status(order_id: str, *, api_key: str, timeout_seconds: float = 15.0) -> PaymentStatusResult:
    """Query the payment status API for one order. Never raises for
    ordinary HTTP/network conditions -- callers get a normalized
    :class:`PaymentStatusResult` in every case, including transport errors."""
    url = f"{config.PAYMENT_API_BASE_URL}/status/{order_id}"
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, params={"api_key": api_key}) as response:
                if response.status == 404:
                    return PaymentStatusResult(outcome="not_found", error_type="http_404")

                if response.status != 200:
                    log.warning(
                        "Payment API returned HTTP %s for an order (order id length %s).",
                        response.status,
                        len(order_id),
                    )
                    return PaymentStatusResult(outcome="error", error_type=f"http_{response.status}")

                try:
                    payload = await response.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    log.warning("Payment API returned a non-JSON response body.")
                    return PaymentStatusResult(outcome="error", error_type="invalid_json")

    except aiohttp.ClientError as error:
        log.warning("Payment API request failed (%s).", type(error).__name__)
        return PaymentStatusResult(outcome="error", error_type=type(error).__name__)
    except TimeoutError:
        log.warning("Payment API request timed out.")
        return PaymentStatusResult(outcome="error", error_type="timeout")

    return parse_status_response(payload)
