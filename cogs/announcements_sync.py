import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands, tasks

log = logging.getLogger(__name__)

ALLOWED_FEEDS = {
    "announcements",
    "route_news",
}

IMAGE_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".avif",
)

MENTION_PATTERN = re.compile(
    r"<@!?&?\d+>|@everyone|@here",
    flags=re.IGNORECASE,
)

CUSTOM_EMOJI_PATTERN = re.compile(
    r"<a?:[A-Za-z0-9_]+:\d+>"
)

TIMESTAMP_PATTERN = re.compile(
    r"<t:(\d{1,12})(?::[tTdDfFR])?>"
)


def _utc_naive(value: Optional[datetime]) -> Optional[datetime]:
    """Convert a datetime to UTC without timezone information for MySQL."""
    if value is None:
        return None

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _clean_discord_text(value: Optional[str]) -> str:
    """Remove Discord mentions, custom emoji and format timestamps."""
    if not value:
        return ""

    value = MENTION_PATTERN.sub("", value)
    value = CUSTOM_EMOJI_PATTERN.sub("", value)

    def replace_timestamp(match: re.Match) -> str:
        try:
            timestamp = int(match.group(1))
            converted = datetime.fromtimestamp(
                timestamp,
                tz=timezone.utc,
            )
            return converted.strftime("%Y-%m-%d %H:%M UTC")
        except (ValueError, OverflowError, OSError):
            return ""

    value = TIMESTAMP_PATTERN.sub(replace_timestamp, value)

    value = re.sub(r"[ \t]{2,}", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)

    return value.strip()


def _clean_embed_data(value: Any, key: Optional[str] = None) -> Any:
    """Clean embed text recursively while preserving URLs and other data."""
    if isinstance(value, dict):
        return {
            item_key: _clean_embed_data(item_value, item_key)
            for item_key, item_value in value.items()
        }

    if isinstance(value, list):
        return [
            _clean_embed_data(item, key)
            for item in value
        ]

    if isinstance(value, str) and key not in {"url", "proxy_url"}:
        return _clean_discord_text(value)

    return value


def _extract_title_and_body(
    content: str,
    embeds: List[Dict[str, Any]],
) -> tuple:
    """Extract a suitable announcement title and remaining body."""
    lines = content.splitlines()

    first_index = next(
        (index for index, line in enumerate(lines) if line.strip()),
        None,
    )

    title = None

    if first_index is not None:
        first_line = lines[first_index].strip()

        heading = re.match(r"^#{1,6}\s+(.+?)\s*#*$", first_line)
        bold = re.match(r"^\*\*(.+?)\*\*$", first_line)

        if heading:
            title = heading.group(1).strip()
            lines.pop(first_index)
        elif bold:
            title = bold.group(1).strip()
            lines.pop(first_index)
        elif len(first_line) <= 100:
            title = first_line
            lines.pop(first_index)

    if not title:
        for embed in embeds:
            candidate = embed.get("title")
            if candidate:
                title = str(candidate).strip()
                break

    if not title:
        title = "Qatari Virtual Announcement"

    title = _clean_discord_text(title)
    title = title[:255] or "Qatari Virtual Announcement"

    body = _clean_discord_text("\n".join(lines))

    return title, body


def _normalise_message(message: Any, feed: str) -> Dict[str, Any]:
    """Convert a Discord message into the shared database format."""
    if feed not in ALLOWED_FEEDS:
        raise ValueError(f"Unsupported announcements feed: {feed}")

    if message.guild is None:
        raise ValueError("Announcement messages must belong to a guild.")

    raw_embeds = [
        _clean_embed_data(embed.to_dict())
        for embed in message.embeds
    ]

    cleaned_content = _clean_discord_text(message.content)

    title, body = _extract_title_and_body(
        cleaned_content,
        raw_embeds,
    )

    images = []

    for attachment in message.attachments:
        content_type = getattr(attachment, "content_type", None)
        filename = getattr(attachment, "filename", "").lower()

        if (
            (content_type and content_type.startswith("image/"))
            or filename.endswith(IMAGE_EXTENSIONS)
        ):
            images.append(attachment.url)

    for embed in raw_embeds:
        image = embed.get("image") or {}
        thumbnail = embed.get("thumbnail") or {}

        if image.get("url"):
            images.append(image["url"])

        if thumbnail.get("url"):
            images.append(thumbnail["url"])

    images = list(dict.fromkeys(images))

    reactions = []

    for reaction in message.reactions:
        reactions.append({
            "emoji": str(reaction.emoji),
            "count": reaction.count,
            "me": reaction.me,
        })

    author = message.author
    display_name = getattr(
        author,
        "display_name",
        getattr(author, "name", "Unknown"),
    )

    avatar = None
    display_avatar = getattr(author, "display_avatar", None)

    if display_avatar is not None:
        avatar = display_avatar.url

    author_role = "Staff Announcement"

    roles = getattr(author, "roles", [])

    if roles:
        highest_role = next(
            (
                role
                for role in reversed(roles)
                if getattr(role, "name", "") != "@everyone"
            ),
            None,
        )

        if highest_role is not None:
            author_role = str(highest_role.name)[:64]

    return {
        "message_id": str(message.id),
        "feed": feed,
        "channel_id": str(message.channel.id),
        "guild_id": str(message.guild.id),
        "title": title,
        "body": body,
        "author_name": _clean_discord_text(str(display_name))[:128],
        "author_avatar": avatar,
        "author_role": _clean_discord_text(author_role)[:64],
        "images": images,
        "embeds": raw_embeds,
        "reactions": reactions,
        "discord_url": message.jump_url,
        "pinned": bool(message.pinned),
        "published_at": _utc_naive(message.created_at),
        "edited_at": _utc_naive(message.edited_at),
        "synced_at": datetime.now(timezone.utc).replace(tzinfo=None),
    }


class AnnouncementsSyncCog(commands.Cog):
    """Synchronise configured Discord announcement feeds to MySQL."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

        self.model = getattr(
            bot,
            "announcements_model",
            None,
        )

        self.announcements_channel_id = self._read_channel_id(
            "ANNOUNCEMENTS_CHANNEL_ID"
        )

        self.route_news_channel_id = self._read_channel_id(
            "ROUTE_NEWS_CHANNEL_ID"
        )

        try:
            self.sync_limit = int(
                os.getenv("ANNOUNCEMENTS_SYNC_LIMIT", "50")
            )
        except (TypeError, ValueError):
            self.sync_limit = 50

        self.sync_limit = max(1, min(self.sync_limit, 100))

        self._schema_checked = False

        if self.model is None:
            log.error(
                "Announcements sync cannot start: "
                "AnnouncementsModel is not registered on the bot."
            )
            return

        if not self.announcements_channel_id:
            log.warning(
                "ANNOUNCEMENTS_CHANNEL_ID is not configured. "
                "The announcements feed will be skipped."
            )

        self.sync_announcements.start()

    @staticmethod
    def _read_channel_id(variable: str) -> Optional[int]:
        value = os.getenv(variable, "").strip()

        if not value:
            return None

        try:
            return int(value)
        except ValueError:
            log.error("%s must contain a numeric Discord channel ID.", variable)
            return None

    def cog_unload(self):
        if self.sync_announcements.is_running():
            self.sync_announcements.cancel()

    async def _wait_for_database(self):
        """Wait for Discord readiness and a usable MySQL pool."""
        await self.bot.wait_until_ready()

        manager = getattr(self.bot, "db_manager", None)

        if manager is None:
            raise RuntimeError("Bot database manager is unavailable.")

        while not self.bot.is_closed():
            if manager._pool is not None:
                return

            log.info(
                "Announcements sync waiting for the MySQL connection pool."
            )

            await manager.connect()

            if manager._pool is not None:
                return

            await asyncio.sleep(10)

        raise asyncio.CancelledError

    @tasks.loop(hours=1)
    async def sync_announcements(self):
        """Synchronise configured feeds."""
        if self.model is None:
            return

        try:
            if not self._schema_checked:
                await self.model.ensure_tables()
                self._schema_checked = True

            feeds = (
                (
                    "announcements",
                    self.announcements_channel_id,
                ),
                (
                    "route_news",
                    self.route_news_channel_id,
                ),
            )

            for feed, channel_id in feeds:
                if channel_id is None:
                    continue

                try:
                    await self._sync_feed(feed, channel_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception(
                        "Failed to synchronise announcements feed %s.",
                        feed,
                    )

        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Announcements synchronisation cycle failed.")

    @sync_announcements.before_loop
    async def before_sync_announcements(self):
        await self._wait_for_database()

    async def _resolve_channel(self, channel_id: int):
        channel = self.bot.get_channel(channel_id)

        if channel is None:
            channel = await self.bot.fetch_channel(channel_id)

        if not hasattr(channel, "history"):
            raise TypeError(
                f"Configured channel {channel_id} does not support history."
            )

        return channel

    async def _sync_feed(self, feed: str, channel_id: int):
        channel = await self._resolve_channel(channel_id)

        messages = []

        # Fetch must complete successfully before reconciliation is allowed.
        async for message in channel.history(limit=self.sync_limit):
            messages.append(
                _normalise_message(message, feed)
            )

        result = await self.model.sync_feed(feed, messages)

        log.info(
            "Announcements feed %s synchronised: "
            "%s upserted, %s removed, %s fetched.",
            feed,
            result["upserted"],
            result["removed"],
            len(messages),
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(AnnouncementsSyncCog(bot))
