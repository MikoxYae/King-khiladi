"""Tests for the /recheckorder owner recovery command in plugins/buy.py.

Verified bugs covered:
  1. ``await is_owner(...)`` crash — is_owner is synchronous and must NOT be
     awaited.  Awaiting a plain bool raises:
       TypeError: object bool can't be used in 'await' expression
  2. Age restriction — orders older than RECHECK_ORDER_MAX_AGE_HOURS must be
     rejected even when they are otherwise eligible.
  3. Non-owner is silently rejected (no reply).
  4. Ineligible status (failed but wrong provider_status) is rejected.
  5. Recent, eligible order is moved to review.
  6. Fail-closed age validation (_is_recheck_order_age_within_limit): missing,
     non-datetime, unsafely-naive, future, and too-old created_at values are
     all rejected, and the check never raises.
"""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import config
from plugins.buy import _is_recheck_order_age_within_limit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_message(user_id: int, text: str) -> MagicMock:
    """Return a minimal fake Pyrogram Message."""
    msg = MagicMock()
    msg.from_user = MagicMock()
    msg.from_user.id = user_id
    msg.text = text
    msg.reply_text = AsyncMock()
    return msg


def _make_order(
    *,
    order_id: str = "PR-TEST-0001",
    status: str = "failed",
    provider_status: str = "txn_failure",
    age_hours: float = 1.0,
    created_at: object = "__DEFAULT__",
) -> dict:
    """Return a minimal fake order document.

    ``created_at`` can be overridden directly (e.g. to ``None`` or a
    non-datetime value) to exercise the fail-closed age check; by default
    it is derived from ``age_hours``.
    """
    if created_at == "__DEFAULT__":
        created_at = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    return {
        "_id": "fake_object_id",
        "order_id": order_id,
        "status": status,
        "provider_status": provider_status,
        "created_at": created_at,
    }


_OWNER_ID = 999_999
_OTHER_ID = 111_111
_FAKE_CLIENT = MagicMock()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class RecheckOrderCommandTests(unittest.IsolatedAsyncioTestCase):

    async def test_is_owner_is_not_awaited_no_type_error(self) -> None:
        """is_owner() must NOT be awaited — it returns a plain bool.

        The original bug used ``await is_owner(message.from_user.id)``.
        Awaiting a synchronous function that returns bool raises:
          TypeError: object bool can't be used in 'await' expression

        This test confirms the fix: the handler runs to completion without
        any TypeError when called by the owner with a valid eligible order.
        """
        message = _make_message(_OWNER_ID, "/recheckorder PR-TEST-0001")
        order = _make_order()
        with (
            patch("plugins.buy.is_owner", return_value=True),
            patch(
                "plugins.buy.orders.get_order_by_order_id",
                new_callable=AsyncMock,
                return_value=order,
            ),
            patch(
                "plugins.buy.orders.move_failed_to_review_for_recheck",
                new_callable=AsyncMock,
                return_value=True,
            ),
        ):
            from plugins.buy import recheck_order_command
            await recheck_order_command(_FAKE_CLIENT, message)

    async def test_non_owner_is_silently_rejected(self) -> None:
        """A non-owner user must be silently rejected with no reply."""
        message = _make_message(_OTHER_ID, "/recheckorder PR-TEST-0001")
        with patch("plugins.buy.is_owner", return_value=False):
            from plugins.buy import recheck_order_command
            await recheck_order_command(_FAKE_CLIENT, message)
        message.reply_text.assert_not_called()

    async def test_recent_eligible_order_is_requeued(self) -> None:
        """A recent eligible (failed + txn_failure) order is moved to review."""
        message = _make_message(_OWNER_ID, "/recheckorder PR-TEST-0001")
        order = _make_order(age_hours=1.0)
        with (
            patch("plugins.buy.is_owner", return_value=True),
            patch(
                "plugins.buy.orders.get_order_by_order_id",
                new_callable=AsyncMock,
                return_value=order,
            ),
            patch(
                "plugins.buy.orders.move_failed_to_review_for_recheck",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_move,
        ):
            from plugins.buy import recheck_order_command
            await recheck_order_command(_FAKE_CLIENT, message)
        mock_move.assert_called_once_with("fake_object_id")

    async def test_old_order_is_rejected(self) -> None:
        """An order older than RECHECK_ORDER_MAX_AGE_HOURS must be rejected.

        The move must not be called and a rejection reply must be sent.
        """
        max_hours = config.RECHECK_ORDER_MAX_AGE_HOURS
        message = _make_message(_OWNER_ID, "/recheckorder PR-OLD-0001")
        order = _make_order(
            order_id="PR-OLD-0001",
            age_hours=max_hours + 1,
        )
        with (
            patch("plugins.buy.is_owner", return_value=True),
            patch(
                "plugins.buy.orders.get_order_by_order_id",
                new_callable=AsyncMock,
                return_value=order,
            ),
            patch(
                "plugins.buy.orders.move_failed_to_review_for_recheck",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_move,
        ):
            from plugins.buy import recheck_order_command
            await recheck_order_command(_FAKE_CLIENT, message)
        mock_move.assert_not_called()
        message.reply_text.assert_called_once()
        reply_text = message.reply_text.call_args[0][0]
        self.assertIn("ᴛᴏᴏ ᴏʟᴅ", reply_text)

    async def test_unrelated_failed_status_is_rejected(self) -> None:
        """status=failed + provider_status='declined' is NOT eligible for recheck.

        Only status=failed + provider_status=txn_failure may be requeued.
        Any other provider_status combination must be rejected.
        """
        message = _make_message(_OWNER_ID, "/recheckorder PR-TEST-0002")
        order = _make_order(
            order_id="PR-TEST-0002",
            status="failed",
            provider_status="declined",
        )
        with (
            patch("plugins.buy.is_owner", return_value=True),
            patch(
                "plugins.buy.orders.get_order_by_order_id",
                new_callable=AsyncMock,
                return_value=order,
            ),
            patch(
                "plugins.buy.orders.move_failed_to_review_for_recheck",
                new_callable=AsyncMock,
            ) as mock_move,
        ):
            from plugins.buy import recheck_order_command
            await recheck_order_command(_FAKE_CLIENT, message)
        mock_move.assert_not_called()
        message.reply_text.assert_called_once()

    async def test_order_not_found_sends_reply(self) -> None:
        """A non-existent order ID sends a 'not found' reply."""
        message = _make_message(_OWNER_ID, "/recheckorder PR-GHOST-0001")
        with (
            patch("plugins.buy.is_owner", return_value=True),
            patch(
                "plugins.buy.orders.get_order_by_order_id",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            from plugins.buy import recheck_order_command
            await recheck_order_command(_FAKE_CLIENT, message)
        message.reply_text.assert_called_once()

    async def test_missing_order_id_arg_sends_usage(self) -> None:
        """Calling /recheckorder with no argument shows the usage hint."""
        message = _make_message(_OWNER_ID, "/recheckorder")
        with patch("plugins.buy.is_owner", return_value=True):
            from plugins.buy import recheck_order_command
            await recheck_order_command(_FAKE_CLIENT, message)
        message.reply_text.assert_called_once()
        reply_text = message.reply_text.call_args[0][0]
        self.assertIn("ᴜsᴀɢᴇ", reply_text)

    # -----------------------------------------------------------------
    # Milestone 1 fix: fail-closed age validation
    # -----------------------------------------------------------------

    async def test_missing_created_at_is_rejected_via_command(self) -> None:
        """created_at=None must reject the recheck, not skip the age check."""
        message = _make_message(_OWNER_ID, "/recheckorder PR-NOCREATED-0001")
        order = _make_order(order_id="PR-NOCREATED-0001", created_at=None)
        with (
            patch("plugins.buy.is_owner", return_value=True),
            patch(
                "plugins.buy.orders.get_order_by_order_id",
                new_callable=AsyncMock,
                return_value=order,
            ),
            patch(
                "plugins.buy.orders.move_failed_to_review_for_recheck",
                new_callable=AsyncMock,
            ) as mock_move,
        ):
            from plugins.buy import recheck_order_command
            await recheck_order_command(_FAKE_CLIENT, message)
        mock_move.assert_not_called()
        message.reply_text.assert_called_once()

    async def test_non_datetime_created_at_is_rejected_never_crashes(self) -> None:
        """A malformed (string) created_at must reject, not raise."""
        message = _make_message(_OWNER_ID, "/recheckorder PR-BADTYPE-0001")
        order = _make_order(order_id="PR-BADTYPE-0001", created_at="not-a-datetime")
        with (
            patch("plugins.buy.is_owner", return_value=True),
            patch(
                "plugins.buy.orders.get_order_by_order_id",
                new_callable=AsyncMock,
                return_value=order,
            ),
            patch(
                "plugins.buy.orders.move_failed_to_review_for_recheck",
                new_callable=AsyncMock,
            ) as mock_move,
        ):
            from plugins.buy import recheck_order_command
            # Must not raise -- this is the crash the fix guards against.
            await recheck_order_command(_FAKE_CLIENT, message)
        mock_move.assert_not_called()
        message.reply_text.assert_called_once()

    async def test_timezone_naive_created_at_does_not_crash_and_is_validated(self) -> None:
        """A timezone-naive created_at must not raise (naive - aware
        subtraction would normally raise TypeError) and must still be
        correctly validated against the age limit."""
        message = _make_message(_OWNER_ID, "/recheckorder PR-NAIVE-0001")
        naive_recent = datetime.utcnow() - timedelta(hours=1)  # no tzinfo
        order = _make_order(order_id="PR-NAIVE-0001", created_at=naive_recent)
        with (
            patch("plugins.buy.is_owner", return_value=True),
            patch(
                "plugins.buy.orders.get_order_by_order_id",
                new_callable=AsyncMock,
                return_value=order,
            ),
            patch(
                "plugins.buy.orders.move_failed_to_review_for_recheck",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_move,
        ):
            from plugins.buy import recheck_order_command
            await recheck_order_command(_FAKE_CLIENT, message)
        mock_move.assert_called_once_with("fake_object_id")

    async def test_future_created_at_is_rejected(self) -> None:
        """A created_at far in the future (e.g. bad data) must be rejected."""
        message = _make_message(_OWNER_ID, "/recheckorder PR-FUTURE-0001")
        future = datetime.now(timezone.utc) + timedelta(hours=2)
        order = _make_order(order_id="PR-FUTURE-0001", created_at=future)
        with (
            patch("plugins.buy.is_owner", return_value=True),
            patch(
                "plugins.buy.orders.get_order_by_order_id",
                new_callable=AsyncMock,
                return_value=order,
            ),
            patch(
                "plugins.buy.orders.move_failed_to_review_for_recheck",
                new_callable=AsyncMock,
            ) as mock_move,
        ):
            from plugins.buy import recheck_order_command
            await recheck_order_command(_FAKE_CLIENT, message)
        mock_move.assert_not_called()
        message.reply_text.assert_called_once()


class RecheckOrderAgeHelperTests(unittest.TestCase):
    """Direct unit tests for ``_is_recheck_order_age_within_limit`` -- the
    pure, fail-closed helper backing the /recheckorder age check."""

    def test_missing_created_at_rejected(self) -> None:
        self.assertFalse(_is_recheck_order_age_within_limit(None))

    def test_non_datetime_type_rejected(self) -> None:
        for bad_value in ("2024-01-01", 12345, {}, [], object()):
            with self.subTest(bad_value=bad_value):
                self.assertFalse(_is_recheck_order_age_within_limit(bad_value))

    def test_timezone_naive_recent_is_accepted(self) -> None:
        naive_recent = datetime.utcnow() - timedelta(hours=1)
        self.assertTrue(_is_recheck_order_age_within_limit(naive_recent))

    def test_timezone_naive_too_old_is_rejected(self) -> None:
        naive_old = datetime.utcnow() - timedelta(hours=config.RECHECK_ORDER_MAX_AGE_HOURS + 1)
        self.assertFalse(_is_recheck_order_age_within_limit(naive_old))

    def test_aware_recent_is_accepted(self) -> None:
        recent = datetime.now(timezone.utc) - timedelta(hours=1)
        self.assertTrue(_is_recheck_order_age_within_limit(recent))

    def test_aware_too_old_is_rejected(self) -> None:
        old = datetime.now(timezone.utc) - timedelta(hours=config.RECHECK_ORDER_MAX_AGE_HOURS + 1)
        self.assertFalse(_is_recheck_order_age_within_limit(old))

    def test_just_under_limit_is_accepted(self) -> None:
        # Use a small margin under the limit rather than an exact boundary --
        # an exact `now - max_age_hours` value is inherently flaky because a
        # few microseconds elapse between computing it and calling the
        # function under test, which would push it just over the limit.
        just_under_limit = datetime.now(timezone.utc) - timedelta(
            hours=config.RECHECK_ORDER_MAX_AGE_HOURS
        ) + timedelta(seconds=5)
        self.assertTrue(_is_recheck_order_age_within_limit(just_under_limit))

    def test_just_over_limit_is_rejected(self) -> None:
        over_limit = datetime.now(timezone.utc) - timedelta(
            hours=config.RECHECK_ORDER_MAX_AGE_HOURS, seconds=1
        )
        self.assertFalse(_is_recheck_order_age_within_limit(over_limit))

    def test_far_future_is_rejected(self) -> None:
        far_future = datetime.now(timezone.utc) + timedelta(hours=5)
        self.assertFalse(_is_recheck_order_age_within_limit(far_future))

    def test_small_clock_skew_future_is_still_accepted(self) -> None:
        """A tiny amount of future skew (e.g. clock drift) should not be
        treated the same as a clearly-impossible future timestamp."""
        slight_future = datetime.now(timezone.utc) + timedelta(seconds=30)
        self.assertTrue(_is_recheck_order_age_within_limit(slight_future))

    def test_non_utc_aware_timezone_is_normalized_correctly(self) -> None:
        """A timezone-aware datetime in a non-UTC offset must be normalized
        (not misinterpreted) before the age comparison."""
        from datetime import timezone as tz

        plus_five_thirty = tz(timedelta(hours=5, minutes=30))
        # 1 hour ago in IST is still recent in absolute (UTC) time.
        recent_ist = datetime.now(plus_five_thirty) - timedelta(hours=1)
        self.assertTrue(_is_recheck_order_age_within_limit(recent_ist))

    def test_never_raises_on_pathological_datetime(self) -> None:
        """datetime.max has no further headroom for tzinfo normalization in
        some paths -- the helper must catch this and reject, never raise."""
        try:
            result = _is_recheck_order_age_within_limit(datetime.max)
        except Exception as error:  # pragma: no cover - failure path
            self.fail(f"_is_recheck_order_age_within_limit raised {error!r} instead of returning False")
        self.assertFalse(result)


if __name__ == "__main__":
    unittest.main()
