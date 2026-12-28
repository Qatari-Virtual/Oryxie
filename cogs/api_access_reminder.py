"""DMs an admin when their API Access login stops working.

OryxGate says which logins are broken. `live_if_oauth_tokens.reauth_notified_at`
remembers who has been told, so there is one DM for each time a login breaks.
"""

import logging
import os
import time

import discord
from discord.ext import commands, tasks

log = logging.getLogger("oryxie.api_access_reminder")

POLL_INTERVAL_MINUTES = 10
RETRY_FAILED_DM_SECONDS = 24 * 60 * 60
DEFAULT_URL = "https://live-dev.qatarivirtual.com/admin/settings"


class ApiAccessReminder(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.url = os.getenv("API_ACCESS_URL") or DEFAULT_URL
        self._failed_at = {}  # pilot_id -> time.monotonic() of the DM that did not arrive
        self.check_logins.start()

    def cog_unload(self):
        self.check_logins.cancel()

    @tasks.loop(minutes=POLL_INTERVAL_MINUTES)
    async def check_logins(self):
        try:
            await self.run_check()
        except Exception:
            log.exception("API Access reminder check failed.")

    @check_logins.before_loop
    async def before_check_logins(self):
        await self.bot.wait_until_ready()

    async def run_check(self):
        oryxgate = getattr(self.bot, "oryxgate_manager", None)
        tokens = getattr(self.bot, "if_live_tokens_model", None)
        if not oryxgate or not oryxgate.is_configured or not tokens:
            return

        status = await oryxgate.get_if_login_status()
        # Raises if the column is missing or the database is down, so nobody is
        # messaged without a way to remember it.
        notified = await tokens.get_reauth_notices()

        for login in status.get("admins") or []:
            # A login that was never finished has not broken.
            if login.get("is_pending"):
                continue
            pilot_id = login["pilot_id"]
            if login.get("is_valid"):
                self._failed_at.pop(pilot_id, None)
                if notified.get(pilot_id):
                    await tokens.clear_reauth_notified(pilot_id)
            elif not notified.get(pilot_id):
                await self._remind(pilot_id, tokens)

    async def _remind(self, pilot_id: int, tokens):
        failed_at = self._failed_at.get(pilot_id)
        if failed_at is not None and time.monotonic() - failed_at < RETRY_FAILED_DM_SECONDS:
            return

        pilot = await self.bot.pilots_model.get_pilot_by_id(pilot_id)
        discord_id = str((pilot or {}).get("discordid") or "")
        if not discord_id.isdigit():
            log.warning("Pilot %s has a broken API Access login but no linked Discord account.", pilot_id)
            self._failed_at[pilot_id] = time.monotonic()
            return

        try:
            user = self.bot.get_user(int(discord_id)) or await self.bot.fetch_user(int(discord_id))
            await user.send(
                "**API Access: please sign in again**\n"
                "Your login stopped working. Sign in again here:\n"
                f"{self.url}"
            )
        except discord.HTTPException as exc:
            log.warning("Could not DM pilot %s about API Access: %s", pilot_id, exc)
            self._failed_at[pilot_id] = time.monotonic()
            return
        await tokens.mark_reauth_notified(pilot_id)


async def setup(bot: commands.Bot):
    await bot.add_cog(ApiAccessReminder(bot))
