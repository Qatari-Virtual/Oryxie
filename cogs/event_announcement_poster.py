"""Creates the Discord events of scheduled announcements, and posts them in time.

The rules live in `services/events/scheduled_announcements.py`. Every step is saved,
and the bot looks for what it already made, so a crash never causes a second post.
"""

import logging
from datetime import datetime, timedelta
from typing import Dict, Iterable, Optional

import discord
from discord.ext import commands, tasks

from cogs.cog_helpers import get_channel, timestamp, utc_now
from cogs.event_announcement_image import find_image
from database.events_model import SavedItem
from services.events.parser import join_leads
from services.events.scheduled_announcements import (
    CANCELLED,
    FINISHED,
    POST_LOCK,
    POSTED,
    POSTING,
    LedEvent,
    ScheduledAnnouncementService,
    Step,
    cancelled_status,
    load_post_channel_id,
    route_airports,
    without_everyone,
)

logger = logging.getLogger(__name__)

RETRY_DELAY = timedelta(minutes=15)
DEFAULT_FLIGHT_TIME = timedelta(hours=4)
CRUISE_SPEED_KNOTS = 460
TAXI_AND_CLIMB = timedelta(minutes=30)
POST_HISTORY_LIMIT = 200
# Limits set by Discord
MAX_EVENT_NAME = 100
MAX_EVENT_DESCRIPTION = 1000
MAX_EVENT_LOCATION = 100


class PostingProblem(Exception):
    """Something staff have to fix, for example a missing permission."""


def _event_url(guild_id: int, discord_event_id: int) -> str:
    return f"https://discord.com/events/{guild_id}/{discord_event_id}"


class EventAnnouncementPosterCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.model = bot.events_model
        self.config = bot.events_service.config
        self.service = ScheduledAnnouncementService(bot.events_model)
        self.post_channel_id = load_post_channel_id()
        self._retry_at: Dict[str, datetime] = {}

    async def cog_load(self) -> None:
        self.post_announcements.start()

    async def cog_unload(self) -> None:
        self.post_announcements.cancel()

    # ==================== SCHEDULE ====================

    @tasks.loop(minutes=1)
    async def post_announcements(self) -> None:
        if not self.post_channel_id:
            return
        try:
            await self.run_schedule(utc_now())
        except Exception:
            logger.exception("Could not check the scheduled event announcements.")

    @post_announcements.before_loop
    async def before_post_announcements(self) -> None:
        await self.bot.wait_until_ready()

    async def run_schedule(self, now: datetime) -> None:
        """Do what is due. One failing announcement doesn't stop the others."""
        for item, event in await self.service.saved_events(now):
            if now < self._retry_at.get(item.key, now):
                continue
            try:
                await self._run_step(item, event, now)
                self._retry_at.pop(item.key, None)
            except PostingProblem as problem:
                self._retry_at[item.key] = now + RETRY_DELAY
                logger.warning(
                    "Announcement %s can't be posted: %s", item.key, problem
                )
            except Exception:
                self._retry_at[item.key] = now + RETRY_DELAY
                logger.exception(
                    "Event announcement %s failed; retrying in 15 minutes.", item.key
                )

    async def _run_step(
        self, item: SavedItem, event: Optional[LedEvent], now: datetime
    ) -> None:
        item = await self.service.with_current_hosts(item, event, now)
        if item is None:
            return
        step = self.service.next_step(item, event, now)
        if step is Step.POST:
            await self._prepare(item, event, now, post=True)
        elif step is Step.UPDATE_DISCORD_EVENT:
            await self._prepare(item, event, now, post=False)
        elif step is Step.CANCEL_DISCORD_EVENT:
            await self._cancel_discord_event(item, now)
        elif step is Step.TELL_NEW_TIME:
            await self._tell_new_time(item, event, now)
        elif step is Step.MOVE_DISCORD_EVENT:
            await self._move_discord_event(item, event, now)
        elif step is Step.LEAD_GONE:
            await self._handle_lead_gone(item, event, now)
        elif step is Step.FINISH:
            await self.service.save(item, FINISHED, now)
        elif step is Step.TOO_LATE:
            logger.warning(
                "Announcement %s wasn't posted before departure.", item.key
            )
            await self.service.save(item, CANCELLED, now)

    # ==================== POSTING ====================

    async def _prepare(
        self, item: SavedItem, event: LedEvent, now: datetime, *, post: bool
    ) -> None:
        """Create or update the Discord event, then post the announcement if it's time.

        Goes on where a crash stopped it.
        """
        status = POSTING if post else item.status
        try:
            channel = await self._get_post_channel(has_image=bool(event.image))
        except PostingProblem as problem:
            await self._report_problem(item, event, str(problem), now)
            raise
        # Nobody else can post, edit or cancel it from here on.
        locked = await self.service.save(item, status, now, lock_for=POST_LOCK)
        if locked is None:
            return
        try:
            discord_event = await self._get_discord_event(channel.guild, locked, event)
            locked = await self.service.save(
                locked,
                status,
                now,
                lock_for=POST_LOCK if post else None,
                discord_event_id=discord_event.id,
                discord_event_version=event.discord_event_version,
                guild_id=channel.guild.id,
                problem_told=False,
            )
            if not post:
                return
            if locked is None:
                raise RuntimeError("The announcement was changed while posting it.")
            message = await self._send_once(channel, locked, discord_event.id)
        except discord.Forbidden as error:
            problem = f"Discord refused it: {error.text or error}"
            if locked is not None:
                await self._report_problem(locked, event, problem, now)
            raise PostingProblem(problem) from error
        await self.service.save(
            locked,
            POSTED,
            now,
            channel_id=channel.id,
            message_id=message.id,
            departure=event.departure.isoformat(),
        )
        logger.info("Posted event announcement %s.", item.key)
        if event.image and not message.attachments:
            await self._tell_leads(
                item,
                event.leads,
                f"I posted the announcement of **{event.name}** without its image, "
                "because the message with the image was deleted.",
            )

    async def _get_post_channel(self, *, has_image: bool) -> discord.TextChannel:
        try:
            channel = await get_channel(self.bot, self.post_channel_id)
        except (discord.NotFound, discord.Forbidden) as error:
            raise PostingProblem(
                f"I can't open the events channel <#{self.post_channel_id}>."
            ) from error
        if not isinstance(channel, discord.TextChannel):
            raise PostingProblem(
                f"The events channel <#{self.post_channel_id}> must be a text channel."
            )
        in_channel = channel.permissions_for(channel.guild.me)
        needed = {
            "View Channel": in_channel.view_channel,
            "Send Messages": in_channel.send_messages,
            "Read Message History": in_channel.read_message_history,
            "Mention @everyone": in_channel.mention_everyone,
            "Create Events": channel.guild.me.guild_permissions.create_events,
        }
        if has_image:
            needed["Attach Files"] = in_channel.attach_files
        missing = [name for name, is_allowed in needed.items() if not is_allowed]
        if missing:
            raise PostingProblem(
                f"I'm missing these permissions for {channel.mention}: "
                + ", ".join(missing)
            )
        return channel

    async def _get_discord_event(
        self, guild: discord.Guild, item: SavedItem, event: LedEvent
    ) -> discord.ScheduledEvent:
        """The up-to-date Discord event. Created only if there is none."""
        details = {
            "name": event.name[:MAX_EVENT_NAME],
            "description": without_everyone(event.written)[:MAX_EVENT_DESCRIPTION],
            "start_time": event.departure,
            "end_time": event.departure + self._flight_time(event.route),
            "location": self._location(event.route),
        }
        saved_id = item.data.get("discord_event_id")
        for existing in await guild.fetch_scheduled_events(with_counts=False):
            if saved_id:
                is_same = existing.id == saved_id
            else:
                # Made just before a crash, so its ID wasn't saved.
                is_same = (
                    existing.creator_id == self.bot.user.id
                    and existing.name == details["name"]
                    and existing.start_time == details["start_time"]
                )
            if not is_same:
                continue
            if any(getattr(existing, key) != value for key, value in details.items()):
                await existing.edit(**details)
            return existing
        return await guild.create_scheduled_event(
            **details,
            entity_type=discord.EntityType.external,
            privacy_level=discord.PrivacyLevel.guild_only,
        )

    async def _find_discord_event(
        self, item: SavedItem
    ) -> Optional[discord.ScheduledEvent]:
        """The saved Discord event, or None if it's deleted, cancelled or started."""
        guild = self.bot.get_guild(item.data["guild_id"])
        if guild is None:
            raise PostingProblem("I can't see the server of the Discord event.")
        try:
            discord_event = await guild.fetch_scheduled_event(
                item.data["discord_event_id"], with_counts=False
            )
        except discord.NotFound:
            return None
        if discord_event.status is not discord.EventStatus.scheduled:
            return None
        return discord_event

    async def _cancel_discord_event(self, item: SavedItem, now: datetime) -> None:
        """Cancel the Discord event of a cancelled announcement."""
        locked = await self.service.save(item, item.status, now, lock_for=POST_LOCK)
        if locked is None:
            return
        discord_event = await self._find_discord_event(item)
        if discord_event is not None:
            await discord_event.cancel()
        await self.service.save(
            locked, CANCELLED, now, discord_event_id=None, discord_event_version=None
        )

    def _flight_time(self, route: str) -> timedelta:
        """An estimate from the distance between the airports."""
        airports = route_airports(route)
        distances = [
            self.bot.flightdata.calculate_distance(origin, destination)
            for origin, destination in zip(airports, airports[1:])
        ]
        if not distances or not all(distances):
            return DEFAULT_FLIGHT_TIME
        minutes = round(sum(distances) / CRUISE_SPEED_KNOTS * 60)
        return TAXI_AND_CLIMB + timedelta(minutes=minutes)

    @staticmethod
    def _location(route: str) -> str:
        airports = route_airports(route)
        location = " → ".join(airports) if len(airports) > 1 else route.strip()
        return (location or "Infinite Flight")[:MAX_EVENT_LOCATION]

    async def _send_once(
        self,
        channel: discord.TextChannel,
        item: SavedItem,
        discord_event_id: int,
    ) -> discord.Message:
        url = _event_url(channel.guild.id, discord_event_id)
        # Each post ends with its own event link, so that shows if it was sent before.
        async for message in channel.history(
            limit=POST_HISTORY_LIMIT,
            after=discord.Object(discord_event_id),
            oldest_first=False,
        ):
            if message.author.id == self.bot.user.id and message.content.endswith(url):
                return message
        return await channel.send(
            f"{item.data['text']}\n\n{url}",
            file=await self._get_image_file(item),
            allowed_mentions=discord.AllowedMentions(
                everyone=True, roles=False, users=True
            ),
        )

    async def _get_image_file(self, item: SavedItem) -> Optional[discord.File]:
        """A deleted image doesn't stop the announcement."""
        image = await find_image(self.bot, item.data.get("image"))
        if image is None:
            return None
        try:
            return await image.file.to_file()
        except (discord.NotFound, discord.Forbidden):
            return None

    # ==================== CHANGES ====================

    async def _tell_new_time(
        self, item: SavedItem, event: LedEvent, now: datetime
    ) -> None:
        """The departure moved before the announcement was posted."""
        if not await self.service.save(
            item, item.status, now, departure=event.departure.isoformat()
        ):
            return
        if event.post_at <= now:
            when = "will be sent in a few minutes."
        else:
            when = f"will now be sent on {timestamp(event.post_at)}."
        await self._tell_leads(
            item,
            event.leads,
            f"The departure time of **{event.name}** changed to "
            f"{timestamp(event.departure)}. Your announcement {when}",
        )

    async def _move_discord_event(
        self, item: SavedItem, event: LedEvent, now: datetime
    ) -> None:
        """The departure moved after the announcement was posted."""
        discord_event = await self._find_discord_event(item)
        if discord_event is not None:
            await discord_event.edit(
                start_time=event.departure,
                end_time=event.departure + self._flight_time(event.route),
            )
        if not await self.service.save(
            item, item.status, now, departure=event.departure.isoformat()
        ):
            return
        text = (
            f"The departure time of **{event.name}** changed to "
            f"{timestamp(event.departure)}, but it was already announced. "
        )
        if discord_event is not None:
            text += (
                "I updated the Discord event. Please tell everyone about the new "
                f"time.\n{discord_event.url}"
            )
        else:
            text += "Please tell everyone about the new time."
        await self._tell_leads(item, event.leads, text)

    async def _handle_lead_gone(
        self, item: SavedItem, event: Optional[LedEvent], now: datetime
    ) -> None:
        """The lead cancelled their claim, or the event left the sheet."""
        name, hosts = item.data["event_name"], item.data["hosts"]
        is_removed = await self.service.is_removed_from_sheet(item)
        reason = (
            "it was removed from the event sheet"
            if is_removed
            else join_leads(f"<@{host}>" for host in hosts) + " cancelled"
        )

        if item.status != POSTED:
            if not await self.service.save(item, cancelled_status(item), now):
                return
            if is_removed:
                await self._tell_leads(
                    item,
                    hosts,
                    f"**{name}** was removed from the event sheet, so its scheduled "
                    "announcement is cancelled.",
                )
            return

        # Saved first, so staff are told once at most.
        if not await self.service.save(item, item.status, now, lead_gone=True):
            return
        guild_id, event_id = item.data["guild_id"], item.data["discord_event_id"]
        new_lead = (
            " It is led by " + join_leads(f"<@{lead}>" for lead in event.leads) + " now."
            if event
            else ""
        )
        await self._tell_staff(
            f"**{name}** was already announced, but {reason}.{new_lead} The "
            "announcement and the Discord event are still up.\n"
            f"https://discord.com/channels/{guild_id}/{item.data['channel_id']}/"
            f"{item.data['message_id']}\n{_event_url(guild_id, event_id)}"
        )

    # ==================== MESSAGES ====================

    async def _report_problem(
        self, item: SavedItem, event: LedEvent, problem: str, now: datetime
    ) -> None:
        """Tell the leads and staff, once for each announcement."""
        if item.data.get("problem_told") or not await self.service.save(
            item, item.status, now, problem_told=True
        ):
            return
        text = (
            f"I can't prepare the announcement of **{event.name}** yet. {problem}\n"
            "I'll try again every 15 minutes until departure."
        )
        await self._tell_leads(item, event.leads, text)
        await self._tell_staff(text)

    async def _tell_leads(
        self, item: SavedItem, leads: Iterable[int], text: str
    ) -> None:
        """Ping the leads in the weekly thread. Failing doesn't stop the schedule."""
        leads = list(leads)
        try:
            week = await self.model.get_week(item.week_id)
            thread = await get_channel(self.bot, week["thread_id"])
            await thread.send(
                " ".join(f"<@{lead}>" for lead in leads) + f" {text}",
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    roles=False,
                    users=[discord.Object(lead) for lead in leads],
                ),
            )
        except Exception:
            logger.exception("Could not tell the leads about %s.", item.key)

    async def _tell_staff(self, text: str) -> None:
        role_ids = [
            role_id
            for role_id in (self.config.coordinator_role_id, self.config.cmo_role_id)
            if role_id
        ]
        try:
            channel = await get_channel(
                self.bot, self.config.activity_check_channel_id
            )
            await channel.send(
                " ".join(f"<@&{role_id}>" for role_id in role_ids) + f" {text}",
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    users=False,
                    roles=[discord.Object(role_id) for role_id in role_ids],
                ),
            )
        except Exception:
            logger.exception("Could not tell staff about an event announcement.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventAnnouncementPosterCog(bot))
