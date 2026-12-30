"""Standalone test bot for previewing Christmas Ops 2026 Wrapped in a dev server.

Uses TD_TOKEN from .env and loads ONLY `cogs.christmas_wrapped`.
Mirrors the core Database/Service initialization from `bot.py` without loading
any unrelated cogs or external APIs.
"""

import asyncio
import logging
import logging.handlers
import os
import sys

try:
    import msvcrt
except ImportError:  # Non-Windows fallback
    msvcrt = None

import discord
from discord.ext import commands
from dotenv import load_dotenv

from database.christmas_model import ChristmasModel
from database.event_transaction_model import EventTransactionModel
from database.manager import DatabaseManager
from database.pireps_model import PirepsModel
from services.christmas_wrapped_service import ChristmasWrappedService

load_dotenv()

TOKEN = os.getenv("TD_TOKEN")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True


class WrappedTestBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.db_manager: DatabaseManager = None
        self.christmas_model: ChristmasModel = None
        self.event_transaction_model: EventTransactionModel = None
        self.pireps_model: PirepsModel = None
        self.christmas_wrapped_service: ChristmasWrappedService = None

    async def setup_hook(self):
        self.db_manager = DatabaseManager(self)
        await self.db_manager.connect()

        self.christmas_model = ChristmasModel(self.db_manager)
        self.event_transaction_model = EventTransactionModel(self.db_manager)
        self.pireps_model = PirepsModel(self.db_manager)
        self.christmas_wrapped_service = ChristmasWrappedService(self)

        print("Loading ONLY cogs.christmas_wrapped...")
        await self.load_extension("cogs.christmas_wrapped")
        print("Loaded cogs.christmas_wrapped successfully!")

    async def on_ready(self):
        print(f"Test Bot logged in as {self.user} (ID: {self.user.id})")
        logging.info("Test Bot logged in as %s (ID: %s)", self.user, self.user.id)

        try:
            # Sync globally + per joined guild for instant slash-command appearance in dev servers.
            synced_global = await self.tree.sync()
            print(f"Synced {len(synced_global)} global slash command(s): {[c.name for c in self.tree.get_commands()]}")

            for guild in self.guilds:
                self.tree.copy_global_to(guild=guild)
                synced_guild = await self.tree.sync(guild=guild)
                print(
                    f"Synced {len(synced_guild)} command(s) instantly to guild '{guild.name}' ({guild.id})."
                )
        except Exception as exc:
            logging.exception("Failed syncing slash commands on test bot: %s", exc)
            print(f"Command sync error: {exc}")

    async def on_disconnect(self):
        if self.db_manager:
            await self.db_manager.close()


async def _watch_console_hotkeys(bot: WrappedTestBot, state: dict):
    """Allow pressing [R] anytime in the Windows console to restart, or [Q] to quit."""
    if msvcrt is None:
        return
    while not bot.is_closed():
        if msvcrt.kbhit():
            ch = msvcrt.getwch().lower()
            if ch in ("1", " "):
                print("\n[Restart] Reloading test bot...")
                state["exit_code"] = 42
                await bot.close()
                return
            if ch == "2":
                print("\n[Quit] Stopping test bot...")
                state["exit_code"] = 0
                await bot.close()
                return
        await asyncio.sleep(0.15)


async def start_test_bot() -> int:
    if not TOKEN:
        raise RuntimeError(
            "TD_TOKEN environment variable not set. Add TD_TOKEN=YOUR_TEST_BOT_TOKEN to .env."
        )
    bot = WrappedTestBot()
    state = {"exit_code": 0}
    async with bot:
        hotkey_task = asyncio.create_task(_watch_console_hotkeys(bot, state))
        try:
            await bot.start(TOKEN)
        finally:
            hotkey_task.cancel()
    return state["exit_code"]


if __name__ == "__main__":
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    dt_fmt = "%Y-%m-%d %H:%M:%S"
    formatter = logging.Formatter("[{asctime}] [{levelname:<8}] {name}: {message}", dt_fmt, style="{")

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(formatter)
    root_logger.addHandler(stdout_handler)

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    try:
        exit_code = asyncio.run(start_test_bot())
        sys.exit(exit_code)
    except KeyboardInterrupt:
        print("\nTest bot interrupted — restarting via batch file...")
        sys.exit(42)
