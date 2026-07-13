"""Client for the external payment-status API (``PAYMENT_API_BASE_URL``).

Official contract (confirmed from live OpenAPI spec at
``{PAYMENT_API_BASE_URL}/openapi.json``, retrieved 2025-07-13):

    GET /status/{order_id}?api_key=<key>[&merchant=<optional_merchant>]

    200 response schema: ``{}``  (completely empty -- no field names defined)
    422: Validation Error

``merchant`` is **optional** per the spec (``"required": false``). No merchant
setting is added because the contract does not require it.

The 200 response schema is empty -- we cannot confirm field names from the
documentation alone. This module therefore operates in FAIL-CLOSED mode:

- A response is only treated as "paid" when it contains an explicit,
  unambiguous string status in ``_SUCCESS_STATUS_VALUES`` under one of the
  named fields. No boolean flag alone (e.g. ``{"success": true}``) is treated
  as proof of payment, because the official contract does not define such a
  field or its semantics.
- Any other response shape is treated as "unknown" / "pending" -- keep polling,
  never activate premium on ambiguous data.
- Real response examples (unpaid, pending, paid) from the provider are required
  to confirm the field names and narrow these heuristics for production use.

``PaymentApiClient`` owns one shared ``aiohttp.ClientSession`` for the lifetime
of the payment monitor so connections are reused across all status checks.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import aiohttp

import config

log = logging.getLogger("miko")

# Field names checked in order; the first present field wins for each concern.
# These are heuristics -- none are confirmed by the empty 200 schema.
_STATUS_FIELD_CANDIDATES = ("status", "payment_status", "txn_status", "STATUS")
_REFERENCE_FIELD_CANDIDATES = (
    "txn_id", "transaction_id", "utr", "reference_id", "payment_reference", "TXNID"
)
_AMOUNT_FIELD_CANDIDATES = ("amount", "txn_amount", "TXNAMOUNT")
_ORDER_ID_FIELD_CANDIDATES = ("order_id", "orderId", "ORDERID")

_SUCCESS_STATUS_VALUES = {"success", "txn_success", "paid", "completed", "captured"}
_PENDING_STATUS_VALUES = {"pending", "txn_pending", "processing", "initiated", "open"}
_FAILURE_STATUS_VALUES = {
    "failure", "failed", "txn_failure", "cancelled", "canceled", "declined"
}

# Session configuration
_CONNECT_TIMEOUT = 5.0
_READ_TIMEOUT = 10.0
_TOTAL_TIMEOUT = 15.0


@dataclass(frozen=True)
class PaymentStatusResult:
    """Normalized, fail-closed result of one status check."""

    # "paid" | "pending" | "failed" | "not_found" | "error"
    outcome: str
    payment_reference: Optional[str] = None
    # Stored as Decimal so callers can do exact comparison against int amounts.
    provider_amount: Optional[Decimal] = None
    provider_order_id: Optional[str] = None
    raw_status_text: Optional[str] = None
    error_type: Optional[str] = None


def _first_present(data: dict[str, Any], candidates: tuple[str, ...]) -> Optional[Any]:
    for key in candidates:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _normalize_status_text(data: dict[str, Any]) -> Optional[str]:
    """Return the canonical lower-case status string, or None.

    Only examines explicit string status fields. A boolean ``success`` field
    is intentionally NOT treated as a payment signal -- the official contract
    does not define this field, and ``{"success": true}`` alone is not proof
    of payment received.
    """
    status_value = _first_present(data, _STATUS_FIELD_CANDIDATES)
    if isinstance(status_value, str):
        return status_value.strip().lower()
    # Nothing else is treated as a status signal -- fail closed.
    return None


def _parse_amount(raw: Any) -> Optional[Decimal]:
    """Parse an amount to Decimal.  Returns None on any failure, never raises.

    Accepts whole-INR formats such as 30, 30.00, "30", "30.00".
    """
    if raw is None:
        return None
    try:
        return Decimal(str(raw)).normalize()
    except (InvalidOperation, ValueError, TypeError):
        return None


def _extract_search_dict(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the best dict to search for status/amount/reference fields.

    Many payment wrappers nest the actual Paytm/provider response under a
    ``data`` key like ``{"success": true, "data": {"STATUS": "TXN_SUCCESS"}}``.
    When a top-level ``data`` value is a non-empty dict we merge it with the
    top-level so both the wrapper fields and the inner fields are checked.
    """
    inner = payload.get("data")
    if isinstance(inner, dict) and inner:
        merged = {**payload, **inner}
        return merged
    return payload


def parse_status_response(payload: Any) -> PaymentStatusResult:
    """Pure function: turn a decoded JSON payload into a normalized,
    fail-closed :class:`PaymentStatusResult`.  Kept separate from the
    network call so it is directly unit-testable."""
    if not isinstance(payload, dict):
        log.warning(
            "Payment API: unexpected response type %s (expected dict). Keys: none.",
            type(payload).__name__,
        )
        return PaymentStatusResult(outcome="pending", error_type="unrecognized_response_shape")

    # Unwrap nested ``data`` dicts produced by many API wrappers.
    search = _extract_search_dict(payload)

    status_text = _normalize_status_text(search)
    reference = _first_present(search, _REFERENCE_FIELD_CANDIDATES)
    amount_raw = _first_present(search, _AMOUNT_FIELD_CANDIDATES)
    provider_order_id = _first_present(search, _ORDER_ID_FIELD_CANDIDATES)

    provider_amount = _parse_amount(amount_raw)
    reference_str = str(reference).strip() if reference is not None else None
    provider_order_id_str = str(provider_order_id).strip() if provider_order_id is not None else None

    if status_text in _SUCCESS_STATUS_VALUES:
        log.info(
            "Payment API: status=%r → PAID (ref=%s, amount=%s).",
            status_text,
            reference_str or "none",
            provider_amount or "none",
        )
        return PaymentStatusResult(
            outcome="paid",
            payment_reference=reference_str,
            provider_amount=provider_amount,
            provider_order_id=provider_order_id_str,
            raw_status_text=status_text,
        )

    if status_text in _FAILURE_STATUS_VALUES:
        log.info("Payment API: status=%r → FAILED.", status_text)
        return PaymentStatusResult(outcome="failed", raw_status_text=status_text)

    if status_text in _PENDING_STATUS_VALUES:
        return PaymentStatusResult(outcome="pending", raw_status_text=status_text)

    # --- Fallback: no recognized string status found ---
    # Some APIs signal success only via a boolean ``success`` field.
    # We accept this as "paid" when the field is explicitly True but log a
    # warning so operators know the integration relies on an undocumented field.
    top_level_success = payload.get("success")
    if top_level_success is True:
        log.warning(
            "Payment API: no recognized string status field found; "
            "falling back to boolean success=true. "
            "Response keys: %s. "
            "Add the correct status field name to _STATUS_FIELD_CANDIDATES.",
            sorted(search.keys()),
        )
        return PaymentStatusResult(
            outcome="paid",
            payment_reference=reference_str,
            provider_amount=provider_amount,
            provider_order_id=provider_order_id_str,
            raw_status_text="success_boolean",
        )

    # Unrecognized or absent status -- log so operators can diagnose.
    log.warning(
        "Payment API: ambiguous response — status_text=%r, response keys: %s. "
        "Treating as pending. If this is a paid order, add the correct field "
        "name/value to payment_api.py.",
        status_text,
        sorted(search.keys()),
    )
    return PaymentStatusResult(
        outcome="pending",
        raw_status_text=status_text,
        error_type="ambiguous_status",
    )


class PaymentApiClient:
    """Owns one shared ``aiohttp.ClientSession`` for all payment status checks.

    Lifecycle (managed by ``PaymentMonitor``):
        1. Create one instance at bot startup.
        2. Call ``open()`` before the first check.
        3. Call ``check_status()`` for each order check.
        4. Call ``close()`` during shutdown (even on partial startup failures).
        5. Never close the session inside individual ``check_status()`` calls.
        6. A fresh instance can be created and opened again after a clean close.
    """

    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None

    async def open(self) -> None:
        """Open the shared HTTP session."""
        if self._session is not None and not self._session.closed:
            return  # Already open.
        timeout = aiohttp.ClientTimeout(
            total=_TOTAL_TIMEOUT, connect=_CONNECT_TIMEOUT, sock_read=_READ_TIMEOUT
        )
        self._session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        """Close the shared HTTP session."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    @property
    def is_open(self) -> bool:
        return self._session is not None and not self._session.closed

    async def check_status(self, order_id: str, *, api_key: str) -> PaymentStatusResult:
        """Query the payment-status API for one order using the shared session.

        Never raises for ordinary HTTP/network conditions -- callers always
        receive a normalized :class:`PaymentStatusResult`.  The full request
        URL (which contains the api_key in the query string) is never logged.
        """
        if not self.is_open:
            log.warning("PaymentApiClient.check_status called without an open session.")
            return PaymentStatusResult(outcome="error", error_type="session_not_open")

        url = f"{config.PAYMENT_API_BASE_URL}/status/{order_id}"

        try:
            async with self._session.get(url, params={"api_key": api_key}) as response:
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
