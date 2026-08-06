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


API_ID = get_int_env("API_ID", 32947515)
API_HASH = os.getenv("API_HASH", "cc73af06049861e86e404ddd1fc6da35").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "8809557890:AAGKofLyLiQNf659cnGtW7S2Nt6xV6tsdVY").strip()

OWNER_ID = get_int_env("OWNER_ID", 8539278569)

MONGO_URL = os.getenv("MONGO_URL", "mongodb+srv://President2:Aloksingh@cluster0.e5lyefu.mongodb.net/?appName=Cluster0").strip()
DATABASE_NAME = os.getenv(
    "DATABASE_NAME",
    "President",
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
ORDER_PREFIX = _get_order_prefix("PR")

PAYMENT_API_BASE_URL = (
    os.getenv("PAYMENT_API_BASE_URL", "https://ptapi.sellgram.in")
    .strip()
    .rstrip("/")
) or "https://ptapi.sellgram.in"

PAYMENT_POLL_INTERVAL = max(get_int_env("PAYMENT_POLL_INTERVAL", 15), 3)
PAYMENT_ORDER_TTL_MINUTES = max(get_int_env("PAYMENT_ORDER_TTL_MINUTES", 5), 1)
PAYMENT_MAX_CONCURRENCY = max(get_int_env("PAYMENT_MAX_CONCURRENCY", 5), 1)
ADMIN_SESSION_TTL_MINUTES = max(get_int_env("ADMIN_SESSION_TTL_MINUTES", 15), 1)

# Seconds between channel-access expiry sweeps. Min 10, default 30.
CHANNEL_ACCESS_SWEEP_SECONDS = max(get_int_env("CHANNEL_ACCESS_SWEEP_SECONDS", 30), 10)

# Seconds to wait before retrying an order after a provider-confirmed txn_failure.
# A single txn_failure does not permanently fail the order; it keeps retrying
# at this interval until the order expires, at which point it moves to "review".
PAYMENT_FAILURE_RETRY_SECONDS = max(get_int_env("PAYMENT_FAILURE_RETRY_SECONDS", 60), 10)

# Minutes that a "review" order remains eligible for background rechecking
# after it was moved to review (provider unavailable or unresolved at expiry).
PAYMENT_REVIEW_GRACE_MINUTES = max(get_int_env("PAYMENT_REVIEW_GRACE_MINUTES", 60), 5)

# IANA timezone used to compute "day" boundaries for the staff /id, /amount,
# and /ord reporting commands. All other timestamps in the system remain UTC
# in storage; this only affects how a report's start/end *dates* are turned
# into UTC instants for the query. Must be a valid zoneinfo key.
REPORT_TIMEZONE = os.getenv("REPORT_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"

# Maximum age (hours) of an order the owner may manually requeue via
# /recheckorder.  Orders older than this limit are considered too stale to
# recover: the dispute window with the provider is typically closed and
# requeuing them is unlikely to succeed.  Minimum enforced: 1 hour.
RECHECK_ORDER_MAX_AGE_HOURS = max(get_int_env("RECHECK_ORDER_MAX_AGE_HOURS", 24), 1)

# ---------------------------------------------------------------------------
# Operator-confirmed payment "paid" status values (services/payment_api.py)
# ---------------------------------------------------------------------------
# The Sellgram payment-status API's 200 response schema is completely
# undocumented (the OpenAPI spec declares an empty ``{}`` schema -- no field
# names, no value enumerations). The three strings below are NOT officially
# confirmed by the provider's documentation. They are common status strings
# used by comparable Indian UPI payment gateways and are shipped as a
# deliberate, *operator-confirmed* default -- i.e. the operator running this
# bot has chosen to trust them in the absence of an official contract, not
# because Sellgram's docs prove they are correct.
#
# This is centralized here (not hardcoded inside payment_api.py) so the
# trust decision is visible and auditable in one place, and so an operator
# can withdraw trust without editing code:
#   - Set CONFIRMED_PAID_STATUS_VALUES to a comma-separated subset of
#     {"success", "txn_success", "paid"} to accept only those values.
#   - Set CONFIRMED_PAID_STATUS_VALUES="" (empty) to fail closed entirely --
#     no provider response will ever be treated as "paid" automatically.
#   - Any value in the env var that is NOT already one of the three known
#     candidates is dropped rather than accepted. Operators may narrow this
#     allow-list; they may not invent new unconfirmed statuses through
#     configuration -- only a verified provider response sample (updating
#     this code and comment) can add a new confirmed value.
_KNOWN_PAID_STATUS_CANDIDATES = frozenset({"success", "txn_success", "paid"})


def _get_confirmed_paid_status_values() -> "frozenset[str]":
    raw = os.getenv("CONFIRMED_PAID_STATUS_VALUES")
    if raw is None:
        # Env var not set at all -- use the documented operator-confirmed
        # default (preserves existing behaviour for existing deployments).
        return _KNOWN_PAID_STATUS_CANDIDATES
    candidates = {value.strip().lower() for value in raw.split(",") if value.strip()}
    # Fail closed against typos or invented values: only members of the
    # fixed, known allow-list ever pass through, even if configured.
    return frozenset(candidates & _KNOWN_PAID_STATUS_CANDIDATES)


CONFIRMED_PAID_STATUS_VALUES = _get_confirmed_paid_status_values()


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
