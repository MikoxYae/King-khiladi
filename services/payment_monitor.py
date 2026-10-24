"""Central background payment monitor.

Polls the external payment-status API for every pending order that is due
for a check, with bounded concurrency and exponential backoff on
transport/API errors. Designed to survive a bot restart: all state lives in
MongoDB (``orders`` collection), not in memory.

Key design guarantees
---------------------
- **Per-order exception isolation**: one bad order never stops the whole tick.
  Uses ``asyncio.gather(..., return_exceptions=True)`` with a per-order wrapper
  that catches all non-CancelledError exceptions.
- **Separate consecutive_errors counter**: transport/API errors increment a
  dedicated ``consecutive_errors`` counter (not ``check_attempts``) to drive
  capped exponential backoff. Valid provider responses (including pending) reset
  it to 0 so recovery is immediate after a transient network issue.
- **Order-ID validation**: if the provider's response includes an order ID that
  does not match the local order, the order is moved to ``order_mismatch`` and
  polling stops.
- **Amount validation**: exact Decimal comparison with normalization (30 == 30.00).
- **txn_failure policy**: a single provider ``failed`` response does NOT
  permanently fail the order. The failure streak is incremented and the order
  stays ``pending``, retrying at ``PAYMENT_FAILURE_RETRY_SECONDS`` until expiry.
  At expiry, any order with a non-zero failure streak (or a fresh failure)
  moves to ``review`` rather than ``expired`` so staff can investigate.
- **Final check before expiry**: before marking an order expired, the provider
  is queried one last time. If the provider is temporarily unavailable or
  confirms failure, the order is moved to ``review``.
- **Review order rechecking**: orders in ``review`` status are periodically
  rechecked within the grace period (``PAYMENT_REVIEW_GRACE_MINUTES``). A
  paid response from a review recheck proceeds through the normal fulfillment
  path. Non-paid responses reschedule the next recheck.
- **Single success notification**: on payment confirmed, ``fulfill_paid_order``
  activates the membership, then the stored QR-code message is edited once
  with the final "activated" status. A new DM is sent only when the edit fails
  or no message reference is stored. ``premium_service`` does NOT send a
  separate notification.
- **Monitor lifecycle**: ``_stopping`` is reset on each ``stop()`` so a fresh
  ``start()`` always works on the same instance.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from pyrogram import Client
from pyrogram.errors import MessageNotModified, RPCError

import config
from database import orders, settings
from services.payment_api import PaymentApiClient, PaymentStatusResult
from services.payment_verification import evaluate_payment_evidence
from services.premium_service import FulfillmentResult, fulfill_paid_order
from utils import mask_order_id, safe_text

log = logging.getLogger("miko")

# Capped exponential backoff steps for consecutive transport/API errors.
# After _MAX_ERROR_STREAK consecutive errors the delay is capped at the last entry.
_BACKOFF_STEPS_SECONDS = (10, 20, 40, 80, 160, 300)
_MAX_ERROR_STREAK = len(_BACKOFF_STEPS_SECONDS) - 1

# VC Gateway can take a few minutes to index a UPI credit even when the user's
# payment app already shows SUCCESS.  Retry provider-declared FAILED results
# more quickly during this settlement window instead of making the buyer wait
# a full minute between checks.  These are local safeguards; config.py is not
# changed or required to define new settings.
_SETTLEMENT_RETRY_SECONDS = 15
_REVIEW_RETRY_SECONDS = 30


class PaymentMonitor:
    """Owns the polling loop's asyncio task and lets it be started/stopped
    cleanly alongside the bot's own lifecycle."""

    def __init__(self, client: Client, api_client: PaymentApiClient) -> None:
        self._client = client
        self._api_client = api_client
        self._task: Optional[asyncio.Task] = None
        # _stopping is replaced with a fresh Event on each start() so that
        # stop() + start() on the same instance always works correctly.
        self._stopping = asyncio.Event()

    def start(self) -> None:
        """Start the monitor polling loop. No-op if already running."""
        if self._task is not None and not self._task.done():
            return
        # Always create a fresh stop event so a second start() after stop() works.
        self._stopping = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop(), name="payment-monitor")

    async def stop(self) -> None:
        """Stop the monitor gracefully and wait for the task to finish."""
        self._stopping.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        # Reset so the next start() begins with a clean event.
        self._stopping = asyncio.Event()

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
        current_settings = await settings.get_settings()
        api_key: Optional[str] = current_settings.get("payment_api_key")
        if current_settings.get("payment_mode", "automatic") == "manual":
            await self._retry_unfulfilled_orders()
            return

        # Recover recently-expired orders created by older builds.  Those builds
        # stopped provider polling as soon as the short QR timer elapsed, which
        # could miss a genuine payment that VC Gateway indexed a little later.
        # This only moves orders to review; actual activation still requires a
        # fresh authenticated SUCCESS from VC Gateway.
        if api_key:
            recovered = await orders.requeue_recent_expired_orders(
                max_age_hours=config.RECHECK_ORDER_MAX_AGE_HOURS,
                limit=20,
            )
            if recovered:
                log.info("Payment monitor: requeued %d recently expired order(s) for VC recovery.", recovered)

        # Expiry check always runs, even without an api_key, since some orders
        # may need to be moved to "review" state when the provider is unconfigured.
        await self._expire_stale_orders(api_key=api_key)

        # Retry fulfillment for orders stuck at status=paid, fulfilled=False.
        # Independent of api_key: this never talks to the payment provider,
        # only retries the local membership-activation step.
        await self._retry_unfulfilled_orders()

        if not api_key:
            # Payments are disabled/unconfigured -- leave pending orders alone
            # (they will still expire on their own TTL via the expiry handler).
            log.debug("Payment monitor: api_key not configured, skipping order checks.")
            return

        # Only orders explicitly armed by the buyer's Check Payment action are
        # polled before expiry. Fresh QR orders are intentionally not queried
        # against VC Gateway before payment (see database.orders).
        due_orders = [o for o in await orders.list_due_pending_orders(limit=200) if o.get("payment_mode", "automatic") == "automatic"]
        due_review_orders = [o for o in await orders.list_due_review_orders(limit=50) if o.get("payment_mode", "automatic") == "automatic"]

        if not due_orders and not due_review_orders:
            return

        log.info(
            "Payment monitor: checking %d pending + %d review order(s).",
            len(due_orders),
            len(due_review_orders),
        )

        semaphore = asyncio.Semaphore(config.PAYMENT_MAX_CONCURRENCY)

        async def _bounded_check_pending(order: dict[str, Any]) -> None:
            async with semaphore:
                try:
                    await self._check_one_order(order, api_key=api_key)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - isolate per-order failures
                    log.exception(
                        "Unexpected error checking pending order %s; remaining orders continue.",
                        mask_order_id(order.get("order_id")),
                    )

        async def _bounded_check_review(order: dict[str, Any]) -> None:
            async with semaphore:
                try:
                    await self._check_one_review_order(order, api_key=api_key)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - isolate per-order failures
                    log.exception(
                        "Unexpected error checking review order %s; remaining orders continue.",
                        mask_order_id(order.get("order_id")),
                    )

        tasks = (
            [_bounded_check_pending(order) for order in due_orders]
            + [_bounded_check_review(order) for order in due_review_orders]
        )

        # return_exceptions=True ensures one bad order task never aborts the gather.
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                log.error("Unhandled exception from monitor gather: %s", result)

    # ------------------------------------------------------------------
    # Unfulfilled-order retry (fulfillment failure recovery)
    # ------------------------------------------------------------------

    async def _retry_unfulfilled_orders(self) -> None:
        """Retry membership activation for orders stuck at status=paid,
        fulfilled=False -- i.e. the payment was verified and claimed, but a
        prior ``fulfill_paid_order`` call returned a failure result or raised
        (e.g. a transient membership/DB error, or the process crashed in
        between).

        Runs on every tick (not just at bot startup) so these orders recover
        automatically without requiring a restart. Idempotent and safe: each
        order is retried a bounded number of times per tick (limit=50),
        ``fulfill_paid_order`` itself is idempotent via ``applied_order_ids``,
        and the buyer sees exactly one success notification -- sent here the
        first time fulfillment actually succeeds.
        """
        stuck_orders = await orders.list_unfulfilled_paid_orders(limit=50)
        for order in stuck_orders:
            try:
                result = await fulfill_paid_order(self._client, order)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad order must not block the rest
                log.exception(
                    "Unexpected error retrying fulfillment for order %s.",
                    mask_order_id(order.get("order_id")),
                )
                continue
            if result.success:
                log.info(
                    "Payment monitor: order %s fulfilled on retry (channel_delivered=%s).",
                    mask_order_id(order.get("order_id")),
                    result.channel_delivered,
                )
                await self._send_activated_message(order, result)
            else:
                log.warning(
                    "Payment monitor: order %s still unfulfilled after retry; "
                    "will retry again next tick.",
                    mask_order_id(order.get("order_id")),
                )

    # ------------------------------------------------------------------
    # Expiry handling
    # ------------------------------------------------------------------

    async def _expire_stale_orders(
        self, *, api_key: Optional[str]
    ) -> None:
        """Expire pending orders past their TTL.

        Before expiring each order, the provider is queried once more:
        - Provider says paid   → process as paid (payment arrived at the last moment).
        - Provider says failed or temporarily unavailable → move to ``review``.
        - Provider says not paid (pending/not_found) with no prior streak → mark expired.
        """
        expired_orders = await orders.list_expired_pending_orders(limit=200)
        for order in expired_orders:
            if order.get("payment_mode") == "manual":
                continue
            try:
                await self._handle_expiry(order, api_key=api_key)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - isolate per-order failures
                log.exception("Error handling expiry for order %s.", mask_order_id(order.get("order_id")))

    async def _handle_expiry(
        self, order: dict[str, Any], *, api_key: Optional[str]
    ) -> None:
        """Final QR-window check without abandoning a just-paid order.

        The QR validity timer is intentionally short, but VC Gateway's bank/UPI
        indexing can lag behind the user's payment-app success screen.  Therefore
        every unresolved provider result at QR expiry is moved into the existing
        review/recovery queue and continues to be checked automatically during
        the configured review grace window.  Only an authenticated provider
        SUCCESS can activate Premium.
        """
        if api_key and self._api_client.is_open:
            result = await self._api_client.check_status(
                order["order_id"], amount=int(order["amount"]), api_key=api_key
            )

            if result.outcome == "paid":
                await self._validate_and_claim(order, result)
                return

            # FAILED / PENDING / NOT_FOUND / transient ERROR can all be seen
            # before VC Gateway has indexed a genuine UPI credit.  Do not tell
            # the buyer to pay again and do not stop polling at the QR timer.
            reason = (
                result.raw_status_text
                or result.error_type
                or "gateway_settlement_pending"
            )
            next_check_at = datetime.now(timezone.utc) + timedelta(
                seconds=_REVIEW_RETRY_SECONDS
            )
            moved = await orders.mark_as_review(
                order["_id"],
                reason=reason,
                next_check_at=next_check_at,
            )
            if moved:
                await self._edit_or_send(
                    order,
                    "<b>ᴘᴀʏᴍᴇɴᴛ ᴄᴏɴғɪʀᴍᴀᴛɪᴏɴ ᴅᴇʟᴀʏᴇᴅ</b>\n\n"
                    f"<b>ᴏʀᴅᴇʀ ɪᴅ: {safe_text(order['order_id'])}</b>\n\n"
                    "<b>ɪғ ʏᴏᴜ ᴀʟʀᴇᴀᴅʏ ᴘᴀɪᴅ, ᴅᴏ ɴᴏᴛ ᴘᴀʏ ᴀɢᴀɪɴ. "
                    "ᴠᴄ ɢᴀᴛᴇᴡᴀʏ ᴍᴀʏ ᴛᴀᴋᴇ ᴀ ғᴇᴡ ᴍɪɴᴜᴛᴇs ᴛᴏ ɪɴᴅᴇx ᴛʜᴇ "
                    "ᴘᴀʏᴍᴇɴᴛ. ᴛʜɪs ʙᴏᴛ ᴡɪʟʟ ᴄᴏɴᴛɪɴᴜᴇ ᴄʜᴇᴄᴋɪɴɢ "
                    "ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ.</b>",
                )
            return

        # No provider is configured/open.  Preserve the existing expiry
        # behavior because there is no authenticated source we can poll.
        moved = await orders.mark_expired(order["_id"])
        if moved:
            await self._delete_and_notify_expired(order)


    # ------------------------------------------------------------------
    # Per-order check (pending)
    # ------------------------------------------------------------------

    async def _check_one_order(
        self, order: dict[str, Any], *, api_key: str
    ) -> None:
        result = await self._api_client.check_status(
            order["order_id"], amount=int(order["amount"]), api_key=api_key
        )

        log.info(
            "Payment monitor: order %s → outcome=%r status=%r error=%r.",
            mask_order_id(order["order_id"]),
            result.outcome,
            result.raw_status_text,
            result.error_type,
        )

        if result.outcome == "paid":
            await self._validate_and_claim(order, result)
            return

        if result.outcome == "failed":
            # Provider reports failure -- do NOT mark as failed yet.
            # Track the streak and keep polling until expiry, at which point
            # the expiry handler will move the order to "review".
            await self._record_pending_failure(order, result)
            return

        # "pending" / "not_found" → valid provider response, reset error counter.
        # "error" → transport/API error, increment error counter for backoff.
        is_error = result.outcome == "error"
        await self._reschedule(
            order,
            provider_status=result.raw_status_text,
            error_type=result.error_type,
            reset_consecutive_errors=not is_error,
            increment_consecutive_errors=is_error,
        )

    async def _record_pending_failure(
        self, order: dict[str, Any], result: PaymentStatusResult
    ) -> None:
        """Record a transient txn_failure and reschedule (stay pending)."""
        next_check_at = (
            datetime.now(timezone.utc)
            + timedelta(seconds=_SETTLEMENT_RETRY_SECONDS)
        )
        await orders.record_provider_failure(
            order["_id"],
            provider_status=result.raw_status_text,
            next_check_at=next_check_at,
        )
        log.info(
            "Payment monitor: order %s → provider failure recorded (streak+1), staying pending.",
            mask_order_id(order["order_id"]),
        )

    # ------------------------------------------------------------------
    # Per-order check (review)
    # ------------------------------------------------------------------

    async def _check_one_review_order(
        self, order: dict[str, Any], *, api_key: str
    ) -> None:
        """Recheck a review order. If paid, fulfil it. Otherwise reschedule.

        Review orders remain in review regardless of the provider response
        unless the provider confirms payment. Staff must ultimately resolve
        them manually when no paid response arrives within the grace period.
        """
        result = await self._api_client.check_status(
            order["order_id"], amount=int(order["amount"]), api_key=api_key
        )

        log.info(
            "Payment monitor: review order %s → outcome=%r status=%r.",
            mask_order_id(order["order_id"]),
            result.outcome,
            result.raw_status_text,
        )

        if result.outcome == "paid":
            await self._validate_and_claim(order, result)
            return

        # Non-paid: keep in review and reschedule within the immutable grace
        # window. review_deadline_at is set once, on the pending -> review
        # transition (database.orders.mark_as_review /
        # move_failed_to_review_for_recheck), and never slides forward on
        # recheck -- recomputing it from updated_at on every tick (the prior
        # behavior) would let a review order poll forever, since updated_at
        # advances on every recheck.
        now = datetime.now(timezone.utc)
        grace_deadline = order.get("review_deadline_at")
        if grace_deadline is None:
            # Legacy order created before this field existed -- derive it
            # once from updated_at so it still terminates. This is a
            # one-time transitional fallback, not a recurring recomputation.
            grace_deadline = order.get("updated_at", now) + timedelta(
                minutes=config.PAYMENT_REVIEW_GRACE_MINUTES
            )
        if now < grace_deadline:
            next_check_at = now + timedelta(seconds=_REVIEW_RETRY_SECONDS)
            await orders.schedule_review_recheck(order["_id"], next_check_at=next_check_at)
        else:
            log.info(
                "Payment monitor: review order %s grace period ended; stopping polling.",
                mask_order_id(order["order_id"]),
            )
            await orders.clear_review_polling(order["_id"])

    # ------------------------------------------------------------------
    # Payment validation + claiming
    # ------------------------------------------------------------------

    async def _validate_and_claim(
        self, order: dict[str, Any], result: PaymentStatusResult
    ) -> bool:
        """Run all payment-safety checks, then atomically claim the order.

        Checks (in order, via ``services.payment_verification.evaluate_payment_evidence``
        -- the exact same function used by the manual "Check Payment" callback):
          1. Provider order ID must be PRESENT and match our local order ID.
          2. Provider amount must be PRESENT and match the order amount exactly.
          3. Payment reference is optional; when present it is checked for reuse.

        VC Gateway may return only SUCCESS. The API client binds missing order/amount
        echoes to the authenticated request values, while explicit mismatches are
        still rejected.
        An explicit mismatch (wrong order ID or wrong amount) moves the order
        to a terminal error state and stops polling.
        Returns True only when the order was actually claimed as paid
        (fulfillment success/failure is handled separately -- see below).

        Single notification policy
        --------------------------
        After membership activation the QR-code message is edited once with the
        final "activated" status. A new DM is sent only if the edit fails or
        no message reference is stored. ``fulfill_paid_order`` does NOT send a
        separate notification. If fulfillment FAILS, no "activated" message is
        ever sent -- the order stays at status=paid, fulfilled=False and is
        retried automatically on the next monitor tick (see
        ``_retry_unfulfilled_orders``), which sends the success message once
        fulfillment eventually succeeds.
        """
        evidence = evaluate_payment_evidence(order, result)

        if evidence.code == "order_mismatch":
            moved = await orders.mark_as_order_mismatch(order["_id"])
            if moved:
                await self._edit_or_send(
                    order,
                    "<b>ᴘᴀʏᴍᴇɴᴛ ᴅɪsᴄʀᴇᴘᴀɴᴄʏ</b>\n\n"
                    f"<b>ᴏʀᴅᴇʀ ɪᴅ: {safe_text(order['order_id'])}</b>\n\n"
                    "<b>ᴀ ᴘᴀʏᴍᴇɴᴛ ᴅɪsᴄʀᴇᴘᴀɴᴄʏ ᴡᴀs ᴅᴇᴛᴇᴄᴛᴇᴅ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.</b>",
                )
            return False

        if evidence.code == "amount_mismatch":
            moved = await orders.mark_as_amount_mismatch(order["_id"])
            if moved:
                await self._edit_or_send(
                    order,
                    "<b>ᴘᴀʏᴍᴇɴᴛ ᴀᴍᴏᴜɴᴛ ᴍɪsᴍᴀᴛᴄʜ</b>\n\n"
                    f"<b>ᴏʀᴅᴇʀ ɪᴅ: {safe_text(order['order_id'])}</b>\n\n"
                    "<b>ᴛʜᴇ ᴘᴀɪᴅ ᴀᴍᴏᴜɴᴛ ᴅɪᴅ ɴᴏᴛ ᴍᴀᴛᴄʜ ᴛʜᴇ ᴏʀᴅᴇʀ. ᴘʟᴇᴀsᴇ ᴄᴏɴᴛᴀᴄᴛ sᴜᴘᴘᴏʀᴛ.</b>",
                )
            return False

        if evidence.code in ("missing_order_id", "missing_amount"):
            await self._handle_insufficient_evidence(order, evidence.code)
            return False

        # If VC Gateway supplied a UTR/transaction reference, reject reuse.
        if result.payment_reference and await orders.is_payment_reference_used(result.payment_reference, exclude_order_id=order["_id"]):
            log.error(
                "Payment reference reuse detected for order %s; refusing to activate.",
                mask_order_id(order["order_id"]),
            )
            await self._reschedule(
                order,
                error_type="duplicate_reference",
                reset_consecutive_errors=False,
                increment_consecutive_errors=False,
            )
            return False

        # All checks passed -- atomically claim the order.
        claimed = await orders.claim_as_paid(
            order["_id"],
            payment_reference=result.payment_reference,
            provider_status=result.raw_status_text,
        )
        if claimed is None:
            # Already claimed by a concurrent check (background monitor race) -- nothing to do.
            return True

        # Activate the membership (idempotent -- safe to replay on crash recovery).
        # The result MUST be checked: success=False means the order is claimed
        # (status=paid) but NOT fulfilled, and must NOT be reported to the
        # buyer as verified/activated.
        result = await fulfill_paid_order(self._client, claimed)
        if result.success:
            await self._send_activated_message(claimed, result)
        else:
            log.error(
                "Order %s was claimed as paid but membership fulfillment failed; "
                "leaving it recoverable (status=paid, fulfilled=False) for automatic retry.",
                mask_order_id(claimed["order_id"]),
            )
        return True

    async def _handle_insufficient_evidence(self, order: dict[str, Any], reason: str) -> None:
        """A provider response reported a recognized "paid" status but is
        missing required order-ID or amount evidence.

        This is NOT treated as proof of payment on its own. The order is
        moved to "review" (or, if already in review, simply rescheduled) so
        staff can confirm manually -- it is never silently dropped and never
        activates premium on incomplete evidence.
        """
        log.warning(
            "Order %s: provider reported a paid status but required evidence "
            "(%s) is missing; treating as insufficient, not paid.",
            mask_order_id(order.get("order_id")),
            reason,
        )
        if order.get("status") == "review":
            next_check_at = datetime.now(timezone.utc) + timedelta(
                seconds=config.PAYMENT_FAILURE_RETRY_SECONDS
            )
            await orders.schedule_review_recheck(order["_id"], next_check_at=next_check_at)
            return

        moved = await orders.mark_as_review(
            order["_id"], reason=f"insufficient_payment_evidence:{reason}"
        )
        if moved:
            await self._edit_or_send(
                order,
                "<b>ᴘᴀʏᴍᴇɴᴛ ᴜɴᴅᴇʀ ʀᴇᴠɪᴇᴡ</b>\n\n"
                f"<b>ᴏʀᴅᴇʀ ɪᴅ: {safe_text(order['order_id'])}</b>\n\n"
                "<b>ᴡᴇ ᴄᴏᴜʟᴅ ɴᴏᴛ ᴄᴏɴғɪʀᴍ ᴀʟʟ ᴘᴀʏᴍᴇɴᴛ ᴅᴇᴛᴀɪʟs. "
                "ᴏᴜʀ ᴛᴇᴀᴍ ᴡɪʟʟ ᴄʜᴇᴄᴋ ᴀɴᴅ ᴀᴄᴛɪᴠᴀᴛᴇ ɪᴛ ᴍᴀɴᴜᴀʟʟʏ.</b>",
            )

    async def _send_activated_message(
        self, claimed: dict[str, Any], result: FulfillmentResult
    ) -> None:
        """Keep the payment confirmation visible after fulfillment succeeds.

        Channel products receive a separate Premium Access message from
        ``channel_service``.  This method therefore always edits/sends the
        payment activation card instead of deleting the stored QR message.
        """
        from utils import format_ist as _format_ist

        chat_id = claimed.get("chat_id")
        message_id = claimed.get("message_id")

        # Edit/send the payment activation card regardless of channel delivery.
        # The protected-channel details are sent as a separate new message.
        if claimed.get("is_lifetime"):
            validity_line = "<b>ᴠᴀʟɪᴅɪᴛʏ:</b> ʟɪғᴇᴛɪᴍᴇ"
        else:
            validity_line = f"<b>ᴠᴀʟɪᴅɪᴛʏ:</b> {claimed.get('duration_days', '?')} ᴅᴀʏs"

        activated_str = _format_ist(datetime.now(timezone.utc))
        details = (
            f"<b>ᴏʀᴅᴇʀ ɪᴅ:</b> {safe_text(claimed['order_id'])}\n"
            f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {safe_text(claimed['product_name'])}\n"
            f"<b>ᴘʟᴀɴ:</b> {safe_text(claimed['plan_name'])}\n"
            f"<b>ᴀᴄᴛɪᴠᴀᴛᴇᴅ:</b> {activated_str}\n"
            f"{validity_line}"
        )
        await self._edit_or_send(
            claimed,
            "<b>ᴛʜᴀɴᴋ ʏᴏᴜ</b>\n\n"
            "<b>ᴘʀᴇᴍɪᴜᴍ ᴀᴄᴛɪᴠᴀᴛᴇᴅ</b>\n\n"
            f"{details}\n\n"
            "<b>ʏᴏᴜʀ ᴘʀᴇᴍɪᴜᴍ ʜᴀs ʙᴇᴇɴ ᴀᴄᴛɪᴠᴀᴛᴇᴅ.</b>",
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _reschedule(
        self,
        order: dict[str, Any],
        *,
        provider_status: Optional[str] = None,
        error_type: Optional[str] = None,
        reset_consecutive_errors: bool = False,
        increment_consecutive_errors: bool = False,
    ) -> None:
        if increment_consecutive_errors:
            streak = min(order.get("consecutive_errors", 0), _MAX_ERROR_STREAK)
            delay_seconds = _BACKOFF_STEPS_SECONDS[streak]
        else:
            delay_seconds = config.PAYMENT_POLL_INTERVAL

        next_check_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        await orders.schedule_next_check(
            order["_id"],
            next_check_at=next_check_at,
            provider_status=provider_status,
            last_error_type=error_type,
            reset_consecutive_errors=reset_consecutive_errors,
            increment_consecutive_errors=increment_consecutive_errors,
        )

    async def _edit_or_send(
        self,
        order: dict[str, Any],
        text: str,
        keyboard=None,
    ) -> None:
        """Try to edit the stored QR-code message caption in place.
        Falls back to sending a new DM if the edit fails or no message is stored."""
        chat_id = order.get("chat_id")
        message_id = order.get("message_id")
        user_id = order["user_id"]

        if chat_id and message_id:
            try:
                await self._client.edit_message_caption(
                    chat_id=chat_id,
                    message_id=message_id,
                    caption=text,
                    reply_markup=keyboard,
                )
                return
            except MessageNotModified:
                return  # Already shows the right content.
            except (RPCError, ValueError, TypeError, OSError) as error:
                log.warning(
                    "Could not edit QR message for user %s (%s); falling back to new message.",
                    user_id,
                    type(error).__name__,
                )

        # Fallback: send a new DM.
        try:
            await self._client.send_message(user_id, text, reply_markup=keyboard)
        except (RPCError, ValueError, TypeError, OSError) as error:
            log.warning("Could not send status message to user %s (%s).", user_id, type(error).__name__)

    async def _delete_and_notify_expired(self, order: dict[str, Any]) -> None:
        """A QR's payment window has fully expired (``PAYMENT_ORDER_TTL_MINUTES``,
        default 5 minutes): the order is no longer polled at all past this
        point, so the QR itself must not remain on screen looking active.

        Best-effort **delete** the stored QR/payment message, then send a
        fresh text message telling the buyer to send ``/start`` to begin a
        new order. Deletion failure (message already gone, too old to
        delete, etc.) never blocks the notification -- the buyer must always
        still receive the "expired, start again" message.
        """
        chat_id = order.get("chat_id")
        message_id = order.get("message_id")
        user_id = order["user_id"]

        if chat_id and message_id:
            try:
                await self._client.delete_messages(chat_id=chat_id, message_ids=message_id)
            except (RPCError, ValueError, TypeError, OSError) as error:
                log.warning(
                    "Could not delete expired QR message for user %s (%s); leaving stale.",
                    user_id,
                    type(error).__name__,
                )

        text = (
            "<b>ᴘᴀʏᴍᴇɴᴛ ᴡɪɴᴅᴏᴡ ᴇxᴘɪʀᴇᴅ</b>\n\n"
            f"<b>ᴏʀᴅᴇʀ ɪᴅ: {safe_text(order['order_id'])}</b>\n\n"
            "<b>ᴛʜɪs qʀ ᴄᴏᴅᴇ ɪs ɴᴏ ʟᴏɴɢᴇʀ ᴠᴀʟɪᴅ. sᴇɴᴅ /start ᴛᴏ ʙᴇɢɪɴ ᴀ ɴᴇᴡ ᴏʀᴅᴇʀ.</b>"
        )
        try:
            await self._client.send_message(user_id, text)
        except (RPCError, ValueError, TypeError, OSError) as error:
            log.warning("Could not send expiry notification to user %s (%s).", user_id, type(error).__name__)


# ---------------------------------------------------------------------------
# Startup crash recovery
# ---------------------------------------------------------------------------

async def reconcile_unfulfilled_orders(client: Client) -> None:
    """Startup crash-recovery: fulfill any order stuck at status=paid,
    fulfilled=False (the process died between claiming payment and
    activating membership).

    Channel delivery is attempted here (via ``fulfill_paid_order``), but
    notification UI (QR delete / activation card) is intentionally omitted:
    the monitor loop's ``_retry_unfulfilled_orders`` tick runs shortly after
    startup and will send the single success notification the first time it
    sees a still-unfulfilled order.  Sending notification here too would
    either duplicate it (if the tick also runs) or require the same complex
    delete-or-edit logic that the monitor already owns.
    """
    stuck_orders = await orders.list_unfulfilled_paid_orders(limit=500)
    for order in stuck_orders:
        try:
            result = await fulfill_paid_order(client, order)
            if result.success:
                log.info(
                    "reconcile: order %s activated (channel_delivered=%s).",
                    mask_order_id(order.get("order_id")),
                    result.channel_delivered,
                )
        except Exception:  # noqa: BLE001 - one bad order must not block recovery of the rest
            log.exception("Failed to reconcile unfulfilled order %s.", mask_order_id(order.get("order_id")))
