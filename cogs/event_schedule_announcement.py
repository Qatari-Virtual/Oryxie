import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.cog_helpers import EMBED_COLOR, timestamp, utc_now
from services.events.scheduled_announcements import (
    EVERYONE,
    MAX_TEXT_LENGTH,
    LedEvent,
    Result,
    ScheduledAnnouncementService,
    load_post_channel_id,
    text_to_edit,
    with_one_everyone,
)

logger = logging.getLogger(__name__)

NO_PINGS = discord.AllowedMentions.none()
TRY_LATER = (
    "Something went wrong. Run `/schedule-event-announcement` again to see what is "
    "saved, or try again later."
)
PROBLEMS = {
    Result.NOT_LEAD: (
        "You don't lead this event anymore, or it has already departed. "
        "Nothing was changed."
    ),
    Result.NO_TIME: (
        "This event has no departure time anymore, so nothing was saved. Ask the "
        "Event Coordinator to set one with `/set_event_time`."
    ),
    Result.DEPARTED: "This event has already departed, so nothing was changed.",
    Result.ALREADY_POSTED: (
        "This announcement has already been posted, so it can't be changed anymore."
    ),
    Result.CHANGED: (
        "This announcement was changed in the meantime, so nothing was saved. "
        "Copy your text if you need it, then run `/schedule-event-announcement` again."
    ),
}


def _post_time(event: LedEvent) -> str:
    if event.post_at <= utc_now():
        return (
            "There are less than 24 hours left, so it will be posted right after "
            "you confirm."
        )
    return (
        f"It will be posted on {timestamp(event.post_at)} "
        f"({timestamp(event.post_at, 'R')}), 24 hours before departure."
    )


class AnnouncementView(discord.ui.View):
    """Private buttons of one member. Errors keep the message, so no text is lost."""

    def __init__(self, cog: "EventScheduleAnnouncementCog", event: Optional[LedEvent]):
        super().__init__(timeout=3600)
        self.cog = cog
        self.event = event

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item
    ) -> None:
        logger.error("Event announcement button failed.", exc_info=error)
        await _tell(interaction, TRY_LATER)


async def _tell(interaction: discord.Interaction, text: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


class EventPicker(AnnouncementView):
    def __init__(self, cog: "EventScheduleAnnouncementCog", events: list[LedEvent]):
        super().__init__(cog, None)
        self.events = events[:25]
        self.select.options = [
            discord.SelectOption(
                label=event.name[:100],
                description=event.event_date.strftime("%A %d %B")
                + (f", {event.departure:%H:%M}Z" if event.departure else ", no time yet"),
                value=str(index),
            )
            for index, event in enumerate(self.events)
        ]

    @discord.ui.select(placeholder="Choose an event")
    async def select(
        self, interaction: discord.Interaction, select: discord.ui.Select
    ) -> None:
        await interaction.response.defer()
        event = self.events[int(select.values[0])]
        await self.cog.show_event(interaction, event)


class WriteView(AnnouncementView):
    @discord.ui.button(label="Write announcement", style=discord.ButtonStyle.primary)
    async def write(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(
            AnnouncementForm(self.cog, self.event, self.event.text)
        )


class SavedView(AnnouncementView):
    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary)
    async def edit(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(
            AnnouncementForm(self.cog, self.event, self.event.text)
        )

    @discord.ui.button(label="Cancel announcement", style=discord.ButtonStyle.danger)
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer()
        result = await self.cog.service.cancel(
            interaction.user.id,
            self.event.week_id,
            self.event.event_id,
            self.event.version,
            utc_now(),
        )
        if result is not Result.DONE:
            await _tell(interaction, PROBLEMS[result])
            return
        self.stop()
        await interaction.edit_original_response(
            content=(
                f"The announcement for **{self.event.name}** is cancelled. Run "
                "`/schedule-event-announcement` to schedule it again."
            ),
            embed=None,
            view=None,
            allowed_mentions=NO_PINGS,
        )


class PreviewView(AnnouncementView):
    def __init__(
        self, cog: "EventScheduleAnnouncementCog", event: LedEvent, text: str
    ):
        super().__init__(cog, event)
        self.text = text
        self.saving = False

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer()
        if self.saving:
            return
        self.saving = True
        try:
            result, event = await self.cog.service.schedule(
                interaction.user.id,
                self.event.week_id,
                self.event.event_id,
                self.text,
                self.event.version,
                utc_now(),
            )
        finally:
            self.saving = False
        if result is not Result.DONE:
            await _tell(interaction, PROBLEMS[result])
            return
        self.stop()
        await self.cog.confirm_scheduled(interaction, event)

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.secondary)
    async def edit(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(
            AnnouncementForm(self.cog, self.event, self.text)
        )


class AnnouncementForm(discord.ui.Modal, title="Event announcement"):
    announcement = discord.ui.TextInput(
        label=f"Announcement (up to {MAX_TEXT_LENGTH:,} characters)",
        style=discord.TextStyle.paragraph,
        placeholder="The bot adds the event link, and @everyone if you leave it out.",
        max_length=MAX_TEXT_LENGTH,
    )

    def __init__(
        self, cog: "EventScheduleAnnouncementCog", event: LedEvent, text: str
    ):
        super().__init__()
        self.cog = cog
        self.event = event
        self.announcement.default = text_to_edit(text) or None

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text = self.announcement.value.strip()
        if not text.replace(EVERYONE, "").strip():
            await _tell(interaction, "The announcement can't be empty.")
            return
        text = with_one_everyone(text)
        embed = discord.Embed(
            title="Preview",
            description=(
                f"This is the announcement for **{self.event.name}**.\n"
                f"{_post_time(self.event)}\n\n"
                "Nothing is scheduled until you press **Confirm**."
            ),
            color=EMBED_COLOR,
        )
        await interaction.response.edit_message(
            content=text,
            embed=embed,
            view=PreviewView(self.cog, self.event, text),
            allowed_mentions=NO_PINGS,
        )

    async def on_error(
        self, interaction: discord.Interaction, error: Exception
    ) -> None:
        logger.error("Event announcement form failed.", exc_info=error)
        await _tell(interaction, TRY_LATER)


class EventScheduleAnnouncementCog(commands.Cog):
    """Lets a lead write the announcement of their event and schedule it."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.service = ScheduledAnnouncementService(bot.events_model)
        self.post_channel_id = load_post_channel_id()

    @app_commands.command(
        name="schedule-event-announcement",
        description="Write the announcement of an event you claimed, and schedule it.",
    )
    @app_commands.guild_only()
    async def schedule_event_announcement(
        self, interaction: discord.Interaction
    ) -> None:
        if not self.post_channel_id:
            await interaction.response.send_message(
                "Scheduling event announcements isn't set up yet.", ephemeral=True
            )
            return
        # A form can't open after this, so the lead opens it with a button.
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            events = await self.service.events_led_by(interaction.user.id, utc_now())
            if not events:
                await interaction.followup.send(
                    "You haven't claimed an event that is still to come. Claim one "
                    "with `/claim_event` first.",
                    ephemeral=True,
                )
            elif len(events) == 1:
                await self.show_event(interaction, events[0])
            else:
                await interaction.edit_original_response(
                    content="Which event do you want to announce?",
                    view=EventPicker(self, events),
                )
        except Exception:
            logger.exception("Could not open the event announcement of a lead.")
            await interaction.followup.send(TRY_LATER, ephemeral=True)

    async def show_event(
        self, interaction: discord.Interaction, event: LedEvent
    ) -> None:
        """Show what the lead can do for this event. The interaction is deferred."""
        event = await self.service.get_event(
            interaction.user.id, event.week_id, event.event_id, utc_now()
        )
        embed = view = None
        if event is None:
            content = PROBLEMS[Result.NOT_LEAD]
        elif event.is_posted:
            content = f"The announcement for **{event.name}** has already been posted."
        elif event.departure is None:
            content = (
                f"**{event.name}** has no departure time yet. Ask the Event "
                "Coordinator to set one with `/set_event_time`, then run this "
                "command again."
            )
        elif event.is_scheduled:
            content = event.text
            embed = discord.Embed(
                title="Scheduled announcement",
                description=(
                    f"This is saved for **{event.name}**.\n"
                    + (
                        "It will be posted in a few minutes."
                        if event.post_at <= utc_now()
                        else _post_time(event)
                    )
                ),
                color=EMBED_COLOR,
            )
            view = SavedView(self, event)
        else:
            content = (
                f"Write the announcement for **{event.name}**.\n{_post_time(event)}\n\n"
                "Don't worry about the Discord event, I'll create it for you."
            )
            view = WriteView(self, event)
        await interaction.edit_original_response(
            content=content, embed=embed, view=view, allowed_mentions=NO_PINGS
        )

    async def confirm_scheduled(
        self, interaction: discord.Interaction, event: LedEvent
    ) -> None:
        """Tell everyone about a new announcement, and only the lead about an edit.

        `event` is the event as it was before saving.
        """
        if event.is_scheduled:
            done = "Your changes are saved, and I'll update the Discord event."
        else:
            done = "Your announcement is scheduled. I'll create the Discord event now."
        await interaction.edit_original_response(
            content=(
                f"{done} Run `/schedule-event-announcement` again to edit or "
                "cancel it."
            ),
            embed=None,
            view=None,
        )
        if event.is_scheduled:
            return
        if event.post_at <= utc_now():
            when = "will be sent in a few minutes."
        else:
            when = (
                f"is scheduled to be sent on {timestamp(event.post_at)} "
                f"({timestamp(event.post_at, 'R')})."
            )
        try:
            await interaction.followup.send(
                f"{interaction.user.mention} your event announcement {when}",
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, users=[interaction.user]
                ),
            )
        except discord.HTTPException:
            logger.exception("Could not post that an announcement was scheduled.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventScheduleAnnouncementCog(bot))
