import logging
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.cog_helpers import EMBED_COLOR, timestamp, utc_now
from cogs.event_announcement_image import (
    AnnouncementImage,
    delete_image,
    find_image,
    is_usable,
    keep_image,
)
from services.events.scheduled_announcements import (
    MAX_POST_TEXT_LENGTH,
    MAX_TEXT_LENGTH,
    LedEvent,
    Mentionable,
    Result,
    ScheduledAnnouncementService,
    load_post_channel_id,
    with_mentions,
    with_one_everyone,
    without_everyone,
)

logger = logging.getLogger(__name__)

NO_PINGS = discord.AllowedMentions.none()
# A message has five rows, and the buttons need one.
MAX_NAME_SELECTS = 4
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


@dataclass(frozen=True)
class Draft:
    """What a lead filled in, before it is scheduled."""

    # As typed, for the form, and as it will be posted
    written: str
    text: str
    image: Optional[AnnouncementImage] = None
    # The mentions for names that the lead chose a person for
    chosen: Dict[str, str] = field(default_factory=dict)
    # Names the bot can't turn into a mention by itself
    unknown: List[str] = field(default_factory=list)
    is_too_long: bool = False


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


class EventView(AnnouncementView):
    """Buttons for an event, with its saved announcement if there is one."""

    def __init__(
        self,
        cog: "EventScheduleAnnouncementCog",
        event: LedEvent,
        image: Optional[AnnouncementImage],
    ):
        super().__init__(cog, event)
        self.draft = Draft(event.written, event.text, image, event.chosen)

    async def open_form(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            AnnouncementForm(self.cog, self.event, self.draft)
        )


class WriteView(EventView):
    @discord.ui.button(label="Write announcement", style=discord.ButtonStyle.primary)
    async def write(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.open_form(interaction)


class SavedView(EventView):
    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary)
    async def edit(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.open_form(interaction)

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


class NameSelect(discord.ui.UserSelect):
    """Asks who the lead meant with a name. Discord lets them search the members."""

    def __init__(self, name: str):
        super().__init__(placeholder=f"Who is @{name[:100]}?")
        self.name = name

    async def callback(self, interaction: discord.Interaction) -> None:
        view: PreviewView = self.view
        draft = view.cog.make_draft(
            view.draft.written,
            view.draft.image,
            {**view.draft.chosen, self.name.casefold(): self.values[0].mention},
            interaction.guild,
        )
        await interaction.response.edit_message(
            **PreviewView(view.cog, view.event, draft).message()
        )


class PreviewView(AnnouncementView):
    def __init__(
        self, cog: "EventScheduleAnnouncementCog", event: LedEvent, draft: Draft
    ):
        super().__init__(cog, event)
        self.draft = draft
        self.saving = False
        if draft.image is None:
            self.remove_item(self.remove_image)
        for name in draft.unknown[:MAX_NAME_SELECTS]:
            self.add_item(NameSelect(name))

    def message(self, notes: str = "") -> Dict:
        """The preview, as arguments for editing the private message."""
        if self.draft.is_too_long:
            notes += (
                "⚠️ The text is too long to turn names into mentions. Press **Edit** "
                "to shorten it.\n\n"
            )
        if self.draft.unknown:
            names = ", ".join(f"@{name}" for name in self.draft.unknown)
            notes += (
                "⚠️ I'm not sure who this is: "
                f"{discord.utils.escape_markdown(names[:500])}\n"
                "Choose the person below, or leave it as normal text.\n\n"
            )
        embed = discord.Embed(
            title="Preview",
            description=(
                f"This is the announcement for **{self.event.name}**.\n"
                f"{_post_time(self.event)}\n\n{notes}"
                "Nothing is scheduled until you press **Confirm**."
            ),
            color=EMBED_COLOR,
        )
        if self.draft.image:
            embed.set_image(url=self.draft.image.file.url)
        return {
            "content": self.draft.text,
            "embed": embed,
            "view": self,
            "allowed_mentions": NO_PINGS,
        }

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success, row=4)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer()
        if self.saving:
            return
        self.saving = True
        try:
            try:
                await self._keep_image()
            except discord.HTTPException:
                logger.exception("Could not keep the image of an announcement.")
                await _tell(
                    interaction,
                    "I couldn't save your image, so nothing is scheduled yet. Press "
                    "**Edit** to upload it again, or **Remove image**.",
                )
                return
            kept_in = self.draft.image.kept_in if self.draft.image else None
            result, event = await self.cog.service.schedule(
                interaction.user.id,
                self.event.week_id,
                self.event.event_id,
                self.draft.text,
                self.event.version,
                utc_now(),
                written=self.draft.written,
                chosen=self.draft.chosen,
                image=kept_in,
            )
        finally:
            self.saving = False
        if result is not Result.DONE:
            await _tell(interaction, PROBLEMS[result])
            return
        self.stop()
        await self.cog.confirm_scheduled(interaction, event)
        if event.image and event.image != kept_in:
            await delete_image(self.cog.bot, event.image)

    async def _keep_image(self) -> None:
        if self.draft.image is None:
            return
        week = await self.cog.bot.events_model.get_week(self.event.week_id)
        # Remembered, so pressing Confirm again doesn't store it twice.
        self.draft = replace(
            self.draft,
            image=await keep_image(
                self.cog.bot, week["thread_id"], self.event.name, self.draft.image
            ),
        )

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.secondary, row=4)
    async def edit(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(
            AnnouncementForm(self.cog, self.event, self.draft)
        )

    @discord.ui.button(label="Remove image", style=discord.ButtonStyle.secondary, row=4)
    async def remove_image(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        draft = replace(self.draft, image=None)
        await interaction.response.edit_message(
            **PreviewView(self.cog, self.event, draft).message()
        )


class AnnouncementForm(discord.ui.Modal, title="Event announcement"):
    def __init__(
        self,
        cog: "EventScheduleAnnouncementCog",
        event: LedEvent,
        draft: Draft,
    ):
        super().__init__()
        self.cog = cog
        self.event = event
        self.draft = draft
        self.announcement = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="The bot adds the event link, and @everyone if you leave it out.",
            default=draft.written[:MAX_TEXT_LENGTH] or None,
            max_length=MAX_TEXT_LENGTH,
        )
        self.upload = discord.ui.FileUpload(required=False, min_values=0, max_values=1)
        self.add_item(
            discord.ui.Label(
                text=f"Announcement (up to {MAX_TEXT_LENGTH:,} characters)",
                description=(
                    "Write @name to mention someone. If I'm not sure who it is, you "
                    "can choose them next."
                ),
                component=self.announcement,
            )
        )
        self.add_item(
            discord.ui.Label(
                text="Image (optional)",
                description=(
                    "Leave this empty to keep the image you have."
                    if draft.image
                    else "PNG, JPG, GIF or WebP, up to 10 MB."
                ),
                component=self.upload,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        written = self.announcement.value.strip()
        if not without_everyone(written):
            await _tell(interaction, "The announcement can't be empty.")
            return
        notes = ""
        image = self.draft.image
        if self.upload.values:
            if is_usable(self.upload.values[0]):
                image = AnnouncementImage(self.upload.values[0])
            else:
                notes += (
                    "⚠️ Your file wasn't added. Press **Edit** to choose a PNG, JPG, "
                    "GIF or WebP image of up to 10 MB.\n\n"
                )
        draft = self.cog.make_draft(
            written, image, self.draft.chosen, interaction.guild
        )
        await interaction.response.edit_message(
            **PreviewView(self.cog, self.event, draft).message(notes)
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

    def make_draft(
        self,
        written: str,
        image: Optional[AnnouncementImage],
        chosen: Dict[str, str],
        guild: discord.Guild,
    ) -> Draft:
        """Work out how a text will be posted."""
        text = with_one_everyone(written)
        with_names, unknown = with_mentions(text, self._people(guild), chosen)
        if len(with_names) > MAX_POST_TEXT_LENGTH:
            return Draft(written, text, image, chosen, is_too_long=True)
        return Draft(written, with_names, image, chosen, unknown)

    def _people(self, guild: discord.Guild) -> List[Mentionable]:
        """Everyone who can be mentioned where the announcement is posted."""
        channel = self.bot.get_channel(self.post_channel_id)
        if channel is not None:
            guild = channel.guild
        members = [
            Mentionable(
                member.mention,
                (member.display_name, member.global_name or member.name),
                member.name,
            )
            for member in guild.members
            if not member.bot
        ]
        roles = [
            Mentionable(role.mention, (role.name,))
            for role in guild.roles
            if not role.is_default()
        ]
        return members + roles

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
        image = await find_image(self.bot, event.image) if event else None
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
            if image:
                embed.set_image(url=image.file.url)
            elif event.image:
                embed.description += (
                    "\n\n⚠️ Its image was deleted. Press **Edit** to upload it again."
                )
            view = SavedView(self, event, image)
        else:
            content = (
                f"Write the announcement for **{event.name}**.\n{_post_time(event)}\n\n"
                "Don't worry about the Discord event, I'll create it for you."
            )
            view = WriteView(self, event, image)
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
