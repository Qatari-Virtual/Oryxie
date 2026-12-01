import asyncio
import logging
from datetime import time, timezone

from discord.ext import commands, tasks

from services.events.parser import (
    active_week_start,
    most_recent_due_week_start,
    utc_now,
)

logger = logging.getLogger(__name__)


class EventsAnnouncementCog(commands.Cog):
    """Runs the Sunday announcement, catch-up, and persistent reminder workers."""

    def __init__(self, bot):
        self.bot = bot
        self.service = bot.events_service
        self._initialization_lock = asyncio.Lock()
        self._initialized = False
        self.sunday_publisher.start()
        self.saturday_blank_schedule_check.start()
        self.saturday_publication_reminder.start()
        self.recovery_worker.start()
        self.reminder_worker.start()

    def cog_unload(self):
        self.sunday_publisher.cancel()
        self.saturday_blank_schedule_check.cancel()
        self.saturday_publication_reminder.cancel()
        self.recovery_worker.cancel()
        self.reminder_worker.cancel()

    async def _initialize(self) -> bool:
        if self._initialized:
            return True
        async with self._initialization_lock:
            if self._initialized:
                return True
            try:
                await self.service.initialize()
                self._initialized = True
                return True
            except Exception:
                logger.exception("Could not initialize the events subsystem.")
                return False

    @tasks.loop(time=time(hour=16, minute=0, tzinfo=timezone.utc))
    async def sunday_publisher(self):
        if utc_now().weekday() != 6:
            return
        if not await self._initialize():
            return
        try:
            await self.service.publish_automatic(active_week_start(utc_now()))
        except Exception:
            logger.exception("The scheduled Sunday events announcement failed.")

    @sunday_publisher.before_loop
    async def before_sunday_publisher(self):
        await self.bot.wait_until_ready()
        if await self._initialize():
            await self._catch_up()

    @tasks.loop(time=time(hour=11, minute=0, tzinfo=timezone.utc))
    async def saturday_blank_schedule_check(self):
        now = utc_now()
        if now.weekday() != 5:
            return
        if not await self._initialize():
            return
        try:
            await self.service.send_blank_schedule_reminder_if_due(now)
        except Exception:
            logger.exception("The scheduled blank-schedule check failed.")

    @saturday_blank_schedule_check.before_loop
    async def before_saturday_blank_schedule_check(self):
        await self.bot.wait_until_ready()
        await self._initialize()

    @tasks.loop(time=time(hour=16, minute=0, tzinfo=timezone.utc))
    async def saturday_publication_reminder(self):
        now = utc_now()
        if now.weekday() != 5:
            return
        if not await self._initialize():
            return
        try:
            await self.service.send_saturday_publication_reminder_if_due(now)
        except Exception:
            logger.exception("The scheduled Saturday 24-hour reminder failed.")

    @saturday_publication_reminder.before_loop
    async def before_saturday_publication_reminder(self):
        await self.bot.wait_until_ready()
        await self._initialize()

    @tasks.loop(minutes=1)
    async def recovery_worker(self):
        if not await self._initialize():
            return
        await self._catch_up()
        try:
            await self.service.reconcile_claim_synchronization()
            await self.service.send_blank_schedule_reminder_if_due()
            await self.service.send_saturday_publication_reminder_if_due()
            await self.service.repair_missing_threads()
            await self.service.deliver_pending_claim_notifications()
        except Exception:
            logger.exception("The events recovery worker encountered an error.")

    @recovery_worker.before_loop
    async def before_recovery_worker(self):
        await self.bot.wait_until_ready()
        await self._initialize()

    @tasks.loop(seconds=5)
    async def reminder_worker(self):
        if not await self._initialize():
            return
        try:
            await self.service.deliver_due_reminders()
        except Exception:
            logger.exception("The event reminder worker encountered an error.")

    @reminder_worker.before_loop
    async def before_reminder_worker(self):
        await self.bot.wait_until_ready()
        await self._initialize()

    async def _catch_up(self):
        week_start = most_recent_due_week_start(utc_now())
        if week_start is None:
            return
        try:
            await self.service.publish_automatic(week_start)
        except Exception:
            logger.exception("Could not catch up the missed weekly announcement.")


async def setup(bot):
    await bot.add_cog(EventsAnnouncementCog(bot))
