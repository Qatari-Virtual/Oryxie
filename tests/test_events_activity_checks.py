import asyncio
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from database.events_model import EventsModel
from services.events.activity_service import (
    ACTIVITY_CHECK_DM,
    CoordinatorActivityService,
)
from services.events.config import EventsConfig


UTC = timezone.utc
CHECK_MONDAY = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
WEEK_START = date(2026, 11, 23)
PUBLISHED_AT = datetime(2026, 11, 22, 16, 0, tzinfo=UTC)
TEST_RECIPIENT_ID = 30


def _config(**overrides):
    values = {
        "sheet_id": "",
        "service_account_file": "",
        "announcement_channel_id": 1,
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
        "activity_check_test_coordinator_id": TEST_RECIPIENT_ID,
    }
    values.update(overrides)
    return EventsConfig(**values)


def _claim(event_id, claimant, claimed_at, cancelled_at=None, status="claimed"):
    return {
        "event_id": event_id,
        "claimed_by": str(claimant),
        "claim_status": status,
        "active_claim": 1 if status == "claimed" else None,
        "claimed_at": claimed_at,
        "cancelled_at": cancelled_at,
    }


def _event(event_id="event-1", event_date=date(2026, 11, 26)):
    return {
        "event_id": event_id,
        "event_date": event_date,
        "event_time": "1800Z",
    }


class ActivityModel:
    def __init__(self, events=None, claims=None, publication_at=PUBLISHED_AT):
        self.history = {
            "publication": {"published_at": publication_at},
            "events": list(events or []),
            "claims": list(claims or []),
        }
        self.checks = {}
        self.next_id = 1
        self.dm_try_count = 0
        self.notification_try_count = {"staff_message": 0, "response": 0, "timeout": 0}
        self.dm_lookup = None

    async def ensure_tables(self):
        return None

    async def activity_check_week_data(self, week_id):
        self.requested_week_id = week_id
        return self.history

    async def create_activity_check(
        self, coordinator_id, week_id, *, had_opportunity, active_claim_count
    ):
        key = (str(coordinator_id), week_id, 0)
        if key in self.checks:
            return False
        status = (
            "pending"
            if had_opportunity and active_claim_count == 0
            else "no_action"
        )
        self.checks[key] = {
            "id": self.next_id,
            "coordinator_id": str(coordinator_id),
            "week_id": week_id,
            "is_test": 0,
            "dm_delivery_status": status,
            "staff_message_status": "not_required",
            "response_notification_status": "not_required",
            "timeout_notification_status": "not_required",
            "had_opportunity": int(had_opportunity),
            "active_claim_count": active_claim_count,
        }
        self.next_id += 1
        return True

    async def prepare_test_activity_check(self, coordinator_id, reset_token):
        key = (str(coordinator_id), "TEST", 1)
        check = self.checks.get(key)
        if check is None:
            check = {
                "id": self.next_id,
                "coordinator_id": str(coordinator_id),
                "week_id": "TEST",
                "is_test": 1,
                "dm_delivery_status": "pending",
                "staff_message_status": "not_required",
                "response_notification_status": "not_required",
                "timeout_notification_status": "not_required",
                "had_opportunity": 1,
                "active_claim_count": 0,
                "test_reset_token": reset_token,
            }
            self.next_id += 1
            self.checks[key] = check
        elif reset_token and check.get("test_reset_token") != reset_token:
            check.update(
                dm_delivery_status="pending",
                dm_message_id=None,
                dm_sent_at=None,
                staff_message_status="not_required",
                staff_message_id=None,
                response_text=None,
                response_received_at=None,
                response_notification_status="not_required",
                timeout_notification_status="not_required",
                test_reset_token=reset_token,
            )
        return check

    async def pending_activity_dms(self, *, is_test):
        return [
            row
            for row in self.checks.values()
            if row["dm_delivery_status"] == "pending"
            and bool(row["is_test"]) == is_test
        ]

    async def try_start_activity_dm(self, check_id):
        self.dm_try_count += 1
        check = self._by_id(check_id)
        if check["dm_delivery_status"] != "pending":
            return False
        check["dm_delivery_status"] = "sending"
        return True

    async def mark_activity_dm_sent(self, check_id, message_id, sent_at):
        self._by_id(check_id).update(
            dm_delivery_status="sent",
            dm_message_id=str(message_id),
            dm_sent_at=sent_at,
            staff_message_status="pending",
            response_notification_status="not_required",
            timeout_notification_status="pending",
        )

    async def mark_activity_dm_failed(self, check_id, error):
        self._by_id(check_id).update(
            dm_delivery_status="failed", last_error=error
        )

    async def pending_activity_notifications(self):
        return [
            row
            for row in self.checks.values()
            if row["dm_delivery_status"] == "sent"
            and (
                row["staff_message_status"] == "pending"
                or row["response_notification_status"] == "pending"
                or row["timeout_notification_status"] == "pending"
            )
        ]

    async def get_activity_check_by_id(self, check_id):
        return self._by_id(check_id)

    async def try_start_activity_notification(self, check_id, notification):
        self.notification_try_count[notification] += 1
        column = {
            "staff_message": "staff_message_status",
            "response": "response_notification_status",
            "timeout": "timeout_notification_status",
        }[notification]
        check = self._by_id(check_id)
        if check[column] != "pending":
            return False
        check[column] = "sending"
        return True

    async def mark_activity_notification_sent(self, check_id, notification, message_id):
        column = {
            "staff_message": "staff_message_status",
            "response": "response_notification_status",
            "timeout": "timeout_notification_status",
        }[notification]
        message_column = {
            "staff_message": "staff_message_id",
            "response": "response_notification_message_id",
            "timeout": "timeout_notification_message_id",
        }[notification]
        self._by_id(check_id).update(
            **{column: "sent", message_column: str(message_id)}
        )

    async def mark_activity_notification_failed(self, check_id, notification, error):
        column = {
            "staff_message": "staff_message_status",
            "response": "response_notification_status",
            "timeout": "timeout_notification_status",
        }[notification]
        self._by_id(check_id).update(**{column: "failed", "last_error": error})

    async def find_activity_check_for_reply(self, coordinator_id, dm_message_id):
        if self.dm_lookup and (
            str(coordinator_id), str(dm_message_id)
        ) == (
            self.dm_lookup["coordinator_id"],
            self.dm_lookup["dm_message_id"],
        ):
            return self.dm_lookup
        return None

    async def record_activity_response(self, check_id, response, received_at):
        check = self._by_id(check_id)
        if check.get("response_text") is not None:
            return False
        deadline = check["dm_sent_at"] + timedelta(days=7)
        timely = (
            received_at < deadline
            and check["timeout_notification_status"]
            in {"pending", "preparing", "failed"}
        )
        check.update(
            response_text=response,
            response_received_at=received_at,
            response_notification_status="pending" if timely else "not_required",
        )
        if timely:
            check["timeout_notification_status"] = "cancelled"
        return True

    async def try_start_activity_timeout(self, check_id, now):
        check = self._by_id(check_id)
        deadline = check["dm_sent_at"] + timedelta(days=7)
        response_at = check.get("response_received_at")
        if (
            check["timeout_notification_status"] != "pending"
            or now < deadline
            or (response_at is not None and response_at < deadline)
        ):
            return False
        check["timeout_notification_status"] = "preparing"
        return True

    async def try_commit_activity_timeout(self, check_id, now):
        check = self._by_id(check_id)
        deadline = check["dm_sent_at"] + timedelta(days=7)
        response_at = check.get("response_received_at")
        if (
            check["timeout_notification_status"] != "preparing"
            or now < deadline
            or (response_at is not None and response_at < deadline)
        ):
            return False
        check["timeout_notification_status"] = "sending"
        return True

    async def recover_interrupted_activity_notifications(self):
        for check in self.checks.values():
            status = check.get("timeout_notification_status")
            if status in {"sending", "failed"}:
                check["timeout_notification_status"] = "unknown"
            elif status == "preparing":
                check["timeout_notification_status"] = "pending"
        return 0

    def _by_id(self, check_id):
        return next(row for row in self.checks.values() if row["id"] == check_id)


class AtomicActivityCheckDatabase:
    def __init__(self, sent_at=CHECK_MONDAY):
        self.lock = asyncio.Lock()
        self.row = {
            "id": 9,
            "dm_delivery_status": "sent",
            "dm_sent_at": sent_at.replace(tzinfo=None),
            "timeout_notification_status": "pending",
            "response_notification_status": "not_required",
            "response_text": None,
            "response_received_at": None,
        }

    async def execute_or_raise(self, query, args=None):
        normalized = " ".join(query.split())
        async with self.lock:
            row = self.row
            if normalized.startswith(
                "UPDATE events_coordinator_activity_checks SET response_text = %s"
            ):
                response, response_at, timely_at, cancel_at, check_id = args
                if (
                    check_id != row["id"]
                    or row["dm_delivery_status"] != "sent"
                    or row["response_text"] is not None
                ):
                    return 0
                deadline = row["dm_sent_at"] + timedelta(days=7)
                timely = timely_at < deadline
                can_cancel = row["timeout_notification_status"] in {
                    "pending",
                    "preparing",
                    "failed",
                }
                row["response_text"] = response
                row["response_received_at"] = response_at
                if timely and can_cancel:
                    row["response_notification_status"] = "pending"
                    row["timeout_notification_status"] = "cancelled"
                else:
                    row["response_notification_status"] = "not_required"
                self.assert_same_timestamp(response_at, cancel_at)
                return 1

            if "SET timeout_notification_status = 'preparing'" in normalized:
                check_id, deadline_floor = args
                deadline = row["dm_sent_at"] + timedelta(days=7)
                response_at = row["response_received_at"]
                if (
                    check_id == row["id"]
                    and row["dm_delivery_status"] == "sent"
                    and row["timeout_notification_status"] == "pending"
                    and row["dm_sent_at"] <= deadline_floor
                    and (response_at is None or response_at >= deadline)
                ):
                    row["timeout_notification_status"] = "preparing"
                    return 1
                return 0

            if "SET timeout_notification_status = 'sending'" in normalized:
                check_id, deadline_floor = args
                deadline = row["dm_sent_at"] + timedelta(days=7)
                response_at = row["response_received_at"]
                if (
                    check_id == row["id"]
                    and row["dm_delivery_status"] == "sent"
                    and row["timeout_notification_status"] == "preparing"
                    and row["dm_sent_at"] <= deadline_floor
                    and (response_at is None or response_at >= deadline)
                ):
                    row["timeout_notification_status"] = "sending"
                    return 1
                return 0

            if "SET timeout_notification_status = 'unknown'" in normalized:
                if row["timeout_notification_status"] == "sending":
                    row["timeout_notification_status"] = "unknown"
                    return 1
                return 0

            if "SET timeout_notification_status = 'pending'" in normalized:
                if row["timeout_notification_status"] in {"preparing", "failed"}:
                    row["timeout_notification_status"] = "pending"
                    return 1
                return 0

            return 0

    @staticmethod
    def assert_same_timestamp(first, second):
        if first != second:
            raise AssertionError("Response timestamp parameters differ.")


def _setup_bot(members, *, user=None, channel=None):
    coordinator_role = SimpleNamespace(id=40, members=members)
    staff_role = SimpleNamespace(id=60)
    guild = SimpleNamespace(
        id=1,
        get_role=lambda role_id: {
            40: coordinator_role,
            60: staff_role,
        }.get(role_id),
    )
    channel = channel or SimpleNamespace()
    channel.send = getattr(channel, "send", AsyncMock(return_value=SimpleNamespace(id=501)))
    default_staff_message = SimpleNamespace(
        id=501,
        reply=AsyncMock(return_value=SimpleNamespace(id=502))
    )
    channel.fetch_message = getattr(
        channel, "fetch_message", AsyncMock(return_value=default_staff_message)
    )
    bot = SimpleNamespace(
        user=SimpleNamespace(id=999),
        get_guild=lambda guild_id: guild,
        guilds=[guild],
        get_channel=lambda channel_id: channel,
        fetch_channel=AsyncMock(return_value=channel),
        get_user=lambda user_id: user,
        fetch_user=AsyncMock(return_value=user),
    )
    return bot, channel


class EventCoordinatorActivityTests(unittest.IsolatedAsyncioTestCase):
    async def test_monday_check_uses_previous_iso_week_and_active_claims(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        model = ActivityModel(
            events=[_event()],
            claims=[_claim("event-1", 101, PUBLISHED_AT + timedelta(hours=2))],
        )
        bot, _ = _setup_bot([member])
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)

        check = model.checks[("101", "2026-W48", 0)]
        self.assertEqual(model.requested_week_id, "2026-W48")
        self.assertEqual(check["active_claim_count"], 1)
        self.assertEqual(check["dm_delivery_status"], "no_action")

    async def test_zero_claims_with_unclaimed_opportunity_sends_dm_and_unpinged_embed(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        user = SimpleNamespace(
            send=AsyncMock(
                return_value=SimpleNamespace(
                    id=801, created_at=CHECK_MONDAY
                )
            )
        )
        bot, channel = _setup_bot([member], user=user)
        model = ActivityModel(events=[_event()])
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)

        check = model.checks[("101", "2026-W48", 0)]
        user.send.assert_awaited_once_with(ACTIVITY_CHECK_DM)
        channel.send.assert_awaited_once()
        call = channel.send.await_args
        self.assertEqual(call.kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.assertEqual(
            call.kwargs["embed"].title, "Event Coordinator Activity Check"
        )
        self.assertEqual(check["dm_message_id"], "801")
        self.assertEqual(check["staff_message_id"], "501")
        self.assertEqual(check["dm_delivery_status"], "sent")

    async def test_claimed_events_with_no_available_window_do_not_send_dm(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        model = ActivityModel(
            events=[_event()],
            claims=[_claim("event-1", 202, PUBLISHED_AT)],
        )
        user = SimpleNamespace(send=AsyncMock())
        bot, _ = _setup_bot([member], user=user)
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)

        check = model.checks[("101", "2026-W48", 0)]
        self.assertFalse(check["had_opportunity"])
        self.assertEqual(check["dm_delivery_status"], "no_action")
        user.send.assert_not_awaited()

    async def test_other_coordinators_claims_do_not_count_for_this_coordinator(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        model = ActivityModel(
            events=[
                _event("claimed-event"),
                _event("available-event", date(2026, 11, 27)),
            ],
            claims=[
                _claim("claimed-event", 202, PUBLISHED_AT),
            ],
        )
        user = SimpleNamespace(
            send=AsyncMock(
                return_value=SimpleNamespace(id=801, created_at=CHECK_MONDAY)
            )
        )
        bot, _ = _setup_bot([member], user=user)
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)

        check = model.checks[("101", "2026-W48", 0)]
        self.assertEqual(check["active_claim_count"], 0)
        self.assertTrue(check["had_opportunity"])
        user.send.assert_awaited_once_with(ACTIVITY_CHECK_DM)

    async def test_empty_week_and_coordinator_without_staff_eligibility_do_not_send(self):
        coordinator = SimpleNamespace(id=101, roles=[])
        model = ActivityModel(events=[])
        user = SimpleNamespace(send=AsyncMock())
        bot, _ = _setup_bot([coordinator], user=user)
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)

        self.assertEqual(model.checks, {})
        user.send.assert_not_awaited()

    async def test_empty_week_for_eligible_coordinator_creates_no_action_record(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        model = ActivityModel(events=[])
        user = SimpleNamespace(send=AsyncMock())
        bot, _ = _setup_bot([member], user=user)
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)

        check = model.checks[("101", "2026-W48", 0)]
        self.assertFalse(check["had_opportunity"])
        self.assertEqual(check["dm_delivery_status"], "no_action")
        user.send.assert_not_awaited()

    async def test_two_qualifying_claims_do_not_trigger_activity_dm(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        model = ActivityModel(
            events=[_event("event-1"), _event("event-2", date(2026, 11, 27))],
            claims=[
                _claim("event-1", 101, PUBLISHED_AT + timedelta(hours=1)),
                _claim("event-2", 101, PUBLISHED_AT + timedelta(hours=2)),
            ],
        )
        user = SimpleNamespace(send=AsyncMock())
        bot, _ = _setup_bot([member], user=user)
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)

        check = model.checks[("101", "2026-W48", 0)]
        self.assertEqual(check["active_claim_count"], 2)
        self.assertEqual(check["dm_delivery_status"], "no_action")
        user.send.assert_not_awaited()

    async def test_cancelled_claim_without_replacement_keeps_activity_opportunity(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        claimed_at = PUBLISHED_AT + timedelta(hours=3)
        cancelled_at = claimed_at + timedelta(hours=2)
        model = ActivityModel(
            events=[_event()],
            claims=[
                _claim(
                    "event-1",
                    101,
                    claimed_at,
                    cancelled_at,
                    status="cancelled",
                )
            ],
        )
        user = SimpleNamespace(
            send=AsyncMock(return_value=SimpleNamespace(id=801, created_at=CHECK_MONDAY))
        )
        bot, _ = _setup_bot([member], user=user)
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)

        user.send.assert_awaited_once_with(ACTIVITY_CHECK_DM)

    async def test_cancelled_claim_with_active_replacement_meets_minimum(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        model = ActivityModel(
            events=[_event("event-1"), _event("event-2", date(2026, 11, 27))],
            claims=[
                _claim(
                    "event-1",
                    101,
                    PUBLISHED_AT + timedelta(hours=1),
                    PUBLISHED_AT + timedelta(hours=2),
                    status="cancelled",
                ),
                _claim(
                    "event-2",
                    101,
                    PUBLISHED_AT + timedelta(hours=4),
                ),
            ],
        )
        user = SimpleNamespace(send=AsyncMock())
        bot, _ = _setup_bot([member], user=user)
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)

        check = model.checks[("101", "2026-W48", 0)]
        self.assertEqual(check["active_claim_count"], 1)
        self.assertEqual(check["dm_delivery_status"], "no_action")
        user.send.assert_not_awaited()

    async def test_duplicate_check_does_not_send_duplicate_dm(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        user = SimpleNamespace(
            send=AsyncMock(return_value=SimpleNamespace(id=801, created_at=CHECK_MONDAY))
        )
        bot, _ = _setup_bot([member], user=user)
        model = ActivityModel(events=[_event()])
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)
        await service.run_due_weekly_check(CHECK_MONDAY)

        user.send.assert_awaited_once_with(ACTIVITY_CHECK_DM)

    async def test_restart_recovers_initial_embed_without_posting_a_duplicate(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        existing = SimpleNamespace(
            id=501,
            author=SimpleNamespace(id=999),
            embeds=[
                SimpleNamespace(
                    footer=SimpleNamespace(text="Activity check ID: 1")
                )
            ],
        )
        channel = SimpleNamespace(
            send=AsyncMock(),
            fetch_message=AsyncMock(),
        )

        async def history(*, limit):
            yield existing

        channel.history = history
        bot, _ = _setup_bot([member], channel=channel)
        model = ActivityModel()
        check = {
            "id": 1,
            "coordinator_id": "101",
            "week_id": "2026-W48",
            "is_test": 0,
            "dm_delivery_status": "sent",
            "dm_message_id": "801",
            "dm_sent_at": CHECK_MONDAY,
            "staff_message_status": "pending",
            "staff_message_id": None,
            "response_notification_status": "not_required",
            "timeout_notification_status": "pending",
        }
        model.checks[("101", "2026-W48", 0)] = check
        service = CoordinatorActivityService(bot, model, _config())

        await service.process_pending_notifications(
            is_test=False, now=CHECK_MONDAY + timedelta(days=1)
        )

        self.assertEqual(check["staff_message_status"], "sent")
        self.assertEqual(check["staff_message_id"], "501")
        channel.send.assert_not_awaited()

    async def test_failed_dm_delivery_is_recorded_and_not_retried(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        user = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("DM closed")))
        bot, channel = _setup_bot([member], user=user)
        model = ActivityModel(events=[_event()])
        service = CoordinatorActivityService(bot, model, _config())

        await service.run_due_weekly_check(CHECK_MONDAY)
        await service.deliver_pending_dms(is_test=False)

        check = model.checks[("101", "2026-W48", 0)]
        self.assertEqual(check["dm_delivery_status"], "failed")
        self.assertIn("DM closed", check["last_error"])
        user.send.assert_awaited_once()
        channel.send.assert_not_awaited()

    async def test_only_direct_reply_to_saved_dm_is_recorded_and_staff_roles_are_pinged(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        staff_message = SimpleNamespace(
            id=501,
            reply=AsyncMock(return_value=SimpleNamespace(id=502))
        )
        channel = SimpleNamespace(
            send=AsyncMock(return_value=SimpleNamespace(id=501)),
            fetch_message=AsyncMock(return_value=staff_message),
        )
        bot, _ = _setup_bot([member], channel=channel)
        model = ActivityModel()
        check = {
            "id": 9,
            "coordinator_id": "101",
            "week_id": "2026-W48",
            "is_test": 0,
            "dm_delivery_status": "sent",
            "dm_message_id": "801",
            "dm_sent_at": CHECK_MONDAY,
            "staff_message_status": "sent",
            "staff_message_id": "501",
            "response_notification_status": "not_required",
            "timeout_notification_status": "pending",
            "response_text": None,
            "response_received_at": None,
        }
        model.checks[("101", "2026-W48", 0)] = check
        model.dm_lookup = check
        service = CoordinatorActivityService(bot, model, _config())

        unrelated = SimpleNamespace(
            guild=None,
            author=SimpleNamespace(id=101, bot=False),
            reference=SimpleNamespace(message_id=802),
            content="unrelated",
        )
        self.assertFalse(await service.handle_dm_reply(unrelated))
        message = SimpleNamespace(
            guild=None,
            author=SimpleNamespace(id=101, bot=False),
            reference=SimpleNamespace(message_id=801),
            content="I was unavailable.",
            created_at=CHECK_MONDAY + timedelta(days=1),
        )

        self.assertTrue(await service.handle_dm_reply(message))

        self.assertEqual(check["response_text"], "I was unavailable.")
        staff_message.reply.assert_awaited_once()
        reply = staff_message.reply.await_args
        self.assertEqual(reply.kwargs["content"], "<@&71> <@&72>")
        self.assertEqual(
            reply.kwargs["allowed_mentions"].to_dict()["roles"], [71, 72]
        )
        self.assertEqual(reply.kwargs["embed"].color.value, 0x6A0C2C)
        self.assertFalse(await service.handle_dm_reply(message))
        staff_message.reply.assert_awaited_once()

    async def test_timeout_is_sent_once_and_timely_reply_prevents_it(self):
        service = CoordinatorActivityService(
            SimpleNamespace(),
            ActivityModel(),
            _config(),
        )
        model = service.model
        sent_at = CHECK_MONDAY
        check = {
            "id": 9,
            "coordinator_id": "101",
            "is_test": 0,
            "dm_delivery_status": "sent",
            "dm_message_id": "801",
            "dm_sent_at": sent_at,
            "staff_message_status": "sent",
            "staff_message_id": "501",
            "response_notification_status": "not_required",
            "timeout_notification_status": "pending",
            "response_text": "before deadline",
            "response_received_at": sent_at + timedelta(days=6),
        }
        model.checks[("101", "2026-W48", 0)] = check

        self.assertFalse(
            await model.try_start_activity_timeout(9, sent_at + timedelta(days=7))
        )
        check["response_text"] = None
        check["response_received_at"] = None
        self.assertTrue(
            await model.try_start_activity_timeout(9, sent_at + timedelta(days=7))
        )
        self.assertEqual(check["timeout_notification_status"], "preparing")
        self.assertTrue(
            await model.try_commit_activity_timeout(
                9, sent_at + timedelta(days=7)
            )
        )
        self.assertEqual(check["timeout_notification_status"], "sending")
        self.assertFalse(
            await model.try_start_activity_timeout(9, sent_at + timedelta(days=8))
        )

    async def test_timeout_replies_to_initial_embed_and_is_not_resent_after_restart(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        staff_message = SimpleNamespace(
            id=501,
            reply=AsyncMock(return_value=SimpleNamespace(id=502))
        )
        channel = SimpleNamespace(
            send=AsyncMock(return_value=SimpleNamespace(id=501)),
            fetch_message=AsyncMock(return_value=staff_message),
        )
        bot, _ = _setup_bot([member], channel=channel)
        model = ActivityModel()
        check = {
            "id": 9,
            "coordinator_id": "101",
            "week_id": "2026-W48",
            "is_test": 0,
            "dm_delivery_status": "sent",
            "dm_message_id": "801",
            "dm_sent_at": CHECK_MONDAY,
            "staff_message_status": "sent",
            "staff_message_id": "501",
            "response_notification_status": "not_required",
            "timeout_notification_status": "pending",
            "response_text": None,
            "response_received_at": None,
        }
        model.checks[("101", "2026-W48", 0)] = check
        due_at = CHECK_MONDAY + timedelta(days=7)
        service = CoordinatorActivityService(bot, model, _config())

        await service.process_pending_notifications(is_test=False, now=due_at)
        restarted_service = CoordinatorActivityService(bot, model, _config())
        await restarted_service.process_pending_notifications(
            is_test=False, now=due_at + timedelta(minutes=5)
        )

        self.assertEqual(check["timeout_notification_status"], "sent")
        staff_message.reply.assert_awaited_once()
        reply = staff_message.reply.await_args
        self.assertEqual(reply.kwargs["content"], "<@&71> <@&72>")
        self.assertEqual(
            reply.kwargs["allowed_mentions"].to_dict()["roles"], [71, 72]
        )
        self.assertEqual(
            reply.kwargs["embed"].title,
            "Event Coordinator Activity Check — No Reply",
        )

    async def test_reply_before_deadline_prevents_timeout_staff_reply(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        staff_message = SimpleNamespace(id=501, reply=AsyncMock())
        channel = SimpleNamespace(
            send=AsyncMock(return_value=SimpleNamespace(id=501)),
            fetch_message=AsyncMock(return_value=staff_message),
        )
        bot, _ = _setup_bot([member], channel=channel)
        model = ActivityModel()
        sent_at = CHECK_MONDAY
        model.checks[("101", "2026-W48", 0)] = {
            "id": 9,
            "coordinator_id": "101",
            "week_id": "2026-W48",
            "is_test": 0,
            "dm_delivery_status": "sent",
            "dm_message_id": "801",
            "dm_sent_at": sent_at,
            "staff_message_status": "sent",
            "staff_message_id": "501",
            "response_notification_status": "not_required",
            "timeout_notification_status": "pending",
            "response_text": "on time",
            "response_received_at": sent_at + timedelta(days=6),
        }
        service = CoordinatorActivityService(bot, model, _config())

        await service.process_pending_notifications(
            is_test=False, now=sent_at + timedelta(days=7)
        )

        self.assertEqual(
            model.checks[("101", "2026-W48", 0)]["timeout_notification_status"],
            "pending",
        )
        staff_message.reply.assert_not_awaited()

    async def test_late_reply_is_recorded_and_timeout_notification_still_sends(self):
        member = SimpleNamespace(id=101, roles=[SimpleNamespace(id=60)])
        staff_message = SimpleNamespace(
            id=501,
            reply=AsyncMock(return_value=SimpleNamespace(id=502))
        )
        channel = SimpleNamespace(
            send=AsyncMock(return_value=SimpleNamespace(id=501)),
            fetch_message=AsyncMock(return_value=staff_message),
        )
        bot, _ = _setup_bot([member], channel=channel)
        model = ActivityModel()
        check = {
            "id": 9,
            "coordinator_id": "101",
            "week_id": "2026-W48",
            "is_test": 0,
            "dm_delivery_status": "sent",
            "dm_message_id": "801",
            "dm_sent_at": CHECK_MONDAY,
            "staff_message_status": "sent",
            "staff_message_id": "501",
            "response_notification_status": "not_required",
            "timeout_notification_status": "pending",
            "response_text": None,
            "response_received_at": None,
        }
        model.checks[("101", "2026-W48", 0)] = check
        model.dm_lookup = check
        service = CoordinatorActivityService(bot, model, _config())
        late_at = CHECK_MONDAY + timedelta(days=8)
        service._effective_now = lambda is_test: late_at
        message = SimpleNamespace(
            guild=None,
            author=SimpleNamespace(id=101, bot=False),
            reference=SimpleNamespace(message_id=801),
            content="Late explanation.",
            created_at=late_at,
        )

        self.assertTrue(await service.handle_dm_reply(message))

        self.assertEqual(check["response_received_at"], late_at)
        self.assertEqual(check["response_text"], "Late explanation.")
        self.assertEqual(check["timeout_notification_status"], "sent")
        self.assertEqual(
            check["response_notification_status"], "not_required"
        )
        self.assertEqual(model.notification_try_count["response"], 0)

    async def test_persisted_timely_response_cancels_uncommitted_timeout(self):
        database = AtomicActivityCheckDatabase()
        model = EventsModel(database)
        received_at = CHECK_MONDAY + timedelta(days=6)

        self.assertTrue(
            await model.record_activity_response(9, "On time", received_at)
        )
        self.assertFalse(
            await model.try_start_activity_timeout(
                9, CHECK_MONDAY + timedelta(days=7)
            )
        )

        self.assertEqual(
            database.row["response_notification_status"], "pending"
        )
        self.assertEqual(
            database.row["timeout_notification_status"], "cancelled"
        )

    async def test_timeout_commits_only_after_deadline_without_timely_response(self):
        database = AtomicActivityCheckDatabase()
        model = EventsModel(database)
        deadline = CHECK_MONDAY + timedelta(days=7)

        self.assertTrue(await model.try_start_activity_timeout(9, deadline))
        self.assertEqual(
            database.row["timeout_notification_status"], "preparing"
        )
        self.assertTrue(await model.try_commit_activity_timeout(9, deadline))
        self.assertEqual(
            database.row["timeout_notification_status"], "sending"
        )

    async def test_simultaneous_response_and_timeout_commit_have_one_winner(self):
        database = AtomicActivityCheckDatabase()
        timeout_model = EventsModel(database)
        response_model = EventsModel(database)
        deadline = CHECK_MONDAY + timedelta(days=7)
        received_at = CHECK_MONDAY + timedelta(days=6)

        self.assertTrue(
            await timeout_model.try_start_activity_timeout(9, deadline)
        )
        await asyncio.gather(
            response_model.record_activity_response(9, "On time", received_at),
            timeout_model.try_commit_activity_timeout(9, deadline),
        )

        row = database.row
        response_won = (
            row["response_notification_status"] == "pending"
            and row["timeout_notification_status"] == "cancelled"
        )
        timeout_won = (
            row["response_notification_status"] == "not_required"
            and row["timeout_notification_status"] == "sending"
        )
        self.assertEqual(int(response_won) + int(timeout_won), 1)

    async def test_response_cannot_revive_committed_timeout(self):
        database = AtomicActivityCheckDatabase()
        model = EventsModel(database)
        deadline = CHECK_MONDAY + timedelta(days=7)

        self.assertTrue(await model.try_start_activity_timeout(9, deadline))
        self.assertTrue(await model.try_commit_activity_timeout(9, deadline))
        self.assertTrue(
            await model.record_activity_response(
                9, "Previously sent", CHECK_MONDAY + timedelta(days=6)
            )
        )

        self.assertEqual(
            database.row["timeout_notification_status"], "sending"
        )
        self.assertEqual(
            database.row["response_notification_status"], "not_required"
        )

    async def test_response_at_deadline_is_not_treated_as_timely(self):
        database = AtomicActivityCheckDatabase()
        model = EventsModel(database)
        deadline = CHECK_MONDAY + timedelta(days=7)

        self.assertTrue(
            await model.record_activity_response(9, "At the deadline", deadline)
        )

        self.assertEqual(
            database.row["response_notification_status"], "not_required"
        )
        self.assertEqual(
            database.row["timeout_notification_status"], "pending"
        )

    async def test_restart_marks_committed_timeout_unknown_without_second_notification(self):
        database = AtomicActivityCheckDatabase()
        model = EventsModel(database)
        deadline = CHECK_MONDAY + timedelta(days=7)

        self.assertTrue(await model.try_start_activity_timeout(9, deadline))
        self.assertTrue(await model.try_commit_activity_timeout(9, deadline))
        await model.recover_interrupted_activity_notifications()
        await model.record_activity_response(
            9, "Delayed gateway event", CHECK_MONDAY + timedelta(days=6)
        )
        recovered_model = ActivityModel()
        recovered_model.checks[("101", "2026-W48", 0)] = {
            "id": 9,
            "coordinator_id": "101",
            "is_test": 0,
            "dm_delivery_status": "sent",
            "dm_sent_at": CHECK_MONDAY,
            "timeout_notification_status": database.row[
                "timeout_notification_status"
            ],
            "response_notification_status": database.row[
                "response_notification_status"
            ],
            "response_received_at": database.row["response_received_at"],
            "response_text": database.row["response_text"],
            "staff_message_status": "sent",
            "staff_message_id": "501",
        }
        service = CoordinatorActivityService(
            SimpleNamespace(), recovered_model, _config()
        )
        await service.process_pending_notifications(
            is_test=False, now=CHECK_MONDAY + timedelta(days=8)
        )

        self.assertEqual(database.row["timeout_notification_status"], "unknown")
        self.assertEqual(
            database.row["response_notification_status"], "not_required"
        )

    async def test_test_mode_uses_fixed_recipient_and_suppresses_staff_role_pings(self):
        user = SimpleNamespace(
            send=AsyncMock(return_value=SimpleNamespace(id=801, created_at=CHECK_MONDAY))
        )
        bot, channel = _setup_bot([], user=user)
        model = ActivityModel()
        config = _config(activity_check_test_mode=True)
        service = CoordinatorActivityService(bot, model, config)
        service._effective_now = lambda is_test: CHECK_MONDAY + timedelta(days=7)

        await service.run_test_startup()

        user.send.assert_awaited_once_with(ACTIVITY_CHECK_DM)
        check = model.checks[(str(TEST_RECIPIENT_ID), "TEST", 1)]
        self.assertNotEqual(
            config.activity_check_test_coordinator_id, config.owner_user_id
        )
        self.assertEqual(check["dm_delivery_status"], "sent")
        self.assertEqual(check["timeout_notification_status"], "sent")
        initial = channel.send.await_args
        self.assertTrue(initial.kwargs["embed"].title.startswith("TEST — "))
        self.assertEqual(initial.kwargs["allowed_mentions"].to_dict()["parse"], [])
        replies = channel.fetch_message.return_value.reply
        replies.assert_awaited_once()
        self.assertIsNone(replies.await_args.kwargs["content"])

    async def test_test_reset_token_is_required_for_another_test_dm(self):
        user = SimpleNamespace(
            send=AsyncMock(return_value=SimpleNamespace(id=801, created_at=CHECK_MONDAY))
        )
        bot, _ = _setup_bot([], user=user)
        model = ActivityModel()
        service = CoordinatorActivityService(
            bot,
            model,
            _config(
                activity_check_test_mode=True,
                activity_check_test_reset_token="run-1",
            ),
        )
        service._effective_now = lambda is_test: CHECK_MONDAY

        await service.run_test_startup()
        await service.run_test_startup()

        user.send.assert_awaited_once_with(ACTIVITY_CHECK_DM)
        await model.prepare_test_activity_check(TEST_RECIPIENT_ID, "run-2")
        await service.deliver_pending_dms(is_test=True)
        self.assertEqual(user.send.await_count, 2)

    async def test_test_mode_does_not_require_staff_mention_role_ids(self):
        test_config = _config(
            activity_check_test_mode=True,
            activity_check_role_one_id=0,
            activity_check_role_two_id=0,
        )
        service = CoordinatorActivityService(SimpleNamespace(), ActivityModel(), test_config)
        self.assertTrue(service._configuration_ready())

        missing_test_recipient = CoordinatorActivityService(
            SimpleNamespace(),
            ActivityModel(),
            _config(
                activity_check_test_mode=True,
                activity_check_test_coordinator_id=0,
            ),
        )
        self.assertFalse(missing_test_recipient._configuration_ready())

        production_service = CoordinatorActivityService(
            SimpleNamespace(),
            ActivityModel(),
            _config(activity_check_role_two_id=0),
        )
        self.assertFalse(production_service._configuration_ready())


if __name__ == "__main__":
    unittest.main()
