# Miko Bot

A Telegram selling bot built with Python and Pyrogram, designed to run on a Linux VPS. Sells product/plan subscriptions with UPI QR checkout and fully automatic payment verification -- no web server, no manual order confirmation.

## Requirements

- Python 3.10 or newer
- MongoDB database (local or hosted, e.g. MongoDB Atlas)
- A Telegram API ID/hash (from https://my.telegram.org) and a bot token (from @BotFather)
- A UPI ID to receive payments and access to the configured payment-status API (set at runtime via `/settings`, not in `.env`)

## Project structure

```
Satyam/
├── miko.py                    Application entry point; also owns the payment monitor lifecycle
├── config.py                  Environment-based configuration and validation
├── utils.py                   Shared helpers (safe mention/text, masking, owner/maintenance checks)
├── requirements.txt           Python dependencies
├── .env.example                Placeholder environment variables
├── .gitignore
│
├── database/
│   ├── __init__.py
│   ├── db.py                  Async MongoDB connection manager (Motor) + index creation
│   ├── users.py                User CRUD
│   ├── admins.py               Dynamic admin management + staff permission checks
│   ├── settings.py             Global settings singleton (support contact, UPI/API key, enable flag)
│   ├── catalog.py               Product & plan repository (soft delete, short codes, per-product demo)
│   ├── orders.py                Order creation, atomic status transitions, due/expired queries
│   ├── memberships.py           Membership activation/extension + user stats
│   ├── sessions.py              MongoDB-backed FSM for multi-step admin text input
│   ├── start_manager.py         Dynamic /start config: photo, message template, button list
│   └── channel_access.py        Per-user channel access records, expiry/history snapshots
│
├── services/
│   ├── __init__.py
│   ├── qr_service.py            UPI URL building + in-memory QR PNG rendering
│   ├── payment_api.py           External payment-status API client (fail-closed parsing)
│   ├── payment_verification.py  Shared paid-evidence evaluation (manual check + monitor)
│   ├── premium_service.py       Turns a paid order into an activated membership
│   ├── payment_monitor.py       Background polling loop, backoff, crash recovery
│   ├── channel_service.py       Invite/approve/revoke logic for per-product access channels
│   └── channel_sweep.py         Background expiry sweep + delivery-retry loop for channel access
│
└── plugins/
    ├── __init__.py
    ├── _menu.py                 Shared callback/menu helpers (not a plugin itself)
    ├── _settings_flow.py         Shared Settings navigation/session helpers
    ├── start.py                  /start command (renders the dynamic Start Manager screen)
    ├── help.py                   /help command, menu navigation, and back_start
    ├── buy.py                    Product -> plan -> QR checkout flow, manual payment check, /recheckorder
    ├── channel_access.py          Join-request approval and access-related callbacks
    ├── order_reports.py           Staff order-reporting commands (/id, /amount, /ord)
    ├── settings.py                /settings entry command + main menu
    ├── settings_users.py          Settings > Users (stats)
    ├── settings_admins.py         Settings > Admin (add/list/remove, owner-only)
    ├── settings_premium.py        Settings > Premium (product/plan catalog management)
    ├── settings_channel.py        Settings > per-product access channel configuration
    ├── settings_demo.py           Settings > per-product Demo Manager
    ├── settings_start_manager.py  Settings > Start Manager (dynamic /start photo/message/buttons)
    ├── settings_support.py        Settings > Support (support contact)
    ├── settings_payment.py        Settings > Payment (UPI ID, payee name, API key, enable/disable)
    └── settings_input.py          Central FSM text-input router for all settings_* flows
```

## Configuration

All configuration is read from environment variables. Copy the example file and fill in your values:

```
cp .env.example .env
```

| Variable | Required | Description |
| --- | --- | --- |
| `API_ID` | yes | Telegram API ID from my.telegram.org |
| `API_HASH` | yes | Telegram API hash from my.telegram.org |
| `BOT_TOKEN` | yes | Bot token from @BotFather |
| `OWNER_ID` | yes | Telegram user ID of the bot owner |
| `MONGO_URL` | yes | MongoDB connection string |
| `DATABASE_NAME` | no | MongoDB database name (default: `MikoClientBot`) |
| `LOG_CHANNEL` | no | Chat ID to receive a startup notification (default: disabled) |
| `START_PIC` | no | Image URL used on `/start` and `/help` |
| `SETTINGS_PIC` | no | Image URL used on `/settings` (falls back to `START_PIC`) |
| `MAINTENANCE_MODE` | no | `True` or `False` (default: `False`) |
| `ORDER_PREFIX` | no | Short alphanumeric order-ID prefix, max 8 chars (default: `PR`) |
| `PAYMENT_API_BASE_URL` | no | Base URL of the payment-status API (default: `https://ptapi.sellgram.in`) |
| `PAYMENT_POLL_INTERVAL` | no | Seconds between monitor ticks (default: `15`) |
| `PAYMENT_ORDER_TTL_MINUTES` | no | Minutes before an unpaid order's QR expires (default: `5`) |
| `PAYMENT_MAX_CONCURRENCY` | no | Max concurrent payment-status API calls (default: `5`) |
| `ADMIN_SESSION_TTL_MINUTES` | no | Minutes an in-progress admin text input is remembered (default: `15`) |
| `CHANNEL_ACCESS_SWEEP_SECONDS` | no | Seconds between channel-access expiry sweeps (default: `30`, min `10`) |
| `PAYMENT_FAILURE_RETRY_SECONDS` | no | Seconds before retrying an order after a provider-confirmed `txn_failure` (default: `60`) |
| `PAYMENT_REVIEW_GRACE_MINUTES` | no | Minutes a `review` order stays eligible for background rechecking (default: `60`) |
| `RECHECK_ORDER_MAX_AGE_HOURS` | no | Max age of an order the owner may requeue via `/recheckorder` (default: `24`) |
| `REPORT_TIMEZONE` | no | IANA timezone used for buyer-facing timestamps and `/id`, `/amount`, `/ord` report day boundaries (default: `Asia/Kolkata`). Storage and calculations always remain UTC -- this only affects display and report windowing. |
| `CONFIRMED_PAID_STATUS_VALUES` | no | Comma-separated subset of `success,txn_success,paid` to trust as "paid" from the payment API (default: all three). Set to empty to fail closed entirely. |

If a required variable is missing, the bot prints a clear error naming the missing variable and exits without starting.

**UPI ID, payee name, the payment API key, and the support contact are intentionally not environment variables.** They are set at runtime by the owner/admins through `/settings` and stored in MongoDB, so they can be changed without redeploying.

## Local setup

```
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
nano .env
python3 miko.py
```

## VPS deployment (Ubuntu)

```
sudo apt update
sudo apt install -y python3 python3-pip python3-venv git

git clone -b main https://github.com/MikoxYae/Satyam.git
cd Satyam

python3 -m venv venv
source venv/bin/activate

pip install --upgrade pip
pip install -r requirements.txt

cp .env.example .env
nano .env

python3 miko.py
```

### Running as a systemd service

Create `/etc/systemd/system/miko-bot.service`:

```
[Unit]
Description=Miko Telegram Bot
After=network.target

[Service]
Type=simple
User=your-linux-user
WorkingDirectory=/path/to/Satyam
EnvironmentFile=/path/to/Satyam/.env
ExecStart=/path/to/Satyam/venv/bin/python3 miko.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Replace `your-linux-user` and `/path/to/Satyam` with your actual values, then run:

```
sudo systemctl daemon-reload
sudo systemctl enable miko-bot
sudo systemctl start miko-bot
sudo systemctl status miko-bot
```

The service starts automatically on boot, restarts automatically after a crash, and loads its configuration from the `.env` file.

### Running inside screen (alternative to systemd)

```
screen -S miko-bot
source venv/bin/activate
python3 miko.py
```

Detach with `Ctrl+A` then `D`. Reattach later with `screen -r miko-bot`.

## Available commands

- `/start` - opens the dynamic start menu (see Start Manager below); shows a Buy button (and a Settings button for staff)
- `/buy` - opens the same product-selection screen as the Buy button directly, as a fresh message (useful when a buyer wants to start a purchase without going through `/start`)
- `/help` - opens the help menu
- `/settings` - opens the admin settings panel (owner/admins only)
- `/cancel` - cancels any in-progress settings text-input flow
- `/id`, `/amount`, `/ord` - staff-only order-reporting commands (see `plugins/order_reports.py`); day boundaries use `REPORT_TIMEZONE` (IST by default) while all stored data remains UTC
- `/recheckorder` - owner-only; requeues an eligible failed order (status `failed`, provider status `txn_failure`, within `RECHECK_ORDER_MAX_AGE_HOURS`) for a fresh provider check. It only moves the order to `review` for re-polling -- it never marks an order paid itself; that still requires provider confirmation.

## First-time setup (selling flow)

1. Message the bot as the configured `OWNER_ID` and open `/settings`.
2. Under **Premium**, add at least one product and one plan (name, duration or lifetime, price). Optionally configure a per-product **Access Channel** and **Demo** from the product detail screen.
3. Under **Payment**, set the UPI ID, payee name, and payment API key, then enable payments.
4. Optionally, under **Support**, set a support contact shown to buyers -- the Support button only appears once this is configured.
5. Optionally, under **Start Manager**, customize the `/start` photo, greeting message, and button list.
6. Buyers can now use the **Buy** button from `/start` to purchase; payment is detected automatically and premium is activated without any manual step.

## Start Manager

Settings > Start Manager lets staff fully customize the `/start` screen without redeploying. Everything is stored in MongoDB (`database/start_manager.py`) and rendered live by `plugins/start.py` on every `/start` and "back" navigation, so changes take effect immediately for all users.

- **Photo** - set a custom photo by URL or by sending a Telegram photo (its `file_id` is stored); remove the photo entirely to fall back to a text-only start screen; or leave it on the built-in default (`START_PIC`).
- **Message** - set a custom greeting template. Supports `{mention}` (safe HTML mention link), `{first_name}`, and `{bot_name}` placeholders; the latter two are HTML-escaped before substitution so a buyer's name can never break formatting or inject markup.
- **Buttons** - add, edit, remove, enable/disable, and reorder buttons. Each button targets one of: **Buy** (opens the product list), **Help**, a specific **Product**, a specific **Product's Demo**, or a custom **URL**. A Settings button is always shown to staff and cannot be removed or edited from this list.
- **Safety** - if a button's target product (or that product's demo) is later disabled, deleted, or never existed, the button is silently omitted from the rendered screen instead of producing a broken or crashing button. If no custom configuration exists at all, `/start` reproduces the original hardcoded Buy/Help behavior exactly.

## Premium product posters, details, and channel replacement

Each Premium product can now have its own buyer-facing poster and details from **Settings > Premium > Manage Products > Product**.

- **Select Page Poster** changes the poster shown before the buyer chooses a premium channel; Reset Poster falls back to `BUY_PIC`.
- **Set Poster** stores the Telegram photo `file_id`; selecting that product swaps the Buy card to the product-specific poster.
- **Edit Details** stores plain text. Blank lines create separate native Telegram quote blocks on the buyer screen.
- **Preview** shows the exact buyer layout without creating an order.
- Plan buttons use a readable `Plan - ₹Price (Duration)` format and checkout remains **UPI-only**.
- **Channel replacement / backup recovery:** if the current premium channel is banned or replaced, set the new channel in **Access Channel**. Every still-active premium buyer for that product is automatically synchronized to the new channel without buying again. An immediate sync starts after the change, and the background channel sweep also reconciles periodically so a restart cannot permanently miss users.

## Product Demo Manager

Each product can have its own demo, configured from Settings > Premium > (product) > Demo (`plugins/settings_demo.py`, data in `database/catalog.py`). Demos are stored as a sub-document on the product itself, so every product's demo is completely independent -- there is no shared or global demo registry, and a demo can never appear under a product other than the one it was configured for.

- **Text/instructions demo** - free-form HTML-safe text shown directly in the chat.
- **Link demo** - an `http(s)://` URL or a `tg://` deep link, shown as a direct button.
- Staff can set, edit the button label, enable/disable, check (preview), and remove a product's demo independently of its other settings.
- A demo only appears to buyers when it is enabled, has valid content, and its parent product is not deleted/disabled -- otherwise it is hidden safely, with no broken buttons.
- The product detail screen uses two-column rows (e.g. Rename/Enable-Disable, View Plans/Add Plan, Access Channel/Demo) for these per-product controls.
- A Start Manager button can target a product's demo directly, using the same availability filtering as a product target.

## How automatic payment verification works

- Selecting a plan creates a pending order and sends a UPI QR code. The order message uses readable, clearly separated sections (heading, order details, expiry, instructions).
- A background monitor (`services/payment_monitor.py`) polls the configured payment-status API for orders that are due, with bounded concurrency and exponential backoff on errors. Buyers can also trigger a manual check; both paths share the same fail-closed evidence evaluation (`services/payment_verification.py`) and the same idempotent order-claim, so a duplicate confirmation can never double-activate a membership.
- A confirmed payment atomically transitions the order to `paid` and activates/extends the buyer's membership exactly once. An order that is not paid within `PAYMENT_ORDER_TTL_MINUTES` (default 5 minutes) is checked once more, then marked `expired`: the QR message is deleted (not just edited) and the buyer receives one message telling them to send `/start` to begin a new order -- no further automatic checks ever run for that QR. A single `txn_failure` from the provider is not terminal -- the order keeps retrying every `PAYMENT_POLL_INTERVAL` seconds (default 15s) until it expires, at which point it moves to `review` instead of `expired` if the provider had reported a prior failure.
- **Single success-message policy:** a completed purchase always produces exactly one success message to the buyer -- never zero, never two. If the product has a configured access channel, the bot delivers channel access and best-effort deletes the old QR/payment message; if channel delivery fails for any reason, the buyer still receives one fallback confirmation rather than losing the only success message. If the product has no access channel, the bot sends one thank-you activation confirmation instead.
- Repeat purchases always unban the buyer and reset any stale access record before issuing a fresh invite, so a previously-removed buyer can rejoin cleanly.
- On restart, the bot reconciles any order that was marked `paid` but not yet fulfilled (crash recovery) before resuming normal polling.
- **IST display, UTC storage:** all buyer-facing timestamps (order expiry, report windows) are shown in IST (`Asia/Kolkata`, configurable via `REPORT_TIMEZONE`), but every value is stored and compared in UTC internally -- the timezone conversion is presentation-only and never affects payment or expiry logic.

**Important:** the payment-status API's published documentation does not specify its response field names (see the docstring in `services/payment_api.py`). The client is written to fail closed -- it never guesses that a payment succeeded on ambiguous data. Trigger one real test payment after deployment and confirm the logged response shape matches the field names assumed in that file; adjust them there if needed.

## Working with this private repository (Replit)

This is a private GitHub repository. When cloning or pushing from a Replit agent/workspace:

- Authenticate using only a `GITHUB_TOKEN` stored in Replit Secrets -- never the Replit GitHub integration/Connect, and never a token typed directly into chat or committed to a file.
- Never print, log, or write the token to disk. A one-shot `GIT_ASKPASS` helper (reading the token from the environment at call time) is enough to clone/pull/push without the token ever touching the URL, git config, or a file.
- After cloning, `origin` must remain the plain, token-free URL:
  `https://github.com/MikoxYae/Satyam.git`
- If a token is ever pasted in plain text (e.g. into a chat message) instead of a secret store, treat it as compromised and revoke/rotate it, even if it is also stored correctly elsewhere.

## Adding new plugins

1. Create a new file inside `plugins/`, e.g. `plugins/example.py`.
2. Define handlers with `@Client.on_message(...)` or `@Client.on_callback_query(...)`.
3. The plugin is loaded automatically on startup - no manual registration needed.

## Notes

- The bot uses long polling. It does not run a web server and does not require Flask, FastAPI, Uvicorn, or Gunicorn.
- Bot identity (ID, username, first name) is fetched automatically at startup via `get_me()` and is never hardcoded.
- Admin status is dynamic (`database/admins.py`), managed from `/settings`. `OWNER_ID` always has full, permanent access and cannot be removed.
