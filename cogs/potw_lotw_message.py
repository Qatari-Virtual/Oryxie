"""Text and images of the weekly POTW/LOTW announcements, for `PotwLotwTopicsCog`."""

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import discord

from services.potw_lotw_service import PotwLotwConfig

IMAGE_FILES = {
    "lotw": Path(__file__).resolve().parents[1] / "assets" / "lotw.jpg",
    "potw": Path(__file__).resolve().parents[1] / "assets" / "potw.jpg",
}


def ordinal(number: int) -> str:
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def week_heading(monday: date) -> str:
    """The first Monday of a month starts its 1st week.

    The saved `week_number` counts differently, see `week_start` in
    `services/potw_lotw_service.py`, so it is never shown.
    """
    return f"{ordinal((monday.day - 1) // 7 + 1)} Week of {monday:%B}"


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
    """The channel and role named in an announcement."""

    submissions: str
    entertainment: str
    entertainment_role: discord.Object

    @classmethod
    def from_settings(cls, config: PotwLotwConfig) -> "AnnouncementMentions":
        return cls(
            f"<#{config.submissions_channel_id}>",
            f"<@&{config.entertainment_role_id}>",
            discord.Object(config.entertainment_role_id),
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
                everyone=False, users=False, roles=[mentions.entertainment_role]
            ),
        )
