"""VC Gateway Pro payment-status client.

Endpoint used by the gateway documentation:
    GET https://vcgatewaypro.com/payment_api.php
        ?api_key=...&order_id=...&amount=...

The gateway reports statuses such as SUCCESS, PENDING, FAILED, INVALID and
NOT_FOUND. Some older copies of the provider examples contain the typo
``orer_id``; the client retries that spelling only when the normal
``order_id`` request is explicitly rejected/not found.

UPI QR generation stays local in ``services.qr_service``. The API key and UPI
ID are stored in MongoDB and configured from the bot's Settings panel.
"""

import json
import logging
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import aiohttp

import config

log = logging.getLogger("miko")

_STATUS_FIELDS = ("status", "payment_status", "txnStatus", "txn_status", "STATUS")
_REFERENCE_FIELDS = ("txn_id", "txnId", "transaction_id", "transactionId", "utr", "rrn", "payment_id", "reference_id", "TXNID")
_AMOUNT_FIELDS = ("amount", "txn_amount", "TXNAMOUNT")
_ORDER_FIELDS = ("order_id", "orderId", "orer_id", "ORDERID")
_CURRENCY_FIELDS = ("currency", "txn_currency", "TXNCURRENCY")

_SUCCESS = {"TXNSUCCESS", "SUCCESS", "PAID", "COMPLETED", "PAYMENTSUCCESS"}
_PENDING = {"PENDING", "TXNPENDING", "PROCESSING", "INITIATED", "OPEN", "INPROGRESS"}
_FAILURE = {"FAILED", "FAILURE", "TXNFAILURE", "PAYMENTFAILED", "CANCELLED", "CANCELED", "DECLINED"}
_NOT_FOUND = {"NOTFOUND", "ORDERNOTFOUND"}
_INVALID = {"INVALID", "INVALIDREQUEST", "MISSINGORDERID"}
_FALLBACK_ORDER_KEY_STATUSES = _NOT_FOUND | _INVALID

_CONNECT_TIMEOUT = 5.0
_READ_TIMEOUT = 10.0
_TOTAL_TIMEOUT = 15.0


@dataclass(frozen=True)
class PaymentStatusResult:
    outcome: str  # paid | pending | failed | not_found | error
    payment_reference: Optional[str] = None
    provider_amount: Optional[Decimal] = None
    provider_order_id: Optional[str] = None
    raw_status_text: Optional[str] = None
    error_type: Optional[str] = None


def _merged(payload: dict[str, Any]) -> dict[str, Any]:
    inner = payload.get("data")
    return {**payload, **inner} if isinstance(inner, dict) else payload


def _first(data: dict[str, Any], keys: tuple[str, ...]) -> Optional[Any]:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return None


def _status_text(data: dict[str, Any]) -> str:
    raw = _first(data, _STATUS_FIELDS)
    return str(raw).strip() if raw not in (None, "") else ""


def _status_token(text: Optional[str]) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "", str(text or "")).upper()


def _parse_amount(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return None
    try:
        amount = Decimal(str(value)).normalize()
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return amount


def parse_status_response(
    payload: Any,
    *,
    expected_order_id: Optional[str] = None,
    expected_amount: Optional[int] = None,
) -> PaymentStatusResult:
    """Normalize a VC Gateway response.

    On a confirmed SUCCESS, VC Gateway may return only the status. Because the
    authenticated request itself is scoped to one exact ``order_id`` +
    ``amount``, missing response echoes are safely bound back to those request
    values. If the gateway *does* return order/amount fields, they are preserved
    and later cross-checked; a mismatch is never overwritten.
    """
    if isinstance(payload, str):
        payload = {"status": payload}
    if not isinstance(payload, dict):
        return PaymentStatusResult(outcome="pending", error_type="unrecognized_response_shape")

    data = _merged(payload)
    status_text = _status_text(data)
    token = _status_token(status_text)

    reference_raw = _first(data, _REFERENCE_FIELDS)
    order_raw = _first(data, _ORDER_FIELDS)
    amount_raw = _first(data, _AMOUNT_FIELDS)
    currency_raw = _first(data, _CURRENCY_FIELDS)

    reference = str(reference_raw).strip() if reference_raw not in (None, "") else None
    provider_order = str(order_raw).strip() if order_raw not in (None, "") else None
    provider_amount = _parse_amount(amount_raw)

    if currency_raw not in (None, "") and str(currency_raw).strip().upper() != "INR":
        return PaymentStatusResult(outcome="pending", raw_status_text=status_text or None, error_type="currency_mismatch")

    if token in _SUCCESS:
        if amount_raw is not None and provider_amount is None:
            return PaymentStatusResult(outcome="pending", raw_status_text=status_text or None, error_type="invalid_amount")
        if provider_order is None and expected_order_id:
            provider_order = str(expected_order_id)
        if amount_raw is None and expected_amount is not None:
            provider_amount = Decimal(str(int(expected_amount))).normalize()
        return PaymentStatusResult(
            outcome="paid",
            payment_reference=reference,
            provider_amount=provider_amount,
            provider_order_id=provider_order,
            raw_status_text=status_text or token,
        )

    if token in _FAILURE:
        return PaymentStatusResult(outcome="failed", raw_status_text=status_text or token)
    if token in _NOT_FOUND:
        return PaymentStatusResult(outcome="not_found", raw_status_text=status_text or token, error_type="not_found")
    if token in _INVALID:
        return PaymentStatusResult(outcome="not_found", raw_status_text=status_text or token, error_type="invalid_request")
    if token in _PENDING:
        return PaymentStatusResult(outcome="pending", raw_status_text=status_text or token)

    return PaymentStatusResult(outcome="pending", raw_status_text=status_text or None, error_type="ambiguous_status")


class PaymentApiClient:
    """One shared aiohttp session for all VC Gateway status checks."""

    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None

    async def open(self) -> None:
        if self._session is not None and not self._session.closed:
            return
        timeout = aiohttp.ClientTimeout(total=_TOTAL_TIMEOUT, connect=_CONNECT_TIMEOUT, sock_read=_READ_TIMEOUT)
        self._session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    @property
    def is_open(self) -> bool:
        return self._session is not None and not self._session.closed

    async def _request(
        self, *, order_key: str, order_id: str, amount: int, api_key: str
    ) -> PaymentStatusResult:
        assert self._session is not None
        params = {
            "api_key": str(api_key),
            order_key: str(order_id),
            "amount": str(int(amount)),
        }
        try:
            async with self._session.get(config.VC_GATEWAY_API_URL, params=params) as response:
                raw = await response.text()
                if response.status == 404:
                    return PaymentStatusResult(outcome="not_found", error_type="http_404")
                if response.status != 200:
                    log.warning("VC Gateway returned HTTP %s for order %s.", response.status, order_id[-6:])
                    return PaymentStatusResult(outcome="error", error_type=f"http_{response.status}")

                try:
                    payload: Any = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    payload = raw.strip()
                return parse_status_response(
                    payload, expected_order_id=order_id, expected_amount=amount
                )
        except (aiohttp.ClientError, TimeoutError) as error:
            log.warning("VC Gateway request failed for order %s (%s).", order_id[-6:], type(error).__name__)
            return PaymentStatusResult(outcome="error", error_type=type(error).__name__)

    async def check_status(
        self, order_id: str, *, amount: int, api_key: str
    ) -> PaymentStatusResult:
        if not self.is_open:
            return PaymentStatusResult(outcome="error", error_type="session_not_open")
        if not api_key:
            return PaymentStatusResult(outcome="error", error_type="api_key_missing")

        first = await self._request(
            order_key="order_id", order_id=order_id, amount=amount, api_key=api_key
        )
        if _status_token(first.raw_status_text) in _FALLBACK_ORDER_KEY_STATUSES:
            fallback = await self._request(
                order_key="orer_id", order_id=order_id, amount=amount, api_key=api_key
            )
            fallback_token = _status_token(fallback.raw_status_text)
            if fallback.outcome == "paid" or fallback_token not in _FALLBACK_ORDER_KEY_STATUSES:
                return fallback
        return first
