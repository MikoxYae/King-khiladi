# Miko Bot

A Telegram bot built with Python and Pyrogram, designed to run on a Linux VPS.

## Requirements

- Python 3.10 or newer
- MongoDB database (local or hosted, e.g. MongoDB Atlas)
- A Telegram API ID/hash (from https://my.telegram.org) and a bot token (from @BotFather)

## Project structure

```
telegram-bot/
├── miko.py              Application entry point
├── config.py            Environment-based configuration and validation
├── utils.py             Shared helpers (safe mentions, owner check, maintenance check)
├── requirements.txt     Python dependencies
├── .env.example         Placeholder environment variables
├── .gitignore
│
├── database/
│   ├── __init__.py
│   └── db.py            Async MongoDB access (Motor)
│
└── plugins/
    ├── __init__.py
    ├── start.py          /start command
    └── help.py           /help command and menu navigation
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
| `MAINTENANCE_MODE` | no | `True` or `False` (default: `False`) |

If a required variable is missing, the bot prints a clear error naming the missing variable and exits without starting.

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

git clone <repository-url>
cd <repository-folder>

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
WorkingDirectory=/path/to/repository-folder
EnvironmentFile=/path/to/repository-folder/.env
ExecStart=/path/to/repository-folder/venv/bin/python3 miko.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Replace `your-linux-user` and `/path/to/repository-folder` with your actual values, then run:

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

- `/start` - opens the start menu and registers the user in the database
- `/help` - opens the help menu

## Adding new plugins

1. Create a new file inside `plugins/`, e.g. `plugins/example.py`.
2. Define handlers with `@Client.on_message(...)` or `@Client.on_callback_query(...)`.
3. The plugin is loaded automatically on startup - no manual registration needed.

## Notes

- The bot uses long polling through `Client.run()`-equivalent startup in `miko.py`. It does not run a web server and does not require Flask, FastAPI, Uvicorn, or Gunicorn.
- Bot identity (ID, username, first name) is fetched automatically at startup via `get_me()` and is never hardcoded.
- There is no admin list. Only `OWNER_ID` receives owner-level treatment (e.g. bypassing maintenance mode).
