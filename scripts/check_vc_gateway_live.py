#!/usr/bin/env python3
"""Safe live VC Gateway diagnostic for President2.

Uses the bot's existing MongoDB-backed payment settings. It never prints the
full API key. It compares a known local order with the provider using the exact
same PaymentApiClient used by the bot.

Usage:
    python3 scripts/check_vc_gateway_live.py ORDER_ID [AMOUNT]

Example:
    python3 scripts/check_vc_gateway_live.py PR-1-...-BEF0 1
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

# Allow this script to be run directly as: python3 scripts/check_vc_gateway_live.py ...
# Python normally puts only the scripts/ directory on sys.path in that case.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from database.db import connect_database, close_database, get_collection
from database.settings import get_settings
from services.payment_api import PaymentApiClient


def _mask_secret(value: Any) -> str:
    text = str(value or "")
    if not text:
        return "<missing>"
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}{'*' * max(4, len(text)-8)}{text[-4:]}"


def _mask_upi(value: Any) -> str:
    text = str(value or "")
    if "@" not in text:
        return "<missing>" if not text else "***"
    left, right = text.split("@", 1)
    shown = left[:2] if len(left) >= 2 else left[:1]
    return f"{shown}{'*' * max(3, len(left)-len(shown))}@{right}"


async def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python3 scripts/check_vc_gateway_live.py ORDER_ID [AMOUNT]")
        return 2

    order_id = sys.argv[1].strip()
    amount_arg = int(sys.argv[2]) if len(sys.argv) >= 3 else None

    await connect_database()
    client = PaymentApiClient()
    try:
        settings = await get_settings()
        api_key = str(settings.get("payment_api_key") or "").strip()
        upi_id = str(settings.get("upi_id") or "").strip()
        if not api_key:
            print("RESULT: FAIL - payment_api_key is missing in MongoDB settings")
            return 3

        order = await get_collection("orders").find_one({"order_id": order_id})
        if order is None:
            if amount_arg is None:
                print("RESULT: FAIL - order is not in local DB; pass AMOUNT explicitly")
                return 4
            amount = amount_arg
            local_status = "<not in local DB>"
        else:
            amount = int(amount_arg if amount_arg is not None else order.get("amount", 0))
            local_status = str(order.get("status") or "<missing>")

        print("VC GATEWAY LIVE CHECK")
        print("endpoint     : https://vcgatewaypro.com/payment_api.php")
        print("api key      :", _mask_secret(api_key))
        print("upi id       :", _mask_upi(upi_id))
        print("order id     :", order_id)
        print("amount       :", amount)
        print("local status :", local_status)

        await client.open()
        result = await client.check_status(order_id, amount=amount, api_key=api_key)
        print("provider outcome :", result.outcome)
        print("provider status  :", result.raw_status_text)
        print("provider order   :", result.provider_order_id)
        print("provider amount  :", result.provider_amount)
        print("reference        :", "present" if result.payment_reference else "absent")
        print("error             :", result.error_type)

        if local_status in {"paid", "fulfilled"} and result.outcome != "paid":
            print("\nDIAGNOSIS: KNOWN-PAID local order is NOT PAID with the current VC API key.")
            print("This points to API-key/account mapping or VC Gateway provider-side state, not QR parsing.")
            return 10
        if result.outcome == "paid":
            print("\nDIAGNOSIS: Current API key can see this order as SUCCESS.")
            return 0
        print("\nDIAGNOSIS: VC Gateway itself is not returning SUCCESS for this order.")
        return 11
    finally:
        await client.close()
        await close_database()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
