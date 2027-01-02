"""Posts the Events v2 messages that the Oryxspace website asks for.

Staff manage events on the website only. This cog reads its jobs from the database,
posts them and saves the result. It has no commands. Every job looks up the event again
before posting, so an old job never announces something that changed meanwhile.

Every minute it also creates and updates the events in Discord's Events tab, and closes
requests to lead an extra event that can't be approved anymore. The CMO answers those
requests with buttons. Announcements are posted by the leaders themselves.
"""

import logging
import re
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set

import discord
from discord.ext import commands, tasks

from cogs.cog_helpers import get_channel, utc_now
from database.events_v2_model import Event, EventsV2Model, OutboxJob
from services import events_v2_messages as messages
from services.events_v2_rules import (
    CREATE_BEFORE,
    GONE_AFTER,
    Answer,
    flight_time,
    reason_to_close,
    should_have_discord_event,
)

logger = logging.getLogger(__name__)

STAFF_CHANNEL = "events_staff_channel_id"
STAFF_GUILD = "discord_staff_guild_id"
MAIN_GUILD = "discord_main_guild_id"
CMO_ROLE = "role_cmo_id"
COORDINATOR_ROLE = "role_ec_id"
DEPARTURE_REMINDER = timedelta(hours=1)
THREAD_ARCHIVE_MINUTES = 10080  # 7 days
DISCORD_EVENT_RETRY = timedelta(minutes=15)
# The website asked for these before. Some may still be waiting in the database.
OLD_KINDS = {
    "announcement_post",
    "discord_event_cancel",
    "discord_event_upsert",
    "extra_event_notice",
}

# A handler returns None when it is done, or the reason why it didn't post anything.
Result = Optional[str]


class JobError(Exception):
    """Something staff can fix. The text is shown on the website."""


class ExtraEventButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"ev2_extra:(?P<answer>approved|denied):(?P<request_id>\d+)",
):
    """Its ID contains the request, so it keeps working after a restart."""

    def __init__(self, answer: Answer, request_id: int):
        approves = answer is Answer.APPROVED
        super().__init__(
            discord.ui.Button(
                label="Approve" if approves else "Decline",
                style=(
                    discord.ButtonStyle.success
                    if approves
                    else discord.ButtonStyle.danger
                ),
                custom_id=f"ev2_extra:{answer.value}:{request_id}",
            )
        )
        self.answer = answer
        self.request_id = request_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: "re.Match[str]",
    ):
        return cls(Answer(match["answer"]), int(match["request_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog(EventsMessenger.__name__)
        if cog is None:
            await interaction.response.send_message(
                "This isn't available right now. Please try again later.",
                ephemeral=True,
            )
            return
        await cog.answer_extra_event(interaction, self.request_id, self.answer)


def extra_event_view(request_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for answer in (Answer.APPROVED, Answer.DENIED):
        view.add_item(ExtraEventButton(answer, request_id))
    return view


class EventsMessenger(commands.Cog):
    def __init__(self, bot: commands.Bot, model: EventsV2Model):
        self.bot = bot
        self.model = model
        self._handlers: Dict[str, Callable[[OutboxJob], Awaitable[Result]]] = {
            "week_publish": self._week_publish,
            "week_update": self._week_update,
            "blank_schedule_reminder": self._blank_schedule_reminder,
            "extra_event_answer": self._extra_event_answer,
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
            "leader_limit_raised": self._leader_limit_raised,
            "extra_event_request": self._extra_event_request,
            "event_link_dm": self._event_link_dm,
            "discord_event_cancelled": self._discord_event_cancelled,
            "discord_event_problem": self._discord_event_problem,
            "unclaimed_ping": self._unclaimed_ping,
            "lead_announce_reminder": self._lead_announce_reminder,
            "lead_1h_reminder": self._lead_1h_reminder,
        }

        # What the minute check remembers. Losing it in a restart does no harm.
        self._retry_at: Dict[int, datetime] = {}
        self._without_leader_since: Dict[int, datetime] = {}
        self._sent_details: Dict[int, Dict[str, Any]] = {}
        self._added_jobs: Set[str] = set()

    async def cog_load(self) -> None:
        # Keeps the buttons on existing messages working after a restart.
        self.bot.add_dynamic_items(ExtraEventButton)
        self.deliver_messages.start()
        self.check_events.start()

    async def cog_unload(self) -> None:
        self.check_events.cancel()
        self.deliver_messages.cancel()
        self.bot.remove_dynamic_items(ExtraEventButton)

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

    @tasks.loop(minutes=1)
    async def check_events(self) -> None:
        for check in (self._close_requests, self._update_discord_events):
            try:
                await check(utc_now())
            except Exception:
                logger.exception("Could not check the events (%s).", check.__name__)

    @check_events.before_loop
    async def before_check_events(self) -> None:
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
        if job.kind in OLD_KINDS:
            return "The bot doesn't use this message type anymore."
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

    async def _leader_limit_raised(self, job: OutboxJob, event: Event) -> Result:
        if not event.open_spots:
            return "No spot is open anymore."
        await self._send(
            job, await self._event_channel(event), messages.leader_limit_text(event)
        )
        return None

    async def _event_time_updated(self, job: OutboxJob, event: Event) -> Result:
        await self._refresh_week(job, event.week_id)
        event_url = await self._event_url(event) if event.discord_event_id else None
        await self._send(
            job,
            await self._event_channel(event),
            messages.time_updated_text(event, event_url),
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

    # ==================== EXTRA EVENTS ====================

    async def _extra_event_request(self, job: OutboxJob, event: Event) -> Result:
        """Ask every CMO in a DM, or in the staff channel if no DM arrives."""
        request = await self.model.get_request(job.id)
        if await self.model.get_answer(request):
            return "The request is already closed."
        role = (await self._guild(STAFF_GUILD)).get_role(await self._setting(CMO_ROLE))
        if role is None:
            raise JobError(f"The role of {CMO_ROLE} was not found in the staff server.")
        text = messages.extra_request_text(request, event)
        sent = []
        for member in role.members:
            if member.bot:
                continue
            try:
                sent.append(
                    await self._send(
                        job, member, text, view=extra_event_view(request.id)
                    )
                )
            except discord.Forbidden as error:
                logger.info("Could not DM the CMO %s: %s", member.id, error)
        if not sent:
            sent.append(
                await self._send(
                    job,
                    await self._channel(STAFF_CHANNEL),
                    f"{messages.mention_roles([role.id])} {text}",
                    roles=[role.id],
                    view=extra_event_view(request.id),
                )
            )
        await self.model.save_request_messages(
            request,
            [
                {"channel_id": message.channel.id, "message_id": message.id}
                for message in sent
            ],
        )
        return None

    async def answer_extra_event(
        self, interaction: discord.Interaction, request_id: int, answer: Answer
    ) -> None:
        """Someone pressed a button. The messages follow with the job of the answer."""
        await interaction.response.defer()
        try:
            problem = await self._save_answer(interaction, request_id, answer)
        except Exception:
            logger.exception("Could not answer the extra event request %s.", request_id)
            problem = "I couldn't save your answer. Please try again."
        if problem:
            await interaction.followup.send(problem, ephemeral=True)

    async def _save_answer(
        self, interaction: discord.Interaction, request_id: int, answer: Answer
    ) -> Optional[str]:
        """Returns what to tell the person who pressed the button, if anything."""
        user_id = interaction.user.id
        # Checked again here, because someone may have lost the role since the DM.
        member = (await self._guild(STAFF_GUILD)).get_member(user_id)
        cmo_role_id = await self._setting(CMO_ROLE)
        if member is None or all(role.id != cmo_role_id for role in member.roles):
            return "Only the CMO can answer this request."
        request = await self.model.get_request(request_id)
        if request is None:
            return "This request doesn't exist anymore."
        event = await self.model.get_event(request.event_id)
        reason = reason_to_close(event, request.pilot_id, utc_now())
        if reason or answer is Answer.DENIED:
            by = None if reason else user_id
            saved = await self.model.answer_request(
                request, (reason or answer).value, by
            )
        else:
            saved = await self.model.approve_request(request, event, user_id)
        outcome = await self.model.get_answer(request)
        if outcome is None:
            return "The event changed at the same moment. Please try again."
        await self._show_outcome(interaction.message, outcome)
        if reason or not saved:
            return "This request was already closed. The message shows how it ended."
        return None

    async def _extra_event_answer(self, job: OutboxJob) -> Result:
        """Show the answer on the messages with the buttons, and tell the pilot."""
        request = await self.model.get_request(job.payload["request_id"])
        if request is None:
            return "The request was deleted."
        for saved in request.messages:
            try:
                message = await self.bot.get_partial_messageable(
                    saved["channel_id"]
                ).fetch_message(saved["message_id"])
                await self._show_outcome(message, job.payload)
            except (discord.NotFound, discord.Forbidden) as error:
                logger.info("Could not close the request %s: %s", request.id, error)
        event = await self.model.get_event(request.event_id)
        text = messages.extra_answer_text(job.payload, event) if event else None
        leader = messages.leader_from_payload(request.payload["leader"])
        if text and leader.discord_id:
            await self._tell_member(job, event, leader.discord_id, text)
        return None

    async def _show_outcome(
        self, message: discord.Message, answer: Dict[str, Any]
    ) -> None:
        if not message.components:
            return  # It already shows the outcome.
        await message.edit(
            content=f"{message.content}\n\n{messages.extra_outcome_text(answer)}",
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _close_requests(self, now: datetime) -> None:
        """Close requests that can't be approved anymore, for example after departure."""
        for request in await self.model.open_requests():
            event = await self.model.get_event(request.event_id)
            reason = reason_to_close(event, request.pilot_id, now)
            if reason:
                await self.model.answer_request(request, reason.value)

    # ==================== DISCORD EVENTS TAB ====================

    async def _update_discord_events(self, now: datetime) -> None:
        """Create, change or cancel what is due. One failure doesn't stop the others."""
        events = [
            event
            for event in await self.model.get_discord_events(now, CREATE_BEFORE)
            if event.closes_at > now and self._retry_at.get(event.id, now) <= now
        ]
        known_ids = {event.discord_event_id for event in events}
        existing: Optional[List[discord.ScheduledEvent]] = None
        for event in events:
            is_wanted = should_have_discord_event(event)
            if is_wanted:
                self._without_leader_since.pop(event.id, None)
                if not event.discord_event_id and event.start - now > CREATE_BEFORE:
                    continue
            try:
                if is_wanted:
                    guild = await self._guild(MAIN_GUILD)
                    if existing is None:
                        existing = await guild.fetch_scheduled_events(with_counts=False)
                    await self._save_discord_event(guild, event, existing, known_ids)
                elif event.discord_event_id and self._is_gone(event, now):
                    await self._cancel_discord_event(event)
                self._retry_at.pop(event.id, None)
            except Exception as error:
                self._retry_at[event.id] = now + DISCORD_EVENT_RETRY
                logger.exception(
                    "The Discord event of event %s failed; retrying in 15 minutes.",
                    event.id,
                )
                if is_wanted and isinstance(error, (JobError, discord.Forbidden)):
                    await self._add_job(
                        "discord_event_problem",
                        f"{event.id}:{event.event_date}",
                        event_id=event.id,
                        problem=(
                            str(error)
                            if isinstance(error, JobError)
                            else f"Discord refused it: {error.text or error}."
                        ),
                    )

    def _is_gone(self, event: Event, now: datetime) -> bool:
        """An event without a leader gets some time, because someone may claim it."""
        if not event.is_published or event.start is None:
            return True
        return now - self._without_leader_since.setdefault(event.id, now) >= GONE_AFTER

    async def _save_discord_event(
        self,
        guild: discord.Guild,
        event: Event,
        existing_events: List[discord.ScheduledEvent],
        known_ids: Set[Optional[int]],
    ) -> None:
        """Create or change the Discord event, and send its link to new leaders."""
        distance = self.bot.flightdata.calculate_distance(event.dep_icao, event.arr_icao)
        details = messages.discord_event_details(event, flight_time(distance))
        for discord_event in existing_events:
            if event.discord_event_id:
                is_same = discord_event.id == event.discord_event_id
            else:
                # Made just before the bot stopped, so its ID wasn't saved.
                is_same = (
                    discord_event.id not in known_ids
                    and discord_event.creator_id == self.bot.user.id
                    and discord_event.name == details["name"]
                    and discord_event.start_time == details["start_time"]
                )
            if not is_same:
                continue
            is_different = any(
                (getattr(discord_event, key) or "") != value
                for key, value in details.items()
            )
            # Discord can't change the start of an event that someone started by hand.
            # The same details are sent once, in case Discord saves them differently.
            if (
                is_different
                and discord_event.status is discord.EventStatus.scheduled
                and self._sent_details.get(event.id) != details
            ):
                await discord_event.edit(**details)
                self._sent_details[event.id] = details
            break
        else:
            discord_event = await guild.create_scheduled_event(
                **details,
                entity_type=discord.EntityType.external,
                privacy_level=discord.PrivacyLevel.guild_only,
            )
            self._sent_details[event.id] = details
        if discord_event.id != event.discord_event_id:
            await self.model.save_discord_event(event.id, discord_event.id)
            known_ids.add(discord_event.id)
        for leader in event.leaders:
            if leader.discord_id:
                await self._add_job(
                    "event_link_dm",
                    f"{leader.claim_id}:{discord_event.id}",
                    event_id=event.id,
                    discord_id=str(leader.discord_id),
                )

    async def _cancel_discord_event(self, event: Event) -> None:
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
        self._without_leader_since.pop(event.id, None)
        self._sent_details.pop(event.id, None)
        if event.is_published and event.start is not None:
            await self._add_job(
                "discord_event_cancelled", str(event.discord_event_id), event_id=event.id
            )

    async def _add_job(self, kind: str, key: str, **payload: Any) -> None:
        """Send a message once, with the same retries as the jobs of the website."""
        key = f"{kind}:{key}"
        if key not in self._added_jobs:
            await self.model.add_job(kind, key, payload)
            self._added_jobs.add(key)

    async def _event_link_dm(self, job: OutboxJob, event: Event) -> Result:
        member_id = int(job.payload["discord_id"])
        if member_id not in _discord_ids(event.leaders):
            return "They don't lead the event anymore."
        if not event.discord_event_id:
            return "The Discord event was cancelled."
        text = messages.event_link_text(event, await self._event_url(event))
        await self._tell_member(job, event, member_id, text)
        return None

    async def _discord_event_cancelled(self, job: OutboxJob, event: Event) -> Result:
        if event.leaders:
            return "Someone leads the event again."
        await self._send(
            job,
            await self._event_channel(event),
            messages.discord_event_cancelled_text(event),
        )
        return None

    async def _discord_event_problem(self, job: OutboxJob, event: Event) -> Result:
        if event.discord_event_id:
            return "The Discord event is online now."
        role_id = (await self.model.get_discord_settings()).get(COORDINATOR_ROLE)
        roles = [role_id] if role_id else []
        await self._send(
            job,
            await self._event_channel(event),
            messages.discord_event_problem_text(event, roles, job.payload["problem"]),
            users=_discord_ids(event.leaders),
            roles=roles,
        )
        return None

    async def _event_url(self, event: Event) -> str:
        guild_id = await self._setting(MAIN_GUILD)
        return f"https://discord.com/events/{guild_id}/{event.discord_event_id}"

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

    async def _tell_member(
        self, job: OutboxJob, event: Event, member_id: int, text: str
    ) -> None:
        """Send a DM, or ping them in the weekly thread if they don't accept DMs."""
        try:
            user = self.bot.get_user(member_id) or await self.bot.fetch_user(member_id)
            await self._send(job, user, text)
        except (discord.Forbidden, discord.NotFound):
            await self._send(
                job,
                await self._event_channel(event),
                f"<@{member_id}> {text}",
                part=1,
                users=[member_id],
            )

    async def _send(
        self,
        job: OutboxJob,
        target: discord.abc.Messageable,
        text: Optional[str] = None,
        *,
        part: int = 0,
        users: Iterable[int] = (),
        roles: Iterable[int] = (),
        **options: Any,
    ) -> discord.Message:
        """Send a message that pings only the given users and roles."""
        return await target.send(
            text,
            # Discord returns the first message if the same nonce is sent again within
            # a few minutes. So a retry doesn't post twice.
            nonce=f"ev2-{job.id}-{part}",
            allowed_mentions=discord.AllowedMentions(
                everyone=False,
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
