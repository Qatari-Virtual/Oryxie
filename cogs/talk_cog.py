import asyncio
import logging
import re
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

logger = logging.getLogger(__name__)

ALLOWED_USER_ID = 1499277307758510153

_MESSAGE_LINK_RE = re.compile(
    r"https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/channels/(?:@me|\d+)/(\d+)/(\d+)"
)

_SAFE_MENTIONS = discord.AllowedMentions(
    everyone=False,
    roles=False,
    users=True,
    replied_user=True,
)


def _parse_reply_target(raw: str, default_channel_id: int) -> tuple[Optional[int], Optional[int]]:
    """Parse a raw message ID or Discord message URL into (channel_id, message_id)."""
    value = raw.strip()
    if not value:
        return None, None

    match = _MESSAGE_LINK_RE.fullmatch(value)
    if match:
        return int(match.group(1)), int(match.group(2))

    if value.isdigit():
        return default_channel_id, int(value)

    return None, None


class _SyncPayloadModal(discord.ui.Modal, title="Sync"):
    def __init__(
        self,
        bot: commands.Bot,
        target_channel: discord.abc.Messageable,
        reply_to: Optional[str] = None,
        typing: bool = True,
        attachment: Optional[discord.Attachment] = None,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.target_channel = target_channel
        self.reply_to = reply_to
        self.typing = typing
        self.attachment = attachment

        self.payload = discord.ui.TextInput(
            label="Payload",
            style=discord.TextStyle.paragraph,
            placeholder="Enter text...",
            required=attachment is None,
            max_length=2000,
        )
        self.add_item(self.payload)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != ALLOWED_USER_ID:
            await interaction.response.send_message(
                "You do not have permission to use this command.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        content = self.payload.value or ""
        if not content.strip() and self.attachment is None:
            await interaction.followup.send("Nothing to send.", ephemeral=True)
            return

        reference: Optional[discord.MessageReference] = None
        if self.reply_to:
            channel_id = getattr(self.target_channel, "id", 0)
            ref_channel_id, ref_message_id = _parse_reply_target(self.reply_to, channel_id)
            if ref_message_id is None:
                await interaction.followup.send(
                    "Invalid `reply_to` value. Provide a message ID or link.",
                    ephemeral=True,
                )
                return
            if ref_channel_id != channel_id:
                await interaction.followup.send(
                    "The `reply_to` message must be in the target channel.",
                    ephemeral=True,
                )
                return
            reference = discord.MessageReference(
                message_id=ref_message_id,
                channel_id=ref_channel_id,
                fail_if_not_exists=False,
            )

        files: list[discord.File] = []
        if self.attachment is not None:
            try:
                files.append(await self.attachment.to_file())
            except discord.HTTPException:
                logger.exception("Failed to download attachment for /sync")
                await interaction.followup.send(
                    "Failed to process the attachment.",
                    ephemeral=True,
                )
                return

        try:
            if self.typing:
                delay = min(max(len(content) * 0.05, 1.0), 6.0)
                async with self.target_channel.typing():
                    await asyncio.sleep(delay)

            sent = await self.target_channel.send(
                content=content or None,
                files=files,
                reference=reference,
                allowed_mentions=_SAFE_MENTIONS,
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "I do not have permission to send messages in that channel.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            logger.exception("Failed to send /sync message")
            await interaction.followup.send(
                f"Failed to send message: {exc}",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            f"Done. [Jump]({sent.jump_url})",
            ephemeral=True,
        )


class TalkCog(commands.Cog):
    """Owner-only stealth messaging cog disguised under /sync."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="sync",
        description="Sync internal state.",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(
        channel="Target channel (defaults to current channel).",
        reply_to="Optional message ID or link to reply to.",
        typing="Show typing indicator before sending.",
        attachment="Optional file or image to include.",
    )
    async def sync_command(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        reply_to: Optional[str] = None,
        typing: bool = True,
        attachment: Optional[discord.Attachment] = None,
    ) -> None:
        if interaction.user.id != ALLOWED_USER_ID:
            await interaction.response.send_message(
                "You do not have permission to use this command.",
                ephemeral=True,
            )
            return

        target_channel = channel or interaction.channel
        if not isinstance(target_channel, discord.abc.Messageable):
            await interaction.response.send_message(
                "Invalid target channel.",
                ephemeral=True,
            )
            return

        modal = _SyncPayloadModal(
            bot=self.bot,
            target_channel=target_channel,
            reply_to=reply_to,
            typing=typing,
            attachment=attachment,
        )
        await interaction.response.send_modal(modal)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TalkCog(bot))
