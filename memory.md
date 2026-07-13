# MEMORY — PRESIDENT / MIKO BOT

> Last updated: 13 July 2026

---

## Completed work

### PART 1 — Admin order reporting commands

Added three staff-only commands: `/id`, `/amount`, `/ord`.

**Files changed:**
- `database/orders.py` — added six new reporting functions:
  `_order_date_range_query`, `list_orders_in_range`, `count_orders_in_range`,
  `total_amount_in_range`, `amount_breakdown_in_range`, `list_order_ids_in_range`.
- `plugins/order_reports.py` — new plugin with all command handlers and callbacks.

**Design decisions:**
- Callback data uses compact `DDMMYYYY` (8-char) date tokens; example:
  `rpt:id:13072026:13072026:0` (29 chars) — well within Telegram's 64-byte limit.
- Every callback handler re-checks `is_staff()` independently of the original command.
- Page size: 8 orders per page.
- All dynamic values HTML-escaped via `safe_text()`.

---

### PART 2 — Repeat premium purchase: channel access delivery cycles (13 July 2026)

Fixed the critical bug where a user who re-purchases after expiry/removal gets no
new channel invite link because the old revoked access record blocked delivery,
plus a set of related correctness issues found in the same review pass:

**Reporting correctness (`database/orders.py`, `plugins/order_reports.py`,
`config.py`, `database/db.py`):**
- Report queries now filter `status == "paid"` and use `paid_at` (not
  `created_at`/`fulfilled`) with a half-open `[start, end)` range, replacing the
  old inclusive `created_at <= 23:59:59` cutoff which could double-count or
  drop boundary orders and diverged `/id` vs `/amount` totals (`fulfilled`-only
  vs. all-status).
- Date-range boundaries are computed in a configurable local timezone
  (`config.REPORT_TIMEZONE`, default `Asia/Kolkata`) and converted to UTC,
  rather than treating "today" as a UTC calendar day.
- `/amount` breakdown groups by `product_id`/`plan_id`, not display name —
  two differently-IDed products/plans that happen to share a name no longer
  merge into one row.
- `/id` pagination clamps out-of-range pages and now returns the clamped page
  to all three call sites (list/refresh/page), instead of using the original
  possibly-out-of-range value after only clamping internally.
- `rpt:noop` callback gained the missing `is_staff()` check.
- `_send_error` now uses the handler's own `client` argument instead of the
  private `callback_query.message._client` attribute.
- `/amount`'s oversized-block chunking now splits on line boundaries instead
  of silently dropping a product block that alone exceeds the message-size
  limit.
- `list_order_ids_in_range` streams via an async cursor instead of capping at
  a fixed `to_list(length=...)`, so large exports are no longer truncated.

**Channel access delivery cycles (`database/channel_access.py`,
`services/channel_service.py`, `services/channel_sweep.py`):**
- Replaced the old "reset a terminal record on renewal" patch with an
  explicit delivery-cycle model: every access record has `cycle_order_id`
  (which order currently owns it). `deliver_product_channel_access()` compares
  the incoming `order_id` to `cycle_order_id` — same order resumes the cycle
  (and must redeliver even from a terminal status, not no-op); a different
  order calls `start_new_cycle()`, which archives the old record, rotates
  `access_id` (so old "Click Here To Approve" buttons stop resolving), and
  resets all delivery/invite/approval/revocation state.
- Added a short-lived delivery claim
  (`acquire_delivery_claim`/`release_delivery_claim`, default 120s TTL) so a
  webhook-triggered delivery and a sweep retry racing the same record cannot
  both create invite links / send duplicate messages.
- Replaced the old "swallow every unban error" behavior with a ban-status
  check via `get_chat_member()` before ever calling `unban_chat_member`.
  `ChatAdminRequired`/`PeerIdInvalid` now fail closed (`permission_error`,
  blocks delivery) instead of being logged and ignored; `FloodWait`/other RPC
  uncertainty is now persisted as a retryable `delivery_failed` state instead
  of assuming "not banned" and continuing.
- `deliver_channel_access()` (the old public single-shot delivery function)
  no longer exists as a separate public entry point; its link/message logic
  was extracted into an internal `_deliver_link_and_message()` helper.
  `deliver_product_channel_access()` is now the only entry point for both
  payment fulfillment (`services/premium_service.py`, unchanged — it already
  passed `order_id`) and the retry sweep.
- `channel_sweep._retry_one_delivery()` previously called the link/message
  logic directly, bypassing the ban-check and cycle logic entirely, and never
  passed an order id. It now calls the canonical
  `deliver_product_channel_access(..., order_id=record["cycle_order_id"])`.

---

## Tests executed

A real automated test suite now exists at `tests/` (added 13 July 2026), using
`pytest` + `pytest-asyncio` + `mongomock_motor` (an in-memory Motor-compatible
client — no real MongoDB) and a hand-written fake `pyrogram.Client` stand-in
(no real Telegram). Dev-only dependencies are pinned in `requirements-dev.txt`
(not `requirements.txt`, since they are not needed to run the bot).

To run:
```
cd President
python3 -m venv .venv && PIP_USER=0 .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest -q
```
Result at commit time: **23 passed, 0 failed.**

Coverage: reporting date-range/timezone/half-open-boundary correctness,
paid-only + `paid_at` filtering, deterministic sort tiebreaker, `product_id`
breakdown grouping, unbounded ID-export streaming, `/id` page clamping,
`rpt:noop` staff gating, `_send_error`'s client parameter, cycle-order-id
seeding on creation, `start_new_cycle` access-id rotation + state reset +
history archival, delivery-claim mutual exclusion and expiry-based
re-acquisition, ban-check-before-unban outcomes (permission error fails
closed; confirmed-not-banned skips the unban call; confirmed-banned unbans
then delivers), same-order resume redelivering after a terminal status,
different-order-id starting a new cycle and revoking the old invite link,
genuine same-order no-op when already delivered, a held delivery claim
blocking a concurrent duplicate attempt, and the sweep's retry path calling
the canonical helper with the record's `cycle_order_id`.

Also run: `python3 -m compileall -q .` — PASS (whole tree, including `tests/`).

**Not tested:** no real Telegram API calls and no real MongoDB were used —
`get_chat_member`/`unban_chat_member`/`create_chat_invite_link`/
`revoke_chat_invite_link`/`send_message` are exercised only against the fake
`_FakeClient` in `tests/test_channel_service_delivery.py`, not live Telegram.
Live-environment behavior (actual Telegram permission errors, actual
`Asia/Kolkata` DST-free but real-world clock behavior, actual Mongo index
performance) has not been verified end-to-end.

---

## Important decisions

1. **Report date boundaries**: local-timezone midnight-to-midnight
   (`config.REPORT_TIMEZONE`, default `Asia/Kolkata`), converted to UTC,
   half-open `[start, end)`. Verified `zoneinfo.ZoneInfo("Asia/Kolkata")`
   resolves correctly in this environment without needing an extra `tzdata`
   package.
2. **Report queries use `status == "paid"` + `paid_at`**, not `fulfilled` +
   `created_at`, for count/list/total/breakdown — one consistent definition
   of "a paid order in this range" across all three commands.
3. **Amount grouping**: by `product_id`/`plan_id` (with display name tracked
   separately for rendering) — not by display name — so price-version
   changes or same-named products/plans never merge.
4. **Delivery cycles over ad-hoc reset**: `cycle_order_id` explicitly names
   which order owns the current state, rather than inferring "is this
   stale?" from status alone. This also naturally handles same-order retries
   correctly (must redeliver from any status) vs. renewals (must start over).
5. **`access_id` rotation on renewal** is the invalidation mechanism for old
   approval buttons — no separate "invalidated" flag needed, since
   `handle_approve_callback` already looks up strictly by `access_id`.
6. **Delivery claim is a lease, not a lock with explicit unlock recovery** —
   a crashed holder's claim simply expires after its TTL and can be
   re-acquired; `release_delivery_claim` is best-effort and failures there are
   not fatal.
7. **`deliver_channel_access` removed as a public entry point** — having two
   ways to trigger delivery (one with cycle/claim/ban-check logic, one
   without) was the root cause of the sweep retry bypassing all of it.
8. **No `only_if_banned` param**: Pyrogram 2's `unban_chat_member` has no such
   flag; the ban check is done manually via `get_chat_member()` first.
9. **Callback namespace**: `rpt:*` — does not collide with any existing
   namespace.

---

## Remaining issues

- CRITICAL (pre-existing, not touched in this pass): expiry sweep can starve
  after 500 memberships (brain.md §16).
- HIGH (pre-existing, not touched in this pass): expired membership not
  marked as `expired` in DB.
- HIGH (pre-existing, not touched in this pass): history archive elsewhere in
  the expiry sweep (not the renewal path) may still use a stale
  pre-revocation document — only the renewal/cycle path's archival (now via
  `start_new_cycle`) was fixed in this pass.
- No live Telegram or MongoDB integration test was performed — see "Not
  tested" above.
