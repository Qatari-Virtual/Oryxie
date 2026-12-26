import json
import logging
from typing import TYPE_CHECKING, Any, Dict, List

if TYPE_CHECKING:
    from .manager import DatabaseManager

log = logging.getLogger(__name__)


class AnnouncementsSchemaValidationError(RuntimeError):
    """Raised when the shared announcements database schema is incomplete."""


class AnnouncementsModel:
    """Database operations for synchronised Discord announcements."""

    TABLE_NAME = "discord_announcements"

    REQUIRED_COLUMNS = {
        "message_id",
        "feed",
        "channel_id",
        "guild_id",
        "title",
        "body",
        "author_name",
        "author_avatar",
        "author_role",
        "images_json",
        "embeds_json",
        "reactions_json",
        "discord_url",
        "pinned",
        "published_at",
        "edited_at",
        "synced_at",
    }

    _UPSERT_SQL = """
        INSERT INTO discord_announcements (
            message_id,
            feed,
            channel_id,
            guild_id,
            title,
            body,
            author_name,
            author_avatar,
            author_role,
            images_json,
            embeds_json,
            reactions_json,
            discord_url,
            pinned,
            published_at,
            edited_at,
            synced_at
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s
        )
        ON DUPLICATE KEY UPDATE
            feed = VALUES(feed),
            channel_id = VALUES(channel_id),
            guild_id = VALUES(guild_id),
            title = VALUES(title),
            body = VALUES(body),
            author_name = VALUES(author_name),
            author_avatar = VALUES(author_avatar),
            author_role = VALUES(author_role),
            images_json = VALUES(images_json),
            embeds_json = VALUES(embeds_json),
            reactions_json = VALUES(reactions_json),
            discord_url = VALUES(discord_url),
            pinned = VALUES(pinned),
            published_at = VALUES(published_at),
            edited_at = VALUES(edited_at),
            synced_at = VALUES(synced_at)
    """

    def __init__(self, db_manager: "DatabaseManager"):
        self.db = db_manager

    async def ensure_tables(self) -> None:
        """Validate the manually managed announcements table."""
        rows = await self.db.fetch_all_or_raise(
            """
            SELECT COLUMN_NAME
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = %s
            """,
            (self.TABLE_NAME,),
        )

        existing_columns = {
            row["COLUMN_NAME"] for row in rows
        }
        missing_columns = self.REQUIRED_COLUMNS - existing_columns

        if missing_columns:
            raise AnnouncementsSchemaValidationError(
                "The discord_announcements table is missing required "
                "column(s): " + ", ".join(sorted(missing_columns))
                + ". Apply the announcements database schema before "
                "starting the synchronisation service."
            )

    @staticmethod
    def _json_value(value: Any) -> str:
        """Convert JSON-compatible values into database JSON strings."""
        return json.dumps(
            value if value is not None else [],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @classmethod
    def _message_values(cls, message: Dict[str, Any]) -> tuple:
        """Convert a normalised announcement into database values."""
        return (
            str(message["message_id"]),
            message["feed"],
            str(message["channel_id"]),
            str(message["guild_id"]),
            message["title"],
            message["body"],
            message["author_name"],
            message.get("author_avatar"),
            message.get("author_role", "Staff Announcement"),
            cls._json_value(message.get("images")),
            cls._json_value(message.get("embeds")),
            cls._json_value(message.get("reactions")),
            message["discord_url"],
            bool(message.get("pinned", False)),
            message["published_at"],
            message.get("edited_at"),
            message["synced_at"],
        )

    async def upsert_messages(
        self,
        messages: List[Dict[str, Any]],
    ) -> int:
        """Insert or update a batch of normalised Discord messages."""
        if not messages:
            return 0

        statements = [
            (self._UPSERT_SQL, self._message_values(message))
            for message in messages
        ]

        await self.db.execute_transaction_or_raise(statements)
        return len(statements)

    async def remove_missing_messages(
        self,
        feed: str,
        fetched_message_ids: List[str],
    ) -> int:
        """
        Remove messages deleted from Discord within the fetched history window.

        Older messages are preserved. An empty fetch never triggers deletion.
        """
        if feed not in {"announcements", "route_news"}:
            raise ValueError(f"Unsupported announcements feed: {feed}")

        if not fetched_message_ids:
            log.warning(
                "Skipping announcements pruning for feed %s: "
                "the fetched message list is empty.",
                feed,
            )
            return 0

        message_ids = [str(message_id) for message_id in fetched_message_ids]

        if any(not message_id.isdigit() for message_id in message_ids):
            raise ValueError("Discord message IDs must contain digits only.")

        oldest_id = min(int(message_id) for message_id in message_ids)
        placeholders = ", ".join(["%s"] * len(message_ids))

        query = f"""
            DELETE FROM discord_announcements
            WHERE feed = %s
              AND CAST(message_id AS UNSIGNED) >= %s
              AND message_id NOT IN ({placeholders})
        """

        args = (feed, oldest_id, *message_ids)
        return await self.db.execute_or_raise(query, args)

    async def sync_feed(
        self,
        feed: str,
        messages: List[Dict[str, Any]],
    ) -> Dict[str, int]:
        """Upsert fetched messages, then safely reconcile that feed."""
        if feed not in {"announcements", "route_news"}:
            raise ValueError(f"Unsupported announcements feed: {feed}")

        message_ids = []

        for message in messages:
            if message.get("feed") != feed:
                raise ValueError(
                    "Every message must belong to the feed being synchronised."
                )

            message_id = str(message.get("message_id", ""))

            if not message_id.isdigit():
                raise ValueError(
                    "Discord message IDs must contain digits only."
                )

            message_ids.append(message_id)

        if len(message_ids) != len(set(message_ids)):
            raise ValueError(
                "A synchronised feed cannot contain duplicate message IDs."
            )

        upserted = await self.upsert_messages(messages)

        removed = await self.remove_missing_messages(
            feed,
            message_ids,
        )

        return {
            "upserted": upserted,
            "removed": removed,
        }
