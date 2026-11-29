import asyncio
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from services.events.config import EventsConfig
from services.events.event_service import EventsService
from services.events.parser import Event, build_announcement


def _config():
    return EventsConfig(
        sheet_id="",
        service_account_file="",
        announcement_channel_id=321,
        coordinator_role_id=40,
        leader_role_id=50,
        staff_role_id=60,
        executive_role_id=70,
        manager_role_id=80,
        owner_user_id=10,
        marketing_manager_user_id=20,
        column_map={},
        embed_colour=0x6A0C2C,
    )


def _events():
    return [
        {
            "week_id": "2026-W48",
            "event_id": "event-1",
            "row_reference": "November 2026!3",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 28),
            "route": "OTHH-EGLL",
            "aircraft": "British A380-800",
            "event_time": "1800Z",
            "event_lead": "",
        },
        {
            "week_id": "2026-W48",
            "event_id": "event-2",
            "row_reference": "November 2026!4",
            "event_name": "Doha to Paris",
            "event_date": date(2026, 11, 28),
            "route": "OTHH-LFPG",
            "aircraft": "Qatar A350",
            "event_time": "1900Z",
            "event_lead": "Existing lead",
        },
        {
            "week_id": "2026-W48",
            "event_id": "event-3",
            "row_reference": "November 2026!5",
            "event_name": "Doha to Rome",
            "event_date": date(2026, 11, 29),
            "route": "OTHH-LIRF",
            "aircraft": "Qatar A320",
            "event_time": "2000Z",
            "event_lead": "",
        },
    ]


def _announcement(rows=None):
    rows = rows or _events()
    events = [
        Event(
            event_id=row["event_id"],
            row_reference=row["row_reference"],
            name=row["event_name"],
            event_date=row["event_date"],
            route=row["route"],
            aircraft=row["aircraft"],
            event_time=row["event_time"],
            lead=row["event_lead"],
        )
        for row in rows
    ]
    return build_announcement(
        events,
        date(2026, 11, 23),
        40,
        50,
    ) + "\n\nWeekly discussion: <#777>"


def _service(*, claim, rows=None):
    rows = rows or _events()
    publication = {
        "week_id": "2026-W48",
        "week_start": date(2026, 11, 23),
        "status": "published",
        "channel_id": "321",
        "message_id": "654",
    }
    message = SimpleNamespace(content=_announcement(rows))

    async def edit(*, content, allowed_mentions):
        message.content = content

    message.edit = AsyncMock(side_effect=edit)
    channel = SimpleNamespace(
        id=321,
        fetch_message=AsyncMock(return_value=message),
    )
    model = SimpleNamespace(
        get_week=AsyncMock(return_value=publication),
        get_claim=AsyncMock(return_value=claim),
        get_week_events=AsyncMock(return_value=rows),
    )
    bot = SimpleNamespace(
        get_channel=lambda channel_id: channel if channel_id == 321 else None,
    )
    return EventsService(bot, model, _config()), model, channel, message


class EventAnnouncementClaimTests(unittest.IsolatedAsyncioTestCase):
    async def test_claim_updates_only_its_lead_and_preserves_announcement(self):
        service, _, _, message = _service(
            claim={"claimed_by": "9876"}
        )
        original = message.content

        updated = await service.sync_announcement_event_lead(
            "2026-W48", "event-1"
        )

        self.assertTrue(updated)
        self.assertIn("Lead: <@9876>", message.content)
        self.assertIn("Lead: Existing lead", message.content)
        self.assertIn("Lead: \n", message.content)
        self.assertIn("OTHH-EGLL", message.content)
        self.assertIn("British A380-800", message.content)
        self.assertIn("<@&40> <@&50>", message.content)
        self.assertIn("Weekly discussion: <#777>", message.content)
        self.assertEqual(
            message.content.replace("Lead: <@9876>", "Lead: "),
            original,
        )
        allowed = message.edit.await_args.kwargs["allowed_mentions"].to_dict()
        self.assertEqual(allowed["parse"], [])

    async def test_cancellation_clears_lead_and_later_claim_changes_it(self):
        service, model, _, message = _service(
            claim={"claimed_by": "111"}
        )
        model.get_claim.side_effect = [
            {"claimed_by": "111"},
            None,
            {"claimed_by": "222"},
        ]

        await service.sync_announcement_event_lead("2026-W48", "event-1")
        self.assertIn("Lead: <@111>", message.content)
        await service.sync_announcement_event_lead("2026-W48", "event-1")
        self.assertIn("Lead: \n", message.content)
        await service.sync_announcement_event_lead("2026-W48", "event-1")
        self.assertIn("Lead: <@222>", message.content)
        self.assertNotIn("Lead: <@111>", message.content)

    async def test_repeat_sync_does_not_duplicate_or_edit_unchanged_content(self):
        service, _, _, message = _service(
            claim={"claimed_by": "9876"}
        )

        await service.sync_announcement_event_lead("2026-W48", "event-1")
        first_content = message.content
        edit_count = message.edit.await_count
        await service.sync_announcement_event_lead("2026-W48", "event-1")

        self.assertEqual(message.content, first_content)
        self.assertEqual(message.edit.await_count, edit_count)

    async def test_concurrent_claim_updates_preserve_each_others_lead(self):
        service, model, _, message = _service(
            claim={"claimed_by": "111"}
        )
        claimants = {"event-1": "111", "event-2": "222"}
        model.get_claim.side_effect = lambda week_id, event_id: {
            "claimed_by": claimants[event_id]
        }

        await asyncio.gather(
            service.sync_announcement_event_lead("2026-W48", "event-1"),
            service.sync_announcement_event_lead("2026-W48", "event-2"),
        )

        self.assertIn("Lead: <@111>", message.content)
        self.assertIn("Lead: <@222>", message.content)

    async def test_claim_lead_updates_event_with_missing_departure_time(self):
        rows = _events()
        rows[0]["event_time"] = ""
        service, _, _, message = _service(
            claim={"claimed_by": "9876"},
            rows=rows,
        )

        updated = await service.sync_announcement_event_lead(
            "2026-W48", "event-1"
        )

        self.assertTrue(updated)
        self.assertIn("Lead: <@9876>", message.content)
        self.assertIn("> Time:", message.content)

    async def test_week_mismatch_never_fetches_or_edits_announcement(self):
        service, model, channel, message = _service(
            claim={"claimed_by": "9876"}
        )
        model.get_week.return_value = {
            "week_id": "2026-W48",
            "status": "published",
            "channel_id": "321",
            "message_id": "654",
        }

        updated = await service.sync_announcement_event_lead(
            "2026-W49", "event-1"
        )

        self.assertFalse(updated)
        channel.fetch_message.assert_not_awaited()
        message.edit.assert_not_awaited()

    async def test_discord_edit_failure_does_not_change_claim_record(self):
        service, model, _, message = _service(
            claim={"claimed_by": "9876"}
        )
        message.edit.side_effect = discord.HTTPException(
            SimpleNamespace(status=500, reason="API failure", headers={}),
            "API failure",
        )

        updated = await service.sync_announcement_event_lead(
            "2026-W48", "event-1"
        )

        self.assertFalse(updated)
        model.get_claim.assert_awaited_once_with("2026-W48", "event-1")
        self.assertNotIn("Lead: <@9876>", message.content)


if __name__ == "__main__":
    unittest.main()
