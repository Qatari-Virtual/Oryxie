import json
import unittest

from database.announcements_model import (
    AnnouncementsModel,
    AnnouncementsSchemaValidationError,
)


class FakeDatabase:
    def __init__(self, columns=None):
        self.columns = columns or []
        self.transaction_calls = []
        self.execute_calls = []
        self.fetch_calls = []

    async def fetch_all_or_raise(self, query, args):
        self.fetch_calls.append((query, args))
        return [{"COLUMN_NAME": column} for column in self.columns]

    async def execute_transaction_or_raise(self, statements):
        self.transaction_calls.append(statements)

    async def execute_or_raise(self, query, args):
        self.execute_calls.append((query, args))
        return 2


def sample_message(**overrides):
    message = {
        "message_id": "123456789012345678",
        "feed": "announcements",
        "channel_id": "111111111111111111",
        "guild_id": "222222222222222222",
        "title": "Test announcement",
        "body": "Announcement body",
        "author_name": "Test Staff",
        "author_avatar": None,
        "author_role": "Staff Announcement",
        "images": ["https://example.com/image.png"],
        "embeds": [{"title": "Embed title"}],
        "reactions": [{"emoji": "thumbsup", "count": 2}],
        "discord_url": "https://discord.com/channels/1/2/3",
        "pinned": False,
        "published_at": "2026-12-09 12:00:00",
        "edited_at": None,
        "synced_at": "2026-12-09 13:00:00",
    }
    message.update(overrides)
    return message


class AnnouncementsModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_schema_validation_accepts_all_required_columns(self):
        db = FakeDatabase(AnnouncementsModel.REQUIRED_COLUMNS)
        model = AnnouncementsModel(db)

        await model.ensure_tables()

        self.assertEqual(len(db.fetch_calls), 1)

    async def test_schema_validation_reports_missing_columns(self):
        db = FakeDatabase(["message_id", "feed"])
        model = AnnouncementsModel(db)

        with self.assertRaises(AnnouncementsSchemaValidationError):
            await model.ensure_tables()

    async def test_upsert_serialises_json_and_uses_seventeen_values(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)

        result = await model.upsert_messages([sample_message()])

        self.assertEqual(result, 1)
        self.assertEqual(len(db.transaction_calls), 1)

        statements = db.transaction_calls[0]
        self.assertEqual(len(statements), 1)

        query, values = statements[0]
        self.assertIn("ON DUPLICATE KEY UPDATE", query)
        self.assertEqual(len(values), 17)
        self.assertEqual(
            json.loads(values[9]),
            ["https://example.com/image.png"],
        )
        self.assertEqual(
            json.loads(values[10]),
            [{"title": "Embed title"}],
        )
        self.assertEqual(
            json.loads(values[11]),
            [{"emoji": "thumbsup", "count": 2}],
        )

    async def test_empty_upsert_does_not_call_database(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)

        result = await model.upsert_messages([])

        self.assertEqual(result, 0)
        self.assertEqual(db.transaction_calls, [])

    async def test_empty_fetch_never_prunes_messages(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)

        result = await model.remove_missing_messages("announcements", [])

        self.assertEqual(result, 0)
        self.assertEqual(db.execute_calls, [])

    async def test_pruning_is_limited_to_fetched_history_window(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)

        result = await model.remove_missing_messages(
            "announcements",
            ["300", "200", "100"],
        )

        self.assertEqual(result, 2)
        query, args = db.execute_calls[0]

        self.assertIn("CAST(message_id AS UNSIGNED) >= %s", query)
        self.assertIn("message_id NOT IN (%s, %s, %s)", query)
        self.assertEqual(args, ("announcements", 100, "300", "200", "100"))

    async def test_invalid_feed_is_rejected(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)

        with self.assertRaises(ValueError):
            await model.remove_missing_messages("other", ["123"])

        with self.assertRaises(ValueError):
            await model.sync_feed("other", [])

        self.assertEqual(db.execute_calls, [])

    async def test_non_numeric_message_ids_are_rejected_before_delete(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)

        with self.assertRaises(ValueError):
            await model.remove_missing_messages(
                "announcements",
                ["123", "not-a-snowflake"],
            )

        self.assertEqual(db.execute_calls, [])

    async def test_sync_feed_upserts_then_prunes(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)

        result = await model.sync_feed(
            "announcements",
            [sample_message()],
        )

        self.assertEqual(result, {"upserted": 1, "removed": 2})
        self.assertEqual(len(db.transaction_calls), 1)
        self.assertEqual(len(db.execute_calls), 1)

    async def test_sync_feed_rejects_non_numeric_id_before_writing(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)

        with self.assertRaises(ValueError):
            await model.sync_feed(
                "announcements",
                [sample_message(message_id="invalid-id")],
            )

        self.assertEqual(db.transaction_calls, [])
        self.assertEqual(db.execute_calls, [])

    async def test_sync_feed_rejects_missing_id_before_writing(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)
        message = sample_message()
        del message["message_id"]

        with self.assertRaises(ValueError):
            await model.sync_feed("announcements", [message])

        self.assertEqual(db.transaction_calls, [])
        self.assertEqual(db.execute_calls, [])

    async def test_sync_feed_rejects_duplicate_ids_before_writing(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)

        with self.assertRaises(ValueError):
            await model.sync_feed(
                "announcements",
                [
                    sample_message(),
                    sample_message(title="Duplicate"),
                ],
            )

        self.assertEqual(db.transaction_calls, [])
        self.assertEqual(db.execute_calls, [])

    async def test_sync_feed_rejects_mismatched_message_feed(self):
        db = FakeDatabase()
        model = AnnouncementsModel(db)

        with self.assertRaises(ValueError):
            await model.sync_feed(
                "announcements",
                [sample_message(feed="route_news")],
            )

        self.assertEqual(db.transaction_calls, [])
        self.assertEqual(db.execute_calls, [])


if __name__ == "__main__":
    unittest.main()
