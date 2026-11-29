import asyncio
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from services.events.config import EventsConfig
from services.events.event_service import EventsService


UTC = timezone.utc
SATURDAY = datetime(2026, 11, 28, 16, 0, tzinfo=UTC)
WEEK_START = date(2026, 11, 30)


def _config(**overrides):
    values = {
        "sheet_id": "",
        "service_account_file": "",
        "announcement_channel_id": 5,
        "coordinator_role_id": 40,
        "leader_role_id": 50,
        "staff_role_id": 60,
        "executive_role_id": 70,
        "manager_role_id": 80,
        "owner_user_id": 10,
        "marketing_manager_user_id": 20,
        "column_map": {},
        "embed_colour": 0x6A0C2C,
        "activity_check_channel_id": 44,
        "activity_check_role_one_id": 71,
        "activity_check_role_two_id": 72,
        "activity_check_guild_id": 1,
    }
    values.update(overrides)
    return EventsConfig(**values)


def _tabs(*rows_november, rows_december=()):
    headers = [
        "Date",
        "Event Name",
        "Route",
        "Aircraft/Livery",
        "Leader",
        "Event Time",
    ]
    return {
        "November 2026": [headers, *rows_november],
        "December 2026": [headers, *rows_december],
    }


class ReminderModel:
    def __init__(self):
        self.rows = {}
        self.lock = asyncio.Lock()
        self.next_token = 1

    async def try_begin_blank_schedule_reminder(self, week_id, week_start, now):
        async with self.lock:
            row = self.rows.setdefault(
                week_id,
                {
                    "week_start": week_start,
                    "status": "pending",
                    "lease_token": None,
                    "lease_until": None,
                    "message_id": None,
                    "last_error": None,
                },
            )
            can_acquire = row["status"] == "pending" or (
                row["status"] == "checking" and row["lease_until"] <= now
            )
            if not can_acquire:
                return None
            token = f"lease-{self.next_token}"
            self.next_token += 1
            row.update(
                status="checking",
                lease_token=token,
                lease_until=now + timedelta(minutes=5),
                last_error=None,
            )
            return token

    async def mark_blank_schedule_reminder_pending(self, week_id, token, error):
        async with self.lock:
            row = self.rows[week_id]
            if row["status"] != "checking" or row["lease_token"] != token:
                return False
            row.update(
                status="pending",
                lease_token=None,
                lease_until=None,
                last_error=error,
            )
            return True

    async def mark_blank_schedule_reminder_not_needed(self, week_id, token):
        async with self.lock:
            row = self.rows[week_id]
            if row["status"] != "checking" or row["lease_token"] != token:
                return False
            row.update(status="not_needed", lease_token=None, lease_until=None)
            return True

    async def try_start_blank_schedule_reminder_delivery(self, week_id, token):
        async with self.lock:
            row = self.rows[week_id]
            if row["status"] != "checking" or row["lease_token"] != token:
                return False
            row.update(status="sending", lease_until=None)
            return True

    async def mark_blank_schedule_reminder_sent(self, week_id, token, message_id):
        async with self.lock:
            row = self.rows[week_id]
            if row["status"] != "sending" or row["lease_token"] != token:
                return False
            row.update(
                status="sent",
                message_id=str(message_id),
                lease_token=None,
            )
            return True

    async def mark_blank_schedule_reminder_unknown(self, week_id, token, error):
        async with self.lock:
            row = self.rows[week_id]
            if row["status"] != "sending" or row["lease_token"] != token:
                return False
            row.update(
                status="unknown",
                lease_token=None,
                lease_until=None,
                last_error=error,
            )
            return True


def _service(tabs=None):
    model = ReminderModel()
    channel = SimpleNamespace(
        send=AsyncMock(return_value=SimpleNamespace(id=901)),
        fetch_message=AsyncMock(),
    )
    bot = SimpleNamespace(
        get_channel=lambda channel_id: channel,
        fetch_channel=AsyncMock(return_value=channel),
    )
    service = EventsService(bot, model, _config())
    service.sheets.fetch_week_tabs = AsyncMock(return_value=tabs or _tabs())
    return service, model, channel


class BlankScheduleReminderTests(unittest.IsolatedAsyncioTestCase):
    async def test_saturday_1600_utc_checks_upcoming_week_and_sends_blank_reminder(self):
        service, model, channel = _service(
            _tabs(
                ["", "", "", "optional data", "", ""],
                rows_december=[["", "", "", "", "", ""]],
            )
        )

        sent = await service.send_blank_schedule_reminder_if_due(SATURDAY)

        self.assertTrue(sent)
        service.sheets.fetch_week_tabs.assert_awaited_once_with(WEEK_START)
        self.assertEqual(model.rows["2026-W49"]["status"], "sent")
        channel.send.assert_awaited_once()

    async def test_check_does_not_run_before_saturday_1600_utc(self):
        service, model, channel = _service()

        sent = await service.send_blank_schedule_reminder_if_due(
            SATURDAY - timedelta(minutes=1)
        )

        self.assertFalse(sent)
        service.sheets.fetch_week_tabs.assert_not_awaited()
        self.assertEqual(model.rows, {})
        channel.send.assert_not_awaited()

    async def test_valid_event_with_optional_fields_blank_suppresses_reminder(self):
        service, model, channel = _service(
            _tabs(
                ["30", "Event with minimal details", "", "", "", ""],
                rows_december=[["1", "", "", "", "", ""]],
            )
        )

        sent = await service.send_blank_schedule_reminder_if_due(SATURDAY)

        self.assertFalse(sent)
        self.assertEqual(model.rows["2026-W49"]["status"], "not_needed")
        channel.send.assert_not_awaited()

    async def test_cross_month_week_checks_both_worksheets(self):
        tabs = _tabs(
            ["30", "", "", "", "", ""],
            rows_december=[["1", "December event", "", "", "", ""]],
        )
        service, model, channel = _service(tabs)

        sent = await service.send_blank_schedule_reminder_if_due(SATURDAY)

        self.assertFalse(sent)
        self.assertEqual(model.rows["2026-W49"]["week_start"], WEEK_START)
        service.sheets.fetch_week_tabs.assert_awaited_once_with(WEEK_START)
        channel.send.assert_not_awaited()

    async def test_announcement_timestamp_is_the_next_sunday_at_1600_utc(self):
        service, _, channel = _service()

        await service.send_blank_schedule_reminder_if_due(SATURDAY)

        timestamp = int(
            datetime(2026, 11, 29, 16, 0, tzinfo=UTC).timestamp()
        )
        content = channel.send.await_args.args[0]
        self.assertIn(f"<t:{timestamp}:F>", content)
        self.assertIn(f"<t:{timestamp}:R>", content)

    async def test_only_the_two_configured_roles_are_pinged(self):
        service, _, channel = _service()

        await service.send_blank_schedule_reminder_if_due(SATURDAY)

        call = channel.send.await_args
        self.assertIn("<@&71> <@&72>", call.args[0])
        allowed = call.kwargs["allowed_mentions"].to_dict()
        self.assertEqual(allowed["roles"], [71, 72])
        self.assertEqual(allowed["parse"], [])

    async def test_duplicate_reminder_is_prevented_after_service_restart(self):
        service, model, channel = _service()
        await service.send_blank_schedule_reminder_if_due(SATURDAY)

        restarted_service = EventsService(service.bot, model, _config())
        restarted_service.sheets.fetch_week_tabs = AsyncMock(return_value=_tabs())
        await restarted_service.send_blank_schedule_reminder_if_due(SATURDAY)

        service.sheets.fetch_week_tabs.assert_awaited_once()
        restarted_service.sheets.fetch_week_tabs.assert_not_awaited()
        channel.send.assert_awaited_once()

    async def test_google_sheets_failure_leaves_reminder_retryable(self):
        service, model, channel = _service()
        service.sheets.fetch_week_tabs = AsyncMock(
            side_effect=RuntimeError("temporary Sheets failure")
        )

        sent = await service.send_blank_schedule_reminder_if_due(SATURDAY)

        self.assertFalse(sent)
        self.assertEqual(model.rows["2026-W49"]["status"], "pending")
        self.assertIn("temporary Sheets failure", model.rows["2026-W49"]["last_error"])
        channel.send.assert_not_awaited()

        service.sheets.fetch_week_tabs = AsyncMock(return_value=_tabs())
        self.assertTrue(await service.send_blank_schedule_reminder_if_due(SATURDAY))
        self.assertEqual(model.rows["2026-W49"]["status"], "sent")
        channel.send.assert_awaited_once()

    async def test_reminder_is_not_sent_at_or_after_sunday_announcement(self):
        service, model, channel = _service()
        announcement_at = datetime(2026, 11, 29, 16, 0, tzinfo=UTC)

        sent = await service.send_blank_schedule_reminder_if_due(announcement_at)

        self.assertFalse(sent)
        self.assertEqual(model.rows, {})
        service.sheets.fetch_week_tabs.assert_not_awaited()
        channel.send.assert_not_awaited()

    async def test_missing_role_configuration_is_reported_without_checking_sheets(self):
        service, model, channel = _service()
        service.config = _config(activity_check_role_two_id=0)

        with self.assertLogs("services.events.event_service", level="ERROR") as logs:
            sent = await service.send_blank_schedule_reminder_if_due(SATURDAY)

        self.assertFalse(sent)
        self.assertIn("EVENT_ACTIVITY_CHECK_NOTIFY_ROLE_TWO_ID", logs.output[0])
        self.assertEqual(model.rows, {})
        service.sheets.fetch_week_tabs.assert_not_awaited()
        channel.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
