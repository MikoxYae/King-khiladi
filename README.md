# Miko Bot

A Telegram selling bot built with Python and Pyrogram, designed to run on a Linux VPS. Sells product/plan subscriptions with UPI QR checkout and fully automatic payment verification -- no web server, no manual order confirmation.

## Requirements

- Python 3.10 or newer
- MongoDB database (local or hosted, e.g. MongoDB Atlas)
- A Telegram API ID/hash (from https://my.telegram.org) and a bot token (from @BotFather)
- A UPI ID to receive payments and access to the configured payment-status API (set at runtime via `/settings`, not in `.env`)

## Project structure

```
President/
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
│   ├── catalog.py               Product & plan repository (soft delete, short codes)
│   ├── orders.py                Order creation, atomic status transitions, due/expired queries
│   ├── memberships.py           Membership activation/extension + user stats
│   └── sessions.py              MongoDB-backed FSM for multi-step admin text input
│
├── services/
│   ├── __init__.py
│   ├── qr_service.py            UPI URL building + in-memory QR PNG rendering
│   ├── payment_api.py           External payment-status API client (fail-closed parsing)
│   ├── premium_service.py       Turns a paid order into an activated membership
│   └── payment_monitor.py       Background polling loop, backoff, crash recovery
│
└── plugins/
    ├── __init__.py
    ├── _menu.py                 Shared callback/menu helpers (not a plugin itself)
    ├── start.py                  /start command
    ├── help.py                   /help command and menu navigation
    ├── buy.py                    Product -> plan -> QR checkout flow
    ├── settings.py                /settings entry command + main menu
    ├── settings_users.py          Settings > Users (stats)
    ├── settings_admins.py         Settings > Admin (add/list/remove, owner-only)
    ├── settings_premium.py        Settings > Premium (product/plan catalog management)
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
| `PAYMENT_POLL_INTERVAL` | no | Seconds between monitor ticks (default: `10`) |
| `PAYMENT_ORDER_TTL_MINUTES` | no | Minutes before an unpaid order expires (default: `15`) |
| `PAYMENT_MAX_CONCURRENCY` | no | Max concurrent payment-status API calls (default: `5`) |
| `ADMIN_SESSION_TTL_MINUTES` | no | Minutes an in-progress admin text input is remembered (default: `15`) |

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

git clone https://github.com/MikoxYae/President.git
cd President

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
WorkingDirectory=/path/to/President
EnvironmentFile=/path/to/President/.env
ExecStart=/path/to/President/venv/bin/python3 miko.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Replace `your-linux-user` and `/path/to/President` with your actual values, then run:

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

- `/start` - opens the start menu; shows a Buy button (and a Settings button for staff)
- `/help` - opens the help menu
- `/settings` - opens the admin settings panel (owner/admins only)
- `/cancel` - cancels any in-progress settings text-input flow

## First-time setup (selling flow)

1. Message the bot as the configured `OWNER_ID` and open `/settings`.
2. Under **Premium**, add at least one product and one plan (name, duration or lifetime, price).
3. Under **Payment**, set the UPI ID, payee name, and payment API key, then enable payments.
4. Optionally, under **Support**, set a support contact shown to buyers.
5. Buyers can now use the **Buy** button from `/start` to purchase; payment is detected automatically and premium is activated without any manual step.

## How automatic payment verification works

- Selecting a plan creates a pending order and sends a UPI QR code.
- A background monitor (`services/payment_monitor.py`) polls the configured payment-status API for orders that are due, with bounded concurrency and exponential backoff on errors.
- A confirmed payment atomically transitions the order to `paid` and activates/extends the buyer's membership exactly once; an order that expires before payment is confirmed is marked `expired` and the buyer is notified.
- On restart, the bot reconciles any order that was marked `paid` but not yet fulfilled (crash recovery) before resuming normal polling.

**Important:** the payment-status API's published documentation does not specify its response field names (see the docstring in `services/payment_api.py`). The client is written to fail closed -- it never guesses that a payment succeeded on ambiguous data. Trigger one real test payment after deployment and confirm the logged response shape matches the field names assumed in that file; adjust them there if needed.

## Adding new plugins

1. Create a new file inside `plugins/`, e.g. `plugins/example.py`.
2. Define handlers with `@Client.on_message(...)` or `@Client.on_callback_query(...)`.
3. The plugin is loaded automatically on startup - no manual registration needed.

## Notes

- The bot uses long polling. It does not run a web server and does not require Flask, FastAPI, Uvicorn, or Gunicorn.
- Bot identity (ID, username, first name) is fetched automatically at startup via `get_me()` and is never hardcoded.
- Admin status is dynamic (`database/admins.py`), managed from `/settings`. `OWNER_ID` always has full, permanent access and cannot be removed.
