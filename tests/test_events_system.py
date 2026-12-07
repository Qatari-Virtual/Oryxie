import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiomysql
import discord

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.google_sheets_events import (
    GoogleSheetsEventsClient,
    GoogleSheetsSyncConflictError,
)
from cogs.event_claims import ClaimCancelView, EventClaimsCog
from database.events_model import EventsModel
from services.events.activity_service import CoordinatorActivityService
from services.events.config import EventsConfig
from services.events.event_service import (
    ClaimNotificationResult,
    EventsService,
)
from services.events.formatting import (
    build_claim_cancellation_parts,
    build_claim_notification_embed,
    build_claim_notification_mentions,
    replace_announcement_event,
)
from services.events.parser import (
    Event,
    build_announcement,
    is_event_past,
    parse_sheet_tabs,
)


def _make_config() -> EventsConfig:
    return EventsConfig(
        sheet_id="sheet-123",
        service_account_file="nonexistent-test-creds.json",
        announcement_channel_id=1001,
        coordinator_role_id=2001,
        leader_role_id=2002,
        staff_role_id=2003,
        executive_role_id=2004,
        manager_role_id=2005,
        column_map={
            "date": 0,
            "name": 1,
            "route": 2,
            "aircraft": 3,
            "lead": 4,
            "time": 5,
            "description": 6,
        },
        embed_colour=0x6A0C2C,
        activity_check_channel_id=1002,
        activity_check_guild_id=3001,
    )


class _InMemoryClaimDB:
    """Minimal in-memory fake DatabaseManager for claim/cancel slot tests."""

    def __init__(self):
        self.claims: list[dict] = []
        self.sync_rows: dict[tuple[str, str], dict] = {}
        self.next_id = 1

    async def execute_transaction_or_raise(self, statements):
        row_counts = []
        for idx, stmt in enumerate(statements):
            query, args = stmt[:2]
            skip_if_prev_zero = len(stmt) > 2 and stmt[2]
            if skip_if_prev_zero and (idx == 0 or row_counts[idx - 1] == 0):
                row_counts.append(0)
                continue

            if "INSERT INTO events_weekly_claims" in query:
                (
                    claimed_by,
                    selected_time,
                    claimed_at,
                    reminder_at,
                    reminder_status,
                    is_coord,
                    _cb2,
                    week_id,
                    event_id,
                    _is_coord2,
                    _cb3,
                ) = args
                active_for_event = [
                    c
                    for c in self.claims
                    if c["week_id"] == week_id
                    and c["event_id"] == event_id
                    and c["active_claim"] == 1
                ]
                if active_for_event:
                    raise aiomysql.IntegrityError(1062, "Duplicate active_claim")

                active_for_coord = [
                    c
                    for c in self.claims
                    if c["week_id"] == week_id
                    and c["claimed_by"] == claimed_by
                    and c["claim_status"] == "claimed"
                    and c["active_claim"] == 1
                ]
                if is_coord and len(active_for_coord) >= 2:
                    row_counts.append(0)
                    continue

                slot = None
                if is_coord:
                    has_slot_1 = any(
                        c["coordinator_claim_slot"] == 1 for c in active_for_coord
                    )
                    slot = 2 if has_slot_1 else 1

                self.claims.append(
                    {
                        "id": self.next_id,
                        "week_id": week_id,
                        "event_id": event_id,
                        "claimed_by": claimed_by,
                        "selected_time": selected_time,
                        "claimed_at": claimed_at,
                        "reminder_at": reminder_at,
                        "reminder_status": reminder_status,
                        "claim_status": "claimed",
                        "active_claim": 1,
                        "coordinator_claim_slot": slot,
                    }
                )
                self.next_id += 1
                row_counts.append(1)

            elif "UPDATE events_weekly_claims c" in query and "SET c.claim_status = 'cancelled'" in query:
                assert "c.coordinator_claim_slot = NULL" in query
                actor_id, cancelled_at, claim_id = args[:3]
                owner_filter = args[3] if len(args) > 3 else None
                changed = 0
                for c in self.claims:
                    if (
                        c["id"] == claim_id
                        and c["claim_status"] == "claimed"
                        and c["active_claim"] == 1
                        and (owner_filter is None or c["claimed_by"] == owner_filter)
                    ):
                        c["claim_status"] = "cancelled"
                        c["active_claim"] = None
                        c["coordinator_claim_slot"] = None
                        c["cancelled_by"] = actor_id
                        c["cancelled_at"] = cancelled_at
                        changed = 1
                row_counts.append(changed)

            elif "INSERT INTO events_weekly_claim_sync" in query:
                week_id, event_id = args[0], args[1]
                self.sync_rows[(week_id, event_id)] = {
                    "week_id": week_id,
                    "event_id": event_id,
                    "status": "pending",
                    "last_error": None,
                }
                row_counts.append(1)
            else:
                row_counts.append(0)
        return row_counts


class EventsClaimLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_claim_limit_and_slot_release_on_unclaim_and_reclaim(self):
        db = _InMemoryClaimDB()
        model = EventsModel(db)
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

        self.assertTrue(
            await model.claim_event("2026-W49", "ev1", 111, "1800Z", now, None, is_coordinator=True)
        )
        self.assertTrue(
            await model.claim_event("2026-W49", "ev2", 111, "1900Z", now, None, is_coordinator=True)
        )
        # Third simultaneous/extra active claim blocked at 2
        self.assertFalse(
            await model.claim_event("2026-W49", "ev3", 111, "2000Z", now, None, is_coordinator=True)
        )
        # Duplicate active claim on same event blocked (1062)
        self.assertFalse(
            await model.claim_event("2026-W49", "ev1", 222, "1800Z", now, None, is_coordinator=True)
        )

        # Unclaim ev1 -> slot 1 released, historical row preserved
        self.assertTrue(
            await model.cancel_claim(1, 111, now, allow_any_claim=False)
        )
        self.assertEqual(db.claims[0]["claim_status"], "cancelled")
        self.assertIsNone(db.claims[0]["active_claim"])
        self.assertIsNone(db.claims[0]["coordinator_claim_slot"])

        # Coordinator can now claim ev3 (takes released slot 1)
        self.assertTrue(
            await model.claim_event("2026-W49", "ev3", 111, "2000Z", now, None, is_coordinator=True)
        )
        self.assertEqual(db.claims[-1]["coordinator_claim_slot"], 1)

        # Unclaim ev3 and reclaim ev1
        self.assertTrue(
            await model.cancel_claim(3, 111, now, allow_any_claim=False)
        )
        self.assertTrue(
            await model.claim_event("2026-W49", "ev1", 111, "1800Z", now, None, is_coordinator=True)
        )
        self.assertEqual(len([c for c in db.claims if c["claim_status"] == "cancelled"]), 2)
        self.assertEqual(len([c for c in db.claims if c["active_claim"] == 1]), 2)


class EventsParserAndFormattingTests(unittest.TestCase):
    def test_same_day_past_event_check(self):
        now = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
        self.assertTrue(is_event_past(date(2026, 11, 30), "2300Z", now))
        self.assertTrue(is_event_past(date(2026, 12, 1), "14:00Z", now))
        self.assertTrue(is_event_past(date(2026, 12, 1), "15:00Z", now))
        self.assertFalse(is_event_past(date(2026, 12, 1), "18:00Z", now))
        self.assertFalse(is_event_past(date(2026, 12, 1), "", now))
        self.assertFalse(is_event_past(date(2026, 12, 2), "01:00Z", now))

    def test_cross_month_week_parsing(self):
        week_start = date(2026, 11, 30)
        tabs = {
            "November 2026": [
                ["Date", "Event Name", "Route", "Aircraft", "Leader", "Event Time"],
                ["30", "Nov Event", "OTHH-OMDB", "A350", "", "1800Z"],
            ],
            "December 2026": [
                ["Date", "Event Name", "Route", "Aircraft", "Leader", "Event Time"],
                ["1", "Dec Event", "OTHH-EGLL", "B77W", "", "1900Z"],
            ],
        }
        events = parse_sheet_tabs(tabs, week_start)
        self.assertEqual([e.name for e in events], ["Nov Event", "Dec Event"])

    def test_claim_mentions_and_cancellation_parts(self):
        cfg = _make_config()
        claim = {
            "id": 42,
            "event_name": "Doha Express",
            "event_date": date(2026, 12, 5),
            "claimed_by": "999",
            "cancelled_by": "888",
            "selected_time": "1800Z",
            "route": "OTHH-OMDB",
            "aircraft": "A350",
            "reminder_at": datetime(2026, 12, 5, 17, 0, tzinfo=timezone.utc),
        }
        content, allowed = build_claim_notification_mentions(cfg, claim)
        self.assertEqual(
            content,
            f"<@&{cfg.cmo_role_id}> <@&{cfg.marketing_manager_role_id}> Lead: <@999>",
        )
        self.assertNotIn(str(cfg.coordinator_role_id), content)
        self.assertEqual([r.id for r in allowed.roles], [cfg.cmo_role_id, cfg.marketing_manager_role_id])
        self.assertEqual([u.id for u in allowed.users], [999])

        embed = build_claim_notification_embed(cfg, claim)
        self.assertEqual(embed.footer.text, "Claim ID: 42")
        self.assertTrue(any(f.name == "Lead" and f.value == "<@999>" for f in embed.fields))

        cancel_content, cancel_allowed = build_claim_cancellation_parts(cfg, claim)
        self.assertIn(f"<@&{cfg.coordinator_role_id}>", cancel_content)
        self.assertIn("Can still be changed in the Google Sheet.", cancel_content)
        self.assertIn("<t:", cancel_content)
        self.assertEqual([r.id for r in cancel_allowed.roles], [cfg.coordinator_role_id])

    def test_config_validation_reports_missing_names_only(self):
        cfg = EventsConfig(
            sheet_id="",
            service_account_file="",
            announcement_channel_id=0,
            coordinator_role_id=0,
            leader_role_id=0,
            staff_role_id=0,
            executive_role_id=0,
            manager_role_id=0,
            column_map={},
            embed_colour=0x6A0C2C,
            activity_check_channel_id=0,
        )
        with self.assertRaises(ValueError) as ctx:
            cfg.validate()
        msg = str(ctx.exception)
        self.assertIn("EVENTS_GOOGLE_SHEET_ID", msg)
        self.assertIn("EVENT_ANNOUNCEMENT_CHANNEL_ID", msg)


class EventsSyncAndAnnouncementTests(unittest.IsolatedAsyncioTestCase):
    async def test_claim_and_cancel_sync_updates_sheets_and_discord_mention(self):
        cfg = _make_config()
        week_start = date(2026, 11, 30)
        event = Event(
            event_id="ev1",
            row_reference="December 2026!2",
            name="Doha Express",
            event_date=date(2026, 12, 1),
            route="OTHH-OMDB",
            aircraft="A350",
            event_time="18:00Z",
            lead="",
        )
        initial_content = (
            build_announcement([event], week_start, cfg.coordinator_role_id, cfg.leader_role_id)
            + "\n\nWeekly discussion: <#5555>"
        )

        msg = MagicMock()
        msg.content = initial_content
        msg.id = 777
        msg.thread = MagicMock(spec=discord.Thread)
        msg.thread.id = 5555

        async def edit_side_effect(*, content=None, allowed_mentions=None, embed=None):
            if content is not None:
                msg.content = content
            return msg

        msg.edit = AsyncMock(side_effect=edit_side_effect)

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = cfg.announcement_channel_id
        channel.fetch_message = AsyncMock(return_value=msg)

        bot = MagicMock()
        bot.get_channel.return_value = channel

        model = MagicMock()
        model.is_claim_sync_pending = AsyncMock(return_value=True)
        model.get_week = AsyncMock(
            return_value={
                "week_id": "2026-W49",
                "week_start": week_start,
                "status": "published",
                "channel_id": str(cfg.announcement_channel_id),
                "message_id": "777",
                "thread_id": "5555",
            }
        )
        model.get_week_events = AsyncMock(
            return_value=[
                {
                    "week_id": "2026-W49",
                    "event_id": "ev1",
                    "row_reference": "December 2026!2",
                    "event_name": "Doha Express",
                    "event_date": date(2026, 12, 1),
                    "route": "OTHH-OMDB",
                    "aircraft": "A350",
                    "event_time": "18:00Z",
                    "event_lead": None,
                    "is_active": 1,
                }
            ]
        )
        model.get_latest_claim = AsyncMock(
            return_value={
                "id": 10,
                "claim_status": "claimed",
                "active_claim": 1,
                "claimed_by": "999",
                "selected_time": "1800Z",
            }
        )
        model.complete_claim_sync = AsyncMock(return_value=True)

        service = EventsService(bot, model, cfg)
        service.sheets = MagicMock()
        service.sheets.update_event_cells = AsyncMock(return_value=True)

        ok = await service.sync_announcement_event_lead(
            "2026-W49", "ev1", claimant_name="Hamza | EC", claimant_id=999
        )
        self.assertTrue(ok)
        service.sheets.update_event_cells.assert_awaited_once()
        sheet_call = service.sheets.update_event_cells.await_args.kwargs
        self.assertEqual(sheet_call["lead"], "Hamza")
        self.assertIn("Lead: <@999>", msg.content)
        self.assertIn("Weekly discussion: <#5555>", msg.content)
        edit_mentions = msg.edit.await_args.kwargs["allowed_mentions"]
        self.assertEqual([u.id for u in edit_mentions.users], [999])

        # Now simulate cancellation with stale baseline (event_lead still None)
        model.get_latest_claim = AsyncMock(
            return_value={
                "id": 10,
                "claim_status": "cancelled",
                "active_claim": None,
                "claimed_by": "999",
                "selected_time": "1800Z",
            }
        )
        user_obj = SimpleNamespace(display_name="Hamza", name="hamza", global_name="Hamza")
        bot.guilds = []
        bot.get_guild.return_value = None
        bot.get_user.return_value = user_obj
        service.sheets.update_event_cells.reset_mock()

        ok_cancel = await service.sync_announcement_event_lead("2026-W49", "ev1")
        self.assertTrue(ok_cancel)
        cancel_kwargs = service.sheets.update_event_cells.await_args.kwargs
        self.assertEqual(cancel_kwargs["lead"], "")
        self.assertIn("Hamza", cancel_kwargs["expected_lead"])
        self.assertNotIn("<@999>", msg.content)
        self.assertIn("Weekly discussion: <#5555>", msg.content)

    async def test_cancel_view_surfaces_false_notification_delivery(self):
        cfg = _make_config()
        cog = MagicMock()
        cog.config = cfg
        cog.service = MagicMock()
        cog.service.cancel_claim = AsyncMock(return_value=True)
        cog.service.sync_announcement_event_lead = AsyncMock(return_value=True)
        cog.service.send_claim_cancellation_notification = AsyncMock(return_value=False)
        cog.model = MagicMock()
        cog.model.get_claim_by_id = AsyncMock(
            return_value={"id": 5, "week_id": "2026-W49", "event_id": "ev1"}
        )

        claims = [
            {
                "id": 5,
                "week_id": "2026-W49",
                "event_id": "ev1",
                "event_name": "Doha Express",
                "event_date": date(2026, 12, 1),
                "claimed_by": "999",
            }
        ]
        view = ClaimCancelView(cog, claims)
        interaction = MagicMock()
        interaction.user = MagicMock(id=999, roles=[])
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()

        await view.cancel_claim(interaction, 5)
        sent_msg = interaction.followup.send.await_args.args[0]
        self.assertIn("queued for automatic retry", sent_msg)
        self.assertTrue(view.is_finished())

    async def test_force_send_republish_preserves_thread_link(self):
        cfg = _make_config()
        week_start = date(2026, 11, 30)
        event = Event(
            event_id="ev1",
            row_reference="December 2026!2",
            name="Doha Express",
            event_date=date(2026, 12, 1),
            event_time="18:00Z",
        )
        old_msg = MagicMock()
        old_msg.content = "**EVENTS ...**\n\nWeekly discussion: <#5555>"
        edited_msg = MagicMock()
        edited_msg.content = build_announcement([event], week_start, cfg.coordinator_role_id, cfg.leader_role_id)

        async def edit_side_effect(*, content=None, allowed_mentions=None):
            if content is not None and "Weekly discussion:" in content:
                edited_msg.content = content
                return edited_msg
            return edited_msg

        old_msg.edit = AsyncMock(side_effect=edit_side_effect)
        edited_msg.edit = AsyncMock(side_effect=edit_side_effect)

        thread = MagicMock(spec=discord.Thread)
        thread.id = 5555

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = cfg.announcement_channel_id
        channel.fetch_message = AsyncMock(return_value=old_msg)

        bot = MagicMock()
        bot.get_channel.side_effect = lambda cid: channel if cid == cfg.announcement_channel_id else thread

        model = MagicMock()
        model.get_week = AsyncMock(
            return_value={
                "week_id": "2026-W49",
                "week_start": week_start,
                "status": "published",
                "channel_id": str(cfg.announcement_channel_id),
                "message_id": "777",
                "thread_id": "5555",
            }
        )
        model.add_force_send_audit = AsyncMock()
        model.save_week_events = AsyncMock()
        model.active_week_claims = AsyncMock(return_value=[])
        model.update_published_snapshot = AsyncMock()

        service = EventsService(bot, model, cfg)
        service.fetch_week_events = AsyncMock(
            return_value=([event], datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc))
        )

        res = await service.force_send(week_start, 888, republish=True)
        self.assertEqual(res, "republished")
        self.assertIn("Weekly discussion: <#5555>", edited_msg.content)

    async def test_force_send_republish_preserves_claim_mentions_over_sheet_plain_name(self):
        cfg = _make_config()
        week_start = date(2026, 11, 30)
        event = Event(
            event_id="ev1",
            row_reference="December 2026!2",
            name="Doha Express",
            event_date=date(2026, 12, 1),
            event_time="18:00Z",
            lead="Hamza",
        )
        old_msg = MagicMock()
        old_msg.content = "**EVENTS ...**\n\nWeekly discussion: <#5555>"
        edited_msg = MagicMock()
        edited_msg.content = ""

        async def edit_side_effect(*, content=None, allowed_mentions=None):
            if content is not None:
                edited_msg.content = content
            return edited_msg

        old_msg.edit = AsyncMock(side_effect=edit_side_effect)
        edited_msg.edit = AsyncMock(side_effect=edit_side_effect)

        thread = MagicMock(spec=discord.Thread)
        thread.id = 5555
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = cfg.announcement_channel_id
        channel.fetch_message = AsyncMock(return_value=old_msg)

        bot = MagicMock()
        bot.get_channel.side_effect = lambda cid: channel if cid == cfg.announcement_channel_id else thread

        model = MagicMock()
        model.get_week = AsyncMock(
            return_value={
                "week_id": "2026-W49",
                "week_start": week_start,
                "status": "published",
                "channel_id": str(cfg.announcement_channel_id),
                "message_id": "777",
                "thread_id": "5555",
            }
        )
        model.add_force_send_audit = AsyncMock()
        model.save_week_events = AsyncMock()
        model.active_week_claims = AsyncMock(
            return_value=[
                {
                    "id": 10,
                    "week_id": "2026-W49",
                    "event_id": "ev1",
                    "claimed_by": "999",
                    "selected_time": "1800Z",
                }
            ]
        )
        model.update_claim_schedule = AsyncMock()
        model.is_claim_sync_pending = AsyncMock(return_value=False)
        model.update_published_snapshot = AsyncMock()

        service = EventsService(bot, model, cfg)
        service.fetch_week_events = AsyncMock(
            return_value=([event], datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc))
        )

        res = await service.force_send(week_start, 888, republish=True)
        self.assertEqual(res, "republished")
        self.assertIn("Lead: <@999>", edited_msg.content)
        self.assertNotIn("Lead: Hamza", edited_msg.content)
        self.assertIn("Weekly discussion: <#5555>", edited_msg.content)
        edit_mentions = old_msg.edit.await_args.kwargs["allowed_mentions"]
        self.assertEqual([u.id for u in edit_mentions.users], [999])

    async def test_sheets_client_rejects_unexpected_manual_edit(self):
        client = GoogleSheetsEventsClient("sheet-1", "creds.json")
        client._get_credentials = MagicMock(return_value=SimpleNamespace(valid=True, token="tok"))
        client._get_session = MagicMock()
        client._get_tab_values = AsyncMock(
            return_value=[
                ["Date", "Event Name", "Leader", "Event Time"],
                ["1", "Doha Express", "ManualEditor", "18:00Z"],
            ]
        )
        with patch("pathlib.Path.is_file", return_value=True):
            with self.assertRaises(GoogleSheetsSyncConflictError):
                await client.update_event_cells(
                    "December 2026!2",
                    lead="",
                    event_time="18:00Z",
                    expected_lead=["", "Hamza"],
                    expected_event_time="18:00Z",
                    column_map={"date": 0, "name": 1, "lead": 2, "time": 3},
                    event_name="Doha Express",
                    event_date=date(2026, 12, 1),
                )


class ActivityRaceAndRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_reply_deleted_if_timely_reply_wins_during_send(self):
        cfg = _make_config()
        bot = MagicMock()
        staff_msg = MagicMock()
        reply_msg = MagicMock()
        reply_msg.id = 9001
        reply_msg.delete = AsyncMock()
        staff_msg.reply = AsyncMock(return_value=reply_msg)

        staff_channel = MagicMock(spec=discord.TextChannel)
        staff_channel.fetch_message = AsyncMock(return_value=staff_msg)

        async def empty_history(**kwargs):
            if False:
                yield None

        staff_channel.history = empty_history
        bot.get_channel.return_value = staff_channel

        model = MagicMock()
        model.try_commit_activity_timeout = AsyncMock(return_value=True)
        model.is_activity_timeout_active = AsyncMock(return_value=True)
        # Simulate timely reply cancelling 'sending' while staff_msg.reply() was in flight
        model.mark_activity_notification_sent = AsyncMock(return_value=False)

        svc = CoordinatorActivityService(bot, model, cfg)
        check = {
            "id": 12,
            "coordinator_id": "999",
            "staff_message_id": "700",
            "dm_sent_at": datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc),
        }
        await svc._send_timeout_embed(
            check, datetime(2026, 11, 27, 0, 1, tzinfo=timezone.utc)
        )
        reply_msg.delete.assert_awaited_once()
        reply_kwargs = staff_msg.reply.await_args.kwargs
        self.assertEqual(reply_kwargs["embed"].color, discord.Color.red())
        self.assertEqual(reply_kwargs["content"], f"<@&{cfg.cmo_role_id}>")
        self.assertEqual(
            [r.id for r in reply_kwargs["allowed_mentions"].roles],
            [cfg.cmo_role_id],
        )
        self.assertNotIn(str(cfg.marketing_manager_role_id), reply_kwargs["content"])
        self.assertEqual(len(reply_kwargs["view"].children), 2)

    async def test_timeout_snooze_and_send_warning_button_actions(self):
        cfg = _make_config()
        coord_user = MagicMock()
        coord_user.send = AsyncMock()
        bot = MagicMock()
        bot.get_user.return_value = coord_user
        model = MagicMock()
        svc = CoordinatorActivityService(bot, model, cfg)

        msg = MagicMock()
        msg.embeds = [discord.Embed(title="No Reply", color=discord.Color.red())]
        msg.edit = AsyncMock()

        cmo_member = MagicMock(
            id=555,
            display_name="Hamza | CMO",
            roles=[SimpleNamespace(id=cfg.cmo_role_id)],
        )
        cmo_role = MagicMock(members=[cmo_member])
        guild = MagicMock()
        guild.get_role.return_value = cmo_role
        bot.get_guild.return_value = guild
        interaction = MagicMock()
        interaction.user = cmo_member
        interaction.message = msg
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()

        await svc.handle_timeout_action(interaction, "warn", 12, 999)
        coord_user.send.assert_awaited_once()
        sent_dm_text = coord_user.send.await_args.args[0]
        self.assertIn("Hamza\nChief Marketing Officer", sent_dm_text)
        msg.edit.assert_awaited_once()
        edited_view = msg.edit.await_args.kwargs["view"]
        self.assertTrue(all(child.item.disabled for child in edited_view.children))

    async def test_activity_log_embed_colors_for_failed_sent_waiting_and_reply(self):
        cfg = _make_config()
        staff_channel = MagicMock(spec=discord.TextChannel)
        sent_embeds = []

        async def capture_send(*, embed=None, allowed_mentions=None, content=None):
            sent_embeds.append(embed)
            m = MagicMock(id=500 + len(sent_embeds))
            m.reply = capture_send
            return m

        staff_channel.send = AsyncMock(side_effect=capture_send)

        async def empty_history(**kwargs):
            if False:
                yield None

        staff_channel.history = empty_history
        staff_channel.fetch_message = AsyncMock(
            side_effect=lambda mid: MagicMock(id=mid, reply=capture_send)
        )

        bot = MagicMock()
        bot.user = MagicMock(id=1)
        bot.get_channel.return_value = staff_channel

        user_fail = MagicMock()
        user_fail.send = AsyncMock(side_effect=RuntimeError("Cannot DM user"))
        user_ok = MagicMock()
        dm_msg = MagicMock(
            id=400, created_at=datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc)
        )
        user_ok.send = AsyncMock(return_value=dm_msg)
        bot.get_user.side_effect = lambda uid: user_fail if uid == 111 else user_ok

        model = MagicMock()
        model.pending_activity_dms = AsyncMock(
            return_value=[
                {"id": 1, "coordinator_id": "111"},
                {"id": 2, "coordinator_id": "222"},
            ]
        )
        model.try_start_activity_dm = AsyncMock(return_value=True)
        model.mark_activity_dm_failed = AsyncMock()
        model.mark_activity_dm_sent = AsyncMock()
        model.try_start_activity_notification = AsyncMock(return_value=True)
        model.mark_activity_notification_sent = AsyncMock(return_value=True)

        svc = CoordinatorActivityService(bot, model, cfg)
        await svc.deliver_pending_dms()

        # 1st embed: DM failed -> red; 2nd embed: DM sent -> green
        self.assertEqual(sent_embeds[0].color, discord.Color.red())
        self.assertEqual(sent_embeds[1].color, discord.Color.green())

        # 3rd embed: Waiting for reply -> yellow (gold)
        check = {
            "id": 2,
            "coordinator_id": "222",
            "dm_sent_at": datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc),
            "staff_message_id": "503",
            "response_text": "Was travelling",
            "response_received_at": datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc),
        }
        await svc._send_initial_staff_embed(check)
        self.assertEqual(sent_embeds[2].color, discord.Color.gold())

        # 4th embed: Reply received -> blue
        await svc._send_response_embed(check)
        self.assertEqual(sent_embeds[3].color, discord.Color.blue())


class SaturdaySchedulingAndReminderTests(unittest.IsolatedAsyncioTestCase):
    async def test_saturday_1100_blank_check_and_1600_reminder_are_distinct(self):
        cfg = _make_config()
        announcement_channel = MagicMock(spec=discord.TextChannel)
        announcement_channel.id = cfg.announcement_channel_id
        announcement_channel.send = AsyncMock(return_value=MagicMock(id=777))

        staff_channel = MagicMock(spec=discord.TextChannel)
        staff_channel.id = cfg.activity_check_channel_id
        staff_channel.send = AsyncMock(return_value=MagicMock(id=888))

        async def empty_history(**kwargs):
            if False:
                yield None

        staff_channel.history = empty_history
        bot = MagicMock()
        bot.user = MagicMock(id=1)
        bot.get_channel.side_effect = lambda cid: (
            staff_channel
            if cid == cfg.activity_check_channel_id
            else announcement_channel
        )

        model = MagicMock()
        model.try_begin_blank_schedule_reminder = AsyncMock(return_value="lease-1")
        model.mark_blank_schedule_reminder_not_needed = AsyncMock(return_value=True)

        svc = EventsService(bot, model, cfg)
        svc.fetch_week_events = AsyncMock(
            return_value=(
                [
                    Event(
                        event_id="ev1",
                        row_reference="December 2026!2",
                        name="Doha Express",
                        event_date=date(2026, 12, 8),
                    )
                ],
                datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc),
            )
        )

        # Saturday 11:00 UTC with events present -> no blank warning sent
        sat_1100 = datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)
        self.assertFalse(await svc.send_blank_schedule_reminder_if_due(sat_1100))
        model.mark_blank_schedule_reminder_not_needed.assert_awaited_once()
        staff_channel.send.assert_not_awaited()
        announcement_channel.send.assert_not_awaited()

        # Saturday 11:00 UTC -> 16:00 reminder must NOT fire yet
        self.assertFalse(await svc.send_saturday_publication_reminder_if_due(sat_1100))

        # Saturday 16:00 UTC -> 24-hour reminder fires in staff/activity channel, not main announcement channel
        sat_1600 = datetime(2026, 12, 5, 16, 0, tzinfo=timezone.utc)
        self.assertTrue(await svc.send_saturday_publication_reminder_if_due(sat_1600))
        staff_channel.send.assert_awaited_once()
        announcement_channel.send.assert_not_awaited()
        self.assertFalse(await svc.send_saturday_publication_reminder_if_due(sat_1600))

    async def test_monday_activity_check_waits_until_1100_utc(self):
        cfg = _make_config()
        bot = MagicMock()
        model = MagicMock()
        model.activity_check_week_data = AsyncMock()
        svc = CoordinatorActivityService(bot, model, cfg)

        # Monday 09:00 UTC -> too early, must not run yet
        await svc.run_due_weekly_check(
            datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
        )
        model.activity_check_week_data.assert_not_awaited()

        # Monday 11:00 UTC -> runs for previous ISO week (2026-W49)
        model.activity_check_week_data = AsyncMock(return_value={"publication": None})
        await svc.run_due_weekly_check(
            datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc)
        )
        model.activity_check_week_data.assert_awaited_once_with("2026-W49")


class ThreadVerificationAndCancellationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_reused_thread_after_replaced_announcement_is_verified_and_notified(self):
        cfg = _make_config()
        thread = MagicMock(spec=discord.Thread)
        thread.id = 1576670722359824607
        thread.parent_id = cfg.announcement_channel_id
        thread.send = AsyncMock(return_value=MagicMock(id=9991))

        async def empty_history(**kwargs):
            if False:
                yield None

        thread.history = empty_history

        announcement = MagicMock()
        announcement.id = 1577311441080422411
        announcement.author = MagicMock(id=1)
        announcement.thread = None
        announcement.content = (
            "**EVENTS December 1st - December 7th**\n\n"
            "Weekly discussion: <#1576670722359824607>"
        )

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = cfg.announcement_channel_id
        channel.fetch_message = AsyncMock(return_value=announcement)

        bot = MagicMock()
        bot.user = MagicMock(id=1)
        bot.get_channel.return_value = channel
        bot.fetch_channel = AsyncMock(return_value=thread)

        model = MagicMock()
        model.get_week = AsyncMock(
            return_value={
                "week_id": "2026-W49",
                "status": "published",
                "channel_id": str(cfg.announcement_channel_id),
                "message_id": "1577311441080422411",
                "thread_id": "1576670722359824607",
            }
        )
        model.try_start_claim_cancellation = AsyncMock(return_value=True)
        model.mark_claim_cancellation_sent = AsyncMock()

        svc = EventsService(bot, model, cfg)
        claim = {
            "id": 15,
            "week_id": "2026-W49",
            "event_id": "ev1",
            "event_name": "Doha Express",
            "event_date": date(2026, 12, 5),
            "claimed_by": "999",
            "cancelled_by": "999",
            "selected_time": "1800Z",
            "thread_id": "1576670722359824607",
        }
        delivered = await svc.send_claim_cancellation_notification(claim)
        self.assertTrue(delivered)
        thread.send.assert_awaited_once()
        model.mark_claim_cancellation_sent.assert_awaited_once_with(15, 9991)

    async def test_unrelated_unreferenced_thread_is_rejected_and_deleted_thread_cleared(self):
        cfg = _make_config()
        thread = MagicMock(spec=discord.Thread)
        thread.id = 1576670722359824607
        thread.parent_id = cfg.announcement_channel_id

        announcement = MagicMock()
        announcement.id = 1577311441080422411
        announcement.thread = None
        announcement.content = "**EVENTS** (no thread link)"

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = cfg.announcement_channel_id
        channel.fetch_message = AsyncMock(return_value=announcement)

        bot = MagicMock()
        bot.get_channel.return_value = channel
        bot.fetch_channel = AsyncMock(return_value=thread)

        model = MagicMock()
        model.get_week = AsyncMock(
            return_value={
                "week_id": "2026-W49",
                "status": "published",
                "channel_id": str(cfg.announcement_channel_id),
                "message_id": "1577311441080422411",
                "thread_id": "1576670722359824607",
            }
        )
        model.record_claim_cancellation_thread_issue = AsyncMock(return_value=True)
        model.clear_missing_thread = AsyncMock(return_value=True)

        svc = EventsService(bot, model, cfg)
        claim = {
            "id": 15,
            "week_id": "2026-W49",
            "event_id": "ev1",
            "thread_id": "1576670722359824607",
        }
        self.assertFalse(await svc.send_claim_cancellation_notification(claim))
        model.record_claim_cancellation_thread_issue.assert_awaited_once()

        # Confirmed deleted thread (discord.NotFound) clears stale thread_id
        bot.fetch_channel = AsyncMock(
            side_effect=discord.NotFound(MagicMock(status=404), "Unknown Channel")
        )
        self.assertFalse(await svc.send_claim_cancellation_notification(claim))
        model.clear_missing_thread.assert_awaited_once_with(
            "2026-W49", 1576670722359824607
        )

        # Transient HTTPException and Forbidden must NOT clear thread_id
        model.clear_missing_thread.reset_mock()
        bot.fetch_channel = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=503), "Unavailable")
        )
        self.assertFalse(await svc.send_claim_cancellation_notification(claim))
        bot.fetch_channel = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403), "Forbidden")
        )
        self.assertFalse(await svc.send_claim_cancellation_notification(claim))
        model.clear_missing_thread.assert_not_awaited()

    async def test_cancellation_backoff_dedup_and_older_pending_delivery(self):
        cfg = _make_config()
        thread = MagicMock(spec=discord.Thread)
        thread.id = 1576670722359824607
        thread.parent_id = cfg.announcement_channel_id
        thread.send = AsyncMock(return_value=MagicMock(id=9992))

        existing_msg = MagicMock()
        existing_msg.id = 8881
        existing_msg.author = MagicMock(id=1)

        announcement = MagicMock()
        announcement.id = 1577311441080422411
        announcement.author = MagicMock(id=1)
        announcement.thread = thread

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = cfg.announcement_channel_id
        channel.fetch_message = AsyncMock(return_value=announcement)

        bot = MagicMock()
        bot.user = MagicMock(id=1)
        bot.get_channel.return_value = channel
        bot.fetch_channel = AsyncMock(return_value=thread)

        older_claim = {
            "id": 15,
            "week_id": "2026-W47",
            "event_id": "ev1",
            "event_name": "Older Event",
            "event_date": date(2026, 11, 20),
            "claimed_by": "999",
            "cancelled_by": "999",
            "selected_time": "1800Z",
            "thread_id": "1576670722359824607",
        }

        model = MagicMock()
        model.sending_claim_notification_ids = AsyncMock(return_value=[])
        model.sent_claim_notification_ids = AsyncMock(return_value=[])
        model.pending_claim_notifications = AsyncMock(return_value=[])
        model.pending_claim_cancellations = AsyncMock(return_value=[older_claim])
        model.sync_announcement_event_lead = AsyncMock(return_value=True)
        model.is_claim_sync_pending = AsyncMock(return_value=False)
        model.get_week = AsyncMock(
            return_value={
                "week_id": "2026-W47",
                "status": "published",
                "channel_id": str(cfg.announcement_channel_id),
                "message_id": "1577311441080422411",
                "thread_id": "1576670722359824607",
            }
        )
        model.try_start_claim_cancellation = AsyncMock(return_value=True)
        model.mark_claim_cancellation_sent = AsyncMock()
        model.record_claim_cancellation_thread_issue = AsyncMock(return_value=True)

        svc = EventsService(bot, model, cfg)
        svc._last_sent_claim_notification_audit = datetime(
            2026, 12, 2, 12, 0, tzinfo=timezone.utc
        )

        # First run fails thread fetch (transient) -> backoff recorded
        bot.fetch_channel = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=503), "Unavailable")
        )
        t0 = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        with patch("services.events.event_service.utc_now", return_value=t0):
            await svc.deliver_pending_claim_notifications()
        self.assertIn(15, svc._cancellation_backoff)
        self.assertEqual(svc._cancellation_backoff[15][0], 1)

        # Immediate second run within 60s -> skipped by backoff
        bot.fetch_channel = AsyncMock(return_value=thread)
        with patch(
            "services.events.event_service.utc_now",
            return_value=t0 + timedelta(seconds=30),
        ):
            await svc.deliver_pending_claim_notifications()
        model.try_start_claim_cancellation.assert_not_awaited()

        # After 60s, existing message in history deduplicates and marks sent without thread.send
        content, _ = build_claim_cancellation_parts(cfg, older_claim)
        existing_msg.content = content

        async def matching_history(**kwargs):
            yield existing_msg

        thread.history = matching_history
        with patch(
            "services.events.event_service.utc_now",
            return_value=t0 + timedelta(seconds=61),
        ):
            await svc.deliver_pending_claim_notifications()
        thread.send.assert_not_awaited()
        model.mark_claim_cancellation_sent.assert_awaited_once_with(15, 8881)
        self.assertNotIn(15, svc._cancellation_backoff)


if __name__ == "__main__":
    unittest.main()
