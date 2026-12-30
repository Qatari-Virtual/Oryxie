import asyncio
import logging
from datetime import time, timezone

from discord import app_commands
from discord.ext import commands, tasks

from services.events.activity_service import (
    ActivityTimeoutButton,
    CoordinatorActivityService,
    ReasonButton,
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
        bot.add_dynamic_items(ActivityTimeoutButton, ReasonButton)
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
            await self.service.remind_idle_coordinators()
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

    @app_commands.command(
        name="manual_ec_activity_check",
        description="Manually run the previous week's Event Coordinator activity check (CMO only).",
    )
    async def manual_ec_activity_check(self, interaction):
        cmo_role_id = self.service.config.cmo_role_id
        has_cmo = bool(
            cmo_role_id
            and getattr(interaction.user, "roles", None)
            and any(role.id == cmo_role_id for role in interaction.user.roles)
        )
        if not has_cmo:
            await interaction.response.send_message(
                "Only users with the CMO role can run `/manual_ec_activity_check`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.service.initialize()
            result = await self.service.run_due_weekly_check(
                respect_monday_window=False
            )
        except Exception:
            logger.exception(
                "Manual Coordinator activity check failed (actor=%s).",
                interaction.user.id,
            )
            await interaction.followup.send(
                "The manual activity check failed. Check the bot logs for details.",
                ephemeral=True,
            )
            return

        status = result.get("status")
        week_id = result.get("week_id", "unknown")
        if status == "not_configured":
            msg = f"Activity check for `{week_id}` is not configured; check logs."
        elif status == "no_publication":
            msg = f"Skipped `{week_id}`: no published event schedule was found for that week."
        elif status == "no_coordinators":
            msg = f"Checked `{week_id}`, but found 0 eligible Event Coordinators."
        else:
            msg = (
                f"Activity check completed for `{week_id}`: evaluated "
                f"**{result.get('coordinators', 0)}** coordinator(s), "
                f"created **{result.get('created', 0)}** new record(s), "
                f"and queued **{result.get('queued_dms', 0)}** DM(s)."
            )
        await interaction.followup.send(msg, ephemeral=True)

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
