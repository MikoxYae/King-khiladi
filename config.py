"""Configuration loader for the bot.

All values come from environment variables. On a VPS these are provided by a
".env" file (see ".env.example"). Only the base settings required by the
current feature set are defined here.
"""

import os

from dotenv import load_dotenv

load_dotenv()


def get_int_env(name: str, default: int = 0) -> int:
    raw_value = os.getenv(name, "").strip()

    if not raw_value:
        return default

    try:
        return int(raw_value)
    except ValueError as error:
        raise SystemExit(
            f"{name} must contain a valid integer."
        ) from error


API_ID = get_int_env("API_ID", "32947515")
API_HASH = os.getenv("API_HASH", "cc73af06049861e86e404ddd1fc6da35").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "8623020985:AAH75F8ub3oJYdCMPYji-QeQM0OhqBUy4Ks").strip()

OWNER_ID = get_int_env("OWNER_ID", "7778005218")

MONGO_URL = os.getenv("MONGO_URL", "mongodb+srv://Payal:Aloksingh@payal.jv2kwch.mongodb.net/?appName=Payal").strip()
DATABASE_NAME = os.getenv(
    "DATABASE_NAME",
    "MikoClientBot",
).strip() or "MikoClientBot"

LOG_CHANNEL = get_int_env("LOG_CHANNEL", "-1004441544932")

DEFAULT_START_PIC = (
    "https://graph.org/file/"
    "1489725d1d2f2014046a6-e1e6eb71799939cc1b.jpg"
)

START_PIC = (
    os.getenv("START_PIC", "").strip()
    or DEFAULT_START_PIC
)

SESSION_NAME = "MikoBot"
COMMAND_PREFIXES = ["/", "!", "."]
WORKERS = 50
AUTO_DELETE_TIME = 300

MAINTENANCE_MODE = (
    os.getenv("MAINTENANCE_MODE", "False").strip().lower()
    in {"true", "1", "yes", "on"}
)

MAINTENANCE_TEXT = """
<b>ʙᴏᴛ ɪs ᴄᴜʀʀᴇɴᴛʟʏ ᴜɴᴅᴇʀ ᴍᴀɪɴᴛᴇɴᴀɴᴄᴇ.</b>

<b>ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ ʟᴀᴛᴇʀ.</b>
"""


def validate_config() -> None:
    """Validate required configuration values.

    Stops startup with a clear error identifying the missing variable(s)
    without ever printing secret values.
    """
    missing = []

    if API_ID <= 0:
        missing.append("API_ID")

    if not API_HASH:
        missing.append("API_HASH")

    if not BOT_TOKEN:
        missing.append("BOT_TOKEN")

    if OWNER_ID <= 0:
        missing.append("OWNER_ID")

    if not MONGO_URL:
        missing.append("MONGO_URL")

    if missing:
        raise SystemExit(
            "Missing required configuration: "
            + ", ".join(missing)
        )
