"""Lets the CMO choose how many people can host an event."""

import logging
from datetime import date, datetime

import discord
from discord import app_commands
from discord.ext import commands

from cogs.cog_helpers import get_channel, utc_now
from database.events_model import MAX_HOSTS
from services.events.hosts import EventHosts
from services.events.parser import active_week_start, is_event_past, week_identifier

logger = logging.getLogger(__name__)

MAX_SELECT_OPTIONS = 25  # A Discord limit


def _event_date(event: dict) -> date:
    event_date = event["event_date"]
    return event_date.date() if isinstance(event_date, datetime) else event_date


class EventSelect(discord.ui.Select):
    def __init__(self, events: list[dict], event_hosts: dict[str, EventHosts]):
        super().__init__(
            placeholder="Choose an event",
            options=[
                discord.SelectOption(
                    label=event["event_name"][:100],
                    description=(
                        f"{_event_date(event).strftime('%d %b')} • "
                        + event_hosts.get(event["event_id"], EventHosts()).spots_text
                    ),
                    value=event["event_id"],
                )
                for event in events
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.choose_event(interaction, self.values[0])


class HostCountSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="How many hosts can it have?",
            options=[
                discord.SelectOption(
                    label="1 host" if count == 1 else f"{count} hosts",
                    value=str(count),
                )
                for count in range(1, MAX_HOSTS + 1)
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.choose_count(interaction, int(self.values[0]))


class EventHostsView(discord.ui.View):
    def __init__(
        self,
        cog: "EventHostsCog",
        week_start: date,
        events: list[dict],
        event_hosts: dict[str, EventHosts],
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.week_start = week_start
        self.events = {event["event_id"]: event for event in events}
        self.event_hosts = event_hosts
        self.chosen_event: dict | None = None
        self.add_item(EventSelect(events, event_hosts))

    async def choose_event(
        self, interaction: discord.Interaction, event_id: str
    ) -> None:
        self.chosen_event = self.events[event_id]
        hosts = self.event_hosts.get(event_id, EventHosts())
        text = f"**{self.chosen_event['event_name']}** has {hosts.spots_text} now."
        if hosts.claims:
            text += f" Claimed by {hosts.mentions}."
        self.clear_items()
        self.add_item(HostCountSelect())
        await interaction.response.edit_message(content=text, view=self)

    async def choose_count(self, interaction: discord.Interaction, count: int) -> None:
        await interaction.response.defer()
        self.stop()
        await self.cog.save_hosts(
            interaction, self.week_start, self.chosen_event, count
        )


class EventHostsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.service = bot.events_service
        self.model = bot.events_model
        self.config = self.service.config

    @app_commands.command(
        name="set-event-hosts",
        description="CMO only: choose how many people can host an event.",
    )
    @app_commands.guild_only()
    async def set_event_hosts(self, interaction: discord.Interaction) -> None:
        if self.config.cmo_role_id not in {
            role.id for role in interaction.user.roles
        }:
            await interaction.response.send_message(
                "Only the CMO can choose the number of hosts.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = utc_now()
        week_start = active_week_start(now)
        week_id = week_identifier(week_start)
        try:
            _, events = await self.service.active_schedule(week_id)
            event_hosts = await self.service.event_hosts(week_id)
        except Exception:
            logger.exception("Could not load the events to set their hosts.")
            await interaction.followup.send(
                "The events could not be loaded. Please try again later.",
                ephemeral=True,
            )
            return
        upcoming = [
            event
            for event in events
            if not is_event_past(
                _event_date(event), event.get("event_time") or "", now
            )
        ]
        if not upcoming:
            await interaction.followup.send(
                "There are no upcoming events in the published week.", ephemeral=True
            )
            return
        text = "Which event do you want to change?"
        if len(upcoming) > MAX_SELECT_OPTIONS:
            text += f" These are the next {MAX_SELECT_OPTIONS} events."
        await interaction.followup.send(
            text,
            view=EventHostsView(
                self, week_start, upcoming[:MAX_SELECT_OPTIONS], event_hosts
            ),
            ephemeral=True,
        )

    async def save_hosts(
        self,
        interaction: discord.Interaction,
        week_start: date,
        event: dict,
        count: int,
    ) -> None:
        week_id, event_id = week_identifier(week_start), event["event_id"]
        name = event["event_name"]
        try:
            before = (await self.service.event_hosts(week_id)).get(
                event_id, EventHosts()
            )
            saved = await self.model.set_host_limit(
                week_id, week_start, event_id, count, interaction.user.id, utc_now()
            )
            hosts = (await self.service.event_hosts(week_id)).get(
                event_id, EventHosts()
            )
        except Exception:
            logger.exception("Could not save the number of hosts of an event.")
            text = "The number of hosts could not be saved. Please try again later."
        else:
            if saved:
                logger.info(
                    "User %s set the hosts of event %s in %s to %s.",
                    interaction.user.id,
                    event_id,
                    week_id,
                    count,
                )
                text = f"Saved. **{name}** has {hosts.spots_text} now."
                if hosts.limit > before.limit and hosts.open_spots:
                    if not await self._tell_staff(week_id, name, hosts):
                        text += " I couldn't post it in the weekly event thread."
            elif len(hosts.claims) > count:
                text = (
                    f"**{name}** is already claimed by {hosts.mentions}, so it can't "
                    f"go down to {count}. Cancel a claim with `/cancel_event_claim` "
                    "first."
                )
            else:
                text = f"**{name}** isn't in this week's schedule anymore."
        await interaction.edit_original_response(content=text, view=None)

    async def _tell_staff(self, week_id: str, name: str, hosts: EventHosts) -> bool:
        """Say in the weekly thread that the event has open spots, without a ping."""
        spots = (
            "1 spot is open"
            if hosts.open_spots == 1
            else f"{hosts.open_spots} spots are open"
        )
        try:
            week = await self.model.get_week(week_id)
            thread = await get_channel(self.bot, week["thread_id"])
            await thread.send(
                f"**{name}** can have {hosts.limit} hosts now, and {spots}. "
                "Use `/claim_event` to take one.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            logger.exception("Could not tell staff about the open spots of an event.")
            return False
        return True


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventHostsCog(bot))
