import calendar
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import discord
from discord import app_commands
from discord.ext import commands

from cogs.cog_helpers import timestamp
from services.potw_lotw_service import (
    PotwLotwService,
    RoundExistsError,
    week_start,
)

logger = logging.getLogger("oryxie.cogs.potw_lotw_message")

IMAGE_FILES = {
    "lotw": Path(__file__).resolve().parents[1] / "assets" / "lotw.png",
    "potw": Path(__file__).resolve().parents[1] / "assets" / "potw.jpg",
}
SUBMISSIONS_CHANNEL_NAME = "potw-and-lotw-submissions"
AUTHORIZED_ROLE_NAMES = {"manager", "executive"}
DEFAULT_POST_CHANNEL_IDS = {
    "lotw": 1207938859292434473,
    "potw": 1197457653799059536,
}


def ordinal(number: int) -> str:
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def week_heading(month: int, week_number: int) -> str:
    return f"{ordinal(week_number)} Week of {calendar.month_name[month]}"


def find_submissions_channel(
    channels: Iterable[discord.abc.GuildChannel],
) -> discord.abc.GuildChannel | None:
    """The submissions channel is a forum, so `guild.text_channels` lacks it."""
    return discord.utils.get(channels, name=SUBMISSIONS_CHANNEL_NAME)


def month_week_options(year: int, month: int) -> list[discord.SelectOption]:
    weeks = calendar.Calendar(firstweekday=calendar.MONDAY).monthdayscalendar(
        year, month
    )
    month_abbreviation = calendar.month_abbr[month]
    options = []

    for week_number, days in enumerate(weeks, start=1):
        days_in_month = [day for day in days if day]
        options.append(
            discord.SelectOption(
                label=(
                    f"{ordinal(week_number)} Week "
                    f"({month_abbreviation} {days_in_month[0]}-{days_in_month[-1]})"
                ),
                value=f"{year}-{month}-{week_number}",
            )
        )

    return options


def calendar_week_options(now: datetime) -> list[discord.SelectOption]:
    """Weeks of this month, plus next month's first week in the last 7 days."""
    options = month_week_options(now.year, now.month)
    next_week = now + timedelta(days=7)
    if next_week.month != now.month:
        options.append(month_week_options(next_week.year, next_week.month)[0])
    return options


def announcement_content(
    message_type: str,
    topic: str,
    week_heading: str,
    submissions_reference: str,
    entertainment_reference: str,
) -> str:
    is_lotw = message_type == "lotw"
    photo = "landings" if is_lotw else "pictures"
    restriction = "landing" if is_lotw else "picture"
    no_edit = "video" if is_lotw else "photo"

    return (
        f"**{week_heading}**\n\n"
        f"This week's topic is **{topic}**\n\n"
        f"Use {submissions_reference} to submit a photo. "
        f"Only post {photo} from Infinite Flight.\n\n"
        f"Only one {restriction} from each user will qualify for the penultimate stage.\n\n"
        "Submissions close on saturday 0600Z\n\n"
        f"No edited {no_edit} is allowed\n\n"
        f"{entertainment_reference}"
    )


@dataclass(frozen=True)
class AnnouncementMentions:
    """The channel and role named in an announcement, or plain names if missing."""

    submissions: str
    entertainment: str
    entertainment_role: discord.Role | None

    @classmethod
    def from_guild(cls, guild: discord.Guild | None) -> "AnnouncementMentions":
        channel = find_submissions_channel(guild.channels) if guild else None
        role = discord.utils.get(guild.roles, name="Entertainment") if guild else None
        return cls(
            channel.mention if channel else f"#{SUBMISSIONS_CHANNEL_NAME}",
            role.mention if role else "@Entertainment",
            role,
        )


async def send_announcement(
    channel: discord.abc.Messageable,
    message_type: str,
    topic: str,
    heading: str,
    mentions: AnnouncementMentions,
) -> discord.Message:
    """Post a weekly announcement with its image and the Entertainment ping."""
    image_path = IMAGE_FILES[message_type]
    role = mentions.entertainment_role
    with image_path.open("rb") as image_file:
        return await channel.send(
            announcement_content(
                message_type,
                topic,
                heading,
                mentions.submissions,
                mentions.entertainment,
            ),
            file=discord.File(image_file, filename=image_path.name),
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[role] if role else False
            ),
        )


class CalendarWeekSelect(discord.ui.Select):
    def __init__(self, options: list[discord.SelectOption]):
        super().__init__(
            placeholder="Choose a week from the calendar",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if not isinstance(self.view, WeeklyAnnouncementView):
            raise RuntimeError("Calendar week selector is not attached to its view")

        year, month, week_number = map(int, self.values[0].split("-"))
        self.view.week = (year, month, week_number)
        self.view.confirm_button.disabled = False
        await interaction.response.edit_message(
            content=self.view.preview_content(),
            view=self.view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class WeeklyAnnouncementView(discord.ui.View):
    def __init__(
        self,
        photo_service: PotwLotwService | None,
        author_id: int,
        target_channel: discord.TextChannel | discord.Thread,
        message_type: str,
        topic: str,
        calendar_options: list[discord.SelectOption],
        mentions: AnnouncementMentions,
    ):
        super().__init__(timeout=300)
        self.photo_service = photo_service
        self.author_id = author_id
        self.target_channel = target_channel
        self.message_type = message_type
        self.topic = topic
        self.mentions = mentions
        # Year, month and week number, as chosen from the menu.
        self.week: tuple[int, int, int] | None = None
        self._posting = False

        self.add_item(CalendarWeekSelect(calendar_options))
        self.confirm_button.disabled = True

    def preview_content(self) -> str:
        return announcement_content(
            self.message_type,
            self.topic,
            (
                week_heading(*self.week[1:])
                if self.week
                else "Select a calendar week below"
            ),
            self.mentions.submissions,
            self.mentions.entertainment,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who started this announcement can confirm or cancel it.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Confirm and post", style=discord.ButtonStyle.success)
    async def confirm_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if self.week is None:
            await interaction.response.send_message(
                "Choose a week from the calendar before confirming.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        if self._posting:
            return
        self._posting = True
        try:
            await self._post(interaction)
        finally:
            self._posting = False

    async def _find_round(self) -> dict | None:
        """This week's saved round, if it was announced before."""
        if self.photo_service is None:
            return None
        try:
            return await self.photo_service.find_round(
                self.message_type, week_start(*self.week)
            )
        except Exception:
            logger.exception("Could not check for an earlier announcement")
            return None

    async def _save_round(
        self, announced_at: datetime, earlier_round: dict | None
    ) -> str:
        """Start taking entries. Returns a note for the person who announced it."""
        failed = (
            "⚠️ I couldn't save this week in the database, so I won't collect entries "
            "or run the voting. Please do it by hand this week."
        )
        if self.photo_service is None:
            return failed
        try:
            if earlier_round:
                await self.photo_service.change_topic(earlier_round["id"], self.topic)
                return "This week was already open, so I kept the entries so far."
            photo_round = await self.photo_service.open_round(
                self.message_type, self.topic, *self.week, announced_at
            )
        except RoundExistsError:
            return "This week was already open, so I kept the entries so far."
        except Exception:
            logger.exception("Could not save the %s round", self.message_type)
            return failed
        return (
            "I'm collecting entries until "
            f"{timestamp(photo_round['submissions_close_at'])}."
        )

    async def _post(self, interaction: discord.Interaction) -> None:
        kind = "LOTW" if self.message_type == "lotw" else "POTW"
        earlier_round = await self._find_round()
        if earlier_round and earlier_round["status"] != "collecting":
            await interaction.followup.send(
                f"Entries for this {kind} week have already closed, so it can't be "
                "announced again. Please choose another week.",
                ephemeral=True,
            )
            return

        try:
            message = await send_announcement(
                self.target_channel,
                self.message_type,
                self.topic,
                week_heading(*self.week[1:]),
                self.mentions,
            )
        except OSError:
            logger.exception("Could not read the %s announcement image", kind)
            await interaction.followup.send(
                "The announcement image file is missing or unreadable.",
                ephemeral=True,
            )
            return
        except discord.Forbidden:
            logger.exception(
                "Missing permission to post %s announcement in channel %s",
                kind,
                self.target_channel.id,
            )
            await interaction.followup.send(
                f"I don't have permission to post in {self.target_channel.mention}.",
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            logger.exception(
                "Failed to post %s announcement in channel %s",
                kind,
                self.target_channel.id,
            )
            await interaction.followup.send(
                "Discord couldn't deliver the announcement. Please try again.",
                ephemeral=True,
            )
            return

        note = await self._save_round(message.created_at, earlier_round)
        await interaction.edit_original_response(
            content=(
                f"Posted the {kind} announcement in {self.target_channel.mention}.\n"
                f"{note}"
            ),
            view=None,
            attachments=[],
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await interaction.response.edit_message(
            content="Announcement cancelled.",
            view=None,
            attachments=[],
        )


class PotwLotwMessageCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="potw-lotw-message",
        description="Prepare and confirm this week's LOTW or POTW announcement",
    )
    @app_commands.guild_only()
    @app_commands.choices(
        message_type=[
            app_commands.Choice(name="Landing of the Week (LOTW)", value="lotw"),
            app_commands.Choice(name="Picture of the Week (POTW)", value="potw"),
        ]
    )
    @app_commands.describe(
        message_type="Choose which weekly photo announcement to post",
        topic="This week's LOTW or POTW topic",
        channel="Optional destination override (defaults to the LOTW or POTW channel)",
    )
    async def weekly_photo(
        self,
        interaction: discord.Interaction,
        message_type: app_commands.Choice[str],
        topic: str,
        channel: discord.TextChannel | None = None,
    ):
        if not isinstance(interaction.user, discord.Member) or not any(
            role.name.casefold() in AUTHORIZED_ROLE_NAMES
            for role in interaction.user.roles
        ):
            await interaction.response.send_message(
                "Only members with the Manager or Executive role can post this announcement.",
                ephemeral=True,
            )
            return

        topic = topic.strip()
        if not topic:
            await interaction.response.send_message(
                "Please provide a topic for the announcement.",
                ephemeral=True,
            )
            return
        if len(topic) > 100:
            await interaction.response.send_message(
                "The topic must be 100 characters or fewer.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        default_channel_id = DEFAULT_POST_CHANNEL_IDS[message_type.value]
        target_channel = channel
        if target_channel is None:
            target_channel = (
                interaction.guild.get_channel_or_thread(default_channel_id)
                if interaction.guild
                else None
            )
            if target_channel is None:
                target_channel = self.bot.get_channel(default_channel_id)
            if target_channel is None:
                try:
                    target_channel = await self.bot.fetch_channel(default_channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    target_channel = None

        if not isinstance(target_channel, (discord.TextChannel, discord.Thread)):
            await interaction.followup.send(
                "I can't access the configured weekly announcement channel. "
                "Choose a destination channel or ask an administrator to check my access.",
                ephemeral=True,
            )
            return

        now = datetime.now(timezone.utc)
        view = WeeklyAnnouncementView(
            photo_service=self.bot.potw_lotw_service,
            author_id=interaction.user.id,
            target_channel=target_channel,
            message_type=message_type.value,
            topic=topic,
            calendar_options=calendar_week_options(now),
            mentions=AnnouncementMentions.from_guild(interaction.guild),
        )
        image_path = IMAGE_FILES[message_type.value]

        try:
            with image_path.open("rb") as image_file:
                await interaction.followup.send(
                    view.preview_content(),
                    file=discord.File(image_file, filename=image_path.name),
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                    ephemeral=True,
                )
        except OSError:
            logger.exception(
                "Could not read the %s announcement preview image",
                message_type.value.upper(),
            )
            await interaction.followup.send(
                "The announcement image file is missing or unreadable.",
                ephemeral=True,
            )


async def setup(bot: commands.Bot):
    await bot.add_cog(PotwLotwMessageCog(bot))
