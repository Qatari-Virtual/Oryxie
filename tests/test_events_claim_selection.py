import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cogs.event_claims import ClaimCancelView, EventClaimsCog, EventSelectView
from services.events.config import EventsConfig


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


def _interaction(user_id=9876):
    return SimpleNamespace(
        user=SimpleNamespace(
            id=user_id,
            roles=[SimpleNamespace(id=60)],
        ),
        followup=SimpleNamespace(send=AsyncMock()),
    )


class EventClaimSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_selection_is_rejected_after_weekly_boundary(self):
        config = _config()
        model = SimpleNamespace(claim_event=AsyncMock())
        service = SimpleNamespace(config=config, send_claim_notification=AsyncMock())
        cog = SimpleNamespace(
            config=config,
            model=model,
            service=service,
        )
        interaction = _interaction()
        event = {
            "event_id": "event-1",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 29),
        }
        boundary = datetime(2026, 11, 29, 16, tzinfo=timezone.utc)

        with patch("cogs.event_claims.utc_now", return_value=boundary):
            await EventClaimsCog.claim_selected_event(
                cog,
                interaction,
                "2026-W48",
                event,
                "1800Z",
            )

        model.claim_event.assert_not_awaited()
        message = interaction.followup.send.await_args.args[0]
        self.assertIn("weekly schedule changed", message)
        self.assertIn("/claim_event", message)

    async def test_claimant_is_taken_from_interaction_user_id(self):
        config = _config()
        claim = {
            "id": 9,
            "claimed_by": "9876",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 29),
        }
        model = SimpleNamespace(
            claim_event=AsyncMock(return_value=True),
            get_claim=AsyncMock(return_value=claim),
        )
        service = SimpleNamespace(
            config=config,
            send_claim_notification=AsyncMock(),
            sync_announcement_event_lead=AsyncMock(return_value=True),
        )
        cog = SimpleNamespace(config=config, model=model, service=service)
        interaction = _interaction(user_id=9876)
        event = {
            "event_id": "event-1",
            "event_name": "Doha to London",
            "event_date": date(2026, 11, 29),
        }
        now = datetime(2026, 11, 28, 15, tzinfo=timezone.utc)

        with patch("cogs.event_claims.utc_now", return_value=now):
            await EventClaimsCog.claim_selected_event(
                cog,
                interaction,
                "2026-W48",
                event,
                "1800Z",
            )

        self.assertEqual(model.claim_event.await_args.args[2], 9876)
        self.assertEqual(service.send_claim_notification.await_args.args[0]["claimed_by"], "9876")

    async def test_past_event_is_rejected_without_claim_or_side_effects(self):
        config = _config()
        model = SimpleNamespace(claim_event=AsyncMock())
        service = SimpleNamespace(
            config=config,
            send_claim_notification=AsyncMock(),
            sync_announcement_event_lead=AsyncMock(),
        )
        cog = SimpleNamespace(config=config, model=model, service=service)
        interaction = _interaction()
        event = {
            "event_id": "event-past",
            "event_name": "November 25 flight",
            "event_date": date(2026, 11, 25),
        }
        now = datetime(2026, 11, 28, 15, tzinfo=timezone.utc)

        with patch("cogs.event_claims.utc_now", return_value=now):
            await EventClaimsCog.claim_selected_event(
                cog,
                interaction,
                "2026-W48",
                event,
                "1800Z",
            )

        model.claim_event.assert_not_awaited()
        service.sync_announcement_event_lead.assert_not_awaited()
        service.send_claim_notification.assert_not_awaited()
        self.assertEqual(
            interaction.followup.send.await_args.args[0],
            "This event has already passed and can no longer be claimed. "
            "Please select an upcoming event.",
        )

    async def test_event_on_utc_today_can_still_be_claimed(self):
        config = _config()
        claim = {
            "id": 10,
            "claimed_by": "9876",
            "event_name": "Today flight",
            "event_date": date(2026, 11, 28),
        }
        model = SimpleNamespace(
            claim_event=AsyncMock(return_value=True),
            get_claim=AsyncMock(return_value=claim),
        )
        service = SimpleNamespace(
            config=config,
            send_claim_notification=AsyncMock(),
            sync_announcement_event_lead=AsyncMock(return_value=True),
        )
        cog = SimpleNamespace(config=config, model=model, service=service)
        interaction = _interaction()
        event = {
            "event_id": "event-today",
            "event_name": "Today flight",
            "event_date": date(2026, 11, 28),
        }
        now = datetime(2026, 11, 28, 23, 59, tzinfo=timezone.utc)

        with patch("cogs.event_claims.utc_now", return_value=now):
            await EventClaimsCog.claim_selected_event(
                cog,
                interaction,
                "2026-W48",
                event,
                "1800Z",
            )

        model.claim_event.assert_awaited_once()
        service.send_claim_notification.assert_awaited_once_with(claim)
        self.assertIn("You claimed", interaction.followup.send.await_args.args[0])

    async def test_lead_edit_failure_does_not_undo_saved_claim(self):
        config = _config()
        claim = {
            "id": 11,
            "claimed_by": "9876",
            "event_name": "Future flight",
            "event_date": date(2026, 11, 29),
        }
        model = SimpleNamespace(
            claim_event=AsyncMock(return_value=True),
            get_claim=AsyncMock(return_value=claim),
        )
        service = SimpleNamespace(
            config=config,
            send_claim_notification=AsyncMock(),
            sync_announcement_event_lead=AsyncMock(return_value=False),
        )
        cog = SimpleNamespace(config=config, model=model, service=service)
        interaction = _interaction()
        event = {
            "event_id": "event-future",
            "event_name": "Future flight",
            "event_date": date(2026, 11, 29),
        }
        now = datetime(2026, 11, 28, 15, tzinfo=timezone.utc)

        with patch("cogs.event_claims.utc_now", return_value=now):
            await EventClaimsCog.claim_selected_event(
                cog,
                interaction,
                "2026-W48",
                event,
                "1800Z",
            )

        model.claim_event.assert_awaited_once()
        service.send_claim_notification.assert_awaited_once_with(claim)
        message = interaction.followup.send.await_args.args[0]
        self.assertIn("You claimed", message)
        self.assertIn("Lead field could not be updated", message)

    async def test_today_and_future_events_remain_in_selection_menu(self):
        cog = SimpleNamespace(config=SimpleNamespace(staff_role_id=60))
        events = [
            {
                "event_id": "past",
                "event_name": "Past",
                "event_date": date(2026, 11, 25),
            },
            {
                "event_id": "today",
                "event_name": "Today",
                "event_date": date(2026, 11, 28),
            },
            {
                "event_id": "future",
                "event_name": "Future",
                "event_date": date(2026, 11, 29),
            },
        ]

        view = EventSelectView(
            cog,
            "2026-W48",
            events,
            set(),
            today=date(2026, 11, 28),
        )

        self.assertEqual(
            [event["event_id"] for event in view.events],
            ["today", "future"],
        )

    async def test_claimant_can_cancel_own_claim_without_staff_role(self):
        config = _config()
        service = SimpleNamespace(
            config=config,
            cancel_claim=AsyncMock(return_value=True),
            sync_announcement_event_lead=AsyncMock(return_value=True),
            send_claim_cancellation_notification=AsyncMock(),
        )
        claim = {
            "id": 12,
            "week_id": "2026-W48",
            "event_id": "event-1",
            "event_name": "Claimed flight",
            "event_date": date(2026, 11, 29),
            "claimed_by": "9876",
        }
        model = SimpleNamespace(get_claim_by_id=AsyncMock(return_value=claim))
        cog = SimpleNamespace(config=config, service=service, model=model)
        view = ClaimCancelView(cog, [claim])
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=9876, roles=[]),
            response=SimpleNamespace(
                send_message=AsyncMock(),
                defer=AsyncMock(),
            ),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        with patch("cogs.event_claims.utc_now", return_value=datetime.now(timezone.utc)):
            await view.cancel_claim(interaction, 12)

        service.cancel_claim.assert_awaited_once()
        self.assertEqual(service.cancel_claim.await_args.args[1], interaction.user)
        service.sync_announcement_event_lead.assert_awaited_once_with(
            "2026-W48", "event-1"
        )
        service.send_claim_cancellation_notification.assert_awaited_once_with(claim)
        interaction.followup.send.assert_awaited_once()

    async def test_staff_cannot_cancel_another_users_claim_from_view(self):
        config = _config()
        service = SimpleNamespace(cancel_claim=AsyncMock())
        claim = {
            "id": 12,
            "week_id": "2026-W48",
            "event_id": "event-1",
            "event_name": "Claimed flight",
            "event_date": date(2026, 11, 29),
            "claimed_by": "555",
        }
        cog = SimpleNamespace(config=config, service=service)
        view = ClaimCancelView(cog, [claim])
        interaction = SimpleNamespace(
            user=SimpleNamespace(
                id=9876,
                roles=[SimpleNamespace(id=config.staff_role_id)],
            ),
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        await view.cancel_claim(interaction, 12)

        service.cancel_claim.assert_not_awaited()
        self.assertIn(
            "only cancel your own claim",
            interaction.response.send_message.await_args.args[0],
        )


if __name__ == "__main__":
    unittest.main()
