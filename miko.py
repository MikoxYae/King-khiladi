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
from pyrogram.errors import RPCError

import config
from database.db import close_database, connect_database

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

    async def start(self) -> None:
        await super().start()
        self.is_started = True

        me = await self.get_me()
        self.bot_id = me.id
        self.bot_username = me.username or ""
        self.bot_name = me.first_name or "Bot"

        log.info("Logged in as %s (id: %s)", self.bot_name, self.bot_id)

        await self._send_startup_log()

    async def stop(self, *args, **kwargs) -> None:
        try:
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
            # The client already defaults to ParseMode.HTML; no explicit
            # parse_mode is passed here.
            await self.send_message(config.LOG_CHANNEL, text)
        except (RPCError, ValueError, TypeError) as error:
            log.warning("Could not send startup message to LOG_CHANNEL: %s", error)


async def _connect_database_with_retry() -> None:
    """Connect to MongoDB, retrying briefly on transient failures."""
    attempts = 3
    delay_seconds = 3

    for attempt in range(1, attempts + 1):
        try:
            await connect_database()
            log.info("Connected to MongoDB.")
            return
        except Exception as error:  # noqa: BLE001 - top-level startup guard
            if attempt == attempts:
                raise RuntimeError("Could not connect to MongoDB after retrying.") from error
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
    except Exception:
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
