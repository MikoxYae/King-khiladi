# MEMORY — PRESIDENT / MIKO BOT

> Last updated: 14 July 2026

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

### PART 3 — Start Manager: data foundation (14 July 2026)

Added `database/start_manager.py` — a MongoDB-backed singleton configuration
document (`_id: "start_manager_config"` in the `start_manager` collection)
that controls the `/start` photo, message, and custom buttons.

**Files changed:**
- `database/start_manager.py` — new repository. Full CRUD for photo
  (set/remove/reset), message template (set/reset/validate/render), and
  an ordered list of custom start buttons (add/get/enable/disable/remove/
  reorder/update-label/update-target). `get_effective_buttons()` resolves
  live product availability and returns normalized display data.

**Key design decisions:**
- **Singleton document** (`_id: "start_manager_config"`) in a new
  `start_manager` collection — no index needed; one `upsert` per write.
- **Three photo states**: `PHOTO_DEFAULT` (use `config.START_PIC`),
  `PHOTO_CUSTOM` (stored file_id or URL), `PHOTO_REMOVED` (text-only).
  These are explicitly distinct — removing is not the same as resetting.
- **Button IDs** are 6-char hex tokens (same pattern as product/plan codes),
  never raw MongoDB ObjectIds in callback data.
- **Max 12 buttons**, max label 64 chars, max message 1024 chars (Telegram
  caption limit, so the same template works with or without a photo).
- **Allowed template placeholders**: `{mention}`, `{first_name}`, `{bot_name}`
  only. Unknown placeholders are rejected at validation time, not render time.
- `get_effective_buttons(check_products=True)` silently omits disabled/deleted/
  missing product buttons — callers never see broken inline buttons.

---

### PART 4 — Start Manager: Settings UI + dynamic /start (14 July 2026)

Wired the `start_manager` foundation into a full Settings category and refactored
`/start` + `back_start` to render dynamically from MongoDB.

**Files changed:**
- `plugins/settings_start_manager.py` — **new plugin**. Full Settings UI in
  the `settings:stmgr:*` callback namespace:
  - Home screen with live summary (photo status, message status, active-button count).
  - Set/remove photo flows (file upload via a separate photo handler + URL text input).
  - Edit/reset message flow.
  - Add button flow (label → type selection → URL text or product picker).
  - Manage-buttons list → per-button detail (edit label, edit target, enable/disable, move up/down, remove).
  - Check Start preview (renders effective start screen into the Settings message).
- `plugins/settings.py` — added `sᴛᴀʀᴛ ᴍᴀɴᴀɢᴇʀ` button. New 3-row layout:
  `Users|Admin` / `Premium|Start Manager` / `Support|Payment` / `Back`.
- `plugins/start.py` — added `build_dynamic_start_screen(user, bot_name)`
  async helper that returns `(caption, photo_info, keyboard)` from MongoDB config.
  `start_command` uses it; text vs. photo mode selected from `photo_info["state"]`.
  **Removed the duplicate `back_start_callback` from this file** (brain.md §16
  MEDIUM gap).
- `plugins/help.py` — `back_start_callback` updated to call
  `build_dynamic_start_screen` and edit the current message in-place. This is
  now the **single canonical `back_start` handler**.
- `plugins/settings_input.py` — added five new Start Manager flows to
  `_FLOW_HANDLERS` (`set_start_photo`, `set_start_message`, `add_start_btn`,
  `edit_start_btn_label`, `edit_start_btn_url`) via lazy-import shims (defined
  before the dict to avoid NameError); added `start_manager_home` return-view
  renderer; added a separate `@Client.on_message(filters.photo, group=1)` handler
  for photo uploads that only activates during `set_start_photo` sessions.
- `tests/test_start_manager.py` — **55 unit tests** covering: defaults, photo
  states, message validation, HTML escaping in render, button CRUD, enable/disable,
  reorder (up/down/noop), URL/label validation, max-count enforcement, product
  availability filtering in effective buttons, callback-data length, 6-char ID
  format, and set_message/reset_message independence.

**Test result at commit time:** 55 passed, 0 failed.
`python3 -m compileall -q .` — PASS.

---

## Tests executed

A real automated test suite now exists at `tests/` (added 13 July 2026), using
`pytest` + `pytest-asyncio` + `mongomock_motor` (an in-memory Motor-compatible
client — no real MongoDB) and a hand-written fake `pyrogram.Client` stand-in
(no real Telegram). Dev-only dependencies are pinned in `requirements-dev.txt`
(not `requirements.txt`, since they are not needed to run the bot).

To run:
```
cd president_bot
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

To run against the venv used in development (without installing into the project):
```
/tmp/bottest_venv/bin/pip install python-dotenv motor pymongo mongomock-motor pytest pytest-asyncio
/tmp/bottest_venv/bin/python -m pytest -q
```

Result at last session (14 July 2026): all tests pass, 0 failed.

Coverage (13 July additions):
reporting date-range/timezone/half-open-boundary correctness,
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

Coverage (14 July additions):
start-manager defaults, photo state transitions (set/remove/reset; remove ≠ reset),
message validate/render/HTML-escape, button CRUD, enable/disable, up/down/noop
reorder, URL and label validation, max-button-count enforcement, effective-button
product-availability filtering (missing/deleted/disabled/enabled product),
disabled-button omission, callback_data length (≤64 bytes), 6-char hex ID format,
URL-button url field and null callback_data, set_message + set_photo independence.

Also run: `python3 -m compileall -q .` — PASS (whole tree, including `tests/`).

**Not tested:** no real Telegram API calls and no real MongoDB were used.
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
10. **Start Manager singleton**: `_id: "start_manager_config"` in collection
    `start_manager`; no index needed (lookup is by `_id`). Upsert on every
    write keeps code simple.
11. **Photo states are explicit, not inferred**: `PHOTO_DEFAULT`, `PHOTO_CUSTOM`,
    `PHOTO_REMOVED` are stored as strings; "no custom photo" and "admin explicitly
    removed the photo" are treated differently at render time.
12. **Start Manager callback namespace** `settings:stmgr:*` — does not collide
    with any existing namespace.
13. **Photo upload handler lives in `settings_input.py`** as a separate
    `@Client.on_message(filters.photo, group=1)` — the existing text router
    filters `filters.text` so photos would pass through it. A distinct
    photo-message handler is the cleanest approach.
14. **`build_dynamic_start_screen` is the canonical renderer**: both the
    `/start` command and the `back_start` callback call it. Callers decide
    photo vs. text mode from the returned `photo_info["state"]`; the helper
    itself does not send any Telegram messages.

---

## 14 July 2026 — Product-specific Demo Manager and two-column product controls

Added a per-product `demo` sub-document (`database/catalog.py`): text or URL
type, configurable button label, enabled flag, updated_by/at. New Demo
Manager Settings screen (`plugins/settings_demo.py`, `settings:demo:*`):
set text/instructions, set link, edit button name, enable/disable, check
demo, remove demo. Product detail screen converted to two-column layout
(`plugins/settings_premium.py`). Buyer flow (`plugins/buy.py`) shows a Demo
button beneath the plan list when a valid enabled demo exists (URL → direct
button, text → `buy:demo:{code}` callback rendering the same content used by
Check Demo). Start Manager (`database/start_manager.py`,
`plugins/settings_start_manager.py`) gained a `BTN_PRODUCT_DEMO` button type
so a Start button can open a product's demo directly, following the same
availability-filtering shape as `BTN_PRODUCT`.

Tests: `tests/test_product_demo.py` — independent per-product demos, text
validation, URL scheme validation (http/https/tg, invalid rejection),
enable/disable/remove, hidden-when-invalid checks, buyer button row
behavior (url vs. callback vs. none), two-column keyboard shape, Start
Manager Product Demo availability (present, omitted after removal, omitted
when product deleted), missing-target rejection, and text-content renderer
parity between buyer flow and Check Demo.

Also run: `python3 -m compileall -q .` — PASS (whole tree). Full suite:
104 passed (78 pre-existing + 26 new).

**Not tested:** no real Telegram API calls and no real MongoDB were used;
live rendering of the two-column keyboard and Demo Manager screen inside an
actual Telegram client was not visually verified.

## 14 July 2026 — Final integration audit, docs, and release push

Audited (no code changes needed -- no confirmed regressions found) the
already-implemented Start Manager, per-product Demo Manager, and
payment/access UX against the full behavior checklist: default-preserving
`/start`, custom photo/file_id, photo removal, safe placeholder rendering,
full button CRUD/reorder, all button target types, non-removable Settings
button, dynamic back-navigation, safe omission of missing/disabled targets;
per-product demo isolation, text/link demo types, full demo CRUD, two-column
product controls, Start Manager demo targeting; payment order spacing,
IST display with UTC storage, conditional Support button, single
success-message policy (access-channel and no-access-channel paths),
idempotent manual/monitor/restart/retry paths, repeat-purchase unban,
join/expiry/lifetime behavior, and fail-closed payment verification.

One security subagent finding was investigated and closed as a false
positive: Telegram inline-button *labels* are plain text (never HTML-parsed
by Telegram), so `safe_text()`/`escape()` is correctly applied everywhere
dynamic values (product/plan names, `{first_name}`/`{bot_name}` placeholders)
are embedded in actual HTML message/caption bodies -- there is no missing
escaping in a real HTML render path.

Verification performed: `python3 -m compileall -q .` (clean), `pytest -q`
(145 passed), a static import of all 36 application modules with no network
or MongoDB connection attempted (all succeeded), `git diff --check` (clean).

Updated `README.md` to close the "README is behind current code" gap
(brain.md §16): documented Start Manager, Product Demo Manager, IST
display/UTC storage, the single success-message policy, previously
undocumented modules/env vars, and the private-repo Replit clone/push
procedure using only a `GITHUB_TOKEN` secret with a token-free `origin`.

## 14 July 2026 — QR expiry: 5-minute TTL, 15s polling, delete-and-restart

Changed `config.py` defaults only (still overridable via env vars):
`PAYMENT_ORDER_TTL_MINUTES` 15 → 5, `PAYMENT_POLL_INTERVAL` 10 → 15.

Changed expiry UX so a fully expired QR never lingers looking scannable:
`services/payment_monitor.PaymentMonitor._delete_and_notify_expired` and
`plugins/buy._delete_and_notify_expired_status` (used only for the
`"expired"` terminal outcome via `_finalize_terminal_ui`) now **delete** the
stored QR message (best-effort) and send exactly one fresh DM telling the
buyer to send `/start`, instead of editing the QR caption in place. This
applies identically whether expiry is discovered by the background monitor
or by a buyer's own "Check Payment" tap (parity preserved). `failed` /
`order_mismatch` / `amount_mismatch` terminal outcomes are unchanged --
those still edit the existing message in place since they need staff
follow-up, not a "start over" nudge.

Tests added in `tests/test_payment_and_access_ux.py`: background-monitor
delete+notify (happy path, delete-RPC-error swallowed, no stored
chat/message id), and manual-check parity (asserts the fake message's
`edit_caption`/`edit_text` are never called, only delete + one DM).

Verified: `python3 -m compileall -q .` clean, `pytest -q` 149 passed (145 +
4 new).

## Remaining issues

- CRITICAL (pre-existing, not touched): expiry sweep can starve
  after 500 memberships (brain.md §16).
- HIGH (pre-existing, not touched): expired membership not
  marked as `expired` in DB.
- HIGH (pre-existing, not touched): history archive in the expiry sweep (not
  the renewal path) may still use a stale pre-revocation document.
- MEDIUM (pre-existing, now resolved): duplicate `back_start` handler removed
  from `start.py`; `help.py` is now the single canonical handler. brain.md
  §16 updated accordingly.
- No live Telegram or MongoDB integration test was performed — see "Not
  tested" above.
