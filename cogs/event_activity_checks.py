import asyncio
import logging
from datetime import time, timezone

from discord.ext import commands, tasks

from services.events.activity_service import (
    ActivityTimeoutButton,
    CoordinatorActivityService,
)
from services.events.parser import utc_now

logger = logging.getLogger(__name__)


class EventCoordinatorActivityCog(commands.Cog):
    """Runs persistent weekly Coordinator activity checks and reply handling."""

    def __init__(self, bot):
        self.bot = bot
        self.service = CoordinatorActivityService(
            bot, bot.events_model, bot.events_service.config
        )
        self._startup_lock = asyncio.Lock()
        self._startup_complete = False
        bot.add_dynamic_items(ActivityTimeoutButton)
        self.weekly_check.start()
        self.recovery_worker.start()

    def cog_unload(self):
        self.weekly_check.cancel()
        self.recovery_worker.cancel()

    async def _startup(self) -> None:
        if self._startup_complete:
            return
        async with self._startup_lock:
            if self._startup_complete:
                return
            await self.service.initialize()
            await self.service.run_due_weekly_check()
            self._startup_complete = True

    @tasks.loop(time=time(hour=11, minute=0, tzinfo=timezone.utc))
    async def weekly_check(self):
        if utc_now().weekday() != 0:
            return
        try:
            await self._startup()
            await self.service.run_due_weekly_check()
        except Exception:
            logger.exception("The weekly Coordinator activity check failed.")

    @weekly_check.before_loop
    async def before_weekly_check(self):
        await self.bot.wait_until_ready()
        try:
            await self._startup()
        except Exception:
            logger.exception(
                "Could not initialize the Coordinator activity-check system."
            )

    @tasks.loop(minutes=1)
    async def recovery_worker(self):
        try:
            await self._startup()
            if utc_now().weekday() == 0:
                await self.service.run_due_weekly_check()
            await self.service.deliver_pending_dms()
            await self.service.process_pending_notifications()
        except Exception:
            logger.exception(
                "The Coordinator activity-check recovery worker failed."
            )

    @recovery_worker.before_loop
    async def before_recovery_worker(self):
        await self.bot.wait_until_ready()
        try:
            await self._startup()
        except Exception:
            logger.exception(
                "Could not initialize the Coordinator activity-check recovery worker."
            )

    @commands.Cog.listener()
    async def on_message(self, message):
        try:
            await self.service.handle_dm_reply(message)
        except Exception:
            logger.exception(
                "Could not process a possible Coordinator activity-check reply."
            )


async def setup(bot):
    await bot.add_cog(EventCoordinatorActivityCog(bot))
