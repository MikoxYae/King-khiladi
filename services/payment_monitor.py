"""Central background payment monitor.

Polls the external payment-status API for every pending order that is due
for a check, with bounded concurrency and exponential backoff on
transport/API errors. Designed to survive a bot restart: all state lives in
MongoDB (``orders`` collection), not in memory, so the monitor simply picks
up where it left off.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from pyrogram import Client
from pyrogram.errors import RPCError

import config
from database import orders, settings
from services import payment_api
from services.premium_service import fulfill_paid_order
from utils import safe_text

log = logging.getLogger("miko")

_BACKOFF_STEPS_SECONDS = (10, 20, 40, 80, 160, 300)
_MAX_ERROR_STREAK_BEFORE_FLOOR = len(_BACKOFF_STEPS_SECONDS) - 1


class PaymentMonitor:
    """Owns the polling loop's asyncio task and lets it be started/stopped
    cleanly alongside the bot's own lifecycle."""

    def __init__(self, client: Client) -> None:
        self._client = client
        self._task: Optional[asyncio.Task] = None
        self._stopping = asyncio.Event()

    def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run_loop(), name="payment-monitor")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run_loop(self) -> None:
        log.info("Payment monitor started (poll interval: %ss).", config.PAYMENT_POLL_INTERVAL)
        while not self._stopping.is_set():
            try:
                await self._run_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop itself must never die
                log.exception("Unexpected error in payment monitor tick; continuing.")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=config.PAYMENT_POLL_INTERVAL)
            except asyncio.TimeoutError:
                pass

    async def _run_once(self) -> None:
        await self._expire_stale_orders()

        due_orders = await orders.list_due_pending_orders(limit=200)
        if not due_orders:
            return

        current_settings = await settings.get_settings()
        api_key = current_settings.get("payment_api_key")
        if not api_key:
            # Payments were disabled/unconfigured after orders were created --
            # leave them pending (they will still expire on their own TTL)
            # rather than guessing a status.
            return

        semaphore = asyncio.Semaphore(config.PAYMENT_MAX_CONCURRENCY)

        async def _bounded_check(order: dict[str, Any]) -> None:
            async with semaphore:
                await self._check_one_order(order, api_key=api_key)

        await asyncio.gather(*(_bounded_check(order) for order in due_orders))

    async def _expire_stale_orders(self) -> None:
        expired = await orders.list_expired_pending_orders(limit=200)
        for order in expired:
            moved = await orders.mark_expired(order["_id"])
            if moved:
                await self._notify_expired(order)

    async def _notify_expired(self, order: dict[str, Any]) -> None:
        text = (
            "<b>ᴘᴀʏᴍᴇɴᴛ ᴡɪɴᴅᴏᴡ ᴇxᴘɪʀᴇᴅ</b>\n\n"
            f"<b>ᴏʀᴅᴇʀ ɪᴅ: {safe_text(order['order_id'])}</b>\n\n"
            "<b>ᴘʟᴇᴀsᴇ sᴛᴀʀᴛ ᴀ ɴᴇᴡ ᴏʀᴅᴇʀ ғʀᴏᴍ ᴛʜᴇ ʙᴜʏ ᴍᴇɴᴜ.</b>"
        )
        try:
            await self._client.send_message(order["user_id"], text)
        except RPCError as error:
            log.warning("Could not notify user %s of expiry (%s).", order["user_id"], type(error).__name__)
        except (ValueError, TypeError, OSError) as error:
            log.warning("Could not notify user %s of expiry (%s).", order["user_id"], type(error).__name__)

    async def _check_one_order(self, order: dict[str, Any], *, api_key: str) -> None:
        result = await payment_api.check_status(order["order_id"], api_key=api_key)

        if result.outcome == "paid":
            if result.provider_amount is not None and result.provider_amount != order["amount"]:
                log.error(
                    "Payment API amount mismatch for order %s (expected %s); refusing to activate.",
                    order["order_id"],
                    order["amount"],
                )
                await self._reschedule(order, error_type="amount_mismatch")
                return

            if await orders.is_payment_reference_used(result.payment_reference, exclude_order_id=order["_id"]):
                log.error(
                    "Payment reference reuse detected for order %s; refusing to activate.",
                    order["order_id"],
                )
                await self._reschedule(order, error_type="duplicate_reference")
                return

            claimed = await orders.claim_as_paid(
                order["_id"],
                payment_reference=result.payment_reference,
                provider_status=result.raw_status_text,
            )
            if claimed is None:
                # Already claimed (paid/expired) by a concurrent check -- nothing more to do.
                return

            await fulfill_paid_order(self._client, claimed)
            return

        if result.outcome == "failed":
            await self._reschedule(order, provider_status=result.raw_status_text)
            return

        if result.outcome == "not_found":
            await self._reschedule(order, error_type="not_found")
            return

        # "pending" or "error" -- keep polling with backoff on errors.
        await self._reschedule(order, provider_status=result.raw_status_text, error_type=result.error_type)

    async def _reschedule(
        self,
        order: dict[str, Any],
        *,
        provider_status: Optional[str] = None,
        error_type: Optional[str] = None,
    ) -> None:
        streak = min(order.get("check_attempts", 0), _MAX_ERROR_STREAK_BEFORE_FLOOR)
        delay_seconds = config.PAYMENT_POLL_INTERVAL if error_type is None else _BACKOFF_STEPS_SECONDS[streak]
        next_check_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        await orders.schedule_next_check(
            order["_id"],
            next_check_at=next_check_at,
            provider_status=provider_status,
            last_error_type=error_type,
        )


async def reconcile_unfulfilled_orders(client: Client) -> None:
    """Startup crash-recovery: fulfill any order stuck at status=paid,
    fulfilled=False (the process died between claiming payment and
    activating membership)."""
    stuck_orders = await orders.list_unfulfilled_paid_orders(limit=500)
    for order in stuck_orders:
        try:
            await fulfill_paid_order(client, order)
        except Exception:  # noqa: BLE001 - one bad order must not block recovery of the rest
            log.exception("Failed to reconcile unfulfilled order %s.", order.get("order_id"))
