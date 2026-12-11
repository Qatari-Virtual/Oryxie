import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from cogs.announcements_sync import (
    _clean_discord_text,
    _clean_embed_data,
    _extract_title_and_body,
    _normalise_message,
    _utc_naive,
)


class AnnouncementsNormalisationTests(unittest.TestCase):

    def test_removes_user_role_and_everyone_mentions(self):
        result = _clean_discord_text(
            "Hello <@123456> <@!123457> <@&123458> @everyone @here team"
        )

        self.assertEqual(result, "Hello team")

    def test_removes_custom_emoji(self):
        result = _clean_discord_text(
            "Welcome <:qatar:123456> <a:plane:654321> everyone"
        )

        self.assertEqual(result, "Welcome everyone")

    def test_formats_discord_timestamp(self):
        result = _clean_discord_text(
            "Event starts <t:1735689600:F>"
        )

        self.assertIn("2025-01-01", result)
        self.assertIn("UTC", result)

    def test_cleans_embed_text_but_preserves_urls(self):
        embed = {
            "title": "News <@123456>",
            "description": "Hello @everyone <:plane:123456>",
            "url": "https://example.com/@everyone",
            "fields": [
                {"name": "Route <@&123456>", "value": "Details @here"}
            ],
        }

        result = _clean_embed_data(embed)

        self.assertEqual(result["title"], "News")
        self.assertEqual(result["description"], "Hello")
        self.assertEqual(result["url"], "https://example.com/@everyone")
        self.assertEqual(result["fields"][0]["name"], "Route")
        self.assertEqual(result["fields"][0]["value"], "Details")


    def test_extracts_markdown_heading_and_body(self):
        title, body = _extract_title_and_body(
            "# Important Update\n\nThe fleet update is ready.",
            [],
        )

        self.assertEqual(title, "Important Update")
        self.assertEqual(body, "The fleet update is ready.")

    def test_extracts_bold_title(self):
        title, body = _extract_title_and_body(
            "**Route News**\nNew routes are available.",
            [],
        )

        self.assertEqual(title, "Route News")
        self.assertEqual(body, "New routes are available.")

    def test_uses_embed_title_as_fallback(self):
        title, body = _extract_title_and_body(
            "",
            [{"title": "Schedule Update"}],
        )

        self.assertEqual(title, "Schedule Update")
        self.assertEqual(body, "")

    def test_uses_default_title_when_no_content_exists(self):
        title, body = _extract_title_and_body("", [])

        self.assertEqual(title, "Qatari Virtual Announcement")
        self.assertEqual(body, "")

    def test_converts_datetime_to_utc_naive(self):
        value = datetime(
            2026, 12, 9, 12, 0,
            tzinfo=timezone.utc,
        )

        result = _utc_naive(value)

        self.assertEqual(result, datetime(2026, 12, 9, 12, 0))
        self.assertIsNone(result.tzinfo)

    def test_normalises_message_fields(self):
        created = datetime(
            2026, 12, 9, 10, 30,
            tzinfo=timezone.utc,
        )

        embed = SimpleNamespace(
            to_dict=lambda: {
                "title": "More Information",
                "image": {"url": "https://cdn.example.com/embed.png"},
                "thumbnail": {"url": "https://cdn.example.com/thumb.png"},
            }
        )

        message = SimpleNamespace(
            id=123456789012345678,
            guild=SimpleNamespace(id=111222333444555666),
            channel=SimpleNamespace(id=222333444555666777),
            content="# Fleet Update\n\nHello <@123456> pilots.",
            embeds=[embed],
            attachments=[
                SimpleNamespace(
                    content_type="image/png",
                    filename="announcement.png",
                    url="https://cdn.example.com/attachment.png",
                )
            ],
            reactions=[
                SimpleNamespace(
                    emoji="👍",
                    count=5,
                    me=True,
                )
            ],
            author=SimpleNamespace(
                display_name="Test Author",
                name="testauthor",
                display_avatar=SimpleNamespace(
                    url="https://cdn.example.com/avatar.png"
                ),
                roles=[
                    SimpleNamespace(name="@everyone"),
                    SimpleNamespace(name="Staff"),
                ],
            ),
            jump_url="https://discord.com/channels/1/2/3",
            pinned=True,
            created_at=created,
            edited_at=None,
        )

        result = _normalise_message(message, "announcements")

        self.assertEqual(result["message_id"], str(message.id))
        self.assertEqual(result["feed"], "announcements")
        self.assertEqual(result["channel_id"], str(message.channel.id))
        self.assertEqual(result["guild_id"], str(message.guild.id))
        self.assertEqual(result["title"], "Fleet Update")
        self.assertEqual(result["body"], "Hello pilots.")
        self.assertEqual(result["author_name"], "Test Author")
        self.assertEqual(result["author_avatar"], "https://cdn.example.com/avatar.png")
        self.assertEqual(result["author_role"], "Staff")
        self.assertEqual(len(result["images"]), 3)
        self.assertEqual(len(result["embeds"]), 1)
        self.assertEqual(result["reactions"][0]["count"], 5)
        self.assertEqual(result["discord_url"], message.jump_url)
        self.assertTrue(result["pinned"])
        self.assertEqual(result["published_at"], datetime(2026, 12, 9, 10, 30))
        self.assertIsNone(result["edited_at"])
        self.assertIsInstance(result["synced_at"], datetime)

    def test_rejects_unsupported_feed(self):
        message = SimpleNamespace(guild=SimpleNamespace(id=1))

        with self.assertRaises(ValueError):
            _normalise_message(message, "invalid_feed")

    def test_rejects_direct_messages(self):
        message = SimpleNamespace(guild=None)

        with self.assertRaises(ValueError):
            _normalise_message(message, "announcements")


if __name__ == "__main__":
    unittest.main()
