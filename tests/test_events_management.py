import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.event_management import EventManagementCog, ForceSendConfirmation
from services.events.config import EventsConfig
from services.events.parser import event_time_options


def _config():
    return EventsConfig(
        sheet_id="",
        service_account_file="",
        announcement_channel_id=1,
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


class EventManagementTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_status_lists_claimant_and_unclaimed_event(self):
        config = _config()
        publication = {
            "week_id": "2026-W48",
            "status": "published",
            "channel_id": "1",
            "message_id": "654",
            "thread_id": "777",
        }
        events = [
            {"event_id": "event-1", "event_name": "Claimed flight"},
            {"event_id": "event-2", "event_name": "Open flight"},
        ]
        service = SimpleNamespace(
            config=config,
            active_schedule=AsyncMock(return_value=(publication, events)),
            sheets=SimpleNamespace(last_error=None),
        )
        model = SimpleNamespace(
            get_week_claims=AsyncMock(
                return_value=[
                    {
                        "event_id": "event-1",
                        "event_name": "Claimed flight",
                        "claimed_by": "9876",
                    }
                ]
            ),
            count_reminders=AsyncMock(
                return_value={"pending": 0, "completed": 0}
            ),
        )
        bot = SimpleNamespace(
            events_service=service,
            events_model=model,
            get_channel=MagicMock(return_value=SimpleNamespace()),
        )
        cog = EventManagementCog(bot)
        interaction = SimpleNamespace(
            user=SimpleNamespace(
                id=123,
                roles=[SimpleNamespace(id=config.manager_role_id)],
            ),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        now = datetime(2026, 11, 28, 15, tzinfo=timezone.utc)

        with patch("cogs.event_management.utc_now", return_value=now):
            await cog.event_status.callback(cog, interaction)

        embed = interaction.followup.send.await_args.kwargs["embed"]
        fields = {field.name: field.value for field in embed.fields}
        self.assertEqual(fields["Claimed"], "1")
        self.assertEqual(fields["Unclaimed"], "1")
        self.assertIn("Claimed flight - Claimed by <@9876>", fields["Claim status"])
        self.assertIn("Open flight - Unclaimed", fields["Claim status"])
        self.assertEqual(
            interaction.followup.send.await_args.kwargs[
                "allowed_mentions"
            ].to_dict()["parse"],
            [],
        )
        model.get_week_claims.assert_awaited_once_with("2026-W48")

    async def test_force_send_confirmation_rejects_a_week_changed_at_boundary(self):
        config = _config()
        service = SimpleNamespace(force_send=AsyncMock())
        cog = SimpleNamespace(config=config, service=service)
        view = ForceSendConfirmation(
            cog,
            123,
            date(2026, 11, 23),
            republish=False,
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(
                id=123,
                roles=[SimpleNamespace(id=config.manager_role_id)],
            ),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        boundary = datetime(2026, 11, 29, 16, tzinfo=timezone.utc)

        with patch("cogs.event_management.utc_now", return_value=boundary):
            await view.children[0].callback(interaction)

        service.force_send.assert_not_awaited()
        message = interaction.followup.send.await_args.args[0]
        self.assertIn("weekly schedule changed", message)
        self.assertIn("/force_send_events", message)

    async def test_coordinator_sets_zulu_time_and_schedules_one_hour_reminder(self):
        config = _config()
        claim = {
            "id": 12,
            "claim_status": "claimed",
            "active_claim": 1,
            "event_date": date(2026, 11, 26),
            "selected_time": None,
        }
        model = SimpleNamespace(
            get_claim_by_id=AsyncMock(return_value=claim),
            set_claim_departure_time=AsyncMock(return_value=True),
        )
        service = SimpleNamespace(
            config=config,
            sync_claim_departure_time=AsyncMock(return_value=True),
        )
        bot = SimpleNamespace(events_service=service, events_model=model)
        cog = EventManagementCog(bot)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=123, roles=[SimpleNamespace(id=40)]),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        now = datetime(2026, 11, 24, 16, tzinfo=timezone.utc)

        with patch("services.events.event_service.utc_now", return_value=now):
            await cog.set_event_time.callback(
                cog,
                interaction,
                12,
                "18:00z",
                False,
            )

        model.set_claim_departure_time.assert_awaited_once_with(
            12,
            "1800Z",
            datetime(2026, 11, 26, 17, tzinfo=timezone.utc),
            replace_existing=False,
            expected_selected_time=None,
        )
        interaction.followup.send.assert_awaited_once()
        self.assertIn(
            "one-hour reminder is scheduled",
            interaction.followup.send.await_args.args[0],
        )

    async def test_existing_time_requires_explicit_replace(self):
        config = _config()
        claim = {
            "id": 12,
            "claim_status": "claimed",
            "active_claim": 1,
            "event_date": date(2026, 11, 26),
            "selected_time": "1800Z",
        }
        model = SimpleNamespace(
            get_claim_by_id=AsyncMock(return_value=claim),
            set_claim_departure_time=AsyncMock(return_value=True),
        )
        bot = SimpleNamespace(
            events_service=SimpleNamespace(config=config),
            events_model=model,
        )
        cog = EventManagementCog(bot)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=123, roles=[SimpleNamespace(id=40)]),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        await cog.set_event_time.callback(
            cog,
            interaction,
            12,
            "19:00Z",
            False,
        )

        model.set_claim_departure_time.assert_not_awaited()
        self.assertIn(
            "replace: True",
            interaction.followup.send.await_args.args[0],
        )

    async def test_invalid_saved_sheet_time_accepts_time_without_replace(self):
        self.assertEqual(event_time_options("leader choice"), ())
        config = _config()
        claim = {
            "id": 12,
            "claim_status": "claimed",
            "active_claim": 1,
            "event_date": date(2026, 12, 3),
            "selected_time": "leader choice",
        }
        model = SimpleNamespace(
            get_claim_by_id=AsyncMock(return_value=claim),
            set_claim_departure_time=AsyncMock(return_value=True),
        )
        service = SimpleNamespace(
            config=config,
            sync_claim_departure_time=AsyncMock(return_value=True),
        )
        cog = EventManagementCog(
            SimpleNamespace(events_service=service, events_model=model)
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=123, roles=[SimpleNamespace(id=40)]),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        await cog.set_event_time.callback(
            cog, interaction, 12, "19:00Z", False
        )

        model.set_claim_departure_time.assert_awaited_once_with(
            12,
            "1900Z",
            datetime(2026, 12, 3, 18, tzinfo=timezone.utc),
            replace_existing=False,
            expected_selected_time="leader choice",
        )
        response = interaction.followup.send.await_args.args[0]
        self.assertIn("Saved departure time", response)
        self.assertNotIn("claim changed", response)

    async def test_existing_time_can_be_replaced_and_report_is_synced(self):
        config = _config()
        claim = {
            "id": 12,
            "claim_status": "claimed",
            "active_claim": 1,
            "event_date": date(2026, 12, 3),
            "selected_time": "1800Z",
        }
        model = SimpleNamespace(
            get_claim_by_id=AsyncMock(return_value=claim),
            set_claim_departure_time=AsyncMock(return_value=True),
        )
        service = SimpleNamespace(
            config=config,
            sync_claim_departure_time=AsyncMock(return_value=True),
        )
        cog = EventManagementCog(
            SimpleNamespace(events_service=service, events_model=model)
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=123, roles=[SimpleNamespace(id=40)]),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        await cog.set_event_time.callback(
            cog, interaction, 12, "19:00Z", True
        )

        model.set_claim_departure_time.assert_awaited_once_with(
            12,
            "1900Z",
            datetime(2026, 12, 3, 18, tzinfo=timezone.utc),
            replace_existing=True,
            expected_selected_time="1800Z",
        )
        service.sync_claim_departure_time.assert_awaited_once_with(12)
        self.assertIn(
            "Saved departure time",
            interaction.followup.send.await_args.args[0],
        )

    async def test_inactive_claim_cannot_receive_time_update(self):
        config = _config()
        claim = {
            "id": 12,
            "claim_status": "cancelled",
            "active_claim": None,
            "event_date": date(2026, 11, 26),
            "selected_time": None,
        }
        model = SimpleNamespace(
            get_claim_by_id=AsyncMock(return_value=claim),
            set_claim_departure_time=AsyncMock(return_value=True),
        )
        cog = EventManagementCog(
            SimpleNamespace(
                events_service=SimpleNamespace(config=config),
                events_model=model,
            )
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=123, roles=[SimpleNamespace(id=40)]),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        await cog.set_event_time.callback(
            cog, interaction, 12, "19:00Z", False
        )

        model.set_claim_departure_time.assert_not_awaited()
        self.assertIn(
            "no longer active",
            interaction.followup.send.await_args.args[0],
        )


if __name__ == "__main__":
    unittest.main()
