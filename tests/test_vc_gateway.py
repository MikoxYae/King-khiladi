from decimal import Decimal
import re

from services.payment_api import parse_status_response
from services.payment_verification import evaluate_payment_evidence
from services.qr_service import build_upi_url, generate_order_id


def test_success_status_binds_request_context_when_gateway_returns_only_status():
    result = parse_status_response(
        {"status": "SUCCESS"},
        expected_order_id="ORD260912ABC123",
        expected_amount=100,
    )
    assert result.outcome == "paid"
    assert result.provider_order_id == "ORD260912ABC123"
    assert result.provider_amount == Decimal("100")


def test_explicit_gateway_mismatch_is_not_overwritten():
    result = parse_status_response(
        {"status": "SUCCESS", "order_id": "OTHER", "amount": "99"},
        expected_order_id="ORD260912ABC123",
        expected_amount=100,
    )
    verdict = evaluate_payment_evidence(
        {"order_id": "ORD260912ABC123", "amount": 100}, result
    )
    assert result.outcome == "paid"
    assert verdict.ok is False
    assert verdict.code == "order_mismatch"


def test_amount_mismatch_is_rejected():
    result = parse_status_response(
        {"status": "SUCCESS", "order_id": "ORD260912ABC123", "amount": "99"},
        expected_order_id="ORD260912ABC123",
        expected_amount=100,
    )
    verdict = evaluate_payment_evidence(
        {"order_id": "ORD260912ABC123", "amount": 100}, result
    )
    assert verdict.code == "amount_mismatch"


def test_reference_is_optional_but_preserved_when_present():
    result = parse_status_response(
        {"status": "SUCCESS", "utr": "1234567890"},
        expected_order_id="ORD260912ABC123",
        expected_amount=100,
    )
    verdict = evaluate_payment_evidence(
        {"order_id": "ORD260912ABC123", "amount": 100}, result
    )
    assert verdict.ok is True
    assert result.payment_reference == "1234567890"


def test_pending_failed_and_not_found_statuses():
    assert parse_status_response({"status": "PENDING"}).outcome == "pending"
    assert parse_status_response({"status": "FAILED"}).outcome == "failed"
    assert parse_status_response({"status": "NOT_FOUND"}).outcome == "not_found"
    assert parse_status_response({"status": "INVALID"}).outcome == "not_found"


def test_invalid_paid_amount_fails_closed():
    result = parse_status_response(
        {"status": "SUCCESS", "amount": "abc"},
        expected_order_id="ORD260912ABC123",
        expected_amount=100,
    )
    assert result.outcome == "pending"
    assert result.error_type == "invalid_amount"


def test_order_id_format_is_prefix_date_random6():
    order_id = generate_order_id("ORD")
    assert re.fullmatch(r"ORD\d{6}[A-Z0-9]{6}", order_id)
    assert "123456" not in order_id


def test_upi_uri_contains_order_reference_and_amount():
    uri = build_upi_url(
        upi_id="demo@upi", payee_name="Payee", amount=100, order_id="ORD260912ABC123"
    )
    assert uri.startswith("upi://pay?")
    assert "pa=demo%40upi" in uri
    assert "am=100" in uri
    assert "tn=ORD260912ABC123" in uri
    assert "tr=ORD260912ABC123" in uri
