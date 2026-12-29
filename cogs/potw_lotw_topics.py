"""Announces POTW and LOTW every week with the topics staff plan in a Google Sheet.

A missing topic is never announced; the CMO and Marketing Manager are asked for it. The saved rounds
decide what was already announced, by the bot or by hand, so repeating a step after a
restart or an error is safe. The tick in the sheet is only there for staff to see.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Set, Tuple

import discord
from discord.ext import commands, tasks

from cogs.cog_helpers import get_channel, timestamp, utc_now
from cogs.potw_lotw_message import (
    AnnouncementMentions,
    send_announcement,
    week_heading,
)
from services.events.config import CMO_ROLE_ID, MARKETING_MANAGER_ROLE_ID
from services.photo_topics_service import (
    Stage,
    TopicRow,
    TopicWeek,
    tab_name,
)
from services.potw_lotw_service import CATEGORIES, RoundExistsError, week_names

logger = logging.getLogger("oryxie.cogs.potw_lotw_topics")

RETRY_DELAY = timedelta(minutes=5)
# How often to look again while a topic is missing.
RECHECK_INTERVAL = timedelta(minutes=10)
# An error is reported only if retrying doesn't fix it.
ALERT_AFTER = timedelta(minutes=30)
# Staff may have announced the week by hand a little early.
EARLY_ANNOUNCEMENT = timedelta(days=2)
HISTORY_LIMIT = 1000
REMINDER_ROLE_IDS = (CMO_ROLE_ID, MARKETING_MANAGER_ROLE_ID)
TOPIC_PATTERN = re.compile(r"This week's topic is \*\*(.+)\*\*")


class PotwLotwTopicsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.service = bot.photo_topics_service
        self.photos = bot.potw_lotw_service
        self.config = self.photos.config
        self._finished: Optional[TopicWeek] = None
        self._next_run_at: Optional[datetime] = None
        self._failing_since: Optional[datetime] = None
        self._notified: Set[Tuple[str, datetime]] = set()

    async def cog_load(self):
        self.topic_schedule.start()

    async def cog_unload(self):
        self.topic_schedule.cancel()
        await self.service.sheets.close()

    # ==================== SCHEDULE ====================

    @tasks.loop(minutes=1)
    async def topic_schedule(self):
        try:
            await self.run_schedule(utc_now())
        except Exception:
            logger.exception("The photo topic schedule failed")

    @topic_schedule.before_loop
    async def before_topic_schedule(self):
        await self.bot.wait_until_ready()

    async def run_schedule(self, now: datetime) -> None:
        week = self.service.current_week(now)
        if week is None or week == self._finished:
            self._next_run_at = self._failing_since = None
            return
        if self._next_run_at and now < self._next_run_at:
            return
        try:
            finished = await self._run_week(week)
        except Exception:
            logger.exception("Could not handle the photo topics of %s", week.monday)
            self._next_run_at = now + RETRY_DELAY
            self._failing_since = self._failing_since or now
            if now - self._failing_since >= ALERT_AFTER:
                await self._report_failure(week)
            return
        self._failing_since = None
        self._next_run_at = now + RECHECK_INTERVAL
        if finished:
            self._finished = week

    async def _run_week(self, week: TopicWeek) -> bool:
        """Do what is due. Returns True once nothing is left for this stage."""
        waiting = await self._get_waiting(week)
        announcing = week.stage is Stage.ANNOUNCE
        if not waiting and not announcing:
            return True
        row = await self.service.get_row(week.monday)
        problems: Dict[str, str] = {}
        failed: List[str] = []
        announced = len(waiting) < len(CATEGORIES)
        for category in waiting:
            problem = self._find_problem(week, row, category)
            if problem:
                problems[category] = problem
            elif announcing:
                try:
                    await self._announce(week, category, row.topics[category])
                    announced = True
                except Exception:
                    # One category can't stop the other.
                    logger.exception("Could not announce %s", category.upper())
                    failed.append(category)

        if announcing and announced and not failed and row and not row.is_ticked:
            await self.service.tick(week.monday)
        if problems:
            await self._ask_for_topics(week, problems)
        if failed:
            raise RuntimeError(f"Not announced: {', '.join(failed)}")
        return not (announcing and problems)

    async def _get_waiting(self, week: TopicWeek) -> List[str]:
        """Categories that haven't been announced for this week."""
        return [
            category
            for category in CATEGORIES
            if not await self.photos.find_round(category, week.monday)
        ]

    # ==================== ANNOUNCEMENTS ====================

    async def _announce(self, week: TopicWeek, category: str, topic: str) -> None:
        names = week_names(week.monday)
        channel = await get_channel(
            self.bot, getattr(self.config, f"public_{category}_channel_id")
        )
        # Posted before, but the round couldn't be saved.
        message = await self._find_announcement(
            channel,
            [f"**{week_heading(month, number)}**" for _, month, number in names],
            week.starts_at.replace(tzinfo=timezone.utc) - EARLY_ANNOUNCEMENT,
        )
        if message is None:
            message = await send_announcement(
                channel,
                category,
                topic,
                week_heading(*names[0][1:]),
                AnnouncementMentions.from_settings(self.photos),
            )
        elif match := TOPIC_PATTERN.search(message.content):
            topic = match[1]
        try:
            await self.photos.open_round(
                category, topic, *names[0], message.created_at
            )
        except RoundExistsError:
            pass  # Staff announced it by hand at the same moment.

    async def _find_announcement(
        self,
        channel: discord.abc.Messageable,
        headings: Sequence[str],
        after: datetime,
    ) -> Optional[discord.Message]:
        async for message in channel.history(limit=HISTORY_LIMIT, after=after):
            if message.author.id == self.bot.user.id and message.content.startswith(
                tuple(headings)
            ):
                return message
        return None

    # ==================== REMINDERS ====================

    def _find_problem(
        self, week: TopicWeek, row: Optional[TopicRow], category: str
    ) -> Optional[str]:
        """Why this topic can't be announced, or None if it is ready."""
        kind = category.upper()
        day = f"{week.monday:%a %d/%m/%y}"
        if row is None:
            return (
                f"The topics sheet has no row for **{day}**. It belongs in the tab "
                f"**{tab_name(week.monday)}**."
            )
        if not row.topics[category]:
            return f"The topics sheet has no {kind} topic for **{day}**."
        try:
            self.photos.check_topic(row.topics[category])
        except ValueError as error:
            return f"The {kind} topic for **{day}** can't be used. {error}"
        return None

    async def _ask_for_topics(
        self, week: TopicWeek, problems: Dict[str, str]
    ) -> None:
        if week.stage is Stage.REMIND:
            title = "Photo topic needed"
            deadline = f"Please add it before {timestamp(week.ends_at)}."
        else:
            title = "Photo topic still missing"
            deadline = (
                "I'll announce it once the topic is there, until "
                f"{timestamp(week.ends_at)}."
            )
        # A missing row is the same problem for both categories.
        lines = [*dict.fromkeys(problems.values()), deadline]
        await self._send_reminder(
            week, title, "\n".join([*lines, f"<{self.service.sheets.url}>"])
        )

    async def _report_failure(self, week: TopicWeek) -> None:
        try:
            waiting = await self._get_waiting(week)
        except Exception:
            waiting = list(CATEGORIES)
        if not waiting:
            return
        kinds = " and ".join(category.upper() for category in waiting)
        try:
            await self._send_reminder(
                week,
                "Photo announcement problem",
                f"I keep getting an error with this week's {kinds} announcement. I'll "
                "keep trying. Please check that I can still open the topics sheet. If "
                "nothing is announced in time, use `/potw-lotw-message`.",
            )
        except Exception:
            logger.exception("Could not report the photo announcement problem")

    async def _send_reminder(self, week: TopicWeek, title: str, text: str) -> None:
        """Ping the CMO and Marketing Manager, once per title and stage."""
        if (title, week.starts_at) in self._notified:
            return
        channel = await get_channel(self.bot, self.config.topic_reminder_channel_id)
        heading = f"⚠️ **{title}**"
        # Look for it first, because it may have been sent before a restart. A minute
        # earlier, so a message from the very first moment is found too.
        since = week.starts_at.replace(tzinfo=timezone.utc) - timedelta(minutes=1)
        async for message in channel.history(limit=HISTORY_LIMIT, after=since):
            if message.author.id == self.bot.user.id and message.content.startswith(
                heading
            ):
                break
        else:
            mentions = " ".join(f"<@&{role_id}>" for role_id in REMINDER_ROLE_IDS)
            await channel.send(
                f"{heading}\n{mentions}\n{text}",
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    users=False,
                    roles=[discord.Object(role_id) for role_id in REMINDER_ROLE_IDS],
                ),
            )
        self._notified.add((title, week.starts_at))


async def setup(bot: commands.Bot):
    if bot.potw_lotw_service is None or bot.photo_topics_service is None:
        logger.warning("The photo settings are missing, so topics aren't automatic.")
        return
    if not bot.photo_topics_service.sheets.is_configured:
        logger.warning(
            "The topics sheet or EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE is missing, so "
            "POTW/LOTW must be announced with /potw-lotw-message."
        )
        return
    await bot.add_cog(PotwLotwTopicsCog(bot))
