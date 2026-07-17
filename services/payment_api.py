"""Client for the external payment-status API (``PAYMENT_API_BASE_URL``).

Sellgram Payment API — contract inspection (2025-07-13)
=======================================================
Source: https://ptapi.sellgram.in/openapi.json

Endpoint
--------
    GET /status/{order_id}

Query parameters
----------------
    api_key   (string, required)
    merchant  (string, optional — "required": false)

HTTP responses
--------------
    200  Successful Response — schema: ``{}``  (EMPTY — no fields defined)
    422  Validation Error

Currency
--------
    UPI / INR-only integration. No currency field is declared in the schema.
    The parser enforces INR when a currency field is present in the payload.

Paid / pending / failed values
-------------------------------
    UNDOCUMENTED — the 200 schema is completely empty (``{}``).
    No status field names, no value enumerations, no amount or reference
    field names are defined. Heuristic candidates are used instead.

    Real redacted response samples (paid, pending, failed) from the provider
    are required before the field-name and value heuristics can be confirmed
    for production use. Until samples are received, automatic activation
    operates FAIL-CLOSED:

    - Only an explicit, known string in ``config.CONFIRMED_PAID_STATUS_VALUES``
      triggers "paid". That set is centralized in ``config.py`` and clearly
      marked there as an *operator-confirmed* trust decision, not an
      officially documented contract -- see the comment above
      ``CONFIRMED_PAID_STATUS_VALUES`` in config.py. If the operator clears
      that setting, no response is ever treated as paid (fail closed).
      Boolean ``{"success": true}`` alone is NOT treated as proof of
      payment — the official contract does not define this field and a generic
      success flag is insufficient evidence of a completed transaction.
    - Any other shape → "pending" (keep polling; never activate on ambiguity).

Merchant
--------
    Optional per spec. Passed as the ``merchant`` query parameter when the
    operator has configured ``payment_merchant`` in Settings.

``PaymentApiClient`` owns one shared ``aiohttp.ClientSession`` for the lifetime
of the payment monitor so connections are reused across all status checks.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import aiohttp

import config
from utils import mask_secret

log = logging.getLogger("miko")

# Field names checked in order; the first present field wins for each concern.
# These are heuristics -- none are confirmed by the empty 200 schema.
_STATUS_FIELD_CANDIDATES = ("status", "payment_status", "txn_status", "STATUS")
_REFERENCE_FIELD_CANDIDATES = (
    "txn_id", "transaction_id", "utr", "reference_id", "payment_reference", "TXNID"
)
_AMOUNT_FIELD_CANDIDATES = ("amount", "txn_amount", "TXNAMOUNT")
_ORDER_ID_FIELD_CANDIDATES = ("order_id", "orderId", "ORDERID")
_CURRENCY_FIELD_CANDIDATES = ("currency", "txn_currency", "TXNCURRENCY")

# Only INR is a valid currency for this integration.
_EXPECTED_CURRENCY = "INR"

# NOTE: the "paid" status value mapping used to live here as a hardcoded
# module constant (_SUCCESS_STATUS_VALUES). It has been moved to
# ``config.CONFIRMED_PAID_STATUS_VALUES`` so the trust decision is
# centralized, clearly labeled as operator-confirmed (not officially
# documented by the provider), and can be narrowed or cleared entirely
# (fail closed) without editing this file. See the comment above
# ``CONFIRMED_PAID_STATUS_VALUES`` in config.py for the full rationale.
#
# "completed" and "captured" are intentionally NOT in the known-candidate
# allow-list in config.py — they are not confirmed by the provider OpenAPI
# spec (200 schema is completely empty: {}).  Only add a value there once a
# real redacted paid-response sample confirms the exact field name and value
# used by Sellgram.  Unconfirmed guesses are never a safe signal for
# activating premium access.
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
    """Parse an amount value to a finite, non-negative Decimal.

    Returns ``None`` on any failure; never raises.

    Accepted: whole-INR formats such as 30, 30.00, "30", "30.00", "30.50".
    Rejected (returns None): dicts, lists, negative numbers, NaN, Infinity,
    empty strings, and any non-numeric string.

    Callers must distinguish ``amount_raw is None`` (field absent — skip check)
    from ``amount_raw is not None and _parse_amount(amount_raw) is None``
    (field present but invalid — fail closed).
    """
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return None
    try:
        d = Decimal(str(raw)).normalize()
        if not d.is_finite():
            return None
        if d < Decimal(0):
            return None
        return d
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

    # Currency cross-check: if the provider returns a currency field it must be INR.
    currency_raw = _first_present(search, _CURRENCY_FIELD_CANDIDATES)
    if currency_raw is not None:
        currency_str = str(currency_raw).strip().upper()
        if currency_str != _EXPECTED_CURRENCY:
            log.error(
                "Payment API: currency mismatch — expected %r, got %r. Failing closed.",
                _EXPECTED_CURRENCY,
                currency_str,
            )
            return PaymentStatusResult(outcome="pending", error_type="currency_mismatch")

    if status_text in config.CONFIRMED_PAID_STATUS_VALUES:
        # Fail closed when an amount field is present but could not be parsed.
        # Silently treating it as None and skipping the amount comparison would
        # allow a fraudulent paid response with a garbage amount field to
        # activate premium.  Better to stay pending and let the operator
        # investigate than to activate on incomplete evidence.
        if amount_raw is not None and provider_amount is None:
            log.warning(
                "Payment API: paid status but amount field is present and "
                "unparseable (type=%s) — failing closed to prevent "
                "fraudulent activation. Provide a redacted paid response "
                "sample to confirm the correct amount field format.",
                type(amount_raw).__name__,
            )
            return PaymentStatusResult(outcome="pending", error_type="invalid_amount")

        log.info(
            "Payment API: status=%r → PAID (ref=%s, amount=%s).",
            status_text,
            mask_secret(reference_str) if reference_str else "none",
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
    # A boolean ``success`` field alone is NOT treated as proof of payment.
    # The official contract does not define this field, and generic success
    # flags are insufficient evidence. Fail closed and log so operators can
    # diagnose the response shape and add the correct field to the candidates.
    top_level_success = payload.get("success")
    if top_level_success is True:
        log.warning(
            "Payment API: no recognized string status field found; "
            "boolean success=true present but NOT treated as paid (fail-closed). "
            "Response keys: %s. "
            "Provide a redacted paid response sample so the correct status field "
            "name can be added to _STATUS_FIELD_CANDIDATES.",
            sorted(search.keys()),
        )
        return PaymentStatusResult(
            outcome="pending",
            raw_status_text=None,
            error_type="success_bool_only_unconfirmed",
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

    async def check_status(
        self,
        order_id: str,
        *,
        api_key: str,
        merchant: Optional[str] = None,
    ) -> PaymentStatusResult:
        """Query the payment-status API for one order using the shared session.

        Never raises for ordinary HTTP/network conditions -- callers always
        receive a normalized :class:`PaymentStatusResult`.  The full request
        URL (which contains the api_key in the query string) is never logged.

        Parameters
        ----------
        order_id:
            The local order ID to check.
        api_key:
            Payment provider API key. Never logged.
        merchant:
            Optional merchant identifier. When configured in Settings, sent as
            the ``merchant`` query parameter. Never logged.
        """
        if not self.is_open:
            log.warning("PaymentApiClient.check_status called without an open session.")
            return PaymentStatusResult(outcome="error", error_type="session_not_open")

        url = f"{config.PAYMENT_API_BASE_URL}/status/{order_id}"
        params: dict[str, str] = {"api_key": api_key}
        if merchant:
            params["merchant"] = merchant

        try:
            # Sellgram originally exposed this as GET. Their support later
            # requested a request-method update without publishing a complete
            # contract. Use GET first (documented route), then automatically
            # retry with POST on method/validation responses. POST includes the
            # same values in both query params and a form body for compatibility
            # with either gateway style. Status checks are read-only, so this
            # fallback cannot create or charge an order.
            response = await self._session.get(url, params=params)
            if response.status in {400, 405, 415, 422}:
                response.release()
                response = await self._session.post(url, params=params, data=params)

            async with response:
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
