import unittest
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch

import aiomysql

from database.events_model import EventsModel, EventsSchemaValidationError
from database.manager import DatabaseManager
from services.events.event_service import reminder_time_for


class AtomicEventsDatabase:
    def __init__(self):
        self.publications = {}
        self.claims = set()

    async def execute_or_raise(self, query, args=None):
        normalized = " ".join(query.split())
        if normalized.startswith("INSERT IGNORE INTO events_weekly_publications"):
            week_id, week_start, week_end, channel_id = args
            self.publications.setdefault(
                week_id,
                {
                    "status": "pending",
                    "message_id": None,
                    "week_start": week_start,
                    "week_end": week_end,
                    "channel_id": channel_id,
                },
            )
            return 1
        if "SET status = 'publishing'" in normalized:
            row = self.publications[args[0]]
            if row["status"] in {"pending", "failed"} and row["message_id"] is None:
                row["status"] = "publishing"
                return 1
            return 0
        if normalized.startswith("INSERT INTO events_weekly_claims"):
            key = (args[7], args[8])
            if key in self.claims:
                raise aiomysql.IntegrityError(1062, "duplicate event claim")
            self.claims.add(key)
            return 1
        raise AssertionError(f"Unexpected query: {normalized}")


class ClaimCancellationDatabase:
    def __init__(self, affected_rows=1):
        self.affected_rows = affected_rows
        self.query = None
        self.args = None

    async def execute_or_raise(self, query, args=None):
        self.query = " ".join(query.split())
        self.args = args
        return self.affected_rows


class RecordingEventsDatabase:
    def __init__(self):
        self.operations = []

    async def execute_or_raise(self, query, args=None):
        self.operations.append((" ".join(query.split()), args))
        return 1


class ClaimLookupDatabase:
    def __init__(self):
        self.queries = []

    async def fetch_all(self, query, args=None):
        self.queries.append((" ".join(query.split()), args))
        return [{"event_id": "event-1"}]


class EventsSchemaDatabase:
    def __init__(
        self, tables=None, columns=None, reminder_columns=None, fail_on=None
    ):
        self.tables = set(
            EventsModel._REQUIRED_TABLES if tables is None else tables
        )
        self.columns = set(
            EventsModel._REQUIRED_CLAIM_COLUMNS if columns is None else columns
        )
        self.reminder_columns = set(
            EventsModel._REQUIRED_BLANK_REMINDER_COLUMNS
            if reminder_columns is None
            else reminder_columns
        )
        self.fail_on = fail_on
        self.metadata_queries = []
        self.ddl_calls = []

    async def fetch_one_or_raise(self, query, args=None):
        self.metadata_queries.append((query, args))
        if self.fail_on and self.fail_on in query:
            raise RuntimeError("metadata query failed")

        if "INFORMATION_SCHEMA.TABLES" in query:
            return {"TABLE_NAME": args[0]} if args[0] in self.tables else None
        if "INFORMATION_SCHEMA.COLUMNS" in query:
            table_name, column_name = args
            columns = (
                self.columns
                if table_name == "events_weekly_claims"
                else self.reminder_columns
            )
            return (
                {"COLUMN_NAME": column_name}
                if column_name in columns
                else None
            )
        raise AssertionError(f"Unexpected metadata query: {query}")

    async def execute_or_raise(self, query, args=None):
        self.ddl_calls.append(query)
        return 1


class EventsModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_database_manager_metadata_fetch_propagates_query_errors(self):
        manager = DatabaseManager.__new__(DatabaseManager)
        manager._execute_query = AsyncMock(
            side_effect=RuntimeError("metadata query failed")
        )

        with self.assertRaisesRegex(RuntimeError, "metadata query failed"):
            await manager.fetch_one_or_raise(
                "SHOW TABLES LIKE %s",
                ("events_weekly_claims",),
            )

        manager._execute_query.assert_awaited_once_with(
            "SHOW TABLES LIKE %s",
            ("events_weekly_claims",),
            fetch_type="one",
            raise_errors=True,
        )

    async def test_metadata_query_failure_propagates_without_ddl(self):
        database = EventsSchemaDatabase(fail_on="INFORMATION_SCHEMA.TABLES")

        with self.assertRaisesRegex(RuntimeError, "metadata query failed"):
            await EventsModel(database).ensure_tables()

        self.assertEqual(database.ddl_calls, [])

    async def test_column_metadata_query_failure_propagates_without_ddl(self):
        database = EventsSchemaDatabase(fail_on="INFORMATION_SCHEMA.COLUMNS")

        with self.assertRaisesRegex(RuntimeError, "metadata query failed"):
            await EventsModel(database).ensure_tables()

        self.assertEqual(database.ddl_calls, [])

    async def test_complete_schema_validates_without_ddl(self):
        database = EventsSchemaDatabase()

        await EventsModel(database).ensure_tables()

        self.assertEqual(database.ddl_calls, [])
        table_query_count = sum(
            "INFORMATION_SCHEMA.TABLES" in query
            for query, _ in database.metadata_queries
        )
        self.assertEqual(
            table_query_count,
            len(EventsModel._REQUIRED_TABLES),
        )
        column_query_count = sum(
            "INFORMATION_SCHEMA.COLUMNS" in query
            for query, _ in database.metadata_queries
        )
        self.assertEqual(
            column_query_count,
            len(EventsModel._REQUIRED_CLAIM_COLUMNS)
            + len(EventsModel._REQUIRED_BLANK_REMINDER_COLUMNS),
        )
        checked_columns = {
            (args[0], args[1])
            for query, args in database.metadata_queries
            if "INFORMATION_SCHEMA.COLUMNS" in query
        }
        self.assertEqual(
            checked_columns,
            {
                ("events_weekly_claims", column)
                for column in EventsModel._REQUIRED_CLAIM_COLUMNS
            }
            | {
                ("events_blank_schedule_reminders", column)
                for column in EventsModel._REQUIRED_BLANK_REMINDER_COLUMNS
            },
        )

    async def test_deleted_announcement_replacement_uses_saved_ids_as_guard(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)

        started = await model.try_begin_deleted_announcement_replacement(
            "2026-W48", 321, 654
        )

        query, args = database.operations[-1]
        self.assertTrue(started)
        self.assertIn("SET status = 'publishing'", query)
        self.assertIn("AND status = 'published'", query)
        self.assertIn("AND channel_id = %s", query)
        self.assertIn("AND message_id = %s", query)
        self.assertEqual(args, ("2026-W48", "321", "654"))

    async def test_missing_thread_clear_is_scoped_to_week_and_exact_thread_id(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)

        cleared = await model.clear_missing_thread("2026-W48", 111)

        query, args = database.operations[-1]
        self.assertTrue(cleared)
        self.assertIn("SET thread_id = NULL, thread_status = 'failed'", query)
        self.assertIn("WHERE week_id = %s", query)
        self.assertIn("AND status = 'published'", query)
        self.assertIn("AND thread_id = %s", query)
        self.assertEqual(args, ("2026-W48", "111"))

    async def test_missing_table_raises_clear_error_without_ddl(self):
        tables = set(EventsModel._REQUIRED_TABLES)
        tables.remove("events_weekly_claims")
        database = EventsSchemaDatabase(tables=tables)

        with self.assertRaisesRegex(
            EventsSchemaValidationError,
            "missing table\\(s\\): events_weekly_claims",
        ):
            await EventsModel(database).ensure_tables()

        self.assertEqual(database.ddl_calls, [])
        self.assertFalse(
            any(
                "INFORMATION_SCHEMA.COLUMNS" in query
                for query, _ in database.metadata_queries
            )
        )

    async def test_missing_column_raises_clear_error_without_ddl(self):
        columns = set(EventsModel._REQUIRED_CLAIM_COLUMNS)
        columns.remove("notification_time_request_message_id")
        database = EventsSchemaDatabase(columns=columns)

        with self.assertRaisesRegex(
            EventsSchemaValidationError,
            "missing column\\(s\\) in events_weekly_claims: "
            "notification_time_request_message_id",
        ):
            await EventsModel(database).ensure_tables()

        self.assertEqual(database.ddl_calls, [])

    async def test_missing_blank_reminder_table_is_reported_without_ddl(self):
        tables = set(EventsModel._REQUIRED_TABLES)
        tables.remove("events_blank_schedule_reminders")
        database = EventsSchemaDatabase(tables=tables)

        with self.assertRaisesRegex(
            EventsSchemaValidationError,
            "missing table\\(s\\): events_blank_schedule_reminders",
        ):
            await EventsModel(database).ensure_tables()

        self.assertEqual(database.ddl_calls, [])

    async def test_blank_reminder_uses_database_unique_week_record_and_lease(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)
        now = datetime(2026, 11, 28, 16, tzinfo=timezone.utc)

        await model.try_begin_blank_schedule_reminder(
            "2026-W49", date(2026, 11, 30), now
        )

        insert_query, insert_args = database.operations[-2]
        update_query, update_args = database.operations[-1]
        self.assertIn("INSERT IGNORE INTO events_blank_schedule_reminders", insert_query)
        self.assertIn("week_id, week_start", insert_query)
        self.assertEqual(insert_args, ("2026-W49", date(2026, 11, 30)))
        self.assertIn("status = 'checking'", update_query)
        self.assertIn("lease_until <= %s", update_query)
        self.assertIn("lease_token = %s", update_query)
        self.assertEqual(
            update_args[2:],
            ("2026-W49", datetime(2026, 11, 28, 16)),
        )

    async def test_only_one_concurrent_publication_can_acquire_week_lock(self):
        model = EventsModel(AtomicEventsDatabase())

        first = await model.try_begin_publication(
            "2026-W48", date(2026, 11, 23), 123
        )
        second = await model.try_begin_publication(
            "2026-W48", date(2026, 11, 23), 123
        )

        self.assertTrue(first)
        self.assertFalse(second)

    async def test_cancellation_is_owner_scoped_unless_manager_authorized(self):
        database = ClaimCancellationDatabase()
        model = EventsModel(database)
        cancelled_at = datetime(2026, 11, 24, 16, tzinfo=timezone.utc)

        cancelled = await model.cancel_claim(
            12, 500, cancelled_at, allow_any_claim=False
        )

        self.assertTrue(cancelled)
        self.assertIn("AND claimed_by = %s", database.query)
        self.assertIn("reminder_status = IF(reminder_status = 'sent', 'sent', 'cancelled')", database.query)
        self.assertIn("cancellation_status = 'pending'", database.query)
        self.assertEqual(database.args, ("500", cancelled_at.replace(tzinfo=None), 12, "500"))

        database = ClaimCancellationDatabase(affected_rows=0)
        model = EventsModel(database)
        cancelled = await model.cancel_claim(
            12, 501, cancelled_at, allow_any_claim=True
        )

        self.assertFalse(cancelled)
        self.assertNotIn("AND claimed_by = %s", database.query)

    async def test_claim_lookup_and_status_use_the_same_active_week_keys(self):
        database = ClaimLookupDatabase()
        model = EventsModel(database)

        claimed_ids = await model.get_claimed_event_ids("2026-W48")
        claims = await model.get_week_claims("2026-W48")

        self.assertEqual(claimed_ids, {"event-1"})
        self.assertEqual(len(claims), 1)
        self.assertEqual([args for _, args in database.queries], [
            ("2026-W48",),
            ("2026-W48",),
        ])
        for query, _ in database.queries:
            self.assertIn("e.week_id = c.week_id", query)
            self.assertIn("e.event_id = c.event_id", query)
            self.assertIn("e.is_active = 1", query)
            self.assertIn("claim_status = 'claimed'", query)
            self.assertIn("active_claim = 1", query)

    async def test_setting_missing_claim_time_persists_utc_reminder(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)
        reminder_at = datetime(2026, 11, 26, 17, tzinfo=timezone.utc)

        updated = await model.set_claim_departure_time(
            12,
            "1800Z",
            reminder_at,
            replace_existing=False,
            expected_selected_time=None,
        )

        self.assertTrue(updated)
        query, args = database.operations[-1]
        self.assertIn("selected_time = %s", query)
        self.assertIn("selected_time <=> %s", query)
        self.assertEqual(
            args,
            ("1800Z", reminder_at.replace(tzinfo=None), "pending", 12, None),
        )

    async def test_invalid_legacy_time_update_compares_the_value_read_by_command(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)

        updated = await model.set_claim_departure_time(
            12,
            "1900Z",
            datetime(2026, 11, 26, 18, tzinfo=timezone.utc),
            replace_existing=False,
            expected_selected_time="leader choice",
        )

        self.assertTrue(updated)
        query, args = database.operations[-1]
        self.assertIn("selected_time <=> %s", query)
        self.assertEqual(args[-1], "leader choice")
        self.assertIn("claim_status = 'claimed'", query)
        self.assertIn("active_claim = 1", query)

    async def test_setting_time_does_not_create_or_resend_a_second_reminder(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)

        await model.set_claim_departure_time(
            12,
            "1900Z",
            datetime(2026, 11, 26, 18, tzinfo=timezone.utc),
            replace_existing=True,
            expected_selected_time="1800Z",
        )

        self.assertEqual(len(database.operations), 1)
        query, _ = database.operations[0]
        self.assertIn(
            "reminder_at = IF(reminder_status = 'sent', reminder_at, %s)",
            query,
        )
        self.assertIn(
            "reminder_attempts = IF(reminder_status = 'sent', "
            "reminder_attempts, 0)",
            query,
        )

    async def test_explicit_time_update_removes_existing_time_guard(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)

        await model.set_claim_departure_time(
            12,
            "1900Z",
            None,
            replace_existing=True,
            expected_selected_time="1800Z",
        )

        query, _ = database.operations[-1]
        self.assertNotIn("selected_time <=>", query)

    async def test_duplicate_event_claim_is_rejected_by_unique_record(self):
        model = EventsModel(AtomicEventsDatabase())
        claim_time = datetime(2026, 11, 24, 16, tzinfo=timezone.utc)

        first = await model.claim_event(
            "2026-W48", "event-1", 500, "1800Z", claim_time, None
        )
        second = await model.claim_event(
            "2026-W48", "event-1", 501, "1800Z", claim_time, None
        )

        self.assertTrue(first)
        self.assertFalse(second)

    async def test_claim_insert_explicitly_sets_active_state_and_week_keys(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)
        claim_time = datetime(2026, 11, 24, 16, tzinfo=timezone.utc)

        inserted = await model.claim_event(
            "2026-W48", "event-1", 500, "1800Z", claim_time, None
        )

        query, args = database.operations[-1]
        self.assertTrue(inserted)
        self.assertIn("claim_status, active_claim", query)
        self.assertIn("'claimed', 1", query)
        self.assertIn("e.week_id = %s", query)
        self.assertIn("e.event_id = %s", query)
        self.assertEqual(args[7:9], ("2026-W48", "event-1"))

    async def test_coordinator_claim_is_limited_to_two_atomic_slots(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)
        claim_time = datetime(2026, 11, 24, 16, tzinfo=timezone.utc)

        await model.claim_event(
            "2026-W48",
            "event-1",
            500,
            "1800Z",
            claim_time,
            None,
            is_coordinator=True,
        )

        query, args = database.operations[-1]
        self.assertIn("coordinator_claim_slot", query)
        self.assertIn("SELECT COUNT(*)", query)
        self.assertIn(") < 2", query)
        self.assertEqual(args[5:7], (1, "500"))
        self.assertEqual(args[9:11], (1, "500"))

    async def test_cancellation_preserves_coordinator_weekly_claim_limit_slot(self):
        database = ClaimCancellationDatabase()
        model = EventsModel(database)

        cancelled = await model.cancel_claim(
            9,
            500,
            datetime(2026, 11, 24, 16, tzinfo=timezone.utc),
            allow_any_claim=False,
        )

        self.assertTrue(cancelled)
        self.assertNotIn("coordinator_claim_slot = NULL", database.query)

    async def test_activity_timeout_update_is_conditional_on_response_deadline(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)
        now = datetime(2026, 12, 7, 0, tzinfo=timezone.utc)

        started = await model.try_start_activity_timeout(15, now)

        self.assertTrue(started)
        query, args = database.operations[-1]
        self.assertIn("timeout_notification_status = 'preparing'", query)
        self.assertIn("timeout_notification_status = 'pending'", query)
        self.assertIn("response_received_at IS NULL", query)
        self.assertIn("response_received_at >= DATE_ADD", query)
        self.assertEqual(
            args,
            (15, datetime(2026, 11, 30, 0)),
        )

    async def test_activity_timeout_delivery_requires_atomic_commit(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)
        now = datetime(2026, 12, 7, 0, tzinfo=timezone.utc)

        committed = await model.try_commit_activity_timeout(15, now)

        query, args = database.operations[-1]
        self.assertTrue(committed)
        self.assertIn("timeout_notification_status = 'sending'", query)
        self.assertIn("timeout_notification_status = 'preparing'", query)
        self.assertIn("response_received_at >= DATE_ADD", query)
        self.assertEqual(args, (15, datetime(2026, 11, 30, 0)))

    async def test_timely_response_atomically_cancels_preparing_timeout(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)
        received_at = datetime(2026, 12, 6, 23, 59, tzinfo=timezone.utc)

        await model.record_activity_response(15, "I replied on time", received_at)

        query, args = database.operations[-1]
        self.assertIn("THEN 'cancelled' ELSE timeout_notification_status", query)
        self.assertIn("response_notification_status = CASE", query)
        self.assertIn("timeout_notification_status", query)
        self.assertIn("IN ('pending', 'preparing', 'failed')", query)
        self.assertEqual(args[1], datetime(2026, 12, 6, 23, 59))
        self.assertEqual(args[2], args[3])

    async def test_interrupted_timeout_is_unknown_not_automatically_retried(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)

        await model.recover_interrupted_activity_notifications()

        timeout_updates = [
            query
            for query, _ in database.operations
            if "timeout_notification_status" in query
        ]
        self.assertTrue(
            any(
                "SET timeout_notification_status = 'unknown'" in query
                and "timeout_notification_status IN ('sending', 'failed')" in query
                for query in timeout_updates
            )
        )
        self.assertTrue(
            any(
                "SET timeout_notification_status = 'pending'" in query
                and "timeout_notification_status = 'preparing'" in query
                for query in timeout_updates
            )
        )
        self.assertFalse(
            any(
                "SET timeout_notification_status = 'pending'" in query
                and "IN ('sending', 'failed')" in query
                for query in timeout_updates
            )
        )

    async def test_aircraft_livery_is_persisted_to_the_events_table(self):
        database = RecordingEventsDatabase()
        model = EventsModel(database)
        synced_at = datetime(2026, 11, 24, 16, tzinfo=timezone.utc)

        await model.save_week_events(
            "2026-W48",
            [
                {
                    "event_id": "event-1",
                    "row_reference": "November 2026!2",
                    "name": "Doha to London",
                    "event_date": date(2026, 11, 23),
                    "route": "OTHH-EGLL",
                    "aircraft": "Qatar Airways A350",
                    "event_time": "1800Z",
                    "lead": "Mina",
                    "description": "",
                }
            ],
            synced_at,
        )

        insert_query, insert_args = next(
            operation
            for operation in database.operations
            if operation[0].startswith("INSERT INTO events_weekly_events")
        )
        self.assertIn("aircraft", insert_query)
        self.assertEqual(insert_args[6], "Qatar Airways A350")

    def test_reminder_is_exactly_one_utc_hour_before_event(self):
        now = datetime(2026, 11, 24, 16, tzinfo=timezone.utc)
        with patch("services.events.event_service.utc_now", return_value=now):
            reminder = reminder_time_for(date(2026, 11, 26), "1800z")

        self.assertEqual(
            reminder,
            datetime(2026, 11, 26, 17, tzinfo=timezone.utc),
        )

    def test_past_reminder_is_not_scheduled(self):
        now = datetime(2026, 11, 26, 17, tzinfo=timezone.utc)
        with patch("services.events.event_service.utc_now", return_value=now):
            reminder = reminder_time_for(date(2026, 11, 26), "1800Z")

        self.assertIsNone(reminder)


if __name__ == "__main__":
    unittest.main()
