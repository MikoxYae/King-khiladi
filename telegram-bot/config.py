"""Configuration loader for the bot.

All values come from environment variables. On a VPS these are provided by a
".env" file (see ".env.example"). Only the base settings required by the
current feature set are defined here.
"""

import os

from dotenv import load_dotenv

load_dotenv()

API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")

OWNER_ID = int(os.environ.get("OWNER_ID", "0"))

MONGO_URL = os.environ.get("MONGO_URL", "")
DATABASE_NAME = os.environ.get("DATABASE_NAME", "MikoClientBot")

LOG_CHANNEL = int(os.environ.get("LOG_CHANNEL", "0"))

START_PIC = os.environ.get(
    "START_PIC",
    "https://graph.org/file/1489725d1d2f2014046a6-e1e6eb71799939cc1b.jpg",
)

SESSION_NAME = "MikoBot"
COMMAND_PREFIXES = ["/", "!", "."]
WORKERS = 50

AUTO_DELETE_TIME = 300

MAINTENANCE_MODE = os.environ.get("MAINTENANCE_MODE", "False").lower() == "true"

MAINTENANCE_TEXT = """
<b>ʙᴏᴛ ɪs ᴄᴜʀʀᴇɴᴛʟʏ ᴜɴᴅᴇʀ ᴍᴀɪɴᴛᴇɴᴀɴᴄᴇ.</b>

<b>ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ ʟᴀᴛᴇʀ.</b>
"""

# Config keys that must be present and non-empty/non-zero for the bot to start.
_REQUIRED_KEYS = ("API_ID", "API_HASH", "BOT_TOKEN", "OWNER_ID", "MONGO_URL")


def validate_config() -> None:
    """Validate required configuration values.

    Stops startup with a clear error identifying the missing variable(s)
    without ever printing secret values.
    """
    missing = []

    if API_ID == 0:
        missing.append("API_ID")
    if not API_HASH:
        missing.append("API_HASH")
    if not BOT_TOKEN:
        missing.append("BOT_TOKEN")
    if OWNER_ID == 0:
        missing.append("OWNER_ID")
    if not MONGO_URL:
        missing.append("MONGO_URL")

    if missing:
        joined = ", ".join(missing)
        raise SystemExit(
            f"Missing required configuration: {joined}. "
            "Set these as environment variables or in your .env file before starting the bot."
        )
