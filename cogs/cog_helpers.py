"""Small Discord helpers shared by the entertainment cogs. Not a cog itself."""

from datetime import datetime, timezone
from typing import AbstractSet, Optional

import discord
from discord.ext import commands

EMBED_COLOR = 0x5C0632


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value: datetime, style: str = "F") -> str:
    """Show a time in each reader's own time zone. Saved times are naive UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return discord.utils.format_dt(value, style)


def count(number: int, noun: str, plural: Optional[str] = None) -> str:
    return f"{number:,} {noun if number == 1 else plural or noun + 's'}"


async def get_channel(bot: commands.Bot, channel_id: int) -> discord.abc.Messageable:
    """Find a channel, even if it isn't cached. Raises if it can't be used."""
    channel_id = int(channel_id)
    channel = bot.get_channel(channel_id)
    if channel is None:
        channel = await bot.fetch_channel(channel_id)
    if not isinstance(channel, discord.abc.Messageable):
        raise RuntimeError(f"Channel {channel_id} can't receive messages.")
    return channel


async def require_staff(
    interaction: discord.Interaction,
    staff_roles: AbstractSet[str],
    minimum_role: str,
    refusal: Optional[str] = None,
) -> bool:
    """Check for a staff role, and explain privately if the member has none.

    `staff_roles` comes from `services.staff_roles.roles_at_or_above`. `refusal`
    replaces the usual explanation.
    """
    if isinstance(interaction.user, discord.Member) and any(
        role.name.casefold() in staff_roles for role in interaction.user.roles
    ):
        return True
    await interaction.response.send_message(
        refusal or f"Only members with the {minimum_role} role or higher can use this.",
        ephemeral=True,
    )
    return False
