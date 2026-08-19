"""Main application entry point.

Run with:

    python3 miko.py

Loads configuration, validates it, connects to MongoDB, starts the
Pyrogram client with plugins auto-loaded from the "plugins" package, and
shuts everything down cleanly on exit.
"""

import asyncio
import logging
import signal
import sys
from html import escape
from typing import Optional

from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import PeerIdInvalid, RPCError

import config
from database.db import close_database, connect_database
from database.settings import apply_sellgram_profile
from services.payment_api import PaymentApiClient
from services.channel_sweep import ChannelAccessSweep
from services.payment_monitor import PaymentMonitor, reconcile_unfulfilled_orders

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("pyrogram").setLevel(logging.WARNING)

log = logging.getLogger("miko")


class MikoBot(Client):
    """Pyrogram client with a few runtime attributes populated after start."""

    def __init__(self) -> None:
        super().__init__(
            name=config.SESSION_NAME,
            api_id=config.API_ID,
            api_hash=config.API_HASH,
            bot_token=config.BOT_TOKEN,
            plugins={"root": "plugins"},
            workers=config.WORKERS,
            parse_mode=ParseMode.HTML,
        )
        self.log = log
        self.bot_id: int = 0
        self.bot_username: str = ""
        self.bot_name: str = ""
        self.is_started: bool = False
        self.payment_monitor: Optional[PaymentMonitor] = None
        # One shared HTTP session for all payment provider checks.
        # Plugins that need to make provider calls (e.g. buy.py's manual check
        # button) access this via client.payment_api_client.
        self.payment_api_client: Optional[PaymentApiClient] = None

    async def start(self) -> "MikoBot":
        await super().start()
        self.is_started = True

        # Pyrogram's Client.start() already fetches and caches this via
        # get_me() internally (self.me) -- reuse it instead of making a
        # second, redundant request. Only fall back to an explicit
        # get_me() call if self.me is unexpectedly unavailable.
        me = self.me
        if me is None:
            me = await self.get_me()

        self.bot_id = me.id
        self.bot_username = me.username or ""
        self.bot_name = me.first_name or "Bot"

        log.info("Logged in as %s (id: %s)", self.bot_name, self.bot_id)

        # Open the shared HTTP session before the monitor starts. The session
        # is closed in stop() even if startup fails partway through.
        # Keep the live Sellgram receiving profile synchronized with the
        # provider-approved values before any new QR or status check is made.
        await apply_sellgram_profile(updated_by=config.OWNER_ID)

        self.payment_api_client = PaymentApiClient()
        await self.payment_api_client.open()

        # Crash recovery: any order that was already marked "paid" before a
        # previous process died, but never got its membership activated,
        # gets fulfilled now -- before the live monitor starts polling for
        # new payments.
        try:
            await reconcile_unfulfilled_orders(self)
        except Exception:  # noqa: BLE001 - must never block bot startup
            log.exception("Startup order reconciliation failed.")

        self.payment_monitor = PaymentMonitor(self, self.payment_api_client)
        self.payment_monitor.start()

        self.channel_access_sweep = ChannelAccessSweep(self)
        self.channel_access_sweep.start()

        await self._send_startup_log()
        return self

    async def stop(self, *args, **kwargs) -> None:
        try:
            if getattr(self, "channel_access_sweep", None) is not None:
                await self.channel_access_sweep.stop()
                self.channel_access_sweep = None
            if self.payment_monitor is not None:
                await self.payment_monitor.stop()
                self.payment_monitor = None
            # Close the HTTP session after the monitor is fully stopped so no
            # in-flight checks are cut off mid-request.
            if self.payment_api_client is not None:
                await self.payment_api_client.close()
                self.payment_api_client = None
            await super().stop(*args, **kwargs)
        finally:
            self.is_started = False

    async def _send_startup_log(self) -> None:
        """Send an optional startup notice to LOG_CHANNEL.

        This is best-effort only: any failure here (Telegram error or a
        local formatting/input error) is logged and swallowed -- it must
        never stop the bot from running.
        """
        if not config.LOG_CHANNEL:
            return

        bot_name = escape(self.bot_name)
        username_line = (
            f"<b>ᴜsᴇʀɴᴀᴍᴇ: @{escape(self.bot_username)}</b>\n"
            if self.bot_username
            else "<b>ᴜsᴇʀɴᴀᴍᴇ: ɴᴏᴛ sᴇᴛ</b>\n"
        )
        text = (
            "<b>ʙᴏᴛ sᴛᴀʀᴛᴇᴅ sᴜᴄᴄᴇssғᴜʟʟʏ</b>\n\n"
            f"<b>ʙᴏᴛ: {bot_name}</b>\n"
            f"{username_line}"
            f"<b>ʙᴏᴛ ɪᴅ: {self.bot_id}</b>"
        )

        try:
            # Resolve the configured peer first.  This refreshes Pyrogram's
            # peer cache and avoids a false PeerIdInvalid when the bot has
            # access to the channel but the peer was not cached yet.
            chat = await self.get_chat(config.LOG_CHANNEL)
            await self.send_message(chat.id, text)
        except PeerIdInvalid:
            # LOG_CHANNEL is optional.  A stale/wrong/inaccessible test ID
            # must never affect startup or produce a scary runtime warning.
            log.info(
                "Startup log skipped: LOG_CHANNEL is not accessible to the bot."
            )
        except RPCError as error:
            log.warning(
                "Could not send the optional startup log (%s).",
                type(error).__name__,
            )
        except (ValueError, TypeError, OSError) as error:
            log.warning(
                "Could not send the optional startup log (%s).",
                type(error).__name__,
            )


async def _connect_database_with_retry() -> None:
    """Connect to MongoDB, retrying briefly on transient failures."""
    attempts = 3
    delay_seconds = 3

    for attempt in range(1, attempts + 1):
        try:
            await connect_database()
            log.info("Connected to MongoDB.")
            return
        except Exception:  # noqa: BLE001 - top-level startup guard
            # The original exception (and its text, which may contain a
            # MongoDB hostname or other connection details) is deliberately
            # not chained or logged here -- only a sanitized message.
            if attempt == attempts:
                raise RuntimeError(
                    "Could not connect to MongoDB after retrying."
                ) from None
            log.warning(
                "MongoDB connection attempt %s/%s failed, retrying in %ss.",
                attempt,
                attempts,
                delay_seconds,
            )
            await asyncio.sleep(delay_seconds)


async def main() -> None:
    config.validate_config()

    log.info("Starting bot.")

    # Guarded state: cleanup below only touches what actually got created,
    # regardless of which step failed (MongoDB connect, client construction,
    # Telegram login, plugin loading, get_me(), or startup logging).
    app: Optional[MikoBot] = None
    database_connected = False

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _handle_shutdown_signal() -> None:
        log.info("Shutdown signal received.")
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, _handle_shutdown_signal)
            except NotImplementedError:
                # Signal handlers are not available on some platforms (e.g. Windows).
                pass

    try:
        await _connect_database_with_retry()
        database_connected = True

        app = MikoBot()
        await app.start()
        log.info("Bot is running. Press Ctrl+C to stop.")
        await stop_event.wait()
    except RuntimeError as error:
        # Raised by _connect_database_with_retry() / Database.connect() as a
        # deliberately sanitized message -- log it as-is (no traceback, no
        # chained cause) so no MongoDB URI/host detail can leak.
        log.error("Startup failed: %s", error)
        raise
    except Exception:
        # Unexpected programming errors are not database-related and may be
        # logged with a full traceback to aid debugging.
        log.exception("Startup failed.")
        raise
    finally:
        log.info("Shutting down.")
        if app is not None and app.is_started:
            try:
                await app.stop()
            except Exception:  # noqa: BLE001 - best-effort shutdown
                log.exception("Error while stopping the Telegram client.")
        if database_connected:
            try:
                await close_database()
                log.info("MongoDB connection closed.")
            except Exception:  # noqa: BLE001 - best-effort shutdown
                log.exception("Error while closing the database connection.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except SystemExit as error:
        log.error(str(error))
        sys.exit(1)
    except KeyboardInterrupt:
        pass
