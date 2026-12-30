"""The public log of booked and removed fleet assignments. Not a cog itself."""

import json
import logging
from pathlib import Path

import discord
from discord.ext import commands

from cogs.cog_helpers import get_channel

log = logging.getLogger(__name__)

DISPATCH_CENTER_CONFIG_PATH = (
    Path(__file__).resolve().parent.parent / "assets" / "live_dispatch_center_config.json"
)
DEFAULT_ASSIGNMENT_LOG_CHANNEL_ID = 1555245850312187924


def _load_assignment_log_channel_id() -> int:
    """Load the flight assignment log channel ID from config."""
    try:
        with DISPATCH_CENTER_CONFIG_PATH.open("r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        val = int(cfg.get("assignment_log_channel_id") or 0)
        if val > 0:
            return val
    except FileNotFoundError:
        log.warning("Dispatch Center config not found at %s; using default.", DISPATCH_CENTER_CONFIG_PATH)
    except Exception as exc:
        log.warning("Failed reading %s: %s; using default.", DISPATCH_CENTER_CONFIG_PATH, exc)
    return DEFAULT_ASSIGNMENT_LOG_CHANNEL_ID


async def post_assignment_log(
    bot: commands.Bot, text: str, allowed_mentions: discord.AllowedMentions
) -> None:
    """Post in the booking channel, wherever the pilot pressed the button.

    Never raises, because the assignment itself has already been changed. The pilot
    also gets a private answer.
    """
    channel_id = _load_assignment_log_channel_id()
    try:
        channel = await get_channel(bot, channel_id)
        await channel.send(text, allowed_mentions=allowed_mentions)
    except Exception:
        log.exception("Could not post in the booking channel %s.", channel_id)
