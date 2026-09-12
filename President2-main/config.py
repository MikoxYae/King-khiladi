"""Configuration loader for the bot.

All values come from environment variables. On a VPS these are provided by a
".env" file (see ".env.example"). Only the base settings required by the
current feature set are defined here.

Dynamic selling configuration (UPI ID, payee name, payment API key, support
contact, product/plan catalog) is NOT read from the environment -- it is
managed at runtime through the Telegram Settings panel and stored in
MongoDB (see database/settings.py and database/catalog.py).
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


API_ID = get_int_env("API_ID", 0)
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

OWNER_ID = get_int_env("OWNER_ID", 0)

MONGO_URL = os.getenv("MONGO_URL", "").strip()
DATABASE_NAME = os.getenv(
    "DATABASE_NAME",
    "President",
).strip() or "MikoClientBot"

LOG_CHANNEL = get_int_env("LOG_CHANNEL", 0)

DEFAULT_START_PIC = (
    "https://graph.org/file/"
    "1489725d1d2f2014046a6-e1e6eb71799939cc1b.jpg"
)

START_PIC = (
    os.getenv("START_PIC", "").strip()
    or DEFAULT_START_PIC
)

# Settings panel uses its own picture, falling back to START_PIC when unset.
SETTINGS_PIC = (
    os.getenv("SETTINGS_PIC", "").strip()
    or START_PIC
)

# /buy command uses its own picture, falling back to START_PIC when unset.
BUY_PIC = (
    os.getenv("BUY_PIC", "").strip()
    or START_PIC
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


def _get_order_prefix(default: str) -> str:
    raw = os.getenv("ORDER_PREFIX", default).strip().upper()
    if raw and raw.isalnum() and len(raw) <= 8:
        return raw
    return default


# Non-secret operational settings for the selling flow. UPI ID, payee name,
# and the payment API key are intentionally NOT configured here -- they are
# managed from Telegram Settings and stored in MongoDB (see database/settings.py).
ORDER_PREFIX = _get_order_prefix("ORD")

VC_GATEWAY_API_URL = (
    os.getenv("VC_GATEWAY_API_URL", "https://vcgatewaypro.com/payment_api.php")
    .strip()
) or "https://vcgatewaypro.com/payment_api.php"

PAYMENT_POLL_INTERVAL = max(get_int_env("PAYMENT_POLL_INTERVAL", 15), 3)
PAYMENT_ORDER_TTL_MINUTES = max(get_int_env("PAYMENT_ORDER_TTL_MINUTES", 5), 1)
PAYMENT_MAX_CONCURRENCY = max(get_int_env("PAYMENT_MAX_CONCURRENCY", 5), 1)
ADMIN_SESSION_TTL_MINUTES = max(get_int_env("ADMIN_SESSION_TTL_MINUTES", 15), 1)

# Seconds between channel-access expiry sweeps. Min 10, default 30.
CHANNEL_ACCESS_SWEEP_SECONDS = max(get_int_env("CHANNEL_ACCESS_SWEEP_SECONDS", 30), 10)

# Explicit FAILED responses are retried instead of immediately killing an order.
PAYMENT_FAILURE_RETRY_SECONDS = max(get_int_env("PAYMENT_FAILURE_RETRY_SECONDS", 60), 10)

# Minutes that a review order remains eligible for automatic rechecking.
PAYMENT_REVIEW_GRACE_MINUTES = max(get_int_env("PAYMENT_REVIEW_GRACE_MINUTES", 60), 5)

REPORT_TIMEZONE = os.getenv("REPORT_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"
RECHECK_ORDER_MAX_AGE_HOURS = max(get_int_env("RECHECK_ORDER_MAX_AGE_HOURS", 24), 1)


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
