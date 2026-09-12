# PRESIDENT / MIKO BOT — REPLIT AGENT BRAIN

> **Last full source scan:** 13 July 2026  
> **Scanned source:** `President-main (1).zip`  
> **Purpose:** Read this file first before changing the project. It records the current architecture, behavior, safety rules, data model, handler map, and known gaps so an agent does not need to reread the entire repository for every small task.

---

## 0. Truth and reading order

Use this order whenever instructions conflict:

1. The user's newest explicit instruction.
2. This `brain.md` for architecture, invariants, and known issues.
3. The current source code for exact implementation details.
4. `README.md` only for setup guidance; parts of it are currently stale.

`brain.md` is a high-signal map, not permission to guess. Read only the target files listed in the task map below. Read additional source only when the requested change crosses a boundary or the current code differs from this file.

### Minimal task reading map

| Task | Read these files first |
|---|---|
| Add a normal user command | `brain.md`, `plugins/start.py`, `plugins/help.py`, the relevant `database/*.py` repository |
| Add an owner/admin command | Above + `database/admins.py`, `plugins/settings.py`, `plugins/_menu.py` |
| Change Buy/QR flow | `plugins/buy.py`, `database/orders.py`, `database/catalog.py`, `database/settings.py`, `services/qr_service.py` |
| Change payment verification | `services/payment_api.py`, `services/payment_verification.py`, `services/payment_monitor.py`, `database/orders.py`, `plugins/buy.py` |
| Change membership logic | `database/memberships.py`, `services/premium_service.py`, `database/orders.py` |
| Change product/plan settings | `plugins/settings_premium.py`, `database/catalog.py`, `plugins/settings_input.py`, `database/sessions.py` |
| Change product channel settings | `plugins/settings_channel.py`, `database/catalog.py`, `services/channel_service.py` |
| Change join approval/access delivery | `services/channel_service.py`, `plugins/channel_access.py`, `database/channel_access.py` |
| Change expiry/removal | `services/channel_sweep.py`, `database/channel_access.py`, `database/memberships.py` |
| Change Settings text-input UX | `plugins/_settings_flow.py`, `plugins/settings_input.py`, `database/sessions.py`, target `plugins/settings_*.py` |
| Change startup/background jobs | `miko.py`, `database/db.py`, target service |

---

## 1. Project identity

This is a **Python Telegram selling bot** named Miko/President.

- Runtime: Python 3.10+
- Telegram library: Pyrogram 2
- Database: MongoDB through Motor
- HTTP: `aiohttp` only for payment-provider requests
- QR generation: `qrcode` + Pillow
- Deployment target: Linux VPS
- Telegram transport: long polling
- Entry command: **`python3 miko.py`**
- Plugin loading: automatic from the `plugins/` directory
- Parse mode: HTML
- Command prefixes: `/`, `!`, `.`

### Never introduce without an explicit user request

- Node.js
- Flask, FastAPI, Django, Uvicorn, Gunicorn, or a web server
- Webhooks
- A second Telegram framework
- A second MongoDB client per module
- A global premium access channel
- Manual “mark paid” shortcuts
- A full UI rewrite while adding one command

---

## 2. Non-negotiable behavior rules

### UI and message flow

1. Preserve the existing small-caps Telegram UI style.
2. Escape every dynamic value inserted into HTML using `safe_text()` or the relevant safe helper.
3. Settings navigation must edit the same persistent bot message whenever possible.
4. Multi-step Settings input must store `menu_chat_id`, `menu_message_id`, and `return_view` in the MongoDB session.
5. Delete staff input messages best-effort, especially payment API keys.
6. Do not create duplicate success messages. Payment success currently edits the QR message or sends one fallback DM.
7. Callback query spinners must be answered using `safe_answer_callback()` or equivalent safe handling.
8. Do not casually rename existing callback namespaces; old inline buttons may still exist in Telegram chats.

### Authorization

1. `OWNER_ID` always has permanent full access.
2. Dynamic admins are stored in MongoDB.
3. Every sensitive handler must re-check `is_staff()` or `is_owner()` at execution time.
4. Only owner may add admins.
5. Owner cannot be removed or stored as a removable admin.
6. An admin cannot remove themselves.
7. Callback payloads are not authorization. Load server-side state and verify the caller.

### Product and channel isolation

1. Each product has its own optional `access_channel` sub-document.
2. There is no global access channel.
3. Product A and Product B must remain isolated.
4. All plans under a product inherit that product's configured access channel.
5. Changing one product's channel must not change another product.
6. A `channel_access` record snapshots the channel ID/title used for that entitlement.
7. Never put raw user ID, channel ID, product ObjectId, or membership ObjectId into access approval callback data. The current callback uses only an 8-character `access_id`.

### Orders, payment, and membership safety

1. Order product/plan/price/duration fields are immutable snapshots.
2. Fulfillment must use the order snapshot, not the current editable plan.
3. Premium activation must be idempotent.
4. Never activate from a status word alone.
5. A paid provider result must contain:
   - provider order ID that exactly matches the local order ID;
   - provider amount that exactly matches the order amount;
   - exact order ID and amount match; if a transaction reference is returned, it must not be reused.
6. Ambiguous or incomplete provider responses fail closed.
7. A single `txn_failure` is not terminal. Keep checking until expiry, then move unresolved cases to review.
8. No owner/admin command may directly set an order to paid. Provider verification remains mandatory.
9. Channel delivery failure must not roll back an activated membership.
10. A lifetime membership must never be downgraded by a later timed purchase.

### Security and privacy

1. Do not log invite links, payment API keys, MongoDB credentials, full order IDs, or full user identifiers where masking exists.
2. Use `mask_secret`, `mask_order_id`, and masked access/user helpers for logs.
3. `config.py` contains no default Telegram/Mongo credentials. Required secrets must come from environment variables and must never be logged or copied into docs.
4. Do not expose raw payment-provider response payloads containing user/payment data.

---

## 3. Current repository scan status

At the time of this scan:

- Original ZIP files: 40
- Python files: 36
- Python/Markdown source size: about 9,011 lines
- `python3 -m compileall -q .`: **PASS**
- Automated test suite in ZIP: **not present**
- Runtime Telegram/MongoDB integration test: **not performed**
- Scan environment lacked Pyrogram, Motor, and PyMongo, so import/startup execution was not possible here.
- `rules.md`: not present
- `memory.md`: not present
- `brain.md`: newly added by this scan

Do not claim runtime success from compile success alone. (13 July 2026 update:
a real `tests/` suite now exists — see the OPERATIONAL note in §16 — but it
still uses an in-memory mock database and a stubbed Pyrogram client, not a
live Telegram/MongoDB integration.)

---

## 4. Startup lifecycle

`miko.py` owns the full process lifecycle.

1. Load and validate config.
2. Connect to MongoDB with up to three sanitized retry attempts.
3. Create `MikoBot`, a Pyrogram `Client` with plugin autoloading.
4. Reuse `self.me` to populate bot identity.
5. Open one shared `PaymentApiClient` / `aiohttp.ClientSession`.
6. Reconcile paid-but-unfulfilled orders from an earlier crash.
7. Start `PaymentMonitor` background loop.
8. Start `ChannelAccessSweep` background loop.
9. Send optional startup log.
10. Wait for SIGINT/SIGTERM.
11. Stop channel sweep, payment monitor, HTTP session, Telegram client, then MongoDB.

Important runtime attributes on `MikoBot`:

- `bot_id`
- `bot_username`
- `bot_name`
- `payment_api_client`
- `payment_monitor`
- `channel_access_sweep`
- `log`

Do not open a new HTTP session inside each payment check.

---

## 5. File map

### Root

- `miko.py` — application entry point and background-service lifecycle.
- `config.py` — environment settings, defaults, validation, payment timing, channel sweep interval, paid-status allow-list.
- `utils.py` — HTML safety, mention building, maintenance helper, masking, positive user-ID parsing.
- `requirements.txt` — pinned Python dependencies.
- `.env.example` — deployment environment template.
- `README.md` — setup documentation; currently missing some newer features/files.

### `database/`

- `db.py` — one shared Motor client, MongoDB indexes.
- `users.py` — registration/profile data from `/start`, user count.
- `admins.py` — dynamic admin repository and staff checks.
- `settings.py` — singleton runtime settings: support, payment values, enabled flag.
- `catalog.py` — products, plans, soft deletion, product-specific access channel, product-specific `demo` sub-document (text/URL demo CRUD + validation).
- `orders.py` — order snapshots, payment state machine, polling/review fields, atomic claiming; also contains `list_orders_in_range`, `count_orders_in_range`, `total_amount_in_range`, `amount_breakdown_in_range`, `list_order_ids_in_range` for admin reporting.
- `memberships.py` — active/lifetime checks, atomic activate-or-extend, user stats.
- `sessions.py` — MongoDB-backed Settings FSM with TTL.
- `channel_access.py` — access entitlement snapshots, delivery/join/approval/revocation state; `cycle_order_id`/`cycle_started_at`/`cycle_updated_at` identify which paid order owns the current delivery cycle; `start_new_cycle()` retires the old cycle (archives + rotates `access_id`) when a different order pays for the same membership+channel; `acquire_delivery_claim()`/`release_delivery_claim()` provide a short-lived lease so concurrent delivery attempts (webhook vs. sweep retry) cannot double-deliver.

### `services/`

- `qr_service.py` — UPI URL and in-memory QR PNG.
- `payment_api.py` — shared provider client and fail-closed response parser.
- `payment_verification.py` — single pure evidence-verification source of truth.
- `payment_monitor.py` — pending/review polling, expiry, retry, fulfillment, crash recovery.
- `premium_service.py` — order snapshot to membership fulfillment, then channel delivery attempt via `deliver_product_channel_access`.
- `channel_service.py` — channel validation, invite link, access message, approval callback logic. `deliver_product_channel_access()` is now the **only** entry point (payment fulfillment paths and the retry sweep both call it): it resolves same-order-resume vs. new-cycle via `cycle_order_id`, holds a delivery claim for the duration of the attempt, verifies ban status via `get_chat_member()` before ever calling `unban_chat_member` (fails closed on `ChatAdminRequired`/`PeerIdInvalid`, retries on `FloodWait`/other RPC uncertainty), then delegates to the internal `_deliver_link_and_message()` helper for the idempotent invite-link + message step. There is no longer a public `deliver_channel_access()` — do not add new direct callers of the internal helper.
- `channel_sweep.py` — expiry sweep, channel removal, invite revocation, delivery retries. `_retry_one_delivery()` calls `deliver_product_channel_access(..., order_id=record["cycle_order_id"])` — never call the internal link/message helper directly from here.

### `plugins/`

- `_menu.py` — safe menu/callback helpers; no handlers.
- `_settings_flow.py` — persistent Settings message helpers; no handlers.
- `start.py` — `/start` and start menu.
- `help.py` — `/help` and help menu.
- `buy.py` — product/plan/QR/manual payment check and owner `/recheckorder`.
- `channel_access.py` — Telegram join-request event + approval callback handler.
- `order_reports.py` — staff-only `/id`, `/amount`, `/ord` report commands with inline keyboard callbacks (`rpt:*` namespace).
- `settings.py` — `/settings` and settings home.
- `settings_users.py` — user statistics.
- `settings_admins.py` — add/list/remove admins.
- `settings_premium.py` — product/plan creation, edit, toggle, soft delete.
- `settings_channel.py` — per-product channel configure/test/remove.
- `settings_demo.py` — **new (14 July 2026)**. Per-product Demo Manager: set text/instructions or link, edit button label, enable/disable, check demo, remove. Callback namespace: `settings:demo:*`. Shares `render_demo_content()` with the buyer-facing `buy:demo:*` handler so Check Demo and the real buyer output can never diverge.
- `settings_support.py` — support contact.
- `settings_payment.py` — VC Gateway UPI/payee/API key/payment toggle.
- `settings_input.py` — central text router, `/cancel`, inline cancel. Also owns the separate `filters.photo` handler for Start Manager photo uploads (group 1).
- `settings_start_manager.py` — **new (14 July 2026)**. Full Settings UI for the Start Manager: home, photo flow, message flow, button CRUD. Callback namespace: `settings:stmgr:*`.

---

## 6. Current commands

All configured prefixes work unless a handler intentionally differs.

| Command | Audience | Current behavior |
|---|---|---|
| `/start` | Private users | Saves/updates user, sends start photo/text, Buy + Help; Settings button for staff |
| `/help` | Private users | Shows current help text and Back button |
| `/settings` | Owner/admin | Opens Settings panel; clears stale input session |
| `/cancel` | Owner/admin during active Settings flow | Clears the FSM and returns to the saved parent view |
| `/recheckorder <order_id>` | Owner only | Moves an eligible recent `failed + txn_failure` order to `review`; never marks it paid |
| `/id [DD-MM-YYYY [DD-MM-YYYY]]` | Owner/admin | Paginated detailed order report for a date or date range (today if omitted). Buttons: PREV/PAGE/NEXT, EXPORT ALL, AMOUNT, REFRESH, CLOSE |
| `/amount [DD-MM-YYYY [DD-MM-YYYY]]` | Owner/admin | Product/plan/duration/price breakdown of fulfilled orders for a date or range |
| `/ord [DD-MM-YYYY [DD-MM-YYYY]]` | Owner/admin | List all order IDs for a date or range; auto-exports to .txt file when too large |

There is currently **no `/myplan` or membership-list command** in this ZIP.

### Handler note

`settings_input_router` runs in message handler group 1 and ignores command-like text. Normal command handlers can therefore be added in the standard group without being swallowed by an active Settings session.

---

## 7. Callback namespaces

Keep these namespaces stable unless migration/backward compatibility is handled.

- `buy:*`
- `pay:check:{lookup_code}`
- `open_help`
- `back_start`
- `settings:*`
- `settings:premium:*`
- `settings:channel:*`
- `settings:demo:*` ← added 14 July 2026 (Demo Manager UI)
- `buy:demo:{product_code}` ← added 14 July 2026 (buyer text-demo preview)
- `settings:admins:*`
- `settings:payment:*`
- `settings:support:*`
- `settings:stmgr:*` ← added 14 July 2026 (Start Manager UI)
- `settings:flow:cancel`
- `chaccess:approve:{access_id}`

Identifiers are deliberately short:

- Product code: 6 lowercase hex characters
- Plan code: 6 lowercase hex characters
- Order lookup code: 8 lowercase hex characters
- Channel access ID: 8 lowercase hex characters

Telegram callback data is limited. Do not replace these with long ObjectId strings or compound identity payloads.

---

## 8. User purchase flow

1. `/start`
2. `buy:home` loads enabled, non-deleted products.
3. `buy:product:{product_code}` loads enabled plans for that product.
4. `buy:plan:{plan_code}` re-loads product/plan from MongoDB and checks payment configuration.
5. Reuse an existing non-expired pending order for the same user/product/plan, or create a new order.
6. Order stores immutable product/plan/price/duration snapshots.
7. Generate UPI URL and QR in memory.
8. Send QR caption with order details, expiry, Check Payment, and optional Support.
9. Store QR message chat/message IDs in the order.
10. Payment may be checked by:
    - background `PaymentMonitor`, or
    - user pressing `pay:check:{lookup_code}`.
11. Both paths use the same `evaluate_payment_evidence()` logic.
12. Successful claim changes order to `paid` and calls `fulfill_paid_order()`.
13. Membership is activated/extended atomically.
14. Order is marked `fulfilled=True`.
15. Product access channel is loaded and access delivery is attempted.
16. User sees one payment activation result, normally by editing the QR message.

---

## 9. Payment state machine

### Main order statuses used by code

- `pending`
- `review`
- `paid`
- `expired`
- `failed`
- `order_mismatch`
- `amount_mismatch`

`fulfilled` is currently a Boolean field, not the normal final `status` value used by runtime queries. The top comment in `database/orders.py` mentions a `fulfilled` status, but the implementation keeps `status="paid"` and sets `fulfilled=True`. Treat the implementation as current truth unless a migration is explicitly requested.

### Provider outcomes normalized by `PaymentStatusResult`

- `paid`
- `pending`
- `failed`
- `not_found`
- `error`

### Paid evidence rules

A recognized paid status is only the first gate. The following are mandatory:

1. exact matching order ID;
2. exact matching amount using `Decimal`;
3. if the gateway returns a transaction reference, it must not be used by another order;
4. optional currency, when present, must be INR.

VC Gateway may return only `SUCCESS`. The client binds missing echoed order/amount fields to the exact authenticated request values (`order_id` + `amount`); any explicit mismatch is rejected.

### `txn_failure` policy

- Record the provider failure streak.
- Keep the order pending and retry.
- At order expiry, unresolved failure/provider errors move to `review`.
- Review rechecks continue only within an immutable grace window.
- `/recheckorder` can create a fresh review window only for a recent owner-selected legacy `failed + txn_failure` order.

### Provider contract warning

VC Gateway uses `GET /payment_api.php` with `api_key`, `order_id`, and `amount`. Runtime status handling accepts SUCCESS/PENDING/FAILED/INVALID/NOT_FOUND plus normalized compatibility variants used by the reference implementation. Do not add unrelated success statuses without confirming a real provider response.

---

## 10. Membership model

One membership document is unique per:

- `user_id`
- `product_id`

Important fields:

- product and latest plan snapshot labels/codes
- `status`
- `started_at`
- `expires_at`
- `is_lifetime`
- `source_order_id`
- `last_order_id`
- `applied_order_ids`

### Activation/extension rules

- Same order replay is a no-op through `applied_order_ids`.
- Timed active membership extends from current `expires_at`.
- Expired/absent timed membership starts from current time.
- Lifetime purchase makes membership lifetime.
- Existing lifetime membership is never downgraded.
- Atomic MongoDB aggregation update prevents concurrent extension loss.

### Important current behavior

Expired timed memberships remain stored with `status="active"` and an `expires_at` in the past. `memberships.is_active()` correctly treats them as inactive, but the expiry sweep does not currently change or delete the membership document.

---

## 11. Product and plan model

### Product

Key fields:

- `code`
- `name`
- `button_text`
- `enabled`
- `deleted`
- `sort_order`
- audit timestamps/actor IDs
- optional `access_channel`

### Plan

Key fields:

- `code`
- `product_id`
- `name`
- `duration_days`
- `is_lifetime`
- `price`
- `currency="INR"`
- `enabled`
- `deleted`
- `sort_order`
- audit timestamps/actor IDs

Products/plans are soft-deleted so old orders and memberships retain references.

### Product access channel sub-document

Configured through Settings and validated against Telegram. It includes:

- `channel_id`
- `channel_title`
- optional `channel_username`
- bot invite permission flag
- bot restrict/remove permission flag
- validation timestamp

Channel input currently accepts a numeric `-100...` ID or a positive bare number that is converted to `-100...`. Usernames are intentionally rejected.

### Product demo sub-document ← added 14 July 2026

Optional `demo` field on a product, fully isolated per product (never shared
or inferred across products):

- `enabled` (bool)
- `type` — `"text"` or `"url"` (`catalog.DEMO_TYPE_TEXT` / `catalog.DEMO_TYPE_URL`)
- `content` — the instructions text, or the URL (`http://`, `https://`, or `tg://` deep link)
- `button_text` — configurable inline-button label, defaults to `catalog.DEMO_DEFAULT_BUTTON_TEXT`
- `updated_by` / `updated_at`

`catalog.has_valid_enabled_demo(product)` is the single pure check for
"does this already-fetched product doc have a usable demo" (enabled + valid
type + non-empty content). It does **not** check the product's own
`enabled`/`deleted` flags — callers (`plugins/buy.py`,
`database/start_manager.py`) gate on those separately, mirroring the
`access_channel` convention. Removing a demo only `$unset`s the `demo`
field; the product, its plans, access channel, orders, memberships, and
historical snapshots are untouched.

Buyer flow: `plugins/buy.py::buy_product_callback` appends one Demo button
row (URL demo → direct `url=` button; text demo → `buy:demo:{code}`
callback) beneath the plan list, only when a valid enabled demo exists, and
never an empty row otherwise.

Start Manager: `database/start_manager.BTN_PRODUCT_DEMO` lets a Start button
open a product's demo directly (URL or text), following the same
availability-filtering pattern as `BTN_PRODUCT` in `get_effective_buttons()`
— a disabled/removed demo or unavailable product safely omits the button at
render time rather than rendering broken.

---

## 12. Channel access lifecycle

### Intended flow

1. Premium fulfillment loads the product's current `access_channel`.
2. `deliver_product_channel_access()` finds/creates a per-membership + per-channel access record and resolves the delivery cycle: same `order_id` as `cycle_order_id` → resume; different `order_id` → `start_new_cycle()` (archive old record, rotate `access_id`, reset all state).
3. A short-lived delivery claim (`acquire_delivery_claim`/`release_delivery_claim`) is held for the rest of this attempt so a concurrent retry for the same record cannot run steps 4–7 twice.
4. Ban status is checked via `get_chat_member()`; `unban_chat_member` is only called when the user is confirmed `BANNED`. A permission failure here blocks delivery (`permission_error`, fail closed); other RPC uncertainty is retried later (`delivery_failed` + `next_delivery_retry_at`) rather than assumed safe.
5. Create an invite link with `creates_join_request=True`.
6. Timed link expiry equals the current membership expiry; lifetime link has no expiry.
7. Send one access message with:
   - Join Channel URL button
   - Click Here To Approve callback
   - optional Support URL
8. Join-request event looks up the record using the invite-link URL.
9. Wrong user is declined.
10. Correct request changes status to `join_requested`.
11. User presses approval button.
12. Server loads record by `access_id`, verifies caller and live membership, verifies bot permissions, then approves. A rotated `access_id` from a new cycle naturally invalidates any previously issued approval button (old `access_id` no longer resolves).
13. Access message is edited to the granted state.
14. Expiry sweep removes the user only when no other entitlement for the same channel remains, then retries delivery (if needed) through the same canonical `deliver_product_channel_access()` — not a direct link/message call — passing `order_id=record["cycle_order_id"]`.

### Access statuses

- `pending_delivery`
- `waiting_join_request`
- `join_requested`
- `approved`
- `expired`
- `revocation_pending`
- `revoked`
- `delivery_failed`
- `permission_error`

### Snapshots

A channel access record snapshots:

- membership ID
- user/product/plan identity and names
- channel ID/title
- membership start/expiry/lifetime state
- invite link metadata
- access-message reference
- join/approval/revocation timestamps

Do not silently rewrite old access records to a newly configured product channel.

---

## 13. Settings architecture

### Home categories

- Users
- Admin
- Premium
- **Start Manager** ← added 14 July 2026
- Support
- Payment

### FSM storage

Collection: `admin_sessions`

Key fields:

- `user_id`
- `flow`
- `step`
- `data`
- `menu_chat_id`
- `menu_message_id`
- `return_view`
- `expires_at`

One active session per staff user. TTL is controlled by `ADMIN_SESSION_TTL_MINUTES`.

### Current flow names

- `add_admin`
- `set_channel_id`
- `set_upi_id`
- `set_payee_name`
- `set_api_key`
- `add_product_name`
- `confirm_remove_product`
- `rename_product`
- `add_plan_name`
- `add_plan_duration`
- `add_plan_rate`
- `confirm_remove_plan`
- `edit_plan_name`
- `edit_plan_duration`
- `edit_plan_rate`
- `set_support_id`
- `set_start_photo` ← added 14 July 2026 (text URL step; photo upload handled by separate `filters.photo` handler)
- `set_start_message` ← added 14 July 2026
- `add_start_btn` ← added 14 July 2026 (multi-step: label → type → URL/product; type now also includes Product Demo)
- `edit_start_btn_label` ← added 14 July 2026
- `edit_start_btn_url` ← added 14 July 2026
- `set_demo_text` ← added 14 July 2026 (Demo Manager)
- `set_demo_url` ← added 14 July 2026 (Demo Manager)
- `edit_demo_label` ← added 14 July 2026 (Demo Manager)

When adding a new Settings input flow:

1. Start a session with the original menu message IDs.
2. Add its handler to `_FLOW_HANDLERS` in `plugins/settings_input.py`.
3. Delete user input best-effort.
4. Validate fail closed.
5. Edit the stored menu message.
6. Clear the session on success/cancel.
7. Add a stable `return_view` renderer.

---

## 14. MongoDB collections and indexes

### Collections

- `users`
- `admins`
- `settings`
- `products`
- `plans`
- `orders`
- `memberships`
- `admin_sessions`
- `channel_access`
- `channel_access_history`
- `start_manager` ← added 14 July 2026 (singleton: `_id: "start_manager_config"`; no index needed)

### Important indexes

- unique `users.user_id`
- unique `admins.user_id`
- unique product/plan short codes
- unique `orders.order_id`
- unique `orders.lookup_code`
- sparse unique `orders.payment_reference`
- unique membership `(user_id, product_id)`
- TTL `admin_sessions.expires_at`
- unique `channel_access.access_id`
- unique channel access `(membership_id, channel_id)`

Do not bypass repository modules with direct collection access in new plugins unless there is a strong, documented reason. `services/channel_sweep.py` currently has one direct membership query; new code should preferably add repository functions instead of spreading that pattern.

---

## 15. Safe extension points for upcoming commands

No new command was added during this scan. Use these existing APIs rather than duplicating logic.

### User membership/plan command

Useful existing APIs:

- `database.memberships.list_memberships(user_id)`
- `database.memberships.is_active(membership)`
- `database.settings.get_settings()`
- `database.settings.build_support_url(settings_doc)`
- `utils.safe_text()`

Be explicit whether to show active only or history. Current membership records remain stored after expiry.

### Order lookup/status command

Useful existing APIs:

- `database.orders.get_order_by_order_id()`
- `database.orders.get_order_by_lookup_code()`
- `utils.mask_order_id()` for logs

Never expose another user's order. Verify owner/admin or `order.user_id == caller_id`.

### Access resend/recovery command

Do not implement by merely calling `deliver_channel_access()` on a revoked existing record. The current renewal/revocation bug described below must be fixed first with a clear state reset/new-generation design.

### Standard new command shape

```python
@Client.on_message(
    filters.private
    & filters.command(["commandname"], prefixes=config.COMMAND_PREFIXES)
)
async def command_handler(client: Client, message: Message) -> None:
    ...
```

Then:

- validate `message.from_user`;
- apply maintenance/staff policy consistently;
- load server-side data;
- escape dynamic text;
- keep the existing UI style;
- catch expected DB/RPC errors without leaking secrets;
- update `/help`, `README.md`, and this command table;
- avoid duplicate decorator filters.

---

## 16. Verified known gaps and risks

These are findings from the current source scan. Do not silently fix them as part of an unrelated command. Fix them deliberately with tests.

### RESOLVED — renewed/re-purchased channel access can remain revoked or stale

> Fixed 13 July 2026. See `memory.md` for the exact change list and tests.

Files:

- `database/channel_access.py`
- `services/channel_service.py`
- `services/channel_sweep.py`

Fix summary: delivery is now cycle-aware. Each access record tracks
`cycle_order_id` (the order that owns its current delivery cycle). A
`deliver_product_channel_access()` call with the *same* `order_id` resumes
the cycle — including re-delivering after a terminal status
(`revoked`/`expired`/`permission_error`), which is exactly the case this bug
described. A call with a *different* `order_id` starts a new cycle via
`start_new_cycle()`: the old record is archived, `access_id` is rotated
(invalidating old approval buttons), and all delivery/invite/approval/
revocation state resets. A short-lived delivery claim
(`acquire_delivery_claim`/`release_delivery_claim`) prevents a concurrent
retry (e.g. the sweep) from double-delivering while this is in flight.
`channel_sweep._retry_one_delivery()` now calls the same canonical helper
(previously it bypassed it and called the link/message step directly).

### CRITICAL — expiry processing can starve after 500 old memberships

File: `services/channel_sweep.py`

Cause:

- Sweep queries up to 500 expired memberships where `status="active"`.
- It never changes those membership statuses after cleanup.
- The same first batch can be selected forever.

Impact:

- With more than 500 expired memberships, later memberships may never be processed.
- This also conflicts with the desired database cleanup lifecycle.

Required future fix direction:

- Add a repository-level atomic membership expiry transition/marker.
- Paginate deterministically or process by indexed cursor.
- Ensure already-cleaned memberships do not monopolize every sweep.

### HIGH — expired membership is not removed/marked expired in database

Files:

- `database/memberships.py`
- `services/channel_sweep.py`

Current behavior:

- User is removed from the channel and access record is revoked.
- Membership remains `status="active"` with an old `expires_at`.

`is_active()` makes user-facing logic safe, but database state does not reflect expiry and is not removed. The user's required lifecycle includes automatic removal/cleanup in both channel and database, so this is incomplete.

Before fixing, decide whether the desired database action is:

- mark membership `expired` and retain history; or
- archive then delete.

Prefer an auditable state transition over destructive deletion unless the user explicitly requires deletion.

### HIGH — access-history archive uses a stale pre-revocation document

File: `services/channel_sweep.py`

Current sequence:

1. `mark_revoked(access_id)` updates MongoDB.
2. `archive_to_history(record)` receives the old in-memory record.

Impact:

- History can store `final_status="revocation_pending"`.
- `revoked_at` can be missing.

Reload the updated record or construct the final audit snapshot after revocation.

### RESOLVED — duplicate `back_start` callback handlers

> Fixed 14 July 2026 as part of the Start Manager dynamic-renderer refactor.

The duplicate `@Client.on_callback_query(filters.regex("^back_start$"))` handler
was removed from `plugins/start.py`. `plugins/help.py` is now the single
canonical handler. It calls `build_dynamic_start_screen()` from `start.py` and
edits the current message in-place.

### MEDIUM — maintenance behavior is inconsistent for dynamic admins

Files:

- `plugins/help.py`
- `plugins/buy.py`
- `utils.py`

`is_maintenance_blocked()` only knows that owner is exempt; dynamic admin lookup is async. `/start` and its Back handler add an `is_staff()` check, but Help and Buy guards do not. Therefore dynamic admins can be blocked in maintenance even though comments say staff are allowed.

Decide and enforce one policy across all entry points.

### MEDIUM — `permission_error` access records have no automatic recovery

Files:

- `database/channel_access.py`
- `services/channel_sweep.py`
- `services/channel_service.py`

If the bot loses channel permissions during approval/removal, records can become `permission_error`. The pending delivery retry query and expiry revocation query do not automatically recover this state after permissions are restored. A deliberate admin recovery flow may be needed.

### RESOLVED — README was behind current code

> Fixed 14 July 2026 as part of the final integration/documentation audit.

README now documents the previously-missing modules and settings, plus
Start Manager usage, the per-product Demo Manager, IST-display/UTC-storage
behavior, the single success-message policy, and the private-repo Replit
clone/push setup using only a `GITHUB_TOKEN` secret with a token-free
`origin`. Still do not use README as the sole architecture source -- this
file and `memory.md` remain the source of truth for invariants and gaps.

### OPERATIONAL — automated tests

A `tests/` suite (pytest + `mongomock_motor` for an in-memory Motor-compatible
database, no real MongoDB/Telegram) now covers the reporting-correctness and
channel-access-cycle fixes made 13 July 2026 — see `memory.md`. Run with
`pip install -r requirements.txt -r requirements-dev.txt && pytest -q` inside
this directory. Any further change to payment, renewal, approval, or expiry
must add/extend tests here before claiming completion — do not regress to
compile-only verification.

Minimum future test groups:

- payment parser and evidence matrix;
- pending/review/paid transitions;
- duplicate payment-reference rejection;
- idempotent order fulfillment;
- timed extension and lifetime non-downgrade;
- product channel isolation;
- join request wrong-user rejection;
- approval caller validation;
- renewal before expiry;
- repurchase after revocation;
- multiple entitlements to one channel;
- more than 500 expired memberships;
- restored channel permissions;
- Settings single-message behavior.

---

## 17. Things that are already implemented correctly and must be preserved

- One shared Motor client.
- MongoDB startup index creation.
- Sanitized MongoDB connection errors.
- One shared `aiohttp` session.
- Crash recovery for paid/unfulfilled orders.
- Atomic order claim.
- Atomic membership extension.
- Immutable order snapshots.
- Fail-closed payment evidence.
- Duplicate payment-reference defense.
- Manual/background payment check parity.
- `txn_failure` retry-to-review policy.
- Short callback-safe IDs.
- Product-specific access channel configuration.
- Wrong-user join request decline.
- Approval callback caller verification.
- Channel permission validation.
- Other-entitlement check before removing a user from a shared channel.
- Best-effort invite revocation and ban/unban removal.
- MongoDB-backed Settings FSM.
- Persistent single-message Settings flow.
- Best-effort deletion of sensitive input.
- HTML escaping and secret masking helpers.

Do not replace these mechanisms with simpler but less safe code.

---

## 18. Change protocol for Replit Agent

Before editing:

1. Read this file.
2. State the exact requested behavior and files likely affected.
3. Search for existing handlers/functions before creating new ones.
4. Check for callback/command filter collisions.
5. Preserve existing unrelated behavior.
6. Do not modify production/test credentials unless explicitly instructed.

During editing:

1. Reuse repositories/services.
2. Keep authorization server-side.
3. Keep payment fail closed.
4. Keep product channels isolated.
5. Keep Settings in one editable message.
6. Keep callbacks short and backward compatible.
7. Add focused comments only where the invariant is not obvious.

After editing:

1. Run `python3 -m compileall -q .`.
2. Run all available tests.
3. Add tests for the new behavior.
4. Search for duplicate handlers and stale callback names.
5. Review logs for possible secrets/full IDs.
6. Update `README.md` if user-facing commands/setup changed.
7. Update this `brain.md` command table, file map, flow, and known-gap status.
8. Record changed files and remaining issues in `memory.md` when that file is introduced.
9. Do not claim a live Telegram/Mongo success unless actually tested.

---

## 19. Current baseline summary for the next task

The bot currently supports:

- user registration and start/help menus;
- dynamic staff Settings;
- product and plan catalog;
- UPI QR checkout;
- automated and manual provider checking;
- fail-closed payment validation;
- membership activation/extension;
- per-product access channels;
- join-request approval through a user button;
- expiry channel removal and invite cleanup;
- owner recheck of eligible legacy failed orders;
- **staff admin order-reporting commands `/id`, `/amount`, `/ord` (added 13 Jul 2026)**;
- **repeat-purchase channel access fix: pre-delivery unban + stale-record reset (added 13 Jul 2026)**;
- **Start Manager: fully dynamic `/start` photo/message/buttons configurable from Settings (added 14 Jul 2026)**;
- **per-product Demo Manager: text/instructions or link demo, two-column product controls, buyer-flow Demo button, Start Manager Product Demo shortcut (added 14 Jul 2026)**.

### Key invariants added in the 14 Jul 2026 Demo Manager session

- A product's `demo` sub-document is fully isolated: `catalog.set_product_demo`/`remove_product_demo` always scope by `_id` and never touch another product's fields.
- `catalog.has_valid_enabled_demo(product)` only inspects the `demo` field itself; it is **not** a full availability check. Callers must still verify the product's own `enabled`/`deleted` state, exactly like the existing `access_channel` pattern.
- `plugins/settings_demo.render_demo_content()` is the **single canonical renderer** for text-demo body content. Both the buyer `buy:demo:{code}` handler and the admin "Check Demo" action call it, so preview and live buyer output can never diverge.
- Product detail keyboard (`settings_premium.build_product_detail_keyboard`) is now two columns (Rename|Enable-Disable, View Plans|Add Plan, Access Channel|Demo) plus two full-width rows (Remove Product, Back). Any new per-product action button should follow this row layout, not a new full-width row, unless there's an odd one out (which stays full-width at the end).
- `database/start_manager.BTN_PRODUCT_DEMO` follows the exact `BTN_PRODUCT` availability-filtering shape in `get_effective_buttons()` — do not special-case it differently or a stale product/demo target would render a broken Start button.

### Key invariants added in the 14 Jul 2026 session

- `build_dynamic_start_screen(user, bot_name)` in `start.py` is the **single canonical renderer** for the `/start` UI. Both `/start` and `back_start` call it. Do not add a third call site that assembles the start screen independently.
- `database/start_manager.py` is the **only** place that reads or writes the `start_manager` singleton document. Plugins must not access the `start_manager` collection directly.
- `get_effective_buttons()` must always be called for the live `/start` render; it filters out unavailable product buttons at call time. Callers must not cache the result across requests.
- The `back_start` callback now lives **only** in `help.py`. Do not re-add it to `start.py`.
- The Start Manager photo upload (file) and photo URL (text) are handled by two separate routes in `settings_input.py` — `settings_photo_router` (group 1, `filters.photo`) and the existing text router. The text-route handler for `set_start_photo` processes URL input only; it must not try to access `message.photo`.

### Key invariants added in the 13 Jul 2026 session

- `deliver_product_channel_access` is the **canonical entry point** for all payment-fulfillment channel delivery. It ensures the user is unbanned and any stale revoked/expired access record is reset before a new invite link is created.
- `deliver_channel_access` continues to be used by delivery retries in `channel_sweep.py` (no unban needed there — sweep has already removed the user cleanly).
- All report callbacks use the `rpt:` namespace; compact `DDMMYYYY` date tokens fit in Telegram's 64-byte callback-data limit.
- Order amount breakdowns always use the immutable `amount` stored on each order; current product prices are never used for historical reporting.
