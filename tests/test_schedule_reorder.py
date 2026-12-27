"""Schedules are reordered through OryxGate before any crew is assigned (ORYXIE-7)."""

import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.oryxgate_manager import OryxGateManager
from cogs.request_flight_cog import ClaimRouteView
from services.christmas_service import ChristmasService

AIRCRAFT_ID = "aircraft-1"
PILOT_IF_ID = "pilot-if-1"
MOVED = {"success": True, "data": {"moved": True}}


def refusal(message):
    return {"success": False, "error": {"code": "REFUSED", "message": message}}


class ReorderTestCase(unittest.IsolatedAsyncioTestCase):
    """Runs a real OryxGateManager against a local stand-in for the gateway."""

    async def asyncSetUp(self):
        self.steps = []
        self.gateway_reply = (200, MOVED)
        self.requests = []

        async def reorder(request):
            self.steps.append("reorder")
            self.requests.append(
                (request.path, request.headers.get("Authorization"), await request.json())
            )
            status, body = self.gateway_reply
            return web.json_response(body, status=status)

        app = web.Application()
        app.router.add_post(
            "/api/v1/fleet/aircraft/{aircraft}/schedules/reorder", reorder
        )
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)

        self.oryxgate = OryxGateManager(
            base_url=str(self.server.make_url("/api/v1")), api_token="test-token"
        )
        self.addAsyncCleanup(self.oryxgate.close)

        self.client = MagicMock()
        self.client.assign_crew = AsyncMock(side_effect=self.assign_crew)

        @asynccontextmanager
        async def live_client():
            yield self.client

        self.live_manager = SimpleNamespace(
            get_client=AsyncMock(side_effect=lambda *_: live_client())
        )

    async def assign_crew(self, schedule_id, user_id, _role):
        self.steps.append(f"crew {schedule_id}")
        return {"id": schedule_id, "crew": [{"userId": user_id}]}

    def assert_gateway_asked_to_move(self, schedule_ids):
        self.assertEqual(
            self.requests,
            [
                (
                    f"/api/v1/fleet/aircraft/{AIRCRAFT_ID}/schedules/reorder",
                    "Bearer test-token",
                    {"schedule_ids": schedule_ids},
                )
            ],
        )


class RequestFlightReorderTests(ReorderTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()

        def route(route_id, origin, destination, sequence, crew=()):
            return {
                "id": route_id,
                "aircraft_id": AIRCRAFT_ID,
                "callsign": f"QRV{sequence}",
                "origin_icao": origin,
                "destination_icao": destination,
                "sequence": sequence,
                "status": 0,
                "crew": list(crew),
            }

        other_pilot = {"userId": "someone-else"}
        self.schedules = [
            route("booked-1", "OTHH", "OMDB", 1, [other_pilot]),
            route("booked-2", "OMDB", "OTHH", 2, [other_pilot]),
            route("skipped-1", "OTHH", "EIDW", 3),
            route("skipped-2", "EIDW", "OTHH", 4),
            route("claimed-1", "OTHH", "EGLL", 5),
            route("claimed-2", "EGLL", "OTHH", 6),
        ]
        self.bot = MagicMock()
        self.bot.if_live_manager = self.live_manager
        self.bot.oryxgate_manager = self.oryxgate
        self.cog = SimpleNamespace(
            bot=self.bot,
            _booking_lock=AsyncMock(release=MagicMock()),
            _schedule_cache={AIRCRAFT_ID: "old order"},
            get_organization_schedules=AsyncMock(return_value=self.schedules),
            get_schedules=AsyncMock(return_value=self.schedules),
            booked_aircraft_ids=AsyncMock(return_value=(set(), True)),
        )

    async def confirm(self):
        view = ClaimRouteView(
            self.cog,
            {"discordid": "123", "callsign": "QRV500"},
            {"id": AIRCRAFT_ID, "registration": "A7-ANG", "model": "A350-1000"},
            self.schedules[4],
            PILOT_IF_ID,
            self.schedules[4:],
        )
        interaction = MagicMock()
        interaction.user.id = 123
        interaction.user.send = AsyncMock()
        interaction.response.is_done = lambda: False
        interaction.response.edit_message = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        interaction.client.get_channel.return_value.send = AsyncMock()
        await view.confirm.callback(interaction)
        return interaction.edit_original_response.await_args.kwargs["content"]

    def assert_nothing_assigned(self, message):
        self.client.assign_crew.assert_not_awaited()
        self.assertIn("Nothing was assigned", message)

    async def test_claimed_legs_are_placed_through_oryxgate_before_crew(self):
        message = await self.confirm()

        self.assert_gateway_asked_to_move(["claimed-1", "claimed-2"])
        self.assertEqual(self.steps, ["reorder", "crew claimed-1", "crew claimed-2"])
        self.assertIn("Flight assigned to <@123>", message)
        self.assertNotIn(AIRCRAFT_ID, self.cog._schedule_cache)

    async def test_refused_reorder_assigns_nothing(self):
        for status in (404, 409):
            with self.subTest(status=status):
                self.gateway_reply = (status, refusal("Schedule already has crew assigned."))
                message = await self.confirm()
                self.assert_nothing_assigned(message)
                self.assertIn("run `/request-flight` again", message)

    async def test_pilot_is_told_when_routes_may_have_moved(self):
        self.gateway_reply = (
            502,
            refusal("Infinite Flight rejected a schedule move. Up to 1 schedule(s) may already have moved."),
        )
        message = await self.confirm()
        self.assert_nothing_assigned(message)
        self.assertIn("Some routes may already have moved", message)

    async def test_no_moved_warning_when_nothing_moved(self):
        self.gateway_reply = (502, refusal("Infinite Flight rejected a schedule move."))
        message = await self.confirm()
        self.assert_nothing_assigned(message)
        self.assertNotIn("may already have moved", message)

    async def test_unreachable_gateway_assigns_nothing(self):
        await self.server.close()
        message = await self.confirm()
        self.assert_nothing_assigned(message)
        self.assertIn("Some routes may already have moved", message)

    async def test_missing_gateway_assigns_nothing(self):
        self.oryxgate.api_token = ""
        message = await self.confirm()
        self.assert_nothing_assigned(message)
        self.assertEqual(self.requests, [])


class ChristmasDispatchReorderTests(ReorderTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client.list_aircraft_schedules = AsyncMock(return_value=[])
        self.client.create_schedule = AsyncMock(
            side_effect=[SimpleNamespace(id="leg-1"), SimpleNamespace(id="leg-2")]
        )
        self.client.delete_schedule = AsyncMock(return_value=True)
        self.model = MagicMock()
        self.model.count_active_dispatches_for_pilot = AsyncMock(return_value=0)
        self.model.get_active_legs_for_registration = AsyncMock(return_value=[])
        self.model.generate_next_dispatch_code = AsyncMock(return_value="XMAS1")
        self.model.create_dispatch_pair = AsyncMock(return_value={"dispatch_code": "XMAS1"})
        self.service = ChristmasService(
            SimpleNamespace(
                if_live_manager=self.live_manager,
                oryxgate_manager=self.oryxgate,
                christmas_model=self.model,
            )
        )
        checked = patch.object(
            self.service,
            "check_operation_and_routes",
            AsyncMock(return_value={"ok": True, "allocated_pax": 300}),
        )
        checked.start()
        self.addCleanup(checked.stop)

    async def dispatch(self):
        return await self.service.create_dispatch(
            pilot={"id": 1, "ifuserid": PILOT_IF_ID, "callsign": "QRV500"},
            frame={
                "registration": "A7-ANG",
                "if_org_aircraft_id": AIRCRAFT_ID,
                "icao": "A35K",
            },
            operation="passenger",
            destination={"icao": "EGLL"},
        )

    async def test_both_legs_are_placed_first_before_crew(self):
        result = await self.dispatch()

        self.assertTrue(result["ok"], result)
        self.assert_gateway_asked_to_move(["leg-1", "leg-2"])
        self.assertEqual(self.steps, ["reorder", "crew leg-1", "crew leg-2"])
        self.client.delete_schedule.assert_not_awaited()

    async def test_refused_reorder_removes_both_legs(self):
        self.gateway_reply = (409, refusal("Schedule already has crew assigned."))
        result = await self.dispatch()

        self.assertFalse(result["ok"])
        self.client.assign_crew.assert_not_awaited()
        self.model.create_dispatch_pair.assert_not_awaited()
        self.assertEqual(
            {call.args[0] for call in self.client.delete_schedule.await_args_list},
            {"leg-1", "leg-2"},
        )


if __name__ == "__main__":
    unittest.main()
