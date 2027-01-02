"""Creates the Discord event of each claimed event, and sends its link to the hosts.

The rules live in `services/events/discord_events.py`. The bot looks for what it already
made, so a crash never causes a second Discord event.
"""

import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import Dict, Iterable, Optional

import discord
from discord.ext import commands, tasks

from cogs.cog_helpers import get_channel, timestamp, utc_now
from database.events_model import SavedItem
from services.events.discord_events import (
    CANCELLED,
    FINISHED,
    DiscordEventService,
    EventDetails,
    HostedEvent,
    Result,
    Step,
    description,
    discord_event_version,
    load_events_channel_id,
    route_airports,
    saved_details,
    untold_hosts,
)
from services.events.formatting import event_details_view

logger = logging.getLogger(__name__)

RETRY_DELAY = timedelta(minutes=15)
DEFAULT_FLIGHT_TIME = timedelta(hours=4)
CRUISE_SPEED_KNOTS = 460
TAXI_AND_CLIMB = timedelta(minutes=30)
# A form must open within 3 seconds.
FORM_TIMEOUT_SECONDS = 2
# Limits set by Discord
MAX_EVENT_NAME = 100
MAX_EVENT_LOCATION = 100
TRY_LATER = "Something went wrong, so nothing was saved. Please try again later."
PROBLEMS = {
    Result.NOT_HOST: "Only the hosts of this event can add details.",
    Result.DEPARTED: "This event has already departed.",
}


class EventProblem(Exception):
    """Something staff have to fix, for example a missing permission."""


class EventDetailsButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"event_details:(?P<week>[^:]+):(?P<event>[^:]+)",
):
    """The event is in the button, so it survives restarts.

    `event_details_view` makes the buttons that are sent.
    """

    def __init__(self, button: discord.ui.Button, week_id: str, event_id: str):
        super().__init__(button)
        self.week_id = week_id
        self.event_id = event_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: "re.Match[str]",
    ):
        return cls(item, match["week"], match["event"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("EventDiscordEventsCog")
        if cog is None:
            await interaction.response.send_message(TRY_LATER, ephemeral=True)
            return
        await cog.open_form(interaction, self.week_id, self.event_id)


class EventDetailsForm(discord.ui.Modal, title="Discord event details"):
    def __init__(
        self, cog: "EventDiscordEventsCog", event: HostedEvent, details: EventDetails
    ):
        super().__init__()
        self.cog = cog
        self.event = event
        self.aircraft = discord.ui.TextInput(
            default=(details.aircraft or event.aircraft)[:150] or None,
            placeholder="For example: A350-900 Qatar Airways",
            max_length=150,
            required=False,
        )
        self.server = discord.ui.TextInput(
            default=details.server[:50] or None,
            placeholder="For example: Expert",
            max_length=50,
            required=False,
        )
        self.notes = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=details.notes[:600] or None,
            placeholder="For example the gates, flight plan or cruise altitude",
            max_length=600,
            required=False,
        )
        self.add_item(
            discord.ui.Label(
                text="Aircraft and livery",
                description="All of this is only shown in the Discord event.",
                component=self.aircraft,
            )
        )
        self.add_item(discord.ui.Label(text="Server", component=self.server))
        self.add_item(
            discord.ui.Label(
                text="Other details",
                description="The route and departure time are added for you.",
                component=self.notes,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        details = EventDetails(
            self.aircraft.value.strip(),
            self.server.value.strip(),
            self.notes.value.strip(),
        )
        await interaction.followup.send(
            await self.cog.save_details(interaction.user.id, self.event, details),
            ephemeral=True,
        )

    async def on_error(
        self, interaction: discord.Interaction, error: Exception
    ) -> None:
        logger.error("The form for event details failed.", exc_info=error)
        if interaction.response.is_done():
            await interaction.followup.send(TRY_LATER, ephemeral=True)
        else:
            await interaction.response.send_message(TRY_LATER, ephemeral=True)


class EventDiscordEventsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.model = bot.events_model
        self.config = bot.events_service.config
        self.service = DiscordEventService(bot.events_model)
        self.events_channel_id = load_events_channel_id()
        self._retry_at: Dict[str, datetime] = {}

    async def cog_load(self) -> None:
        # Keeps the buttons on existing messages working after a restart.
        self.bot.add_dynamic_items(EventDetailsButton)
        self.update_discord_events.start()

    async def cog_unload(self) -> None:
        self.update_discord_events.cancel()
        self.bot.remove_dynamic_items(EventDetailsButton)

    # ==================== DETAILS ====================

    async def open_form(
        self, interaction: discord.Interaction, week_id: str, event_id: str
    ) -> None:
        try:
            result, event, item = await asyncio.wait_for(
                self.service.get_event(
                    interaction.user.id, week_id, event_id, utc_now()
                ),
                FORM_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.exception("Could not open the details of event %s.", event_id)
            await interaction.response.send_message(
                "I couldn't open the form. Please press the button again.",
                ephemeral=True,
            )
            return
        if result is not Result.DONE:
            await interaction.response.send_message(PROBLEMS[result], ephemeral=True)
            return
        await interaction.response.send_modal(
            EventDetailsForm(self, event, saved_details(item))
        )

    async def save_details(
        self, member_id: int, event: HostedEvent, details: EventDetails
    ) -> str:
        """Save what a host filled in, and return the private reply."""
        now = utc_now()
        try:
            result, event, exists = await self.service.save_details(
                member_id, event.week_id, event.event_id, details, now
            )
        except Exception:
            logger.exception("Could not save the details of an event.")
            return TRY_LATER
        if result is not Result.DONE:
            return PROBLEMS[result]
        if exists:
            after = "I'll update the Discord event in a minute."
        elif event.departure is None:
            after = (
                "I'll create the Discord event 30 hours before departure, once the "
                "event has a departure time."
            )
        elif event.create_at <= now:
            after = "I'll create the Discord event in a minute and DM you its link."
        else:
            after = (
                f"I'll create the Discord event on {timestamp(event.create_at)} and "
                "DM you its link."
            )
        return (
            f"✅ Saved for **{event.name}**. {after}\n"
            "These details are only shown in the Discord event. I don't post an "
            "announcement, so please do that yourself."
        )

    # ==================== SCHEDULE ====================

    @tasks.loop(minutes=1)
    async def update_discord_events(self) -> None:
        if not self.events_channel_id:
            return
        try:
            await self.run_schedule(utc_now())
        except Exception:
            logger.exception("Could not check the Discord events.")

    @update_discord_events.before_loop
    async def before_update_discord_events(self) -> None:
        await self.bot.wait_until_ready()

    async def run_schedule(self, now: datetime) -> None:
        """Do what is due. One failing event doesn't stop the others."""
        for item, event in await self.service.tracked_events(now):
            source = item or event
            key = f"{source.week_id}:{source.event_id}"
            if now < self._retry_at.get(key, now):
                continue
            try:
                await self._run_step(item, event, now)
                self._retry_at.pop(key, None)
            except EventProblem as problem:
                self._retry_at[key] = now + RETRY_DELAY
                logger.warning("The Discord event of %s has a problem: %s", key, problem)
            except Exception:
                self._retry_at[key] = now + RETRY_DELAY
                logger.exception(
                    "The Discord event of %s failed; retrying in 15 minutes.", key
                )

    async def _run_step(
        self, item: Optional[SavedItem], event: Optional[HostedEvent], now: datetime
    ) -> None:
        step = self.service.next_step(item, event, now)
        if step is Step.FINISH:
            await self.service.close(item, now, FINISHED)
        elif step is Step.CANCEL:
            await self._cancel_discord_event(item, now)
        elif step in (Step.UPDATE, Step.TELL_HOSTS):
            if item is None:
                item = await self.service.start(event)
            if item is not None and step is Step.UPDATE:
                item = await self._update_discord_event(item, event, now)
            if item is not None:
                await self._tell_hosts(item, event, now)

    # ==================== DISCORD EVENT ====================

    async def _update_discord_event(
        self, item: SavedItem, event: HostedEvent, now: datetime
    ) -> Optional[SavedItem]:
        """Create or change the Discord event. None if the item changed meanwhile."""
        try:
            guild = await self._get_guild()
            discord_event = await self._get_discord_event(guild, item, event)
        except (EventProblem, discord.Forbidden) as error:
            problem = (
                str(error)
                if isinstance(error, EventProblem)
                else f"Discord refused it: {error.text or error}"
            )
            await self._report_problem(item, event, problem, now)
            raise EventProblem(problem) from error
        is_new = discord_event.id != item.data.get("discord_event_id")
        told = [] if is_new else item.data.get("told", [])
        old_departure = item.data.get("departure")
        departure = event.departure.isoformat()
        saved = await self.service.save(
            item,
            now,
            event_name=event.name,
            discord_event_id=discord_event.id,
            discord_event_version=discord_event_version(event, saved_details(item)),
            guild_id=guild.id,
            departure=departure,
            told=told,
            problem_told=False,
        )
        if saved is not None and old_departure not in (None, departure):
            for host in set(told) & set(event.hosts):
                await self._tell_host(
                    event,
                    host,
                    f"The departure time of **{event.name}** changed to "
                    f"{timestamp(event.departure)}, and I updated the Discord event. If "
                    "you already announced it, please tell everyone about the new time."
                    f"\n{discord_event.url}",
                )
        return saved

    async def _get_guild(self) -> discord.Guild:
        try:
            channel = await get_channel(self.bot, self.events_channel_id)
        except (discord.NotFound, discord.Forbidden) as error:
            raise EventProblem(
                f"I can't open the events channel <#{self.events_channel_id}>."
            ) from error
        if not channel.guild.me.guild_permissions.create_events:
            raise EventProblem(
                f"I'm missing the Create Events permission in {channel.guild.name}."
            )
        return channel.guild

    async def _get_discord_event(
        self, guild: discord.Guild, item: SavedItem, event: HostedEvent
    ) -> discord.ScheduledEvent:
        """The up-to-date Discord event. Created only if there is none."""
        details = {
            "name": event.name[:MAX_EVENT_NAME],
            "description": description(event, saved_details(item)),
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
            # The start of an event that someone started by hand can't be changed.
            if existing.status is discord.EventStatus.scheduled and any(
                (getattr(existing, key) or "") != value
                for key, value in details.items()
            ):
                await existing.edit(**details)
            return existing
        return await guild.create_scheduled_event(
            **details,
            entity_type=discord.EntityType.external,
            privacy_level=discord.PrivacyLevel.guild_only,
        )

    async def _cancel_discord_event(self, item: SavedItem, now: datetime) -> None:
        """Nobody hosts the event anymore, or it left the sheet."""
        guild = self.bot.get_guild(item.data["guild_id"])
        if guild is None:
            raise EventProblem("I can't see the server of the Discord event.")
        try:
            discord_event = await guild.fetch_scheduled_event(
                item.data["discord_event_id"], with_counts=False
            )
            if discord_event.status is discord.EventStatus.scheduled:
                await discord_event.cancel()
        except discord.NotFound:
            pass  # Someone deleted it.
        if await self.service.close(item, now, CANCELLED) is None:
            return
        await self._post_in_thread(
            item.week_id,
            f"I cancelled the Discord event of **{item.data['event_name']}**, because "
            "nobody hosts it anymore or it was removed from the sheet. If someone "
            "claims it again, I'll create a new one.",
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

    # ==================== MESSAGES ====================

    async def _tell_hosts(
        self, item: SavedItem, event: HostedEvent, now: datetime
    ) -> None:
        """Send the link to each host who doesn't have it yet."""
        url = (
            f"https://discord.com/events/{item.data['guild_id']}/"
            f"{item.data['discord_event_id']}"
        )
        for host in untold_hosts(item, event):
            told = item.data.get("told", [])
            # Saved first, so a change at the same moment can't cause a second message.
            item = await self.service.save(item, now, told=[*told, host])
            if item is None:
                return
            if not await self._tell_host(
                event,
                host,
                f"📅 The Discord event for **{event.name}** is ready:\n{url}\n\n"
                "**Please put this link in your event announcement.** I don't post the "
                f"announcement for you.\nDeparture: {timestamp(event.departure)}\n\n"
                "Press the button to add or change details, like the aircraft. They're "
                "only shown in the description of the Discord event.",
            ):
                await self.service.save(item, now, told=told)
                raise RuntimeError(f"Could not send the event link to {host}.")

    async def _tell_host(self, event: HostedEvent, host: int, text: str) -> bool:
        """DM a host, or ping them in the weekly thread. Returns whether it worked."""
        view = event_details_view(event.week_id, event.event_id)
        try:
            user = self.bot.get_user(host) or await self.bot.fetch_user(host)
            await user.send(text, view=view)
            return True
        except discord.HTTPException as error:
            logger.info("Could not DM event host %s: %s", host, error)
        return await self._post_in_thread(
            event.week_id, f"<@{host}> {text}", hosts=[host], view=view
        )

    async def _post_in_thread(
        self,
        week_id: str,
        text: str,
        *,
        hosts: Iterable[int] = (),
        view: Optional[discord.ui.View] = None,
    ) -> bool:
        """Post in the weekly thread, pinging only these hosts."""
        try:
            week = await self.model.get_week(week_id)
            thread = await get_channel(self.bot, week["thread_id"])
            await thread.send(
                text,
                view=view,
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    roles=False,
                    users=[discord.Object(host) for host in hosts],
                ),
            )
            return True
        except Exception:
            logger.exception("Could not post in the event thread of %s.", week_id)
            return False

    async def _report_problem(
        self, item: SavedItem, event: HostedEvent, problem: str, now: datetime
    ) -> None:
        """Tell the hosts and staff, once for each event."""
        if item.data.get("problem_told") or not await self.service.save(
            item, now, problem_told=True
        ):
            return
        text = (
            f"I can't make the Discord event of **{event.name}** yet. {problem}\n"
            "I'll try again every 15 minutes until departure."
        )
        await self._post_in_thread(
            event.week_id,
            " ".join(f"<@{host}>" for host in event.hosts) + f" {text}",
            hosts=event.hosts,
        )
        await self._tell_staff(text)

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
            logger.exception("Could not tell staff about a Discord event.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventDiscordEventsCog(bot))
