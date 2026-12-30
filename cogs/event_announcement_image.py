"""The optional image of an event announcement.

Discord soon deletes a file that was uploaded in a form. So the bot keeps the image in
a message in the weekly thread, and takes it from there to post the announcement.
"""

import logging
from dataclasses import dataclass
from typing import Dict, Optional

import discord
from discord.ext import commands

from cogs.cog_helpers import get_channel

logger = logging.getLogger(__name__)

IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
# Bots can send files of this size in every server.
MAX_IMAGE_SIZE = 10 * 1024 * 1024


@dataclass(frozen=True)
class AnnouncementImage:
    file: discord.Attachment
    # The message in the weekly thread. None while it was only uploaded in the form.
    kept_in: Optional[Dict[str, int]] = None


def is_usable(file: discord.Attachment) -> bool:
    kind = (file.content_type or "").partition(";")[0]
    return kind in IMAGE_TYPES and file.size <= MAX_IMAGE_SIZE


async def keep_image(
    bot: commands.Bot, thread_id: int, event_name: str, image: AnnouncementImage
) -> AnnouncementImage:
    """Store an uploaded image in the weekly thread. Raises if that fails."""
    if image.kept_in is not None:
        return image
    thread = await get_channel(bot, thread_id)
    message = await thread.send(
        f"🖼️ Image for the announcement of **{event_name}**. Please don't delete this "
        "message, I need it to post the announcement.",
        file=await image.file.to_file(),
        allowed_mentions=discord.AllowedMentions.none(),
    )
    return AnnouncementImage(
        message.attachments[0],
        {"channel_id": message.channel.id, "message_id": message.id},
    )


async def find_image(
    bot: commands.Bot, kept_in: Optional[Dict[str, int]]
) -> Optional[AnnouncementImage]:
    """The stored image, or None if there is none or its message was deleted."""
    if not kept_in:
        return None
    try:
        channel = await get_channel(bot, kept_in["channel_id"])
        message = await channel.fetch_message(kept_in["message_id"])
    except (discord.NotFound, discord.Forbidden):
        return None
    if not message.attachments:
        return None
    return AnnouncementImage(message.attachments[0], kept_in)


async def delete_image(bot: commands.Bot, kept_in: Dict[str, int]) -> None:
    """Clean up an image that isn't used anymore. Failing doesn't matter."""
    try:
        channel = await get_channel(bot, kept_in["channel_id"])
        await channel.get_partial_message(kept_in["message_id"]).delete()
    except Exception:
        logger.warning("Could not delete an unused announcement image.", exc_info=True)
