"""Posts the Events v2 messages that the Oryxspace website asks for.

Staff manage events on the website only. This cog reads its jobs from the database,
posts them and saves the result. It has no commands. Every job looks up the event again
before posting, so an old job never announces something that changed meanwhile.
"""

import io
import logging
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional

import discord
from discord.ext import commands, tasks

from cogs.cog_helpers import get_channel, utc_now
from database.events_v2_model import Event, EventsV2Model, OutboxJob
from services import events_v2_messages as messages

logger = logging.getLogger(__name__)

STAFF_CHANNEL = "events_staff_channel_id"
ANNOUNCEMENT_CHANNEL = "events_announcement_channel_id"
STAFF_GUILD = "discord_staff_guild_id"
MAIN_GUILD = "discord_main_guild_id"
DEPARTURE_REMINDER = timedelta(hours=1)
THREAD_ARCHIVE_MINUTES = 10080  # 7 days

# A handler returns None when it is done, or the reason why it didn't post anything.
Result = Optional[str]


class JobError(Exception):
    """Something staff can fix. The text is shown on the website."""


class EventsMessenger(commands.Cog):
    def __init__(self, bot: commands.Bot, model: EventsV2Model):
        self.bot = bot
        self.model = model
        self._handlers: Dict[str, Callable[[OutboxJob], Awaitable[Result]]] = {
            "week_publish": self._week_publish,
            "week_update": self._week_update,
            "blank_schedule_reminder": self._blank_schedule_reminder,
            "discord_event_cancel": self._discord_event_cancel,
            "activity_report": self._activity_report,
            "thursday_reminder_dm": self._thursday_reminder_dm,
        }
        # Only run while the event is published and hasn't departed.
        self._event_handlers: Dict[
            str, Callable[[OutboxJob, Event], Awaitable[Result]]
        ] = {
            "claim_posted": self._claim_posted,
            "claim_cancelled": self._claim_cancelled,
            "event_time_updated": self._event_time_updated,
            "extra_event_notice": self._extra_event_notice,
            "discord_event_upsert": self._discord_event_upsert,
            "announcement_post": self._announcement_post,
            "unclaimed_ping": self._unclaimed_ping,
            "lead_announce_reminder": self._lead_announce_reminder,
            "lead_1h_reminder": self._lead_1h_reminder,
        }

    async def cog_load(self) -> None:
        self.deliver_messages.start()

    async def cog_unload(self) -> None:
        self.deliver_messages.cancel()

    # ==================== JOBS ====================

    @tasks.loop(seconds=15)
    async def deliver_messages(self) -> None:
        try:
            while job := await self.model.claim_next_job():
                await self._run_job(job)
        except Exception:
            logger.exception("Could not deliver the event messages.")

    @deliver_messages.before_loop
    async def before_deliver_messages(self) -> None:
        await self.bot.wait_until_ready()

    async def _run_job(self, job: OutboxJob) -> None:
        try:
            skipped = await self._handle(job)
        except Exception as error:
            if isinstance(error, JobError):
                logger.warning("Event job %s (%s): %s", job.id, job.kind, error)
                text = str(error)
            else:
                logger.exception("Event job %s (%s) failed.", job.id, job.kind)
                text = f"{type(error).__name__}: {error}"
            await self.model.retry_job(job, text)
            return
        await self.model.finish_job(job, skipped)

    async def _handle(self, job: OutboxJob) -> Result:
        if job.kind in self._handlers:
            return await self._handlers[job.kind](job)
        if job.kind not in self._event_handlers:
            raise JobError(f"The bot doesn't know the message type {job.kind}.")
        event = await self.model.get_event(_event_id(job))
        if event is None or not event.is_published:
            return "The event is not published anymore."
        if event.closes_at <= utc_now():
            return "The event has already departed."
        return await self._event_handlers[job.kind](job, event)

    # ==================== WEEKLY SCHEDULE ====================

    async def _week_publish(self, job: OutboxJob) -> Result:
        week_id = job.payload["week_id"]
        if _week_is_over(week_id):
            return "The week is already over."
        roles = _role_ids(job)
        thread = await self._sync_week(job, week_id, roles)
        await self._send(
            job, thread, messages.week_thread_text(roles), part=1, roles=roles
        )
        return None

    async def _week_update(self, job: OutboxJob) -> Result:
        week_id = job.payload["week_id"]
        if _week_is_over(week_id):
            return "The week is already over."
        await self._sync_week(job, week_id)
        return None

    async def _sync_week(
        self, job: OutboxJob, week_id: str, roles: Iterable[int] = ()
    ) -> discord.Thread:
        """Make the schedule message and its thread match the database.

        Creates what is missing, so it can go on after it was interrupted.
        """
        week = await self.model.get_week(week_id)
        if week is None:
            raise JobError(f"Week {week_id} is not in the database.")
        events = await self.model.get_week_events(week_id)
        channel = await self._channel(STAFF_CHANNEL)
        message = None
        if week.message_id:
            try:
                message = await channel.fetch_message(week.message_id)
            except discord.NotFound:
                logger.warning("The schedule of %s was deleted; posting it again.", week_id)
        if message is None:
            message = await self._send(
                job,
                channel,
                messages.mention_roles(roles) or None,
                roles=roles,
                embed=messages.build_week_embed(week_id, events, None),
            )
            await self.model.save_week_post(week_id, message.id, week.thread_id)
        thread = await self._week_thread(message, week_id, week.thread_id)
        if thread.id != week.thread_id:
            await self.model.save_week_post(week_id, message.id, thread.id)
        await message.edit(
            embed=messages.build_week_embed(week_id, events, thread.id)
        )
        return thread

    async def _week_thread(
        self, message: discord.Message, week_id: str, thread_id: Optional[int]
    ) -> discord.Thread:
        # The thread of a message has the same ID. It may exist without being saved.
        for known_id in filter(None, (thread_id, message.id)):
            try:
                channel = await self.bot.fetch_channel(known_id)
            except discord.NotFound:
                continue
            if isinstance(channel, discord.Thread):
                return channel
        return await message.create_thread(
            name=messages.week_thread_name(week_id),
            auto_archive_duration=THREAD_ARCHIVE_MINUTES,
        )

    async def _refresh_week(self, job: OutboxJob, week_id: str) -> None:
        """Show a new time or leader in a schedule that is already posted."""
        week = await self.model.get_week(week_id)
        if week is not None and week.message_id:
            await self._sync_week(job, week_id)

    async def _blank_schedule_reminder(self, job: OutboxJob) -> Result:
        week_id = job.payload["week_id"]
        publish_at = messages.publish_deadline(week_id)
        if publish_at <= utc_now():
            return "The reminder is too late."
        roles = _role_ids(job)
        await self._send(
            job,
            await self._channel(STAFF_CHANNEL),
            messages.blank_schedule_text(roles, week_id, publish_at),
            roles=roles,
        )
        return None

    # ==================== CLAIMS ====================

    async def _claim_posted(self, job: OutboxJob, event: Event) -> Result:
        leader = messages.leader_from_payload(job.payload["leader"])
        await self._refresh_week(job, event.week_id)
        await self._send(
            job,
            await self._event_channel(event),
            messages.claim_text(event, leader),
            users=_discord_ids([leader]),
            embed=messages.build_claim_embed(event, leader),
        )
        return None

    async def _claim_cancelled(self, job: OutboxJob, event: Event) -> Result:
        roles = _role_ids(job)
        leader = messages.leader_from_payload(job.payload["leader"])
        await self._refresh_week(job, event.week_id)
        await self._send(
            job,
            await self._event_channel(event),
            messages.claim_cancelled_text(
                event,
                leader,
                roles,
                job.payload["removed_by_staff"],
                job.payload["reason"],
            ),
            users=_discord_ids([leader]),
            roles=roles,
        )
        return None

    async def _extra_event_notice(self, job: OutboxJob, event: Event) -> Result:
        roles = _role_ids(job)
        await self._send(
            job,
            await self._channel(STAFF_CHANNEL),
            messages.extra_event_text(
                event,
                messages.leader_from_payload(job.payload["leader"]),
                roles,
                job.payload["weekly_claims"],
            ),
            roles=roles,
        )
        return None

    async def _event_time_updated(self, job: OutboxJob, event: Event) -> Result:
        await self._refresh_week(job, event.week_id)
        await self._send(
            job,
            await self._event_channel(event),
            messages.time_updated_text(event),
            users=_discord_ids(event.leaders),
        )
        return None

    # ==================== REMINDERS ====================

    async def _unclaimed_ping(self, job: OutboxJob, event: Event) -> Result:
        if event.leaders:
            return "Someone leads the event now."
        roles = _role_ids(job)
        await self._send(
            job,
            await self._event_channel(event),
            messages.unclaimed_text(event, roles),
            roles=roles,
        )
        return None

    async def _lead_announce_reminder(self, job: OutboxJob, event: Event) -> Result:
        announcement = await self.model.get_announcement(event.id)
        if announcement is not None and announcement.is_scheduled:
            return "An announcement is scheduled now."
        return await self._remind_leaders(
            job, event, messages.announce_reminder_text(event)
        )

    async def _lead_1h_reminder(self, job: OutboxJob, event: Event) -> Result:
        if event.start is None or event.start - utc_now() > DEPARTURE_REMINDER:
            # The website asks for a new reminder for the new time.
            return "The departure time changed."
        return await self._remind_leaders(
            job, event, messages.departure_reminder_text(event)
        )

    async def _remind_leaders(
        self, job: OutboxJob, event: Event, text: str
    ) -> Result:
        if not event.leaders:
            return "Nobody leads the event anymore."
        await self._send(
            job,
            await self._event_channel(event),
            text,
            users=_discord_ids(event.leaders),
        )
        return None

    async def _thursday_reminder_dm(self, job: OutboxJob) -> Result:
        now = utc_now()
        events = [
            event
            for event in await self.model.get_week_events(job.payload["week_id"])
            if not event.leaders and event.closes_at > now
        ]
        if not events:
            return "All events have a leader now."
        skipped = {int(member_id) for member_id in job.payload["skip_discord_ids"]}
        members = await self._coordinators(job)
        if members is None:
            raise JobError("The Event Coordinator role was not found in the staff server.")
        embed = messages.build_thursday_embed(events)
        for member in members:
            if member.id in skipped:
                continue
            try:
                await self._send(job, member, embed=embed)
            except discord.HTTPException as error:
                # Not tried again, because the others would get a second message.
                logger.info("Could not remind coordinator %s: %s", member.id, error)
        return None

    async def _activity_report(self, job: OutboxJob) -> Result:
        if _week_is_over(job.payload["week_id"], grace=timedelta(days=7)):
            return "The report is too old."
        led = {row["discord_id"] for row in job.payload["coordinators"]}
        members = await self._coordinators(job) or []
        await self._send(
            job,
            await self._channel(STAFF_CHANNEL),
            embed=messages.build_report_embed(
                job.payload,
                [member.id for member in members if str(member.id) not in led],
            ),
        )
        return None

    async def _coordinators(self, job: OutboxJob) -> Optional[List[discord.Member]]:
        """Members with the Event Coordinator role, or None if the role isn't found."""
        role_id = job.payload["coordinator_role_id"]
        if not role_id:
            return None
        role = (await self._guild(STAFF_GUILD)).get_role(int(role_id))
        if role is None:
            return None
        return [member for member in role.members if not member.bot]

    # ==================== ANNOUNCEMENT ====================

    async def _announcement_post(self, job: OutboxJob, event: Event) -> Result:
        announcement = await self.model.get_announcement(event.id)
        if announcement is None or not announcement.is_scheduled:
            return "The announcement is not scheduled anymore."
        if announcement.is_posted:
            return "The announcement was already posted."
        event_url = None
        if event.discord_event_id:
            guild = await self._guild(MAIN_GUILD)
            event_url = f"https://discord.com/events/{guild.id}/{event.discord_event_id}"
        parts, everyone = messages.build_announcement(
            announcement.text, announcement.mention_ids, event_url
        )
        channel = await self._channel(ANNOUNCEMENT_CHANNEL)
        sent = []
        for number, text in enumerate(parts):
            options: Dict[str, Any] = {}
            if number == len(parts) - 1 and announcement.image:
                options["file"] = discord.File(
                    io.BytesIO(announcement.image), announcement.image_name
                )
            sent.append(
                await self._send(
                    job,
                    channel,
                    text,
                    part=number,
                    users=announcement.mention_ids,
                    everyone=everyone,
                    **options,
                )
            )
        await self.model.finish_announcement(event, sent[0].id)
        return None

    # ==================== DISCORD EVENTS TAB ====================

    async def _discord_event_upsert(self, job: OutboxJob, event: Event) -> Result:
        if event.start is None:
            return "The event has no departure time anymore."
        guild = await self._guild(MAIN_GUILD)
        details = messages.discord_event_details(event)
        for existing in await guild.fetch_scheduled_events(with_counts=False):
            if event.discord_event_id:
                is_same = existing.id == event.discord_event_id
            else:
                # Made just before the bot stopped, so its ID wasn't saved.
                is_same = (
                    existing.creator_id == self.bot.user.id
                    and existing.name == details["name"]
                    and existing.start_time == details["start_time"]
                )
            if not is_same:
                continue
            # Discord can't change the start of an event that someone started by hand.
            if existing.status is discord.EventStatus.scheduled:
                await existing.edit(**details)
            break
        else:
            existing = await guild.create_scheduled_event(
                **details,
                entity_type=discord.EntityType.external,
                privacy_level=discord.PrivacyLevel.guild_only,
            )
        if existing.id != event.discord_event_id:
            await self.model.save_discord_event(event.id, existing.id)
        return None

    async def _discord_event_cancel(self, job: OutboxJob) -> Result:
        event = await self.model.get_event(_event_id(job))
        if event is None:
            return "The event was deleted."
        if event.is_published and event.start is not None:
            return "The event is online again."
        if event.status == "cancelled":
            await self.model.delete_announcement_image(event)
        if not event.discord_event_id:
            return "There is no Discord event to cancel."
        guild = await self._guild(MAIN_GUILD)
        try:
            discord_event = await guild.fetch_scheduled_event(
                event.discord_event_id, with_counts=False
            )
            if discord_event.status is discord.EventStatus.scheduled:
                await discord_event.cancel()
        except discord.NotFound:
            pass  # Someone deleted it.
        await self.model.save_discord_event(event.id, None)
        return None

    # ==================== DISCORD ====================

    async def _setting(self, key: str) -> int:
        value = (await self.model.get_discord_settings()).get(key)
        if not value:
            raise JobError(f"{key} is not filled in on the settings page.")
        return value

    async def _guild(self, key: str) -> discord.Guild:
        guild = self.bot.get_guild(await self._setting(key))
        if guild is None:
            raise JobError(f"The bot is not in the server of {key}.")
        return guild

    async def _channel(self, key: str) -> discord.abc.Messageable:
        channel_id = await self._setting(key)
        try:
            return await get_channel(self.bot, channel_id)
        except (discord.NotFound, discord.Forbidden) as error:
            raise JobError(f"The bot can't open the channel of {key}.") from error

    async def _event_channel(self, event: Event) -> discord.abc.Messageable:
        """The weekly thread, or the staff channel while the week isn't published."""
        week = await self.model.get_week(event.week_id)
        if week is None or not week.is_published:
            return await self._channel(STAFF_CHANNEL)
        if not week.thread_id:
            raise JobError(f"The schedule of {event.week_id} is not posted yet.")
        return await get_channel(self.bot, week.thread_id)

    async def _send(
        self,
        job: OutboxJob,
        target: discord.abc.Messageable,
        text: Optional[str] = None,
        *,
        part: int = 0,
        users: Iterable[int] = (),
        roles: Iterable[int] = (),
        everyone: bool = False,
        **options: Any,
    ) -> discord.Message:
        """Send a message that pings only the given users and roles."""
        return await target.send(
            text,
            # Discord returns the first message if the same nonce is sent again within
            # a few minutes. So a retry doesn't post twice.
            nonce=f"ev2-{job.id}-{part}",
            allowed_mentions=discord.AllowedMentions(
                everyone=everyone,
                users=[discord.Object(user_id) for user_id in users],
                roles=[discord.Object(role_id) for role_id in roles],
                replied_user=False,
            ),
            **options,
        )


def _event_id(job: OutboxJob) -> int:
    return job.payload.get("event", job.payload)["event_id"]


def _role_ids(job: OutboxJob) -> List[int]:
    return [int(role_id) for role_id in job.payload["mention_role_ids"]]


def _discord_ids(leaders) -> List[int]:
    return [leader.discord_id for leader in leaders if leader.discord_id]


def _week_is_over(week_id: str, grace: timedelta = timedelta()) -> bool:
    monday = datetime.combine(
        messages.week_start_of(week_id), datetime.min.time(), utc_now().tzinfo
    )
    return utc_now() >= monday + timedelta(days=7) + grace


async def setup(bot: commands.Bot) -> None:
    if bot.events_v2_model is None:
        logger.info("EVENTS_V2_DB_NAME is not set; the Events v2 messenger is off.")
        return
    await bot.add_cog(EventsMessenger(bot, bot.events_v2_model))
