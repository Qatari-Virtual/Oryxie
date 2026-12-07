"""Command to request an Infinite Flight flight assignment from the VA fleet and schedule."""

import asyncio
import logging
import os
import re
import time
import traceback
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from api.if_live_manager import IFLiveRateLimitError, RequestPriority, if_live_context
from cogs.airline_hubs import (
    DEFAULT_HUB_ICAO,
    RETIRED_REGISTRATIONS,
    airline_name_for_registration,
    hubs_for_registration,
    is_cargo_registration,
)
from services.aircraft_classifier import load_aircraft_models

log = logging.getLogger(__name__)


def _debug_log(message, *args, exc=None):
    """Emit debug/error logs to both logger (discord.log) and stdout (pm2 logs)."""
    formatted = message % args if args else str(message)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    if exc is not None:
        tb = traceback.format_exc()
        print(
            f"[{ts} UTC] [ERROR][request_flight] {formatted} | {type(exc).__name__}: {exc}\n{tb}",
            flush=True,
        )
        log.exception(formatted)
    else:
        print(f"[{ts} UTC] [DEBUG][request_flight] {formatted}", flush=True)
        log.info(formatted)


async def _send_dm_chunks(user, content, suppress_embeds=True, limit=1950):
    """Send a DM, splitting into <= limit char chunks so 3-RT briefings never hit Discord's 2000-char cap."""
    text = str(content or "")
    if len(text) <= limit:
        await user.send(text, suppress_embeds=suppress_embeds)
        return

    chunks = []
    current = ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
                current = ""
            if len(block) <= limit:
                current = block
            else:
                for line in block.split("\n"):
                    line_candidate = f"{current}\n{line}" if current else line
                    if len(line_candidate) <= limit:
                        current = line_candidate
                    else:
                        if current:
                            chunks.append(current)
                        current = line[:limit]
    if current:
        chunks.append(current)

    for chunk in chunks:
        await user.send(chunk, suppress_embeds=suppress_embeds)

ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
TOKEN_OWNER_ID = 1

FLEET_CACHE_SECONDS = 300
SCHEDULE_CACHE_SECONDS = 60
MAX_BOOKED_AIRCRAFT = 3
SCHEDULES_PER_SCAN = 3
VIEW_TIMEOUT_SECONDS = 180
AIRCRAFT_AIRLINES = {
    "JA-742J": "JAL",
    "PT-LBN": "LATAM",
    "A7-BAJ": "Qatar Airways",
    "A7BAB": "Qatar Airways",
    "G-ZBKC": "British Airways",
    "A7-APE": "Qatar Airways",
    "B-LRO": "Cathay Pacific",
    "EC-ORE": "Iberia",
    "IF-KSKI": "British Airways",
    "IF-MPSK": "LATAM",
    "IF-FXQK": "JAL",
    "VH-ZNF": "Qantas",
    "N762AN": "American Airlines",
    "N302NY": "American Airlines",
}

AIRLINE_HUBS = {
    "Qatar Airways": "OTHH",
    "Cathay Pacific": "VHHH",
    "Iberia": "LEMD",
    "British Airways": "EGLL",
    "LATAM": ("SBGR", "SBBR"),
    "JAL": "RJTT",
    "Qantas": "YSSY",
    "American Airlines": "KDFW",
}

FLIGHT_RULES = (
    "• Take off within 6 hours at a hub or 12 hours elsewhere\n"
    "• Stopped in air for 6 hours: assignment removed and public recovery claim posted\n"
    "• If unclaimed, recovery DMs start at 7 hours\n"
    "• Staff alerted if unresolved for 9 hours"
)


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _registration(aircraft):
    return str(_get(aircraft, "registration", "") or "").strip().upper()


def _crew_user_id(member):
    for key in ("userId", "user_id", "ifuserid", "id"):
        value = _get(member, key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _aircraft_model(aircraft):
    for key in (
        "model",
        "aircraft_name",
        "aircraftName",
        "name",
        "title",
        "type_name",
        "typeName",
    ):
        value = _get(aircraft, key)
        if value and str(value).strip():
            return str(value).strip()

    return ""


# Explicit overrides for the registrations that were recently changed.
# Keep airline and hub resolution local so the shared lookup cannot silently
# fall back to Qatar Airways / OTHH for these aircraft.
AIRCRAFT_HUB_OVERRIDES = {
    "JA-742J": ("RJTT",),
    "PT-LBN": ("SBGR", "SBBR"),
    "A7-BAJ": ("OTHH",),
    "A7BAB": ("OTHH",),
    "G-ZBKC": ("EGLL",),
    "A7-APE": ("OTHH",),
}


def _airline_name(aircraft):
    livery_name = _get(aircraft, "livery_name")
    if livery_name and str(livery_name).strip():
        return str(livery_name).strip()
    registration = _registration(aircraft)
    if registration in AIRCRAFT_AIRLINES:
        return AIRCRAFT_AIRLINES[registration]
    return airline_name_for_registration(registration)


def _aircraft_hubs(aircraft):
    registration = _registration(aircraft)
    if registration in AIRCRAFT_HUB_OVERRIDES:
        return AIRCRAFT_HUB_OVERRIDES[registration]
    return hubs_for_registration(registration)


def _aircraft_hub(aircraft):
    return ", ".join(_aircraft_hubs(aircraft))


def _aircraft_category(aircraft):
    registration = _registration(aircraft)
    if is_cargo_registration(registration):
        return "Qatar Cargo"
    if registration in RETIRED_REGISTRATIONS:
        return "Retired"

    model = re.sub(r"[^a-z0-9]", "", _aircraft_model(aircraft).lower())

    if model.startswith("airbus") or (
        model.startswith("a") and len(model) > 1 and model[1].isdigit()
    ):
        return "Airbus"

    if model.startswith("boeing") or model.startswith(
        ("777", "787", "737", "747", "757", "767", "717", "727")
    ):
        return "Boeing"

    return "Other"


def _retired_aircraft():
    return [
        {
            "id": f"retired:{registration}",
            "registration": registration,
            "model": "Model unknown",
        }
        for registration in sorted(RETIRED_REGISTRATIONS)
    ]


def _build_cargo_route_chain(schedules, start_index, max_routes=2):
    if start_index < 0 or start_index >= len(schedules):
        return []

    routes = []
    previous = None
    for route in schedules[start_index:]:
        if len(routes) >= max_routes:
            break
        if (
            _is_unavailable_status(route)
            or _route_status(route) in {6, 7, 10}
            or (_get(route, "crew", []) or [])
        ):
            break

        origin = str(_get(route, "origin_icao", "") or "").strip().upper()
        destination = str(
            _get(route, "destination_icao", "") or ""
        ).strip().upper()
        if not origin or not destination:
            break
        if previous is not None and not _connected_routes(previous, route):
            break

        routes.append(route)
        previous = route

    return routes


def _model_label(aircraft):
    return f"{_airline_name(aircraft)} {_aircraft_model(aircraft) or 'Model unknown'}"


def _simbrief_assignment_link(bot, aircraft, pilot, route):
    simbrief_service = getattr(bot, "simbrief_service", None)
    flight_board_service = getattr(bot, "flight_board_service", None)
    convert_aircraft = getattr(
        flight_board_service,
        "convert_aircraft_name_to_icao",
        None,
    )
    aircraft_catalog = _get(flight_board_service, "aircraft_db", {})
    known_aircraft_types = _get(aircraft_catalog, "infinite_flight", {})
    aircraft_model = _aircraft_model(aircraft)
    registration_model = load_aircraft_models().get(_registration(aircraft))
    origin = str(_get(route, "origin_icao") or "").strip().upper()
    destination = str(_get(route, "destination_icao") or "").strip().upper()
    callsign = str((pilot or {}).get("callsign") or "").strip()

    if (
        simbrief_service is None
        or not callable(convert_aircraft)
        or not aircraft_model
        or not re.fullmatch(r"[A-Z]{4}", origin)
        or not re.fullmatch(r"[A-Z]{4}", destination)
        or not callsign
    ):
        return None

    aircraft_type = ""
    if registration_model:
        normalized_registration_model = re.sub(
            r"[^A-Z0-9]",
            "",
            registration_model.upper(),
        )
        aircraft_type = next(
            (
                code
                for code, name in known_aircraft_types.items()
                if re.sub(
                    r"[^A-Z0-9]",
                    "",
                    re.sub(r"^(AIRBUS|BOEING)\s*", "", str(name).upper()),
                )
                == normalized_registration_model
            ),
            "",
        )
    if not aircraft_type:
        aircraft_type = str(
            convert_aircraft(aircraft_model) or ""
        ).strip().upper()
    if (
        not aircraft_type
        or aircraft_type == "XXXX"
        or aircraft_type not in known_aircraft_types
    ):
        log.warning(
            "Could not create SimBrief link: no catalogued ICAO type found for aircraft model %r.",
            aircraft_model,
        )
        return None

    return simbrief_service.generate_dispatch_link(
        origin=origin,
        destination=destination,
        aircraft_type=aircraft_type,
        callsign=callsign,
    )


def _simbrief_assignment_lines(bot, aircraft, pilot, routes):
    if not routes:
        return ""

    labeled_routes = [("Departure FPL", routes[0])]
    labeled_routes.extend(
        (
            f"FPL for Connecting route "
            f"{str(_get(route, 'origin_icao') or '???').strip().upper()} -> "
            f"{str(_get(route, 'destination_icao') or '???').strip().upper()}",
            route,
        )
        for route in routes[1:-1]
    )
    if len(routes) > 1:
        labeled_routes.append(("Return FPL", routes[-1]))

    lines = []
    for label, route in labeled_routes:
        link = _simbrief_assignment_link(bot, aircraft, pilot, route)
        if link:
            lines.append(f"[{label}]({link})")

    return "\n".join(lines)


def _flightaware_assignment_link(bot, route):
    simbrief_service = getattr(bot, "simbrief_service", None)
    if simbrief_service is None or not hasattr(simbrief_service, "generate_flightaware_link"):
        return None
    origin = str(_get(route, "origin_icao") or "").strip().upper()
    destination = str(_get(route, "destination_icao") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{4}", origin) or not re.fullmatch(r"[A-Z]{4}", destination):
        return None
    return simbrief_service.generate_flightaware_link(origin=origin, destination=destination)


def _route_leg_blocks(bot, aircraft, pilot, routes):
    if not routes:
        return ""

    blocks = []
    for index, route in enumerate(routes, 1):
        leg_label = "Route leg" if len(routes) == 1 else f"Route leg {index}"
        leg_text = f"**{leg_label}:** {_route_text(route)}"
        links = []
        sb_link = _simbrief_assignment_link(bot, aircraft, pilot, route)
        if sb_link:
            links.append(f"🔗 [SimBrief Flight Plan Generator]({sb_link})")
        fa_link = _flightaware_assignment_link(bot, route)
        if fa_link:
            links.append(f"🔗 [FlightAware Live Flight Tracker]({fa_link})")
        if links:
            leg_text += "\n" + "\n".join(links)
        blocks.append(leg_text)

    return "\n\n".join(blocks)


def _state_label(position):
    labels = {
        0: "Unknown",
        1: "On ground",
        2: "In flight",
        3: "Cancelled",
        4: "Stopped",
        5: "Maintenance",
    }

    raw = _get(position, "state")

    try:
        return labels.get(int(raw), f"Unknown ({raw})")
    except (TypeError, ValueError):
        return str(raw if raw is not None else "Unknown")


def _route_text(route):
    callsign = _get(route, "callsign") or "Callsign unavailable from API"
    origin = _get(route, "origin_icao") or "???"
    destination = _get(route, "destination_icao") or "???"
    return f"**{callsign}** — {origin} → {destination}"


def _sequence(route):
    try:
        return int(_get(route, "sequence", 0))
    except (TypeError, ValueError):
        return 0


def _route_status(route):
    try:
        return int(_get(route, "status"))
    except (TypeError, ValueError):
        return None


def _is_unavailable_status(route):
    return _route_status(route) in {9, 11}


def _is_return_leg(previous, route):
    previous_origin = str(
        _get(previous, "origin_icao", "") or ""
    ).strip().upper()
    previous_destination = str(
        _get(previous, "destination_icao", "") or ""
    ).strip().upper()
    origin = str(_get(route, "origin_icao", "") or "").strip().upper()
    destination = str(
        _get(route, "destination_icao", "") or ""
    ).strip().upper()
    return bool(
        previous_origin
        and previous_destination
        and origin
        and destination
        and previous_origin == destination
        and previous_destination == origin
    )


def _counted_booked_aircraft_ids(schedules, if_user_id):
    """Count aircraft with the pilot's unflown, non-return assigned routes."""
    target_id = str(if_user_id).strip()
    schedules_by_aircraft = {}
    for route in schedules or []:
        aircraft_id = _get(route, "aircraft_id")
        if aircraft_id not in (None, ""):
            schedules_by_aircraft.setdefault(str(aircraft_id), []).append(route)

    booked = set()
    for aircraft_id, aircraft_schedules in schedules_by_aircraft.items():
        ordered = sorted(aircraft_schedules, key=_sequence)
        for index, route in enumerate(ordered):
            if _is_unavailable_status(route) or _route_status(route) in {6, 7}:
                continue
            if not any(
                _crew_user_id(member) == target_id
                for member in (_get(route, "crew", []) or [])
            ):
                continue
            if index and _is_return_leg(ordered[index - 1], route):
                continue
            booked.add(aircraft_id)
            break
    return booked


def _active_schedules(schedules):
    """Deduplicate schedules and remove cancelled or completed routes."""
    by_id = {}
    no_id = []

    for route in sorted(schedules or [], key=_sequence):
        route_id = _get(route, "id")

        if route_id in (None, ""):
            no_id.append(route)
            continue

        key = str(route_id)
        old = by_id.get(key)

        if old is None:
            by_id[key] = route
        elif _is_unavailable_status(route) and not _is_unavailable_status(old):
            by_id[key] = route
        elif _is_unavailable_status(route) == _is_unavailable_status(old):
            if not (_get(old, "crew", []) or []) and (_get(route, "crew", []) or []):
                by_id[key] = route

    return [
        route
        for route in sorted(list(by_id.values()) + no_id, key=_sequence)
        if not _is_unavailable_status(route)
    ]


def _current_assignments_for_pilot(schedules, if_user_id, registration_by_aircraft):
    """Return this pilot's active assignments on aircraft still in the fleet."""
    assignments = {}
    target_user_id = str(if_user_id).strip()
    current_aircraft_ids = set(registration_by_aircraft)

    for route in _active_schedules(schedules):
        if not any(
            _crew_user_id(member) == target_user_id
            for member in (_get(route, "crew", []) or [])
        ):
            continue

        aircraft_id = str(_get(route, "aircraft_id") or "")
        if aircraft_id not in current_aircraft_ids:
            continue

        assignments.setdefault(aircraft_id, []).append(route)

    return assignments


def _schedules_for_aircraft(schedules, aircraft_id):
    """Keep only schedule records belonging to the requested aircraft."""
    expected_id = str(aircraft_id)
    matched = []
    mismatched_count = 0

    for route in schedules or []:
        route_aircraft_id = _get(route, "aircraft_id")
        if str(route_aircraft_id or "") == expected_id:
            matched.append(route)
        else:
            mismatched_count += 1

    if mismatched_count:
        log.warning(
            "Ignoring %d schedule record(s) returned for a different aircraft "
            "while loading aircraft %s",
            mismatched_count,
            expected_id,
        )

    return matched


def _has_active_assignment_for_pilots(schedules, pilot_ids):
    assigned_pilot_ids = {
        str(pilot_id).strip()
        for pilot_id in pilot_ids
        if pilot_id not in (None, "")
    }
    if not assigned_pilot_ids:
        return False

    return any(
        _crew_user_id(member) in assigned_pilot_ids
        for route in schedules or []
        if not _is_unavailable_status(route)
        for member in (_get(route, "crew", []) or [])
    )


def _assigned_schedule_prefix(schedules):
    """Return the index and ID of the last consecutively assigned route."""
    index = 0
    after_id = None
    for route in schedules:
        if not (_get(route, "crew", []) or []):
            break
        after_id = str(_get(route, "id"))
        index += 1
    return index, after_id


def _next_claimable_index(schedules):
    for index, route in enumerate(schedules):
        if not (_get(route, "crew", []) or []):
            return index
    return None


def _connected_routes(first, second):
    destination = str(
        _get(first, "destination_icao", "") or ""
    ).strip().upper()
    origin = str(
        _get(second, "origin_icao", "") or ""
    ).strip().upper()

    return bool(destination and origin and destination == origin)


def _build_connected_route_chains(
    schedules,
    start_index,
    hub_icao,
    max_round_trips=3,
    max_routes=6,
):
    """
    Build consecutive chain options of unassigned routes that end at the airline hub
    or return to base, yielding options for 1, 2, or up to max_round_trips (max 6 legs).

    Returns a list of valid chains: [chain_1_rt, chain_2_rt, chain_3_rt].
    """
    if start_index < 0 or start_index >= len(schedules):
        return []

    if isinstance(hub_icao, str):
        hubs = {hub_icao.strip().upper()}
    else:
        hubs = {
            str(hub).strip().upper()
            for hub in (hub_icao or (DEFAULT_HUB_ICAO,))
            if hub
        }
    routes = []
    chains = []
    previous = None
    start_origin = str(
        _get(schedules[start_index], "origin_icao", "") or ""
    ).strip().upper()
    completed_round_trips = 0

    for route in schedules[start_index:]:
        if len(routes) >= max_routes:
            break

        if _is_unavailable_status(route) or (_get(route, "crew", []) or []):
            break

        origin = str(
            _get(route, "origin_icao", "") or ""
        ).strip().upper()
        destination = str(
            _get(route, "destination_icao", "") or ""
        ).strip().upper()

        if not origin or not destination:
            break

        if previous is not None and not _connected_routes(previous, route):
            break

        routes.append(route)

        is_round_trip_end = (
            destination in hubs
            or destination == start_origin
            or (
                len(routes) % 2 == 0
                and destination
                == str(
                    _get(routes[len(routes) - 2], "origin_icao", "") or ""
                ).strip().upper()
            )
        )

        if is_round_trip_end:
            completed_round_trips += 1
            chains.append(list(routes))
            if completed_round_trips >= max_round_trips or len(routes) >= max_routes:
                break

        previous = route

    if not chains and routes:
        final_dest = str(_get(routes[-1], "destination_icao", "") or "").strip().upper()
        if final_dest in hubs or final_dest == start_origin or len(routes) % 2 == 0:
            chains.append(list(routes))

    return chains


def _build_connected_route_chain(
    schedules,
    start_index,
    hub_icao,
    max_round_trips=3,
    max_routes=6,
):
    chains = _build_connected_route_chains(
        schedules,
        start_index,
        hub_icao,
        max_round_trips=max_round_trips,
        max_routes=max_routes,
    )
    return chains[-1] if chains else []


def _route_ids(routes):
    return [str(_get(route, "id")) for route in routes]


def _route_option_label_chain(routes):
    callsigns = list(dict.fromkeys(
        str(_get(route, "callsign", "") or "").strip()
        for route in routes
        if _get(route, "callsign")
    ))
    if not callsigns:
        callsign_label = "Scheduled route"
    elif len(callsigns) == 1:
        callsign_label = callsigns[0]
    else:
        parts = [re.fullmatch(r"(.*?)(\d+)", callsign) for callsign in callsigns]
        if all(parts) and len({part.group(1) for part in parts if part}) == 1:
            callsign_label = (
                f"{callsigns[0]} (and "
                f"{', '.join(part.group(2) for part in parts[1:])})"
            )
        else:
            callsign_label = f"{callsigns[0]} (and {', '.join(callsigns[1:])})"

    airports = [
        str(_get(routes[0], "origin_icao", "") or "???").strip().upper()
    ]
    airports.extend(
        str(_get(route, "destination_icao", "") or "???").strip().upper()
        for route in routes
    )
    return f"{callsign_label} - {'-'.join(airports)}"[:100]


def _route_start_key(route):
    return (
        str(_get(route, "callsign", "") or "").strip().casefold(),
        str(_get(route, "origin_icao", "") or "").strip().upper(),
        str(_get(route, "destination_icao", "") or "").strip().upper(),
    )


def _route_chain_description(routes):
    return " → ".join(
        str(_get(route, "destination_icao", "") or "???").upper()
        for route in routes
    )


class AircraftCategorySelect(discord.ui.Select):
    def __init__(self, cog, pilot, aircraft):
        self.cog = cog
        self.pilot = pilot
        self.aircraft = aircraft

        available_categories = [
            name
            for name in ("Airbus", "Boeing", "Other", "Qatar Cargo")
            if any(_aircraft_category(a) == name for a in aircraft)
        ]
        if RETIRED_REGISTRATIONS:
            available_categories.append("Retired")

        options = [
            discord.SelectOption(
                label=name,
                description=(
                    "1 retired aircraft"
                    if name == "Retired"
                    else f"{sum(_aircraft_category(a) == name for a in aircraft)} aircraft"
                ),
            )
            for name in available_categories
        ]

        super().__init__(
            placeholder="Choose aircraft type…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction):
        if str(interaction.user.id) != str(self.pilot.get("discordid")):
            await interaction.response.send_message(
                "Only the requesting pilot can use this menu.",
                ephemeral=True,
            )
            return

        category = self.values[0]
        selected = (
            _retired_aircraft()
            if category == "Retired"
            else [
                aircraft
                for aircraft in self.aircraft
                if _aircraft_category(aircraft) == category
            ]
        )

        await interaction.response.edit_message(
            content=(
                f"**{category} aircraft** — choose a registration. "
                "Airline and model are shown."
            ),
            view=AircraftListView(self.cog, self.pilot, selected, category),
        )


class AircraftListSelect(discord.ui.Select):
    def __init__(self, cog, pilot, aircraft, category, page=0):
        self.cog = cog
        self.pilot = pilot
        self.aircraft = aircraft
        self.category = category
        self.page = page

        page_items = aircraft[page * 25:(page + 1) * 25]
        options = [
            discord.SelectOption(
                label=(_registration(item) or "Unknown")[:100],
                description=_model_label(item)[:100],
                value=str(_get(item, "id")),
            )
            for item in page_items
            if _get(item, "id") not in (None, "")
        ]

        super().__init__(
            placeholder=(
                f"Choose {category} registration "
                f"(page {page + 1}/{max(1, (len(aircraft) + 24) // 25)})…"
            ),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction):
        if str(interaction.user.id) != str(self.pilot.get("discordid")):
            await interaction.response.send_message(
                "Only the requesting pilot can use this menu.",
                ephemeral=True,
            )
            return

        aircraft = next(
            (
                item
                for item in self.aircraft
                if str(_get(item, "id")) == self.values[0]
            ),
            None,
        )

        if aircraft is None:
            await interaction.response.send_message(
                "Aircraft not found. Run `/request-flight` again.",
                ephemeral=True,
            )
            return

        if _registration(aircraft) in RETIRED_REGISTRATIONS:
            await interaction.response.send_message(
                "✈️ **A7BFC · Boeing 777F**\n"
                "She was a beauty—every cargo run showed what a 777F could do. "
                "Though she has retired from the fleet, her legacy still flies "
                "on in every aircraft following in her contrail.",
                ephemeral=False,
            )
            return

        await self.cog.show_aircraft_route(interaction, self.pilot, aircraft)


class AircraftListView(discord.ui.View):
    def __init__(self, cog, pilot, aircraft, category, page=0):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)

        self.add_item(
            AircraftListSelect(cog, pilot, aircraft, category, page)
        )

        if page > 0:
            self.add_item(
                AircraftPageButton(
                    cog, pilot, aircraft, category, page - 1, "Previous"
                )
            )

        if (page + 1) * 25 < len(aircraft):
            self.add_item(
                AircraftPageButton(
                    cog, pilot, aircraft, category, page + 1, "Next"
                )
            )

        self.add_item(
            AircraftPageButton(
                cog,
                pilot,
                aircraft,
                category,
                0,
                "Back to categories",
                back=True,
            )
        )


class AircraftPageButton(discord.ui.Button):
    def __init__(
        self,
        cog,
        pilot,
        aircraft,
        category,
        page,
        label,
        back=False,
    ):
        super().__init__(
            label=label,
            style=discord.ButtonStyle.secondary,
        )

        self.cog = cog
        self.pilot = pilot
        self.aircraft = aircraft
        self.category = category
        self.page = page
        self.back = back

    async def callback(self, interaction):
        if str(interaction.user.id) != str(self.pilot.get("discordid")):
            await interaction.response.send_message(
                "Only the requesting pilot can use this menu.",
                ephemeral=True,
            )
            return

        if self.back:
            aircraft = self.cog._aircraft_cache or self.aircraft

            await interaction.response.edit_message(
                content="Choose an aircraft category:",
                view=AircraftSelectView(self.cog, self.pilot, aircraft),
            )
        else:
            await interaction.response.edit_message(
                content=f"**{self.category} aircraft** — choose a registration:",
                view=AircraftListView(
                    self.cog,
                    self.pilot,
                    self.aircraft,
                    self.category,
                    self.page,
                ),
            )


class AircraftSelectView(discord.ui.View):
    def __init__(self, cog, pilot, aircraft):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.add_item(AircraftCategorySelect(cog, pilot, aircraft))


class RouteStartSelect(discord.ui.Select):
    """Let the pilot choose which valid scheduled route chain to request."""

    def __init__(self, cog, pilot, aircraft, schedules, choices, page=0):
        self.cog = cog
        self.pilot = pilot
        self.aircraft = aircraft
        self.schedules = schedules
        self.choices = choices
        self.page = page

        page_items = choices[page * 25:(page + 1) * 25]
        options = []

        is_cargo = is_cargo_registration(_registration(aircraft))
        for start_index, routes in page_items:
            num_legs = len(routes)
            if is_cargo:
                prefix = f"{num_legs} cargo leg(s) · "
            else:
                num_rt = num_legs // 2 if num_legs % 2 == 0 else None
                rt_desc = (
                    f"{num_rt} round trip{'s' if num_rt > 1 else ''}"
                    if num_rt
                    else f"{num_legs} leg{'s' if num_legs > 1 else ''}"
                )
                prefix = f"{rt_desc} ({num_legs} legs) · "

            label = _route_option_label_chain(routes)
            if not is_cargo and num_legs % 2 == 0:
                num_rt = num_legs // 2
                tag = f"[{num_rt} RT] "
                if not label.startswith("["):
                    label = f"{tag}{label}"

            options.append(
                discord.SelectOption(
                    label=label[:100],
                    description=(
                        prefix + _route_chain_description(routes)
                    )[:100],
                    value=f"{start_index}:{len(routes)}",
                )
            )

        super().__init__(
            placeholder=(
                f"Choose your route "
                f"(page {page + 1}/{max(1, (len(choices) + 24) // 25)})…"
            ),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction):
        if str(interaction.user.id) != str(self.pilot.get("discordid")):
            await interaction.response.send_message(
                "Only the requesting pilot can use this menu.",
                ephemeral=True,
            )
            return

        val = str(self.values[0])
        start_index = -1
        leg_count = None
        if ":" in val:
            parts = val.split(":", 1)
            try:
                start_index = int(parts[0])
                leg_count = int(parts[1])
            except (TypeError, ValueError):
                pass
        else:
            try:
                start_index = int(val)
            except (TypeError, ValueError):
                pass

        _debug_log(
            "RouteStartSelect.callback: user=%s raw_value=%r parsed start_index=%s leg_count=%s",
            interaction.user.id,
            self.values[0],
            start_index,
            leg_count,
        )
        if start_index < 0:
            await interaction.response.send_message(
                "Invalid route selection. Run `/request-flight` again.",
                ephemeral=True,
            )
            return

        selected_routes = next(
            (
                routes
                for index, routes in self.choices
                if index == start_index
                and (leg_count is None or len(routes) == leg_count)
            ),
            None,
        )

        if not selected_routes:
            await interaction.response.send_message(
                "That route option is no longer available. Run `/request-flight` again.",
                ephemeral=True,
            )
            return

        await self.cog.show_route_confirmation(
            interaction,
            self.pilot,
            self.aircraft,
            self.schedules,
            start_index,
            selected_routes,
        )


class RouteStartView(discord.ui.View):
    def __init__(
        self,
        cog,
        pilot,
        aircraft,
        schedules,
        choices,
        page=0,
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)

        self.cog = cog
        self.pilot = pilot
        self.aircraft = aircraft
        self.schedules = schedules
        self.choices = choices
        self.page = page

        self._rebuild()

    def _rebuild(self):
        self.clear_items()

        self.add_item(
            RouteStartSelect(
                self.cog,
                self.pilot,
                self.aircraft,
                self.schedules,
                self.choices,
                self.page,
            )
        )

        if self.page > 0:
            previous = discord.ui.Button(
                label="Previous",
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            previous.callback = self.previous_page
            self.add_item(previous)

        if (self.page + 1) * 25 < len(self.choices):
            next_button = discord.ui.Button(
                label="Next",
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            next_button.callback = self.next_page
            self.add_item(next_button)

    async def previous_page(self, interaction):
        if str(interaction.user.id) != str(self.pilot.get("discordid")):
            await interaction.response.send_message(
                "Only the requesting pilot can use this menu.",
                ephemeral=True,
            )
            return

        self.page = max(0, self.page - 1)
        self._rebuild()
        await interaction.response.edit_message(view=self)

    async def next_page(self, interaction):
        if str(interaction.user.id) != str(self.pilot.get("discordid")):
            await interaction.response.send_message(
                "Only the requesting pilot can use this menu.",
                ephemeral=True,
            )
            return

        max_page = max(0, (len(self.choices) - 1) // 25)
        self.page = min(max_page, self.page + 1)
        self._rebuild()
        await interaction.response.edit_message(view=self)


class CopilotCallsignModal(discord.ui.Modal, title="Set Co-pilot"):
    callsign = discord.ui.TextInput(
        label="Co-pilot callsign",
        placeholder="Enter a VA callsign, e.g. QRV133 or 133",
        required=True,
        max_length=50,
    )

    def __init__(self, parent_view):
        super().__init__(timeout=300)
        self.parent_view = parent_view

    async def on_submit(self, interaction):
        view = self.parent_view

        if view.claimed:
            await interaction.response.send_message(
                "This request has already been processed.",
                ephemeral=True,
            )
            return

        value = str(self.callsign.value).strip().upper()

        if not value:
            await interaction.response.send_message(
                "Enter a valid pilot callsign.",
                ephemeral=True,
            )
            return

        callsign = f"QRV{value.zfill(3)}" if value.isdigit() else value
        model = getattr(view.cog.bot, "pilots_model", None)

        if model is None:
            await interaction.response.send_message(
                "Pilot database unavailable. Contact staff.",
                ephemeral=True,
            )
            return

        try:
            copilot = await model.get_pilot_by_callsign(callsign)
        except Exception as exc:

            log.exception("Co-pilot lookup failed for %s", callsign)
            await interaction.response.send_message(
                "Could not look up that callsign. Try again later.",
                ephemeral=True,
            )
            return

        if not copilot:
            await interaction.response.send_message(
                f"No active pilot profile found for `{callsign}`.",
                ephemeral=True,
            )
            return

        copilot_id = str(copilot.get("ifuserid") or "").strip()

        if not copilot_id:
            await interaction.response.send_message(
                f"`{callsign}` has no Infinite Flight user ID in the database.",
                ephemeral=True,
            )
            return

        if copilot_id == view.pilot_if_user_id:
            await interaction.response.send_message(
                "You cannot select yourself as co-pilot.",
                ephemeral=True,
            )
            return

        view.copilot = copilot
        view.copilot_if_user_id = copilot_id
        view.copilot_callsign = str(copilot.get("callsign") or callsign)

        if view.message and view.confirmation_embed:
            embed = view.confirmation_embed.copy()

            for index, field in enumerate(embed.fields):
                if field.name == "Co-pilot":
                    embed.set_field_at(
                        index,
                        name="Co-pilot",
                        value=view.copilot_callsign,
                        inline=False,
                    )
                    break

            view.confirmation_embed = embed

            try:
                await view.message.edit(embed=embed, view=view)
            except Exception as exc:

                log.exception("Could not update confirmation embed")

        confirmation_view = CopilotConfirmationView(view)
        await interaction.response.send_message(
            f"Co-pilot set to **{view.copilot_callsign}**. Confirm to continue.",
            ephemeral=True,
            view=confirmation_view,
        )
        confirmation_view.message = await interaction.original_response()


class ClaimRouteView(discord.ui.View):
    def __init__(
        self,
        cog,
        pilot,
        aircraft,
        schedule,
        pilot_if_user_id,
        routes_to_assign,
    ):
        super().__init__(timeout=300)

        self.cog = cog
        self.pilot = pilot
        self.aircraft = aircraft
        self.schedule = schedule
        self.pilot_if_user_id = str(pilot_if_user_id)
        self.routes_to_assign = list(routes_to_assign)

        self.claimed = False
        self.copilot = None
        self.copilot_if_user_id = None
        self.copilot_callsign = None
        self.message = None
        self.confirmation_embed = None

    async def on_timeout(self):
        if self.claimed or self.message is None:
            return
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(
                content="This flight request expired. Run `/request-flight` again.",
                view=self,
            )
        except discord.HTTPException:
            log.exception("Could not disable expired route confirmation")

    async def interaction_check(self, interaction):
        if str(interaction.user.id) != str(self.pilot.get("discordid")):
            await interaction.response.send_message(
                "Only the requesting pilot can confirm this flight.",
                ephemeral=True,
            )
            return False

        return True

    @discord.ui.button(
        label="Set Co-pilot",
        style=discord.ButtonStyle.primary,
        row=1,
    )
    async def set_copilot(self, interaction, button):
        if self.claimed:
            await interaction.response.send_message(
                "This request has already been processed.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(CopilotCallsignModal(self))

    @discord.ui.button(
        label="Confirm & Assign Listed Routes",
        style=discord.ButtonStyle.success,
        row=0,
    )
    async def confirm(self, interaction, button):
        if self.claimed:
            await interaction.response.send_message(
                "This request has already been processed.",
                ephemeral=True,
            )
            return

        self.claimed = True

        for child in self.children:
            child.disabled = True

        if interaction.response.is_done():
            await interaction.edit_original_response(view=None)
        else:
            await interaction.response.edit_message(view=self)
        if (
            self.message
            and interaction.message
            and self.message.id != interaction.message.id
        ):
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                log.exception("Could not disable the original route confirmation")

        assigned = []
        failed_route = None
        schedule_order_note = ""
        registration = _registration(self.aircraft)
        _debug_log(
            "ClaimRouteView.confirm: triggered by discord_user=%s pilot_if_user_id=%s copilot_if_user_id=%s aircraft=%s routes_to_assign=%s",
            interaction.user.id,
            self.pilot_if_user_id,
            self.copilot_if_user_id,
            registration,
            _route_ids(self.routes_to_assign),
        )
        hub = _aircraft_hub(self.aircraft)
        hubs = _aircraft_hubs(self.aircraft)
        airline = _airline_name(self.aircraft)
        cargo_aircraft = is_cargo_registration(registration)

        await self.cog._booking_lock.acquire()
        try:
            manager = getattr(self.cog.bot, "if_live_manager", None)

            if manager is None:
                raise RuntimeError(
                    "Infinite Flight Live manager is not initialized"
                )

            with if_live_context("RequestFlight.confirm", RequestPriority.HIGH):
                async with await manager.get_client(
                    TOKEN_OWNER_ID,
                    caller="RequestFlight.confirm",
                    priority=RequestPriority.HIGH,
                ) as client:
                    aircraft_id = str(_get(self.aircraft, "id"))

                    try:
                        organization_schedules = (
                            await self.cog.get_organization_schedules(client)
                        )
                    except Exception as exc:

                        log.exception(
                            "Could not verify organization-wide aircraft bookings"
                        )
                        await interaction.edit_original_response(
                            content=(
                                "I couldn't verify your current aircraft bookings, "
                                "so nothing was assigned. Please try again shortly."
                            ),
                            embed=None,
                            view=None,
                        )
                        return

                    pilot_bookings, pilot_ready = await self.cog.booked_aircraft_ids(
                        client,
                        self.pilot_if_user_id,
                        schedules=organization_schedules,
                    )

                    if len(pilot_bookings - {aircraft_id}) >= MAX_BOOKED_AIRCRAFT:
                        _debug_log(
                            "ClaimRouteView.confirm: pilot %s reached booking limit %d/%d (%s)",
                            self.pilot_if_user_id,
                            len(pilot_bookings - {aircraft_id}),
                            MAX_BOOKED_AIRCRAFT,
                            sorted(pilot_bookings),
                        )
                        await interaction.edit_original_response(
                            content=(
                                "⛔ **Aircraft booking limit reached.** You already have "
                                f"{MAX_BOOKED_AIRCRAFT} other aircraft with unflown outbound routes assigned. "
                                "Flights that have taken off and return legs do not count. "
                                "Contact a Live Admin if you believe this is incorrect."
                            ),
                            embed=None,
                            view=None,
                        )
                        return

                    if not pilot_ready:
                        log.warning(
                            "Booking check for pilot %s is incomplete; continuing with "
                            "known cached assignments. Global booking limit is not guaranteed.",
                            self.pilot_if_user_id,
                        )

                    if self.copilot_if_user_id:
                        copilot_bookings, copilot_ready = (
                            await self.cog.booked_aircraft_ids(
                                client,
                                self.copilot_if_user_id,
                                schedules=organization_schedules,
                            )
                        )

                        if len(copilot_bookings - {aircraft_id}) >= MAX_BOOKED_AIRCRAFT:
                            await interaction.edit_original_response(
                                content=(
                                    "⛔ **Co-pilot aircraft booking limit reached.** "
                                    f"{self.copilot_callsign} already has {MAX_BOOKED_AIRCRAFT} other aircraft "
                                    "with unflown outbound routes assigned. Flights that "
                                    "have taken off and return legs do not count. Choose "
                                    "another co-pilot or contact a Live Admin."
                                ),
                                embed=None,
                                view=None,
                            )
                            return

                        if not copilot_ready:
                            log.warning(
                                "Booking check for co-pilot %s is incomplete; continuing "
                                "with known cached assignments.",
                                self.copilot_if_user_id,
                            )

                    schedules = _schedules_for_aircraft(
                        _active_schedules(
                            await self.cog.get_schedules(
                                client,
                                aircraft_id,
                                force=False,
                                fresh_window=15.0,
                            )
                        ),
                        aircraft_id,
                    )

                    if not schedules:
                        await interaction.edit_original_response(
                            content=(
                                f"{registration} has no active scheduled "
                                f"{'cargo ' if cargo_aircraft else ''}routes. "
                                "Contact a Live Admin."
                            ),
                            embed=None,
                            view=None,
                        )
                        return

                    current_first = next(
                        (
                            route
                            for route in schedules
                            if str(_get(route, "id")) == str(_get(self.schedule, "id"))
                        ),
                        None,
                    )

                    if (
                        current_first is None
                        or _is_unavailable_status(current_first)
                        or (_get(current_first, "crew", []) or [])
                    ):
                        await interaction.edit_original_response(
                            content=(
                                "The route you selected is no longer available. "
                                "Nothing was assigned; run `/request-flight` again."
                            ),
                            embed=None,
                            view=None,
                        )
                        return

                    if cargo_aircraft and _has_active_assignment_for_pilots(
                        schedules,
                        (self.pilot_if_user_id, self.copilot_if_user_id),
                    ):
                        await interaction.edit_original_response(
                            content=(
                                f"**{registration} cargo routes are booked two legs at "
                                "a time.** Finish your currently assigned cargo leg(s) "
                                "before booking the next pair."
                            ),
                            embed=None,
                            view=None,
                        )
                        return

                    start_index = next(
                        (
                            index
                            for index, route in enumerate(schedules)
                            if str(_get(route, "id")) == str(_get(self.schedule, "id"))
                        ),
                        -1,
                    )

                    valid_chains = (
                        [_build_cargo_route_chain(schedules, start_index)]
                        if cargo_aircraft
                        else _build_connected_route_chains(
                            schedules,
                            start_index,
                            hubs,
                        )
                    )

                    target_ids = _route_ids(self.routes_to_assign)
                    matched_chain = next(
                        (
                            chain
                            for chain in valid_chains
                            if _route_ids(chain) == target_ids
                        ),
                        None,
                    )

                    if not matched_chain:
                        _debug_log(
                            "ClaimRouteView.confirm: matched_chain not found! target_ids=%s valid_chains=%s",
                            target_ids,
                            [_route_ids(c) for c in valid_chains],
                        )
                        if cargo_aircraft:
                            changed_route_message = (
                                "The selected cargo legs changed or are no longer "
                                "available. Nothing was assigned; run `/request-flight` "
                                "again."
                            )
                        else:
                            changed_route_message = (
                                "The selected route chain changed or no longer returns "
                                f"to the airline hub ({hub}). Nothing was assigned; "
                                "run `/request-flight` again."
                            )
                        await interaction.edit_original_response(
                            content=changed_route_message,
                            embed=None,
                            view=None,
                        )
                        return

                    insertion_index, after_id = _assigned_schedule_prefix(schedules)
                    route_ids = _route_ids(matched_chain)
                    _debug_log(
                        "ClaimRouteView.confirm: aircraft=%s (%s) matched_chain=%s insertion_index=%s after_id=%s",
                        registration,
                        aircraft_id,
                        route_ids,
                        insertion_index,
                        after_id,
                    )
                    already_positioned = (
                        _route_ids(
                            schedules[
                                insertion_index : insertion_index + len(route_ids)
                            ]
                        )
                        == route_ids
                    )

                    if not already_positioned:
                        next_after_id = after_id
                        reordered_count = 0
                        for route_id in route_ids:
                            try:
                                reordered = await client.reorder_schedules(
                                    aircraft_id,
                                    route_id,
                                    after_id=next_after_id,
                                )
                            except Exception as exc:

                                log.exception(
                                    "Could not reorder schedule %s for aircraft %s",
                                    route_id,
                                    aircraft_id,
                                )
                                partial_reorder_note = (
                                    f" Up to {reordered_count + 1} route(s) may already "
                                    "have moved; check the schedule before retrying."
                                    if reordered_count
                                    else ""
                                )
                                await interaction.edit_original_response(
                                    content=(
                                        "I couldn't move the selected route chain beneath "
                                        "the already-assigned routes. Nothing was assigned;"
                                        f"{partial_reorder_note} please contact a Live Admin."
                                    ),
                                    embed=None,
                                    view=None,
                                )
                                return

                            if not reordered:
                                log.warning(
                                    "Infinite Flight did not reorder schedule %s "
                                    "for aircraft %s.",
                                    route_id,
                                    aircraft_id,
                                )
                                partial_reorder_note = (
                                    f" Up to {reordered_count} route(s) may already have "
                                    "moved; check the schedule before retrying."
                                    if reordered_count
                                    else ""
                                )
                                await interaction.edit_original_response(
                                    content=(
                                        "Infinite Flight rejected the schedule reorder. "
                                        "Nothing was assigned;"
                                        f"{partial_reorder_note} please contact a Live Admin."
                                    ),
                                    embed=None,
                                    view=None,
                                )
                                return
                            next_after_id = route_id
                            reordered_count += 1

                        self.cog._schedule_cache.pop(aircraft_id, None)
                        try:
                            reordered_schedules = _active_schedules(
                                await self.cog.get_schedules(
                                    client,
                                    aircraft_id,
                                    force=True,
                                )
                            )
                        except Exception as exc:

                            log.exception(
                                "Could not verify reordered schedules for aircraft %s",
                                aircraft_id,
                            )
                            await interaction.edit_original_response(
                                content=(
                                    "The schedule reorder was requested, but I couldn't "
                                    "verify the new order. Nothing was assigned; please "
                                    "check the aircraft schedule before retrying."
                                ),
                                embed=None,
                                view=None,
                            )
                            return

                        verified_index, _ = _assigned_schedule_prefix(
                            reordered_schedules
                        )
                        if (
                            _route_ids(
                                reordered_schedules[
                                    verified_index : verified_index + len(route_ids)
                                ]
                            )
                            != route_ids
                        ):
                            log.error(
                                "Schedule reorder verification failed for aircraft %s",
                                aircraft_id,
                            )
                            await interaction.edit_original_response(
                                content=(
                                    "Infinite Flight did not place the selected routes "
                                    "beneath the already-assigned routes. Nothing was "
                                    "assigned; please contact a Live Admin."
                                ),
                                embed=None,
                                view=None,
                            )
                            return

                    schedule_order_note = (
                        "The selected route chain is beneath all consecutive "
                        "already-assigned routes."
                    )

                    _debug_log(
                        "ClaimRouteView.confirm: starting crew assignment loop for %d route(s) on %s (pilot=%s, copilot=%s)",
                        len(matched_chain),
                        registration,
                        self.pilot_if_user_id,
                        self.copilot_if_user_id,
                    )
                    for current in matched_chain:
                        failed_route = current

                        if _is_unavailable_status(current) or (_get(current, "crew", []) or []):
                            break

                        if assigned and not _connected_routes(assigned[-1], current):
                            break

                        if len(assigned) >= len(self.routes_to_assign):
                            break

                        _debug_log(
                            "ClaimRouteView.confirm: assigning captain %s to route %s",
                            self.pilot_if_user_id,
                            _get(current, "id"),
                        )
                        updated = await client.assign_crew(
                            str(_get(current, "id")),
                            self.pilot_if_user_id,
                            0,
                        )

                        crew = _get(updated, "crew", []) or []

                        if not any(
                            _crew_user_id(member) == self.pilot_if_user_id
                            for member in crew
                        ):
                            try:
                                refreshed = _active_schedules(
                                    await self.cog.get_schedules(
                                        client,
                                        aircraft_id,
                                        force=True,
                                    )
                                )
                            except Exception as exc:

                                log.exception(
                                    "Could not verify pilot assignment for route %s",
                                    _get(current, "id"),
                                )
                                break

                            match = next(
                                (
                                    item
                                    for item in refreshed
                                    if str(_get(item, "id")) == str(_get(current, "id"))
                                ),
                                None,
                            )

                            crew = _get(match, "crew", []) or [] if match else []

                        pilot_assigned = any(
                            _crew_user_id(member) == self.pilot_if_user_id
                            for member in crew
                        )

                        if not pilot_assigned:
                            _debug_log(
                                "ClaimRouteView.confirm: pilot %s NOT confirmed in crew for route %s (crew=%s)",
                                self.pilot_if_user_id,
                                _get(current, "id"),
                                crew,
                            )
                            break

                        if self.copilot_if_user_id:
                            _debug_log(
                                "ClaimRouteView.confirm: assigning co-pilot %s to route %s",
                                self.copilot_if_user_id,
                                _get(current, "id"),
                            )
                            updated = await client.assign_crew(
                                str(_get(current, "id")),
                                self.copilot_if_user_id,
                                1,
                            )

                            crew = _get(updated, "crew", []) or []

                            if not any(
                                _crew_user_id(member) == self.copilot_if_user_id
                                for member in crew
                            ):
                                try:
                                    refreshed = _active_schedules(
                                        await self.cog.get_schedules(
                                            client,
                                            aircraft_id,
                                            force=True,
                                        )
                                    )
                                except Exception as exc:

                                    log.exception(
                                        "Could not verify co-pilot assignment for route %s",
                                        _get(current, "id"),
                                    )
                                    break

                                match = next(
                                    (
                                        item
                                        for item in refreshed
                                        if str(_get(item, "id")) == str(_get(current, "id"))
                                    ),
                                    None,
                                )

                                crew = _get(match, "crew", []) or [] if match else []

                            if not (
                                any(
                                    _crew_user_id(member) == self.pilot_if_user_id
                                    for member in crew
                                )
                                and any(
                                    _crew_user_id(member) == self.copilot_if_user_id
                                    for member in crew
                                )
                            ):
                                log.error(
                                    "Could not verify both pilots on route %s",
                                    _get(current, "id"),
                                )
                                break

                        assigned.append(current)
                        failed_route = None

                        if len(assigned) >= len(self.routes_to_assign):
                            break

                    self.cog._schedule_cache.pop(aircraft_id, None)

            if not assigned:
                _debug_log(
                    "ClaimRouteView.confirm: no routes assigned for aircraft=%s pilot=%s",
                    registration,
                    self.pilot_if_user_id,
                )
                await interaction.edit_original_response(
                    content=(
                        "I couldn't verify any route assignments. Contact a Live Admin "
                        "before retrying, especially if a pilot may have been partially assigned."
                    ),
                    embed=None,
                    view=None,
                )
                return

            route_lines = "\n".join(_route_text(route) for route in assigned)
            pilot_name = self.pilot.get(
                "callsign",
                interaction.user.display_name,
            )
            simbrief_lines = _simbrief_assignment_lines(
                self.cog.bot,
                self.aircraft,
                self.pilot,
                assigned,
            )
            copilot_line = ""

            if self.copilot:
                discord_id = (
                    self.copilot.get("discordid")
                    or self.copilot.get("discord_id")
                )
                mention = (
                    f"<@{discord_id}>"
                    if discord_id
                    else f"**{self.copilot_callsign}**"
                )
                copilot_line = (
                    f"Co-pilot: {mention} · **{self.copilot_callsign}**\n"
                )

            leg_blocks = _route_leg_blocks(
                self.cog.bot,
                self.aircraft,
                self.pilot,
                assigned,
            )

            dispatch_message = (
                f"✅ **Flight assignment confirmation**\n"
                f"Pilot: **{pilot_name}**\n"
                f"{copilot_line}"
                f"Aircraft: **{registration}** ({_model_label(self.aircraft)})\n"
                + (
                    ""
                    if cargo_aircraft
                    else f"Airline hub: **{airline} · {hub}**\n"
                )
                + f"\n{leg_blocks}\n\n"
                + f"Schedule: {schedule_order_note}\n\n"

                + f"**Rules**\n{FLIGHT_RULES}"
            )

            dm_sent = False
            try:
                _debug_log("ClaimRouteView.confirm: sending dispatch DM to pilot %s (len=%d)", interaction.user.id, len(dispatch_message))
                await _send_dm_chunks(interaction.user, dispatch_message, suppress_embeds=True)
                _debug_log("ClaimRouteView.confirm: dispatch DM sent to pilot %s", interaction.user.id)
                # (chunked DM sent above)

                _ = (True,
                )
                dm_sent = True
            except (discord.Forbidden, discord.HTTPException) as dm_exc:
                _debug_log(
                    "ClaimRouteView.confirm: pilot DM failed for %s: %s: %s",
                    interaction.user.id,
                    type(dm_exc).__name__,
                    dm_exc,
                )
                log.warning("Could not send flight dispatch DM to pilot %s", interaction.user.id)

            if self.copilot:
                copilot_discord_id = (
                    self.copilot.get("discordid")
                    or self.copilot.get("discord_id")
                )
                if copilot_discord_id and str(copilot_discord_id).isdigit():
                    try:
                        copilot_user = self.cog.bot.get_user(int(copilot_discord_id))
                        if copilot_user is None:
                            copilot_user = await self.cog.bot.fetch_user(int(copilot_discord_id))
                        if copilot_user:
                            _debug_log("ClaimRouteView.confirm: sending dispatch DM to co-pilot %s (len=%d)", copilot_discord_id, len(dispatch_message))
                            await _send_dm_chunks(copilot_user, dispatch_message, suppress_embeds=True)
                            _debug_log("ClaimRouteView.confirm: dispatch DM sent to co-pilot %s", copilot_discord_id)
            
                            _ = (True,
                            )
                    except (discord.Forbidden, discord.HTTPException) as dm_exc:
                        _debug_log(
                            "ClaimRouteView.confirm: co-pilot DM failed for %s: %s: %s",
                            copilot_discord_id,
                            type(dm_exc).__name__,
                            dm_exc,
                        )
                        log.warning("Could not send flight dispatch DM to co-pilot %s", copilot_discord_id)

            if failed_route is not None:
                result = (
                    f"⚠️ **Flight partially assigned to <@{interaction.user.id}>!** "
                    f"{len(assigned)} route(s) were assigned, but the next route "
                    "couldn't be confirmed. Contact staff before retrying."
                )
            elif dm_sent:
                result = (
                    f"✅ **Flight assigned to <@{interaction.user.id}>!** "
                    f"Aircraft: **{registration}** ({len(assigned)} route(s)). "
                    "Dispatch briefing, SimBrief, and FlightAware links have been sent to your **DMs**."
                )
            else:
                result = (
                    f"✅ **Flight assigned to <@{interaction.user.id}>!** "
                    f"Aircraft: **{registration}** ({len(assigned)} route(s)). "
                    "⚠️ Could not send your dispatch briefing via DM (your DMs appear to be closed). "
                    "Please enable direct messages to receive dispatch briefings."
                )

            if interaction.channel is not None:
                try:
                    await interaction.channel.send(
                        result,
                        allowed_mentions=discord.AllowedMentions(
                            users=True,
                            roles=False,
                            everyone=False,
                        ),
                    )
                except discord.HTTPException:
                    pass

            await interaction.edit_original_response(
                content=result,
                embed=None,
                view=None,
            )

        except Exception as exc:

            log.exception("Failed to assign Infinite Flight schedule crew")
            _debug_log(
                "ClaimRouteView.confirm: exception (aircraft=%s, pilot=%s, assigned=%d)",
                registration,
                self.pilot_if_user_id,
                len(assigned),
                exc=exc,
            )

            if isinstance(exc, IFLiveRateLimitError):
                message = (
                    f"⚠️ {len(assigned)} route(s) may have been assigned before Infinite Flight rate-limited requests. "
                    "Check your schedule before retrying."
                    if assigned
                    else (
                        "⏳ Infinite Flight Live is temporarily rate-limited. "
                        f"Please wait a moment and try again. ({exc})"
                    )
                )
            else:
                message = (
                    f"⚠️ {len(assigned)} route(s) may have been assigned. Check the schedule "
                    "and contact a Live Admin before retrying."
                    if assigned
                    else (
                        "There was an error while assigning the flight. "
                        "Contact a Live Admin before retrying."
                    )
                )

            try:
                await interaction.edit_original_response(
                    content=message,
                    embed=None,
                    view=None,
                )
            except Exception as exc:

                log.exception("Could not update assignment response")
        finally:
            self.cog._booking_lock.release()

    @discord.ui.button(
        label="Cancel",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def cancel(self, interaction, button):
        if self.claimed:
            await interaction.response.send_message(
                "This request has already been processed.",
                ephemeral=True,
            )
            return

        self.claimed = True

        for child in self.children:
            child.disabled = True

        await interaction.response.edit_message(
            content="Flight request cancelled.",
            embed=None,
            view=self,
        )
        if (
            self.message
            and interaction.message
            and self.message.id != interaction.message.id
        ):
            try:
                await self.message.edit(
                    content="Flight request cancelled.",
                    embed=None,
                    view=self,
                )
            except discord.HTTPException:
                log.exception("Could not update the original route confirmation")


class CopilotConfirmationView(discord.ui.View):
    def __init__(self, claim_view):
        super().__init__(timeout=300)
        self.claim_view = claim_view
        self.message = None

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(
                content="This flight confirmation expired. Run `/request-flight` again.",
                view=self,
            )
        except discord.HTTPException:
            log.exception("Could not disable expired co-pilot confirmation")

    async def interaction_check(self, interaction):
        if str(interaction.user.id) != str(self.claim_view.pilot.get("discordid")):
            await interaction.response.send_message(
                "Only the requesting pilot can confirm this flight.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(
        label="Confirm & Assign",
        style=discord.ButtonStyle.success,
    )
    async def confirm(self, interaction, button):
        if self.claim_view.claimed:
            await interaction.response.send_message(
                "This request has already been processed.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        await self.claim_view.confirm.callback(interaction)

    @discord.ui.button(
        label="Cancel",
        style=discord.ButtonStyle.secondary,
    )
    async def cancel(self, interaction, button):
        if self.claim_view.claimed:
            await interaction.response.send_message(
                "This request has already been processed.",
                ephemeral=True,
            )
            return
        await self.claim_view.cancel.callback(interaction)


class RequestFlightCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

        self._aircraft_cache = None
        self._aircraft_cache_at = 0.0
        self._aircraft_cache_lock = asyncio.Lock()

        self._schedule_cache = {}
        self._schedule_locks = {}
        self._booking_lock = asyncio.Lock()

    async def get_organization_schedules(self, client, force=False):
        """Fetch every organization schedule using shared LiveFleetService cache."""
        manager = getattr(self.bot, "if_live_manager", None)
        live_fleet_svc = getattr(manager, "fleet_service", None) if manager else None
        if live_fleet_svc is not None and hasattr(live_fleet_svc, "_get_organization_schedules"):
            try:
                return list(await live_fleet_svc._get_organization_schedules(client, ORG_ID, force=force) or [])
            except IFLiveRateLimitError:
                cached_snap = getattr(live_fleet_svc, "_cached_snapshot", None)
                if cached_snap is not None and getattr(cached_snap, "all_schedules", None) is not None:
                    return list(cached_snap.all_schedules)
                cached_list = getattr(live_fleet_svc, "_schedules", None)
                if cached_list is not None:
                    return list(cached_list)
                raise

        schedules = []
        page_number = 1
        total_pages = 1

        while page_number <= total_pages:
            page = await client.list_organization_schedules(
                ORG_ID,
                page=page_number,
                page_size=100,
            )
            if page is None or not hasattr(page, "items"):
                raise RuntimeError(
                    "Infinite Flight returned an invalid organization schedule page"
                )

            schedules.extend(page.items or [])
            try:
                total_pages = max(1, int(page.total_pages or 1))
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    "Infinite Flight returned an invalid organization page count"
                ) from exc
            page_number += 1

        return schedules

    async def _get_fleet(self, client, force=False):
        """Fetch VA fleet from shared LiveFleetService cache and enrich with DB models."""
        now = time.monotonic()

        if (
            not force
            and self._aircraft_cache is not None
            and now - self._aircraft_cache_at < FLEET_CACHE_SECONDS
        ):
            return self._aircraft_cache

        async with self._aircraft_cache_lock:
            now = time.monotonic()

            if (
                not force
                and self._aircraft_cache is not None
                and now - self._aircraft_cache_at < FLEET_CACHE_SECONDS
            ):
                return self._aircraft_cache

            manager = getattr(self.bot, "if_live_manager", None)
            live_fleet_svc = getattr(manager, "fleet_service", None) if manager else None

            fleet = None
            if not force and live_fleet_svc is not None:
                cached_snap = getattr(live_fleet_svc, "_cached_snapshot", None)
                snap_at = float(getattr(live_fleet_svc, "_snapshot_created_at", 0.0) or 0.0)
                if cached_snap is not None and snap_at > 0.0 and (now - snap_at < FLEET_CACHE_SECONDS):
                    fleet = list(getattr(cached_snap, "fleet_list", None) or [])

            if fleet is None:
                try:
                    if live_fleet_svc is not None and hasattr(live_fleet_svc, "_get_fleet_list"):
                        fleet = await live_fleet_svc._get_fleet_list(client, ORG_ID, force=force)
                    else:
                        fleet = await client.list_organization_aircraft(ORG_ID)
                except IFLiveRateLimitError:
                    if live_fleet_svc is not None:
                        cached_snap = getattr(live_fleet_svc, "_cached_snapshot", None)
                        if cached_snap is not None and getattr(cached_snap, "fleet_list", None):
                            fleet = list(cached_snap.fleet_list)
                        elif getattr(live_fleet_svc, "_fleet_list", None):
                            fleet = list(live_fleet_svc._fleet_list)
                    if fleet is None and self._aircraft_cache is not None:
                        return self._aircraft_cache
                    if fleet is None:
                        raise

            self._aircraft_cache = [
                aircraft
                for aircraft in (fleet or [])
                if _registration(aircraft) not in RETIRED_REGISTRATIONS
                and _get(aircraft, "id") not in (None, "")
            ]
            fleet_service = getattr(self.bot, "fleet_service", None)
            if fleet_service is not None:
                try:
                    await fleet_service.enrich_fleet(self._aircraft_cache)
                except Exception:
                    log.exception(
                        "Could not enrich request-flight aircraft with VA database models."
                    )

            self._aircraft_cache_at = time.monotonic()
            return self._aircraft_cache

    def _schedules_from_shared_cache(self, aircraft_id: str, max_age_seconds: float) -> list | None:
        """Read schedules for a single aircraft from LiveFleetService bulk cache when fresh."""
        manager = getattr(self.bot, "if_live_manager", None)
        live_fleet_svc = getattr(manager, "fleet_service", None) if manager else None
        if live_fleet_svc is None:
            return None

        now = time.monotonic()
        shared_schedules = getattr(live_fleet_svc, "_schedules", None)
        shared_at = float(getattr(live_fleet_svc, "_schedules_fetched_at", 0.0) or 0.0)
        if shared_schedules is not None and shared_at > 0.0 and (now - shared_at) < max_age_seconds:
            return [
                sch for sch in shared_schedules
                if str(_get(sch, "aircraft_id") or "") == aircraft_id
            ]
        return None

    async def get_schedules(self, client, aircraft_id, force=False, fresh_window=SCHEDULE_CACHE_SECONDS):
        """Get schedules using shared LiveFleetService cache, local cache, and global cooldown."""
        aircraft_id = str(aircraft_id)
        now = time.monotonic()

        if not force:
            shared_hit = self._schedules_from_shared_cache(aircraft_id, float(fresh_window))
            if shared_hit is not None:
                self._schedule_cache[aircraft_id] = (now, shared_hit)
                return shared_hit

        cached = self._schedule_cache.get(aircraft_id)
        if (
            cached
            and not force
            and now - cached[0] < float(fresh_window)
        ):
            return cached[1]

        manager = getattr(self.bot, "if_live_manager", None)
        if manager is not None and hasattr(manager, "cooldown_remaining_seconds"):
            cooldown_rem = manager.cooldown_remaining_seconds()
            if cooldown_rem > 0:
                if cached:
                    return cached[1]
                shared_fallback = self._schedules_from_shared_cache(aircraft_id, 3600.0)
                if shared_fallback is not None:
                    return shared_fallback
                raise RuntimeError(
                    f"Infinite Flight API cooldown is active for about {int(cooldown_rem) + 1} more seconds, "
                    "and this aircraft has no cached schedule."
                )

        lock = self._schedule_locks.setdefault(
            aircraft_id,
            asyncio.Lock(),
        )

        async with lock:
            now = time.monotonic()
            if not force:
                shared_hit = self._schedules_from_shared_cache(aircraft_id, float(fresh_window))
                if shared_hit is not None:
                    self._schedule_cache[aircraft_id] = (now, shared_hit)
                    return shared_hit

            cached = self._schedule_cache.get(aircraft_id)
            if (
                cached
                and not force
                and now - cached[0] < float(fresh_window)
            ):
                return cached[1]

            if manager is not None and hasattr(manager, "cooldown_remaining_seconds"):
                cooldown_rem = manager.cooldown_remaining_seconds()
                if cooldown_rem > 0:
                    if cached:
                        return cached[1]
                    raise RuntimeError(
                        f"Infinite Flight API cooldown is active for about {int(cooldown_rem) + 1} more seconds."
                    )

            try:
                schedules = await client.list_aircraft_schedules(aircraft_id)
            except Exception as exc:
                _debug_log("get_schedules failed for aircraft_id=%s", aircraft_id, exc=exc)
                error_name = type(exc).__name__.lower()
                error_text = str(exc)
                if "ratelimit" in error_name or "429" in error_text or "cooldown" in error_text.lower():
                    if cached:
                        return cached[1]
                    shared_fallback = self._schedules_from_shared_cache(aircraft_id, 3600.0)
                    if shared_fallback is not None:
                        return shared_fallback
                raise

            schedules = list(schedules or [])
            self._schedule_cache[aircraft_id] = (
                time.monotonic(),
                schedules,
            )
            return schedules

    async def booked_aircraft_ids(self, client, if_user_id, schedules=None):
        """Return aircraft with unflown outbound assignments using organization schedule snapshot."""
        if schedules is None:
            schedules = await self.get_organization_schedules(client)
        return _counted_booked_aircraft_ids(schedules, if_user_id), True

    @app_commands.command(
        name="current-assignments",
        description="View your currently assigned aircraft and routes",
    )
    async def current_assignments(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)

        if not ORG_ID:
            await interaction.followup.send(
                "The bot is missing `IF_ORGANIZATION_ID`.",
                ephemeral=True,
            )
            return

        pilots_model = getattr(self.bot, "pilots_model", None)
        manager = getattr(self.bot, "if_live_manager", None)
        if pilots_model is None or manager is None:
            await interaction.followup.send(
                "Pilot database or Infinite Flight services are unavailable. Contact staff.",
                ephemeral=True,
            )
            return

        try:
            pilot = await pilots_model.get_pilot_by_discord_id(
                str(interaction.user.id)
            )
            if not pilot:
                await interaction.followup.send(
                    "No active pilot profile is linked to your Discord account.",
                    ephemeral=True,
                )
                return

            if_user_id = str(pilot.get("ifuserid") or "").strip()
            if not if_user_id:
                await interaction.followup.send(
                    "Your pilot profile has no Infinite Flight user ID. Contact staff to update it.",
                    ephemeral=True,
                )
                return

            with if_live_context("RequestFlight.current_assignments", RequestPriority.HIGH):
                async with await manager.get_client(
                    TOKEN_OWNER_ID,
                    caller="RequestFlight.current_assignments",
                    priority=RequestPriority.HIGH,
                ) as client:
                    schedules = await self.get_organization_schedules(client)
                    fleet = await self._get_fleet(client)

            registration_by_aircraft = {
                str(_get(aircraft, "id")): _registration(aircraft)
                for aircraft in fleet
                if _get(aircraft, "id") not in (None, "")
            }
            assignments = _current_assignments_for_pilot(
                schedules,
                if_user_id,
                registration_by_aircraft,
            )

            if not assignments:
                await interaction.followup.send(
                    "You have no current aircraft assignments.",
                    ephemeral=True,
                )
                return

            status_labels = {
                0: "Scheduled",
                1: "Scheduled",
                2: "Scheduled",
                3: "Scheduled",
                4: "Scheduled",
                5: "Scheduled",
                6: "In flight",
                7: "Diverted",
                10: "Taxiing",
            }
            embed = discord.Embed(
                title=f"Current assignments · {pilot.get('callsign', 'Pilot')}",
                description=(
                    f"You have **{len(assignments)} distinct aircraft** assigned. "
                    "Connected routes on the same aircraft count as one booking."
                ),
                color=discord.Color.blue(),
            )

            for aircraft_id, routes in sorted(
                assignments.items(),
                key=lambda item: registration_by_aircraft.get(item[0], item[0]),
            )[:25]:
                registration = (
                    registration_by_aircraft.get(aircraft_id) or "Aircraft"
                )
                route_lines = []
                for route in routes:
                    try:
                        status = int(_get(route, "status"))
                    except (TypeError, ValueError):
                        status = None
                    status_label = status_labels.get(status, "Active")
                    route_lines.append(
                        f"• **{_get(route, 'callsign') or 'Callsign unavailable'}** "
                        f"{_get(route, 'origin_icao') or '???'} → "
                        f"{_get(route, 'destination_icao') or '???'} "
                        f"· {status_label}"
                    )

                value = "\n".join(route_lines)
                if len(value) > 1024:
                    value = value[:1000].rsplit("\n", 1)[0] + "\n… more routes omitted"
                embed.add_field(
                    name=f"{registration} · {_airline_name({'registration': registration})}",
                    value=value,
                    inline=False,
                )

            if len(assignments) > 25:
                embed.set_footer(
                    text=f"Showing 25 of {len(assignments)} assigned aircraft."
                )

            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:

            log.exception(
                "Could not load current assignments for Discord user %s",
                interaction.user.id,
            )
            await interaction.followup.send(
                "I couldn't load your current assignments. Please try again shortly.",
                ephemeral=True,
            )

    @app_commands.command(
        name="request-flight",
        description="Choose an aircraft and a scheduled route chain to request",
    )
    async def request_flight(self, interaction: discord.Interaction):
        _debug_log("/request-flight invoked by discord_user=%s (%s)", interaction.user.id, interaction.user)
        await interaction.response.defer(
            ephemeral=True,
            thinking=True,
        )

        if not ORG_ID:
            await interaction.followup.send(
                "The bot is missing `IF_ORGANIZATION_ID`.",
                ephemeral=True,
            )
            return

        pilots_model = getattr(self.bot, "pilots_model", None)

        if pilots_model is None:
            await interaction.followup.send(
                "Pilot database unavailable. Contact staff.",
                ephemeral=True,
            )
            return

        try:
            pilot = await pilots_model.get_pilot_by_discord_id(
                str(interaction.user.id)
            )

            if not pilot:
                await interaction.followup.send(
                    "No active pilot profile is linked to your Discord account.",
                    ephemeral=True,
                )
                return

            stored_if_user_id = str(pilot.get("ifuserid") or "").strip()
            if not stored_if_user_id:
                ifc_url = str(pilot.get("ifc") or "").strip()
                profile_match = re.search(
                    r"/u/([^/?#]+)",
                    ifc_url,
                    re.IGNORECASE,
                )
                if profile_match:
                    community_username = profile_match.group(1)
                    if_api_manager = getattr(self.bot, "if_api_manager", None)
                    if if_api_manager is None:
                        await interaction.followup.send(
                            "I couldn't verify your Infinite Flight profile from "
                            "Crew Center right now. Please contact staff.",
                            ephemeral=True,
                        )
                        return

                    try:
                        profile_data = await if_api_manager.get_user_by_ifc_username(
                            community_username
                        )
                    except Exception as exc:

                        log.exception(
                            "Could not resolve the Community profile for pilot %s",
                            pilot.get("callsign", "unknown"),
                        )
                        await interaction.followup.send(
                            "I couldn't verify your Infinite Flight profile from "
                            "Crew Center right now. Please try again later.",
                            ephemeral=True,
                        )
                        return

                    profile = (profile_data or {}).get("result") or {}
                    resolved_username = str(
                        profile.get("discourseUsername") or ""
                    ).strip()
                    resolved_if_user_id = str(
                        profile.get("userId") or ""
                    ).strip()
                    if (
                        not resolved_if_user_id
                        or resolved_username.casefold()
                        != community_username.casefold()
                    ):
                        log.warning(
                            "Could not verify Community username %s for pilot %s",
                            community_username,
                            pilot.get("callsign", "unknown"),
                        )
                        await interaction.followup.send(
                            "I couldn't match your Crew Center Community profile "
                            "to an Infinite Flight user. Please contact staff to "
                            "check the profile link.",
                            ephemeral=True,
                        )
                        return

                    updated = await pilots_model.update_ifuserid_by_id(
                        pilot["id"],
                        resolved_if_user_id,
                    )
                    if updated != 1:
                        log.error(
                            "Could not update Infinite Flight user ID for pilot %s",
                            pilot.get("callsign", "unknown"),
                        )
                        await interaction.followup.send(
                            "I verified your Infinite Flight profile, but "
                            "couldn't save the updated link. Please contact staff.",
                            ephemeral=True,
                        )
                        return
                    log.info(
                        "Updated Infinite Flight profile link for pilot %s",
                        pilot.get("callsign", "unknown"),
                    )

                    pilot["ifuserid"] = resolved_if_user_id

            if not pilot.get("ifuserid"):
                await interaction.followup.send(
                    "Your pilot profile has no Infinite Flight user ID linked.",
                    ephemeral=True,
                )
                return

            manager = getattr(self.bot, "if_live_manager", None)

            if manager is None:
                await interaction.followup.send(
                    "Infinite Flight Live is not initialized. Contact staff.",
                    ephemeral=True,
                )
                return

            # Do not scan every aircraft schedule here. The user must be able
            # to choose an aircraft before any booking-cache scan is attempted.
            with if_live_context("RequestFlight.menu", RequestPriority.HIGH):
                async with await manager.get_client(
                    TOKEN_OWNER_ID,
                    caller="RequestFlight.menu",
                    priority=RequestPriority.HIGH,
                ) as client:
                    aircraft = sorted(
                        await self._get_fleet(client),
                        key=_registration,
                    )

            if not aircraft:
                await interaction.followup.send(
                    "No aircraft were returned for Qatari Virtual.",
                    ephemeral=True,
                )
                return

            counts = {
                name: sum(
                    _aircraft_category(item) == name
                    for item in aircraft
                )
                for name in ("Airbus", "Boeing", "Other", "Qatar Cargo")
            }
            counts["Retired"] = len(RETIRED_REGISTRATIONS)

            await interaction.followup.send(
                f"Choose an aircraft category ({len(aircraft)} aircraft available): "
                f"Airbus {counts['Airbus']} · "
                f"Boeing {counts['Boeing']} · "
                f"Other {counts['Other']} · "
                f"Qatar Cargo {counts['Qatar Cargo']} · "
                f"Retired {counts['Retired']}.\n\n"
                f"⚠️ Maximum **{MAX_BOOKED_AIRCRAFT} aircraft with unflown outbound "
                "routes per pilot**. Taken-off flights and return legs do not count.",
                view=AircraftSelectView(self, pilot, aircraft),
                ephemeral=True,
            )

        except Exception as exc:

            log.exception("Could not load aircraft for /request-flight")
            _debug_log("/request-flight failed", exc=exc)

            await interaction.followup.send(
                "I couldn't load Qatari Virtual's aircraft. Please try again shortly.",
                ephemeral=True,
            )

    async def show_aircraft_route(self, interaction, pilot, aircraft):
        _debug_log("show_aircraft_route: start for pilot=%s aircraft=%s", pilot.get("callsign"), _registration(aircraft))
        await interaction.response.defer(
            ephemeral=True,
            thinking=False,
        )

        try:
            manager = getattr(self.bot, "if_live_manager", None)

            if manager is None:
                raise RuntimeError(
                    "Infinite Flight Live manager is not initialized"
                )

            aircraft_id = str(_get(aircraft, "id"))
            live_fleet_svc = getattr(manager, "fleet_service", None)
            cached_snap = getattr(live_fleet_svc, "_cached_snapshot", None) if live_fleet_svc else None
            snap_state = (getattr(cached_snap, "aircraft_by_id", None) or {}).get(aircraft_id) if cached_snap else None

            position = None
            if snap_state is not None:
                is_live_v2 = bool(getattr(snap_state, "is_in_multiplayer", False))
                fetched_at = getattr(snap_state, "position_fetched_at", None)
                pos_age = (
                    (datetime.now(timezone.utc) - fetched_at).total_seconds()
                    if fetched_at is not None
                    else 99999.0
                )
                if is_live_v2 or (pos_age < 120.0 and not getattr(snap_state, "position_stale", False)):
                    p_state = int(getattr(snap_state, "persistence_state", 0) or 0)
                    if p_state == 0:
                        if getattr(snap_state, "is_stopped", False):
                            p_state = 4
                        elif getattr(snap_state, "is_actively_flying", False):
                            p_state = 2
                        elif getattr(snap_state, "is_on_ground", False):
                            p_state = 1
                    position = {
                        "state": p_state,
                        "is_on_ground": getattr(snap_state, "is_on_ground", None),
                    }

            with if_live_context("RequestFlight.show_aircraft_route", RequestPriority.HIGH):
                async with await manager.get_client(
                    TOKEN_OWNER_ID,
                    caller="RequestFlight.show_aircraft_route",
                    priority=RequestPriority.HIGH,
                ) as client:
                    if position is None:
                        try:
                            pos_obj = await client.get_aircraft_position(aircraft_id)
                            position = pos_obj
                            if live_fleet_svc is not None and hasattr(live_fleet_svc, "_v3_positions"):
                                live_fleet_svc._v3_positions[aircraft_id] = pos_obj
                                live_fleet_svc._v3_position_timestamps[aircraft_id] = time.monotonic()
                        except IFLiveRateLimitError:
                            if snap_state is not None:
                                position = {
                                    "state": int(getattr(snap_state, "persistence_state", 0) or 0),
                                    "is_on_ground": getattr(snap_state, "is_on_ground", None),
                                }
                    raw_schedules = await self.get_schedules(client, aircraft_id)

            schedules = _schedules_for_aircraft(
                _active_schedules(raw_schedules),
                aircraft_id,
            )
            registration = _registration(aircraft)
            airline = _airline_name(aircraft)
            hub = _aircraft_hub(aircraft)
            hubs = _aircraft_hubs(aircraft)
            cargo_aircraft = is_cargo_registration(registration)

            if not schedules:
                await interaction.edit_original_response(
                    content=(
                        f"{registration} has no active scheduled "
                        f"{'cargo ' if cargo_aircraft else ''}routes. "
                        "Contact a Live Admin."
                    ),
                    embed=None,
                    view=None,
                )
                return

            if cargo_aircraft and _has_active_assignment_for_pilots(
                schedules,
                (pilot.get("ifuserid"),),
            ):
                await interaction.edit_original_response(
                    content=(
                        f"**{registration} cargo routes are booked two legs at a "
                        "time.** Finish your currently assigned cargo leg(s) before "
                        "booking the next pair."
                    ),
                    embed=None,
                    view=None,
                )
                return

            # Present complete hub-return chains, or batches of two cargo legs.
            choices = []
            seen_start_routes = set()
            included_route_ids = set()

            for index, route in enumerate(schedules):
                if _is_unavailable_status(route) or (_get(route, "crew", []) or []):
                    continue

                route_key = _route_start_key(route)
                if (
                    route_key in seen_start_routes
                    or str(_get(route, "id")) in included_route_ids
                ):
                    continue

                chains = (
                    [_build_cargo_route_chain(schedules, index)]
                    if cargo_aircraft
                    else _build_connected_route_chains(schedules, index, hubs)
                )
                chains = [c for c in chains if c]

                if chains:
                    for chain in chains:
                        choices.append((index, chain))
                    seen_start_routes.add(route_key)
                    longest_chain = max(chains, key=len)
                    included_route_ids.update(
                        str(_get(chain_route, "id"))
                        for chain_route in longest_chain
                        if _get(chain_route, "id") not in (None, "")
                    )

            _debug_log(
                "show_aircraft_route: %s (%s) active_schedules=%d choices=%d -> %s",
                registration,
                aircraft_id,
                len(schedules),
                len(choices),
                [(idx, len(ch), _route_ids(ch)) for idx, ch in choices],
            )
            if not choices:
                if cargo_aircraft:
                    no_routes_message = (
                        f"**{registration} has no available cargo legs to book.** "
                        "Please ask a Live Admin to add cargo routes."
                    )
                else:
                    no_routes_message = (
                        f"**{registration} does not have a complete connected route "
                        f"chain in its schedule that returns to a configured "
                        f"{airline} hub ({hub}).** A route may end at an airport "
                        "without a following scheduled route back to a configured hub. "
                        "Please ask a Live Admin to add the missing connecting "
                        "routes to the schedule."
                    )
                await interaction.edit_original_response(
                    content=no_routes_message,
                    embed=None,
                    view=None,
                )
                return

            ground = _get(position, "is_on_ground")

            status = (
                f"Aircraft state: **{_state_label(position)}** · "
                + (
                    "On ground"
                    if ground is True
                    else "In flight"
                    if ground is False
                    else "Ground status unknown"
                )
            )

            embed = discord.Embed(
                title=f"Choose your route · {registration}",
                description=(
                    f"**Aircraft:** {_model_label(aircraft)}\n"
                    + (
                        "Cargo routes do not need to return to an approved hub."
                        if cargo_aircraft
                        else (
                            f"**Airline hubs:** {airline} · **{hub}**\n\n"
                            "Choose the starting route you want. Each option "
                            "includes the connected scheduled routes that follow "
                            "it and return to the airline hub.\n\n"
                            "Only routes that are currently unassigned and have a "
                            "complete connected chain back to the hub are listed."
                        )
                    )
                ),
                color=discord.Color.blue(),
            )

            embed.add_field(
                name="Aircraft status",
                value=status,
                inline=False,
            )

            embed.add_field(
                name="Valid route choices",
                value=str(len(choices)),
                inline=True,
            )

            embed.add_field(
                name="Rules",
                value=FLIGHT_RULES,
                inline=False,
            )

            embed.add_field(
                name="Aircraft booking limit",
                value=(
                    "Maximum **3 aircraft with unflown outbound routes per pilot**. "
                    "Once a route takes off, its aircraft no longer counts. Return "
                    "legs do not count toward the limit."
                ),
                inline=False,
            )

            view = RouteStartView(
                self,
                pilot,
                aircraft,
                schedules,
                choices,
            )

            await interaction.edit_original_response(
                content="Select the route chain you want to request:",
                embed=embed,
                view=view,
            )

        except Exception as exc:

            log.exception(
                "Could not inspect selected aircraft (registration=%s, aircraft_id=%s)",
                _registration(aircraft),
                _get(aircraft, "id"),
            )

            _debug_log(
                "show_aircraft_route failed (registration=%s, aircraft_id=%s)",
                _registration(aircraft),
                _get(aircraft, "id"),
                exc=exc,
            )
            error_text = str(exc)

            if isinstance(exc, IFLiveRateLimitError) or "cooldown is active" in error_text.lower() or "429" in error_text:
                message = (
                    "⏳ Infinite Flight Live is temporarily rate-limited, and this aircraft "
                    "doesn't have a usable cached schedule yet. Please wait for the "
                    "cooldown to expire, then select the aircraft again."
                )
            else:
                message = (
                    "I couldn't inspect that aircraft's schedule right now. "
                    "Please try again shortly."
                )

            await interaction.edit_original_response(
                content=f"{message}\nError type: `{type(exc).__name__}`",
                embed=None,
                view=None,
            )

    async def show_route_confirmation(
        self,
        interaction,
        pilot,
        aircraft,
        schedules,
        start_index,
        routes,
    ):
        _debug_log("show_route_confirmation: start_index=%s routes=%s", start_index, _route_ids(routes))
        try:
            registration = _registration(aircraft)
            airline = _airline_name(aircraft)
            hub = _aircraft_hub(aircraft)
            hubs = _aircraft_hubs(aircraft)
            cargo_aircraft = is_cargo_registration(registration)

            if start_index < 0 or start_index >= len(schedules):
                await interaction.response.send_message(
                    "That route selection is invalid. Please run `/request-flight` again.",
                    ephemeral=True,
                )
                return

            selected_route = schedules[start_index]
            if (
                _is_unavailable_status(selected_route)
                or (_get(selected_route, "crew", []) or [])
            ):
                await interaction.response.send_message(
                    "That route is no longer available. Please select another route.",
                    ephemeral=True,
                )
                return

            valid_chains = (
                [_build_cargo_route_chain(schedules, start_index)]
                if cargo_aircraft
                else _build_connected_route_chains(
                    schedules,
                    start_index,
                    hubs,
                )
            )

            target_ids = _route_ids(routes)
            matched_chain = next(
                (
                    chain
                    for chain in valid_chains
                    if _route_ids(chain) == target_ids
                ),
                None,
            )

            if not matched_chain:
                await interaction.response.send_message(
                    "The selected route chain is no longer valid. Please choose a route again.",
                    ephemeral=True,
                )
                return

            route_lines = "\n".join(
                f"**{index}.** {_route_text(route)}"
                for index, route in enumerate(routes, 1)
            )
            final_hub = str(
                _get(routes[-1], "destination_icao", "") or ""
            ).strip().upper()
            route_policy = (
                ""
                if cargo_aircraft
                else (
                    f"**Return-to-base check:** The final route returns to "
                    f"**{final_hub}**."
                )
            )

            position_state = "Not checked in this step"

            embed = discord.Embed(
                title=f"Confirm flight request · {registration}",
                description=(
                    f"**Aircraft model:** {_model_label(aircraft)}\n"
                    f"**Registration:** {registration}\n"
                    + (
                        ""
                        if cargo_aircraft
                        else f"**Airline hubs:** {airline} · {hub}\n"
                    )
                    + f"**Starting route:** {_route_text(selected_route)}\n"
                    + f"**Routes to be assigned:** {len(routes)}\n\n"
                    + f"**Your selected route chain**\n{route_lines}\n\n"
                    + (f"{route_policy}\n\n" if route_policy else "")
                    + "Confirm only if you want every listed route assigned to you."
                ),
                color=discord.Color.green(),
            )

            embed.add_field(
                name="Aircraft status",
                value=position_state,
                inline=False,
            )

            embed.add_field(
                name="Rules",
                value=FLIGHT_RULES,
                inline=False,
            )

            embed.add_field(
                name="Co-pilot",
                value="Not selected (solo flight)",
                inline=False,
            )

            view = ClaimRouteView(
                self,
                pilot,
                aircraft,
                selected_route,
                pilot["ifuserid"],
                routes,
            )
            view.confirmation_embed = embed

            await interaction.response.edit_message(
                content="Review your selected route chain before confirming:",
                embed=embed,
                view=view,
            )

            view.message = interaction.message

        except Exception as exc:

            log.exception("Could not display route confirmation")
            _debug_log("show_route_confirmation failed for start_index=%s", start_index, exc=Exception("see traceback above"))
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "I couldn't prepare that route confirmation. Please try again.",
                    ephemeral=True,
                )


async def setup(bot):
    await bot.add_cog(RequestFlightCog(bot))

# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] """Command to request an Infinite Flight flight assignment from the VA fleet and schedule."""
# [LEGACY] 
# [LEGACY] import asyncio
# [LEGACY] import logging
# [LEGACY] import os
# [LEGACY] import re
# [LEGACY] import time
# [LEGACY] import traceback
# [LEGACY] from datetime import datetime, timezone
# [LEGACY] 
# [LEGACY] import discord
# [LEGACY] from discord import app_commands
# [LEGACY] from discord.ext import commands
# [LEGACY] 
# [LEGACY] from cogs.airline_hubs import (
# [LEGACY]     DEFAULT_HUB_ICAO,
# [LEGACY]     RETIRED_REGISTRATIONS,
# [LEGACY]     airline_name_for_registration,
# [LEGACY]     hubs_for_registration,
# [LEGACY]     is_cargo_registration,
# [LEGACY] )
# [LEGACY] from services.aircraft_classifier import load_aircraft_models
# [LEGACY] 
# [LEGACY] log = logging.getLogger(__name__)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _debug_log(message, *args, exc=None):
# [LEGACY]     """Emit debug/error logs to both logger (discord.log) and stdout (pm2 logs)."""
# [LEGACY]     formatted = message % args if args else str(message)
# [LEGACY]     ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
# [LEGACY]     if exc is not None:
# [LEGACY]         tb = traceback.format_exc()
# [LEGACY]         print(
# [LEGACY]             f"[{ts} UTC] [ERROR][request_flight] {formatted} | {type(exc).__name__}: {exc}\n{tb}",
# [LEGACY]             flush=True,
# [LEGACY]         )
# [LEGACY]         log.exception(formatted)
# [LEGACY]     else:
# [LEGACY]         print(f"[{ts} UTC] [DEBUG][request_flight] {formatted}", flush=True)
# [LEGACY]         log.info(formatted)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def _send_dm_chunks(user, content, suppress_embeds=True, limit=1950):
# [LEGACY]     """Send a DM, splitting into <= limit char chunks so 3-RT briefings never hit Discord's 2000-char cap."""
# [LEGACY]     text = str(content or "")
# [LEGACY]     if len(text) <= limit:
# [LEGACY]         await user.send(text, suppress_embeds=suppress_embeds)
# [LEGACY]         return
# [LEGACY] 
# [LEGACY]     chunks = []
# [LEGACY]     current = ""
# [LEGACY]     for block in text.split("\n\n"):
# [LEGACY]         candidate = f"{current}\n\n{block}" if current else block
# [LEGACY]         if len(candidate) <= limit:
# [LEGACY]             current = candidate
# [LEGACY]         else:
# [LEGACY]             if current:
# [LEGACY]                 chunks.append(current)
# [LEGACY]                 current = ""
# [LEGACY]             if len(block) <= limit:
# [LEGACY]                 current = block
# [LEGACY]             else:
# [LEGACY]                 for line in block.split("\n"):
# [LEGACY]                     line_candidate = f"{current}\n{line}" if current else line
# [LEGACY]                     if len(line_candidate) <= limit:
# [LEGACY]                         current = line_candidate
# [LEGACY]                     else:
# [LEGACY]                         if current:
# [LEGACY]                             chunks.append(current)
# [LEGACY]                         current = line[:limit]
# [LEGACY]     if current:
# [LEGACY]         chunks.append(current)
# [LEGACY] 
# [LEGACY]     for chunk in chunks:
# [LEGACY]         await user.send(chunk, suppress_embeds=suppress_embeds)
# [LEGACY] 
# [LEGACY] ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
# [LEGACY] TOKEN_OWNER_ID = 1
# [LEGACY] 
# [LEGACY] FLEET_CACHE_SECONDS = 300
# [LEGACY] SCHEDULE_CACHE_SECONDS = 60
# [LEGACY] MAX_BOOKED_AIRCRAFT = 3
# [LEGACY] SCHEDULES_PER_SCAN = 3
# [LEGACY] VIEW_TIMEOUT_SECONDS = 180
# [LEGACY] AIRCRAFT_AIRLINES = {
# [LEGACY]     "JA-742J": "JAL",
# [LEGACY]     "PT-LBN": "LATAM",
# [LEGACY]     "A7-BAJ": "Qatar Airways",
# [LEGACY]     "A7BAB": "Qatar Airways",
# [LEGACY]     "G-ZBKC": "British Airways",
# [LEGACY]     "A7-APE": "Qatar Airways",
# [LEGACY]     "B-LRO": "Cathay Pacific",
# [LEGACY]     "EC-ORE": "Iberia",
# [LEGACY]     "IF-KSKI": "British Airways",
# [LEGACY]     "IF-MPSK": "LATAM",
# [LEGACY]     "IF-FXQK": "JAL",
# [LEGACY]     "VH-ZNF": "Qantas",
# [LEGACY]     "N762AN": "American Airlines",
# [LEGACY]     "N302NY": "American Airlines",
# [LEGACY] }
# [LEGACY] 
# [LEGACY] AIRLINE_HUBS = {
# [LEGACY]     "Qatar Airways": "OTHH",
# [LEGACY]     "Cathay Pacific": "VHHH",
# [LEGACY]     "Iberia": "LEMD",
# [LEGACY]     "British Airways": "EGLL",
# [LEGACY]     "LATAM": ("SBGR", "SBBR"),
# [LEGACY]     "JAL": "RJTT",
# [LEGACY]     "Qantas": "YSSY",
# [LEGACY]     "American Airlines": "KDFW",
# [LEGACY] }
# [LEGACY] 
# [LEGACY] FLIGHT_RULES = (
# [LEGACY]     "• Take off within 6 hours at a hub or 12 hours elsewhere\n"
# [LEGACY]     "• Stopped in air for 6 hours: assignment removed and public recovery claim posted\n"
# [LEGACY]     "• If unclaimed, recovery DMs start at 7 hours\n"
# [LEGACY]     "• Staff alerted if unresolved for 9 hours"
# [LEGACY] )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _get(obj, key, default=None):
# [LEGACY]     return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _registration(aircraft):
# [LEGACY]     return str(_get(aircraft, "registration", "") or "").strip().upper()
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _crew_user_id(member):
# [LEGACY]     for key in ("userId", "user_id", "ifuserid", "id"):
# [LEGACY]         value = _get(member, key)
# [LEGACY]         if value not in (None, ""):
# [LEGACY]             return str(value).strip()
# [LEGACY]     return ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _aircraft_model(aircraft):
# [LEGACY]     for key in (
# [LEGACY]         "model",
# [LEGACY]         "aircraft_name",
# [LEGACY]         "aircraftName",
# [LEGACY]         "name",
# [LEGACY]         "title",
# [LEGACY]         "type_name",
# [LEGACY]         "typeName",
# [LEGACY]     ):
# [LEGACY]         value = _get(aircraft, key)
# [LEGACY]         if value and str(value).strip():
# [LEGACY]             return str(value).strip()
# [LEGACY] 
# [LEGACY]     return ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] # Explicit overrides for the registrations that were recently changed.
# [LEGACY] # Keep airline and hub resolution local so the shared lookup cannot silently
# [LEGACY] # fall back to Qatar Airways / OTHH for these aircraft.
# [LEGACY] AIRCRAFT_HUB_OVERRIDES = {
# [LEGACY]     "JA-742J": ("RJTT",),
# [LEGACY]     "PT-LBN": ("SBGR", "SBBR"),
# [LEGACY]     "A7-BAJ": ("OTHH",),
# [LEGACY]     "A7BAB": ("OTHH",),
# [LEGACY]     "G-ZBKC": ("EGLL",),
# [LEGACY]     "A7-APE": ("OTHH",),
# [LEGACY] }
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _airline_name(aircraft):
# [LEGACY]     livery_name = _get(aircraft, "livery_name")
# [LEGACY]     if livery_name and str(livery_name).strip():
# [LEGACY]         return str(livery_name).strip()
# [LEGACY]     registration = _registration(aircraft)
# [LEGACY]     if registration in AIRCRAFT_AIRLINES:
# [LEGACY]         return AIRCRAFT_AIRLINES[registration]
# [LEGACY]     return airline_name_for_registration(registration)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _aircraft_hubs(aircraft):
# [LEGACY]     registration = _registration(aircraft)
# [LEGACY]     if registration in AIRCRAFT_HUB_OVERRIDES:
# [LEGACY]         return AIRCRAFT_HUB_OVERRIDES[registration]
# [LEGACY]     return hubs_for_registration(registration)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _aircraft_hub(aircraft):
# [LEGACY]     return ", ".join(_aircraft_hubs(aircraft))
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _aircraft_category(aircraft):
# [LEGACY]     registration = _registration(aircraft)
# [LEGACY]     if is_cargo_registration(registration):
# [LEGACY]         return "Qatar Cargo"
# [LEGACY]     if registration in RETIRED_REGISTRATIONS:
# [LEGACY]         return "Retired"
# [LEGACY] 
# [LEGACY]     model = re.sub(r"[^a-z0-9]", "", _aircraft_model(aircraft).lower())
# [LEGACY] 
# [LEGACY]     if model.startswith("airbus") or (
# [LEGACY]         model.startswith("a") and len(model) > 1 and model[1].isdigit()
# [LEGACY]     ):
# [LEGACY]         return "Airbus"
# [LEGACY] 
# [LEGACY]     if model.startswith("boeing") or model.startswith(
# [LEGACY]         ("777", "787", "737", "747", "757", "767", "717", "727")
# [LEGACY]     ):
# [LEGACY]         return "Boeing"
# [LEGACY] 
# [LEGACY]     return "Other"
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _retired_aircraft():
# [LEGACY]     return [
# [LEGACY]         {
# [LEGACY]             "id": f"retired:{registration}",
# [LEGACY]             "registration": registration,
# [LEGACY]             "model": "Model unknown",
# [LEGACY]         }
# [LEGACY]         for registration in sorted(RETIRED_REGISTRATIONS)
# [LEGACY]     ]
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_cargo_route_chain(schedules, start_index, max_routes=2):
# [LEGACY]     if start_index < 0 or start_index >= len(schedules):
# [LEGACY]         return []
# [LEGACY] 
# [LEGACY]     routes = []
# [LEGACY]     previous = None
# [LEGACY]     for route in schedules[start_index:]:
# [LEGACY]         if len(routes) >= max_routes:
# [LEGACY]             break
# [LEGACY]         if (
# [LEGACY]             _is_unavailable_status(route)
# [LEGACY]             or _route_status(route) in {6, 7, 10}
# [LEGACY]             or (_get(route, "crew", []) or [])
# [LEGACY]         ):
# [LEGACY]             break
# [LEGACY] 
# [LEGACY]         origin = str(_get(route, "origin_icao", "") or "").strip().upper()
# [LEGACY]         destination = str(
# [LEGACY]             _get(route, "destination_icao", "") or ""
# [LEGACY]         ).strip().upper()
# [LEGACY]         if not origin or not destination:
# [LEGACY]             break
# [LEGACY]         if previous is not None and not _connected_routes(previous, route):
# [LEGACY]             break
# [LEGACY] 
# [LEGACY]         routes.append(route)
# [LEGACY]         previous = route
# [LEGACY] 
# [LEGACY]     return routes
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _model_label(aircraft):
# [LEGACY]     return f"{_airline_name(aircraft)} {_aircraft_model(aircraft) or 'Model unknown'}"
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _simbrief_assignment_link(bot, aircraft, pilot, route):
# [LEGACY]     simbrief_service = getattr(bot, "simbrief_service", None)
# [LEGACY]     flight_board_service = getattr(bot, "flight_board_service", None)
# [LEGACY]     convert_aircraft = getattr(
# [LEGACY]         flight_board_service,
# [LEGACY]         "convert_aircraft_name_to_icao",
# [LEGACY]         None,
# [LEGACY]     )
# [LEGACY]     aircraft_catalog = _get(flight_board_service, "aircraft_db", {})
# [LEGACY]     known_aircraft_types = _get(aircraft_catalog, "infinite_flight", {})
# [LEGACY]     aircraft_model = _aircraft_model(aircraft)
# [LEGACY]     registration_model = load_aircraft_models().get(_registration(aircraft))
# [LEGACY]     origin = str(_get(route, "origin_icao") or "").strip().upper()
# [LEGACY]     destination = str(_get(route, "destination_icao") or "").strip().upper()
# [LEGACY]     callsign = str((pilot or {}).get("callsign") or "").strip()
# [LEGACY] 
# [LEGACY]     if (
# [LEGACY]         simbrief_service is None
# [LEGACY]         or not callable(convert_aircraft)
# [LEGACY]         or not aircraft_model
# [LEGACY]         or not re.fullmatch(r"[A-Z]{4}", origin)
# [LEGACY]         or not re.fullmatch(r"[A-Z]{4}", destination)
# [LEGACY]         or not callsign
# [LEGACY]     ):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     aircraft_type = ""
# [LEGACY]     if registration_model:
# [LEGACY]         normalized_registration_model = re.sub(
# [LEGACY]             r"[^A-Z0-9]",
# [LEGACY]             "",
# [LEGACY]             registration_model.upper(),
# [LEGACY]         )
# [LEGACY]         aircraft_type = next(
# [LEGACY]             (
# [LEGACY]                 code
# [LEGACY]                 for code, name in known_aircraft_types.items()
# [LEGACY]                 if re.sub(
# [LEGACY]                     r"[^A-Z0-9]",
# [LEGACY]                     "",
# [LEGACY]                     re.sub(r"^(AIRBUS|BOEING)\s*", "", str(name).upper()),
# [LEGACY]                 )
# [LEGACY]                 == normalized_registration_model
# [LEGACY]             ),
# [LEGACY]             "",
# [LEGACY]         )
# [LEGACY]     if not aircraft_type:
# [LEGACY]         aircraft_type = str(
# [LEGACY]             convert_aircraft(aircraft_model) or ""
# [LEGACY]         ).strip().upper()
# [LEGACY]     if (
# [LEGACY]         not aircraft_type
# [LEGACY]         or aircraft_type == "XXXX"
# [LEGACY]         or aircraft_type not in known_aircraft_types
# [LEGACY]     ):
# [LEGACY]         log.warning(
# [LEGACY]             "Could not create SimBrief link: no catalogued ICAO type found for aircraft model %r.",
# [LEGACY]             aircraft_model,
# [LEGACY]         )
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     return simbrief_service.generate_dispatch_link(
# [LEGACY]         origin=origin,
# [LEGACY]         destination=destination,
# [LEGACY]         aircraft_type=aircraft_type,
# [LEGACY]         callsign=callsign,
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _simbrief_assignment_lines(bot, aircraft, pilot, routes):
# [LEGACY]     if not routes:
# [LEGACY]         return ""
# [LEGACY] 
# [LEGACY]     labeled_routes = [("Departure FPL", routes[0])]
# [LEGACY]     labeled_routes.extend(
# [LEGACY]         (
# [LEGACY]             f"FPL for Connecting route "
# [LEGACY]             f"{str(_get(route, 'origin_icao') or '???').strip().upper()} -> "
# [LEGACY]             f"{str(_get(route, 'destination_icao') or '???').strip().upper()}",
# [LEGACY]             route,
# [LEGACY]         )
# [LEGACY]         for route in routes[1:-1]
# [LEGACY]     )
# [LEGACY]     if len(routes) > 1:
# [LEGACY]         labeled_routes.append(("Return FPL", routes[-1]))
# [LEGACY] 
# [LEGACY]     lines = []
# [LEGACY]     for label, route in labeled_routes:
# [LEGACY]         link = _simbrief_assignment_link(bot, aircraft, pilot, route)
# [LEGACY]         if link:
# [LEGACY]             lines.append(f"[{label}]({link})")
# [LEGACY] 
# [LEGACY]     return "\n".join(lines)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _flightaware_assignment_link(bot, route):
# [LEGACY]     simbrief_service = getattr(bot, "simbrief_service", None)
# [LEGACY]     if simbrief_service is None or not hasattr(simbrief_service, "generate_flightaware_link"):
# [LEGACY]         return None
# [LEGACY]     origin = str(_get(route, "origin_icao") or "").strip().upper()
# [LEGACY]     destination = str(_get(route, "destination_icao") or "").strip().upper()
# [LEGACY]     if not re.fullmatch(r"[A-Z]{4}", origin) or not re.fullmatch(r"[A-Z]{4}", destination):
# [LEGACY]         return None
# [LEGACY]     return simbrief_service.generate_flightaware_link(origin=origin, destination=destination)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_leg_blocks(bot, aircraft, pilot, routes):
# [LEGACY]     if not routes:
# [LEGACY]         return ""
# [LEGACY] 
# [LEGACY]     blocks = []
# [LEGACY]     for index, route in enumerate(routes, 1):
# [LEGACY]         leg_label = "Route leg" if len(routes) == 1 else f"Route leg {index}"
# [LEGACY]         leg_text = f"**{leg_label}:** {_route_text(route)}"
# [LEGACY]         links = []
# [LEGACY]         sb_link = _simbrief_assignment_link(bot, aircraft, pilot, route)
# [LEGACY]         if sb_link:
# [LEGACY]             links.append(f"🔗 [SimBrief Flight Plan Generator]({sb_link})")
# [LEGACY]         fa_link = _flightaware_assignment_link(bot, route)
# [LEGACY]         if fa_link:
# [LEGACY]             links.append(f"🔗 [FlightAware Live Flight Tracker]({fa_link})")
# [LEGACY]         if links:
# [LEGACY]             leg_text += "\n" + "\n".join(links)
# [LEGACY]         blocks.append(leg_text)
# [LEGACY] 
# [LEGACY]     return "\n\n".join(blocks)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _state_label(position):
# [LEGACY]     labels = {
# [LEGACY]         0: "Unknown",
# [LEGACY]         1: "On ground",
# [LEGACY]         2: "In flight",
# [LEGACY]         3: "Cancelled",
# [LEGACY]         4: "Stopped",
# [LEGACY]         5: "Maintenance",
# [LEGACY]     }
# [LEGACY] 
# [LEGACY]     raw = _get(position, "state")
# [LEGACY] 
# [LEGACY]     try:
# [LEGACY]         return labels.get(int(raw), f"Unknown ({raw})")
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return str(raw if raw is not None else "Unknown")
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_text(route):
# [LEGACY]     callsign = _get(route, "callsign") or "Callsign unavailable from API"
# [LEGACY]     origin = _get(route, "origin_icao") or "???"
# [LEGACY]     destination = _get(route, "destination_icao") or "???"
# [LEGACY]     return f"**{callsign}** — {origin} → {destination}"
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _sequence(route):
# [LEGACY]     try:
# [LEGACY]         return int(_get(route, "sequence", 0))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return 0
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_status(route):
# [LEGACY]     try:
# [LEGACY]         return int(_get(route, "status"))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _is_unavailable_status(route):
# [LEGACY]     return _route_status(route) in {9, 11}
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _is_return_leg(previous, route):
# [LEGACY]     previous_origin = str(
# [LEGACY]         _get(previous, "origin_icao", "") or ""
# [LEGACY]     ).strip().upper()
# [LEGACY]     previous_destination = str(
# [LEGACY]         _get(previous, "destination_icao", "") or ""
# [LEGACY]     ).strip().upper()
# [LEGACY]     origin = str(_get(route, "origin_icao", "") or "").strip().upper()
# [LEGACY]     destination = str(
# [LEGACY]         _get(route, "destination_icao", "") or ""
# [LEGACY]     ).strip().upper()
# [LEGACY]     return bool(
# [LEGACY]         previous_origin
# [LEGACY]         and previous_destination
# [LEGACY]         and origin
# [LEGACY]         and destination
# [LEGACY]         and previous_origin == destination
# [LEGACY]         and previous_destination == origin
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _counted_booked_aircraft_ids(schedules, if_user_id):
# [LEGACY]     """Count aircraft with the pilot's unflown, non-return assigned routes."""
# [LEGACY]     target_id = str(if_user_id).strip()
# [LEGACY]     schedules_by_aircraft = {}
# [LEGACY]     for route in schedules or []:
# [LEGACY]         aircraft_id = _get(route, "aircraft_id")
# [LEGACY]         if aircraft_id not in (None, ""):
# [LEGACY]             schedules_by_aircraft.setdefault(str(aircraft_id), []).append(route)
# [LEGACY] 
# [LEGACY]     booked = set()
# [LEGACY]     for aircraft_id, aircraft_schedules in schedules_by_aircraft.items():
# [LEGACY]         ordered = sorted(aircraft_schedules, key=_sequence)
# [LEGACY]         for index, route in enumerate(ordered):
# [LEGACY]             if _is_unavailable_status(route) or _route_status(route) in {6, 7}:
# [LEGACY]                 continue
# [LEGACY]             if not any(
# [LEGACY]                 _crew_user_id(member) == target_id
# [LEGACY]                 for member in (_get(route, "crew", []) or [])
# [LEGACY]             ):
# [LEGACY]                 continue
# [LEGACY]             if index and _is_return_leg(ordered[index - 1], route):
# [LEGACY]                 continue
# [LEGACY]             booked.add(aircraft_id)
# [LEGACY]             break
# [LEGACY]     return booked
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _active_schedules(schedules):
# [LEGACY]     """Deduplicate schedules and remove cancelled or completed routes."""
# [LEGACY]     by_id = {}
# [LEGACY]     no_id = []
# [LEGACY] 
# [LEGACY]     for route in sorted(schedules or [], key=_sequence):
# [LEGACY]         route_id = _get(route, "id")
# [LEGACY] 
# [LEGACY]         if route_id in (None, ""):
# [LEGACY]             no_id.append(route)
# [LEGACY]             continue
# [LEGACY] 
# [LEGACY]         key = str(route_id)
# [LEGACY]         old = by_id.get(key)
# [LEGACY] 
# [LEGACY]         if old is None:
# [LEGACY]             by_id[key] = route
# [LEGACY]         elif _is_unavailable_status(route) and not _is_unavailable_status(old):
# [LEGACY]             by_id[key] = route
# [LEGACY]         elif _is_unavailable_status(route) == _is_unavailable_status(old):
# [LEGACY]             if not (_get(old, "crew", []) or []) and (_get(route, "crew", []) or []):
# [LEGACY]                 by_id[key] = route
# [LEGACY] 
# [LEGACY]     return [
# [LEGACY]         route
# [LEGACY]         for route in sorted(list(by_id.values()) + no_id, key=_sequence)
# [LEGACY]         if not _is_unavailable_status(route)
# [LEGACY]     ]
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _current_assignments_for_pilot(schedules, if_user_id, registration_by_aircraft):
# [LEGACY]     """Return this pilot's active assignments on aircraft still in the fleet."""
# [LEGACY]     assignments = {}
# [LEGACY]     target_user_id = str(if_user_id).strip()
# [LEGACY]     current_aircraft_ids = set(registration_by_aircraft)
# [LEGACY] 
# [LEGACY]     for route in _active_schedules(schedules):
# [LEGACY]         if not any(
# [LEGACY]             _crew_user_id(member) == target_user_id
# [LEGACY]             for member in (_get(route, "crew", []) or [])
# [LEGACY]         ):
# [LEGACY]             continue
# [LEGACY] 
# [LEGACY]         aircraft_id = str(_get(route, "aircraft_id") or "")
# [LEGACY]         if aircraft_id not in current_aircraft_ids:
# [LEGACY]             continue
# [LEGACY] 
# [LEGACY]         assignments.setdefault(aircraft_id, []).append(route)
# [LEGACY] 
# [LEGACY]     return assignments
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _schedules_for_aircraft(schedules, aircraft_id):
# [LEGACY]     """Keep only schedule records belonging to the requested aircraft."""
# [LEGACY]     expected_id = str(aircraft_id)
# [LEGACY]     matched = []
# [LEGACY]     mismatched_count = 0
# [LEGACY] 
# [LEGACY]     for route in schedules or []:
# [LEGACY]         route_aircraft_id = _get(route, "aircraft_id")
# [LEGACY]         if str(route_aircraft_id or "") == expected_id:
# [LEGACY]             matched.append(route)
# [LEGACY]         else:
# [LEGACY]             mismatched_count += 1
# [LEGACY] 
# [LEGACY]     if mismatched_count:
# [LEGACY]         log.warning(
# [LEGACY]             "Ignoring %d schedule record(s) returned for a different aircraft "
# [LEGACY]             "while loading aircraft %s",
# [LEGACY]             mismatched_count,
# [LEGACY]             expected_id,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     return matched
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _has_active_assignment_for_pilots(schedules, pilot_ids):
# [LEGACY]     assigned_pilot_ids = {
# [LEGACY]         str(pilot_id).strip()
# [LEGACY]         for pilot_id in pilot_ids
# [LEGACY]         if pilot_id not in (None, "")
# [LEGACY]     }
# [LEGACY]     if not assigned_pilot_ids:
# [LEGACY]         return False
# [LEGACY] 
# [LEGACY]     return any(
# [LEGACY]         _crew_user_id(member) in assigned_pilot_ids
# [LEGACY]         for route in schedules or []
# [LEGACY]         if not _is_unavailable_status(route)
# [LEGACY]         for member in (_get(route, "crew", []) or [])
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _assigned_schedule_prefix(schedules):
# [LEGACY]     """Return the index and ID of the last consecutively assigned route."""
# [LEGACY]     index = 0
# [LEGACY]     after_id = None
# [LEGACY]     for route in schedules:
# [LEGACY]         if not (_get(route, "crew", []) or []):
# [LEGACY]             break
# [LEGACY]         after_id = str(_get(route, "id"))
# [LEGACY]         index += 1
# [LEGACY]     return index, after_id
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _next_claimable_index(schedules):
# [LEGACY]     for index, route in enumerate(schedules):
# [LEGACY]         if not (_get(route, "crew", []) or []):
# [LEGACY]             return index
# [LEGACY]     return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _connected_routes(first, second):
# [LEGACY]     destination = str(
# [LEGACY]         _get(first, "destination_icao", "") or ""
# [LEGACY]     ).strip().upper()
# [LEGACY]     origin = str(
# [LEGACY]         _get(second, "origin_icao", "") or ""
# [LEGACY]     ).strip().upper()
# [LEGACY] 
# [LEGACY]     return bool(destination and origin and destination == origin)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_connected_route_chains(
# [LEGACY]     schedules,
# [LEGACY]     start_index,
# [LEGACY]     hub_icao,
# [LEGACY]     max_round_trips=3,
# [LEGACY]     max_routes=6,
# [LEGACY] ):
# [LEGACY]     """
# [LEGACY]     Build consecutive chain options of unassigned routes that end at the airline hub
# [LEGACY]     or return to base, yielding options for 1, 2, or up to max_round_trips (max 6 legs).
# [LEGACY] 
# [LEGACY]     Returns a list of valid chains: [chain_1_rt, chain_2_rt, chain_3_rt].
# [LEGACY]     """
# [LEGACY]     if start_index < 0 or start_index >= len(schedules):
# [LEGACY]         return []
# [LEGACY] 
# [LEGACY]     if isinstance(hub_icao, str):
# [LEGACY]         hubs = {hub_icao.strip().upper()}
# [LEGACY]     else:
# [LEGACY]         hubs = {
# [LEGACY]             str(hub).strip().upper()
# [LEGACY]             for hub in (hub_icao or (DEFAULT_HUB_ICAO,))
# [LEGACY]             if hub
# [LEGACY]         }
# [LEGACY]     routes = []
# [LEGACY]     chains = []
# [LEGACY]     previous = None
# [LEGACY]     start_origin = str(
# [LEGACY]         _get(schedules[start_index], "origin_icao", "") or ""
# [LEGACY]     ).strip().upper()
# [LEGACY]     completed_round_trips = 0
# [LEGACY] 
# [LEGACY]     for route in schedules[start_index:]:
# [LEGACY]         if len(routes) >= max_routes:
# [LEGACY]             break
# [LEGACY] 
# [LEGACY]         if _is_unavailable_status(route) or (_get(route, "crew", []) or []):
# [LEGACY]             break
# [LEGACY] 
# [LEGACY]         origin = str(
# [LEGACY]             _get(route, "origin_icao", "") or ""
# [LEGACY]         ).strip().upper()
# [LEGACY]         destination = str(
# [LEGACY]             _get(route, "destination_icao", "") or ""
# [LEGACY]         ).strip().upper()
# [LEGACY] 
# [LEGACY]         if not origin or not destination:
# [LEGACY]             break
# [LEGACY] 
# [LEGACY]         if previous is not None and not _connected_routes(previous, route):
# [LEGACY]             break
# [LEGACY] 
# [LEGACY]         routes.append(route)
# [LEGACY] 
# [LEGACY]         is_round_trip_end = (
# [LEGACY]             destination in hubs
# [LEGACY]             or destination == start_origin
# [LEGACY]             or (
# [LEGACY]                 len(routes) % 2 == 0
# [LEGACY]                 and destination
# [LEGACY]                 == str(
# [LEGACY]                     _get(routes[len(routes) - 2], "origin_icao", "") or ""
# [LEGACY]                 ).strip().upper()
# [LEGACY]             )
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         if is_round_trip_end:
# [LEGACY]             completed_round_trips += 1
# [LEGACY]             chains.append(list(routes))
# [LEGACY]             if completed_round_trips >= max_round_trips or len(routes) >= max_routes:
# [LEGACY]                 break
# [LEGACY] 
# [LEGACY]         previous = route
# [LEGACY] 
# [LEGACY]     if not chains and routes:
# [LEGACY]         final_dest = str(_get(routes[-1], "destination_icao", "") or "").strip().upper()
# [LEGACY]         if final_dest in hubs or final_dest == start_origin or len(routes) % 2 == 0:
# [LEGACY]             chains.append(list(routes))
# [LEGACY] 
# [LEGACY]     return chains
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_connected_route_chain(
# [LEGACY]     schedules,
# [LEGACY]     start_index,
# [LEGACY]     hub_icao,
# [LEGACY]     max_round_trips=3,
# [LEGACY]     max_routes=6,
# [LEGACY] ):
# [LEGACY]     chains = _build_connected_route_chains(
# [LEGACY]         schedules,
# [LEGACY]         start_index,
# [LEGACY]         hub_icao,
# [LEGACY]         max_round_trips=max_round_trips,
# [LEGACY]         max_routes=max_routes,
# [LEGACY]     )
# [LEGACY]     return chains[-1] if chains else []
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_ids(routes):
# [LEGACY]     return [str(_get(route, "id")) for route in routes]
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_option_label_chain(routes):
# [LEGACY]     callsigns = list(dict.fromkeys(
# [LEGACY]         str(_get(route, "callsign", "") or "").strip()
# [LEGACY]         for route in routes
# [LEGACY]         if _get(route, "callsign")
# [LEGACY]     ))
# [LEGACY]     if not callsigns:
# [LEGACY]         callsign_label = "Scheduled route"
# [LEGACY]     elif len(callsigns) == 1:
# [LEGACY]         callsign_label = callsigns[0]
# [LEGACY]     else:
# [LEGACY]         parts = [re.fullmatch(r"(.*?)(\d+)", callsign) for callsign in callsigns]
# [LEGACY]         if all(parts) and len({part.group(1) for part in parts if part}) == 1:
# [LEGACY]             callsign_label = (
# [LEGACY]                 f"{callsigns[0]} (and "
# [LEGACY]                 f"{', '.join(part.group(2) for part in parts[1:])})"
# [LEGACY]             )
# [LEGACY]         else:
# [LEGACY]             callsign_label = f"{callsigns[0]} (and {', '.join(callsigns[1:])})"
# [LEGACY] 
# [LEGACY]     airports = [
# [LEGACY]         str(_get(routes[0], "origin_icao", "") or "???").strip().upper()
# [LEGACY]     ]
# [LEGACY]     airports.extend(
# [LEGACY]         str(_get(route, "destination_icao", "") or "???").strip().upper()
# [LEGACY]         for route in routes
# [LEGACY]     )
# [LEGACY]     return f"{callsign_label} - {'-'.join(airports)}"[:100]
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_start_key(route):
# [LEGACY]     return (
# [LEGACY]         str(_get(route, "callsign", "") or "").strip().casefold(),
# [LEGACY]         str(_get(route, "origin_icao", "") or "").strip().upper(),
# [LEGACY]         str(_get(route, "destination_icao", "") or "").strip().upper(),
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_chain_description(routes):
# [LEGACY]     return " → ".join(
# [LEGACY]         str(_get(route, "destination_icao", "") or "???").upper()
# [LEGACY]         for route in routes
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class AircraftCategorySelect(discord.ui.Select):
# [LEGACY]     def __init__(self, cog, pilot, aircraft):
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.aircraft = aircraft
# [LEGACY] 
# [LEGACY]         available_categories = [
# [LEGACY]             name
# [LEGACY]             for name in ("Airbus", "Boeing", "Other", "Qatar Cargo")
# [LEGACY]             if any(_aircraft_category(a) == name for a in aircraft)
# [LEGACY]         ]
# [LEGACY]         if RETIRED_REGISTRATIONS:
# [LEGACY]             available_categories.append("Retired")
# [LEGACY] 
# [LEGACY]         options = [
# [LEGACY]             discord.SelectOption(
# [LEGACY]                 label=name,
# [LEGACY]                 description=(
# [LEGACY]                     "1 retired aircraft"
# [LEGACY]                     if name == "Retired"
# [LEGACY]                     else f"{sum(_aircraft_category(a) == name for a in aircraft)} aircraft"
# [LEGACY]                 ),
# [LEGACY]             )
# [LEGACY]             for name in available_categories
# [LEGACY]         ]
# [LEGACY] 
# [LEGACY]         super().__init__(
# [LEGACY]             placeholder="Choose aircraft type…",
# [LEGACY]             min_values=1,
# [LEGACY]             max_values=1,
# [LEGACY]             options=options,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def callback(self, interaction):
# [LEGACY]         if str(interaction.user.id) != str(self.pilot.get("discordid")):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Only the requesting pilot can use this menu.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         category = self.values[0]
# [LEGACY]         selected = (
# [LEGACY]             _retired_aircraft()
# [LEGACY]             if category == "Retired"
# [LEGACY]             else [
# [LEGACY]                 aircraft
# [LEGACY]                 for aircraft in self.aircraft
# [LEGACY]                 if _aircraft_category(aircraft) == category
# [LEGACY]             ]
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             content=(
# [LEGACY]                 f"**{category} aircraft** — choose a registration. "
# [LEGACY]                 "Airline and model are shown."
# [LEGACY]             ),
# [LEGACY]             view=AircraftListView(self.cog, self.pilot, selected, category),
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class AircraftListSelect(discord.ui.Select):
# [LEGACY]     def __init__(self, cog, pilot, aircraft, category, page=0):
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.aircraft = aircraft
# [LEGACY]         self.category = category
# [LEGACY]         self.page = page
# [LEGACY] 
# [LEGACY]         page_items = aircraft[page * 25:(page + 1) * 25]
# [LEGACY]         options = [
# [LEGACY]             discord.SelectOption(
# [LEGACY]                 label=(_registration(item) or "Unknown")[:100],
# [LEGACY]                 description=_model_label(item)[:100],
# [LEGACY]                 value=str(_get(item, "id")),
# [LEGACY]             )
# [LEGACY]             for item in page_items
# [LEGACY]             if _get(item, "id") not in (None, "")
# [LEGACY]         ]
# [LEGACY] 
# [LEGACY]         super().__init__(
# [LEGACY]             placeholder=(
# [LEGACY]                 f"Choose {category} registration "
# [LEGACY]                 f"(page {page + 1}/{max(1, (len(aircraft) + 24) // 25)})…"
# [LEGACY]             ),
# [LEGACY]             min_values=1,
# [LEGACY]             max_values=1,
# [LEGACY]             options=options,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def callback(self, interaction):
# [LEGACY]         if str(interaction.user.id) != str(self.pilot.get("discordid")):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Only the requesting pilot can use this menu.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         aircraft = next(
# [LEGACY]             (
# [LEGACY]                 item
# [LEGACY]                 for item in self.aircraft
# [LEGACY]                 if str(_get(item, "id")) == self.values[0]
# [LEGACY]             ),
# [LEGACY]             None,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         if aircraft is None:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Aircraft not found. Run `/request-flight` again.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if _registration(aircraft) in RETIRED_REGISTRATIONS:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "✈️ **A7BFC · Boeing 777F**\n"
# [LEGACY]                 "She was a beauty—every cargo run showed what a 777F could do. "
# [LEGACY]                 "Though she has retired from the fleet, her legacy still flies "
# [LEGACY]                 "on in every aircraft following in her contrail.",
# [LEGACY]                 ephemeral=False,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await self.cog.show_aircraft_route(interaction, self.pilot, aircraft)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class AircraftListView(discord.ui.View):
# [LEGACY]     def __init__(self, cog, pilot, aircraft, category, page=0):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY] 
# [LEGACY]         self.add_item(
# [LEGACY]             AircraftListSelect(cog, pilot, aircraft, category, page)
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         if page > 0:
# [LEGACY]             self.add_item(
# [LEGACY]                 AircraftPageButton(
# [LEGACY]                     cog, pilot, aircraft, category, page - 1, "Previous"
# [LEGACY]                 )
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         if (page + 1) * 25 < len(aircraft):
# [LEGACY]             self.add_item(
# [LEGACY]                 AircraftPageButton(
# [LEGACY]                     cog, pilot, aircraft, category, page + 1, "Next"
# [LEGACY]                 )
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         self.add_item(
# [LEGACY]             AircraftPageButton(
# [LEGACY]                 cog,
# [LEGACY]                 pilot,
# [LEGACY]                 aircraft,
# [LEGACY]                 category,
# [LEGACY]                 0,
# [LEGACY]                 "Back to categories",
# [LEGACY]                 back=True,
# [LEGACY]             )
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class AircraftPageButton(discord.ui.Button):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog,
# [LEGACY]         pilot,
# [LEGACY]         aircraft,
# [LEGACY]         category,
# [LEGACY]         page,
# [LEGACY]         label,
# [LEGACY]         back=False,
# [LEGACY]     ):
# [LEGACY]         super().__init__(
# [LEGACY]             label=label,
# [LEGACY]             style=discord.ButtonStyle.secondary,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.aircraft = aircraft
# [LEGACY]         self.category = category
# [LEGACY]         self.page = page
# [LEGACY]         self.back = back
# [LEGACY] 
# [LEGACY]     async def callback(self, interaction):
# [LEGACY]         if str(interaction.user.id) != str(self.pilot.get("discordid")):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Only the requesting pilot can use this menu.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if self.back:
# [LEGACY]             aircraft = self.cog._aircraft_cache or self.aircraft
# [LEGACY] 
# [LEGACY]             await interaction.response.edit_message(
# [LEGACY]                 content="Choose an aircraft category:",
# [LEGACY]                 view=AircraftSelectView(self.cog, self.pilot, aircraft),
# [LEGACY]             )
# [LEGACY]         else:
# [LEGACY]             await interaction.response.edit_message(
# [LEGACY]                 content=f"**{self.category} aircraft** — choose a registration:",
# [LEGACY]                 view=AircraftListView(
# [LEGACY]                     self.cog,
# [LEGACY]                     self.pilot,
# [LEGACY]                     self.aircraft,
# [LEGACY]                     self.category,
# [LEGACY]                     self.page,
# [LEGACY]                 ),
# [LEGACY]             )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class AircraftSelectView(discord.ui.View):
# [LEGACY]     def __init__(self, cog, pilot, aircraft):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY]         self.add_item(AircraftCategorySelect(cog, pilot, aircraft))
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class RouteStartSelect(discord.ui.Select):
# [LEGACY]     """Let the pilot choose which valid scheduled route chain to request."""
# [LEGACY] 
# [LEGACY]     def __init__(self, cog, pilot, aircraft, schedules, choices, page=0):
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.aircraft = aircraft
# [LEGACY]         self.schedules = schedules
# [LEGACY]         self.choices = choices
# [LEGACY]         self.page = page
# [LEGACY] 
# [LEGACY]         page_items = choices[page * 25:(page + 1) * 25]
# [LEGACY]         options = []
# [LEGACY] 
# [LEGACY]         is_cargo = is_cargo_registration(_registration(aircraft))
# [LEGACY]         for start_index, routes in page_items:
# [LEGACY]             num_legs = len(routes)
# [LEGACY]             if is_cargo:
# [LEGACY]                 prefix = f"{num_legs} cargo leg(s) · "
# [LEGACY]             else:
# [LEGACY]                 num_rt = num_legs // 2 if num_legs % 2 == 0 else None
# [LEGACY]                 rt_desc = (
# [LEGACY]                     f"{num_rt} round trip{'s' if num_rt > 1 else ''}"
# [LEGACY]                     if num_rt
# [LEGACY]                     else f"{num_legs} leg{'s' if num_legs > 1 else ''}"
# [LEGACY]                 )
# [LEGACY]                 prefix = f"{rt_desc} ({num_legs} legs) · "
# [LEGACY] 
# [LEGACY]             label = _route_option_label_chain(routes)
# [LEGACY]             if not is_cargo and num_legs % 2 == 0:
# [LEGACY]                 num_rt = num_legs // 2
# [LEGACY]                 tag = f"[{num_rt} RT] "
# [LEGACY]                 if not label.startswith("["):
# [LEGACY]                     label = f"{tag}{label}"
# [LEGACY] 
# [LEGACY]             options.append(
# [LEGACY]                 discord.SelectOption(
# [LEGACY]                     label=label[:100],
# [LEGACY]                     description=(
# [LEGACY]                         prefix + _route_chain_description(routes)
# [LEGACY]                     )[:100],
# [LEGACY]                     value=f"{start_index}:{len(routes)}",
# [LEGACY]                 )
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         super().__init__(
# [LEGACY]             placeholder=(
# [LEGACY]                 f"Choose your route "
# [LEGACY]                 f"(page {page + 1}/{max(1, (len(choices) + 24) // 25)})…"
# [LEGACY]             ),
# [LEGACY]             min_values=1,
# [LEGACY]             max_values=1,
# [LEGACY]             options=options,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def callback(self, interaction):
# [LEGACY]         if str(interaction.user.id) != str(self.pilot.get("discordid")):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Only the requesting pilot can use this menu.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         val = str(self.values[0])
# [LEGACY]         start_index = -1
# [LEGACY]         leg_count = None
# [LEGACY]         if ":" in val:
# [LEGACY]             parts = val.split(":", 1)
# [LEGACY]             try:
# [LEGACY]                 start_index = int(parts[0])
# [LEGACY]                 leg_count = int(parts[1])
# [LEGACY]             except (TypeError, ValueError):
# [LEGACY]                 pass
# [LEGACY]         else:
# [LEGACY]             try:
# [LEGACY]                 start_index = int(val)
# [LEGACY]             except (TypeError, ValueError):
# [LEGACY]                 pass
# [LEGACY] 
# [LEGACY]         _debug_log(
# [LEGACY]             "RouteStartSelect.callback: user=%s raw_value=%r parsed start_index=%s leg_count=%s",
# [LEGACY]             interaction.user.id,
# [LEGACY]             self.values[0],
# [LEGACY]             start_index,
# [LEGACY]             leg_count,
# [LEGACY]         )
# [LEGACY]         if start_index < 0:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Invalid route selection. Run `/request-flight` again.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         selected_routes = next(
# [LEGACY]             (
# [LEGACY]                 routes
# [LEGACY]                 for index, routes in self.choices
# [LEGACY]                 if index == start_index
# [LEGACY]                 and (leg_count is None or len(routes) == leg_count)
# [LEGACY]             ),
# [LEGACY]             None,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         if not selected_routes:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "That route option is no longer available. Run `/request-flight` again.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await self.cog.show_route_confirmation(
# [LEGACY]             interaction,
# [LEGACY]             self.pilot,
# [LEGACY]             self.aircraft,
# [LEGACY]             self.schedules,
# [LEGACY]             start_index,
# [LEGACY]             selected_routes,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class RouteStartView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog,
# [LEGACY]         pilot,
# [LEGACY]         aircraft,
# [LEGACY]         schedules,
# [LEGACY]         choices,
# [LEGACY]         page=0,
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY] 
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.aircraft = aircraft
# [LEGACY]         self.schedules = schedules
# [LEGACY]         self.choices = choices
# [LEGACY]         self.page = page
# [LEGACY] 
# [LEGACY]         self._rebuild()
# [LEGACY] 
# [LEGACY]     def _rebuild(self):
# [LEGACY]         self.clear_items()
# [LEGACY] 
# [LEGACY]         self.add_item(
# [LEGACY]             RouteStartSelect(
# [LEGACY]                 self.cog,
# [LEGACY]                 self.pilot,
# [LEGACY]                 self.aircraft,
# [LEGACY]                 self.schedules,
# [LEGACY]                 self.choices,
# [LEGACY]                 self.page,
# [LEGACY]             )
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         if self.page > 0:
# [LEGACY]             previous = discord.ui.Button(
# [LEGACY]                 label="Previous",
# [LEGACY]                 style=discord.ButtonStyle.secondary,
# [LEGACY]                 row=1,
# [LEGACY]             )
# [LEGACY]             previous.callback = self.previous_page
# [LEGACY]             self.add_item(previous)
# [LEGACY] 
# [LEGACY]         if (self.page + 1) * 25 < len(self.choices):
# [LEGACY]             next_button = discord.ui.Button(
# [LEGACY]                 label="Next",
# [LEGACY]                 style=discord.ButtonStyle.secondary,
# [LEGACY]                 row=1,
# [LEGACY]             )
# [LEGACY]             next_button.callback = self.next_page
# [LEGACY]             self.add_item(next_button)
# [LEGACY] 
# [LEGACY]     async def previous_page(self, interaction):
# [LEGACY]         if str(interaction.user.id) != str(self.pilot.get("discordid")):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Only the requesting pilot can use this menu.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         self.page = max(0, self.page - 1)
# [LEGACY]         self._rebuild()
# [LEGACY]         await interaction.response.edit_message(view=self)
# [LEGACY] 
# [LEGACY]     async def next_page(self, interaction):
# [LEGACY]         if str(interaction.user.id) != str(self.pilot.get("discordid")):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Only the requesting pilot can use this menu.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         max_page = max(0, (len(self.choices) - 1) // 25)
# [LEGACY]         self.page = min(max_page, self.page + 1)
# [LEGACY]         self._rebuild()
# [LEGACY]         await interaction.response.edit_message(view=self)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class CopilotCallsignModal(discord.ui.Modal, title="Set Co-pilot"):
# [LEGACY]     callsign = discord.ui.TextInput(
# [LEGACY]         label="Co-pilot callsign",
# [LEGACY]         placeholder="Enter a VA callsign, e.g. QRV133 or 133",
# [LEGACY]         required=True,
# [LEGACY]         max_length=50,
# [LEGACY]     )
# [LEGACY] 
# [LEGACY]     def __init__(self, parent_view):
# [LEGACY]         super().__init__(timeout=300)
# [LEGACY]         self.parent_view = parent_view
# [LEGACY] 
# [LEGACY]     async def on_submit(self, interaction):
# [LEGACY]         view = self.parent_view
# [LEGACY] 
# [LEGACY]         if view.claimed:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "This request has already been processed.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         value = str(self.callsign.value).strip().upper()
# [LEGACY] 
# [LEGACY]         if not value:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Enter a valid pilot callsign.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         callsign = f"QRV{value.zfill(3)}" if value.isdigit() else value
# [LEGACY]         model = getattr(view.cog.bot, "pilots_model", None)
# [LEGACY] 
# [LEGACY]         if model is None:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Pilot database unavailable. Contact staff.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             copilot = await model.get_pilot_by_callsign(callsign)
# [LEGACY]         except Exception as exc:
# [LEGACY] 
# [LEGACY]             log.exception("Co-pilot lookup failed for %s", callsign)
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Could not look up that callsign. Try again later.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if not copilot:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 f"No active pilot profile found for `{callsign}`.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         copilot_id = str(copilot.get("ifuserid") or "").strip()
# [LEGACY] 
# [LEGACY]         if not copilot_id:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 f"`{callsign}` has no Infinite Flight user ID in the database.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if copilot_id == view.pilot_if_user_id:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "You cannot select yourself as co-pilot.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         view.copilot = copilot
# [LEGACY]         view.copilot_if_user_id = copilot_id
# [LEGACY]         view.copilot_callsign = str(copilot.get("callsign") or callsign)
# [LEGACY] 
# [LEGACY]         if view.message and view.confirmation_embed:
# [LEGACY]             embed = view.confirmation_embed.copy()
# [LEGACY] 
# [LEGACY]             for index, field in enumerate(embed.fields):
# [LEGACY]                 if field.name == "Co-pilot":
# [LEGACY]                     embed.set_field_at(
# [LEGACY]                         index,
# [LEGACY]                         name="Co-pilot",
# [LEGACY]                         value=view.copilot_callsign,
# [LEGACY]                         inline=False,
# [LEGACY]                     )
# [LEGACY]                     break
# [LEGACY] 
# [LEGACY]             view.confirmation_embed = embed
# [LEGACY] 
# [LEGACY]             try:
# [LEGACY]                 await view.message.edit(embed=embed, view=view)
# [LEGACY]             except Exception as exc:
# [LEGACY] 
# [LEGACY]                 log.exception("Could not update confirmation embed")
# [LEGACY] 
# [LEGACY]         confirmation_view = CopilotConfirmationView(view)
# [LEGACY]         await interaction.response.send_message(
# [LEGACY]             f"Co-pilot set to **{view.copilot_callsign}**. Confirm to continue.",
# [LEGACY]             ephemeral=True,
# [LEGACY]             view=confirmation_view,
# [LEGACY]         )
# [LEGACY]         confirmation_view.message = await interaction.original_response()
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class ClaimRouteView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog,
# [LEGACY]         pilot,
# [LEGACY]         aircraft,
# [LEGACY]         schedule,
# [LEGACY]         pilot_if_user_id,
# [LEGACY]         routes_to_assign,
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=300)
# [LEGACY] 
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.aircraft = aircraft
# [LEGACY]         self.schedule = schedule
# [LEGACY]         self.pilot_if_user_id = str(pilot_if_user_id)
# [LEGACY]         self.routes_to_assign = list(routes_to_assign)
# [LEGACY] 
# [LEGACY]         self.claimed = False
# [LEGACY]         self.copilot = None
# [LEGACY]         self.copilot_if_user_id = None
# [LEGACY]         self.copilot_callsign = None
# [LEGACY]         self.message = None
# [LEGACY]         self.confirmation_embed = None
# [LEGACY] 
# [LEGACY]     async def on_timeout(self):
# [LEGACY]         if self.claimed or self.message is None:
# [LEGACY]             return
# [LEGACY]         for child in self.children:
# [LEGACY]             child.disabled = True
# [LEGACY]         try:
# [LEGACY]             await self.message.edit(
# [LEGACY]                 content="This flight request expired. Run `/request-flight` again.",
# [LEGACY]                 view=self,
# [LEGACY]             )
# [LEGACY]         except discord.HTTPException:
# [LEGACY]             log.exception("Could not disable expired route confirmation")
# [LEGACY] 
# [LEGACY]     async def interaction_check(self, interaction):
# [LEGACY]         if str(interaction.user.id) != str(self.pilot.get("discordid")):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Only the requesting pilot can confirm this flight.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return False
# [LEGACY] 
# [LEGACY]         return True
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="Set Co-pilot",
# [LEGACY]         style=discord.ButtonStyle.primary,
# [LEGACY]         row=1,
# [LEGACY]     )
# [LEGACY]     async def set_copilot(self, interaction, button):
# [LEGACY]         if self.claimed:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "This request has already been processed.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await interaction.response.send_modal(CopilotCallsignModal(self))
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="Confirm & Assign Listed Routes",
# [LEGACY]         style=discord.ButtonStyle.success,
# [LEGACY]         row=0,
# [LEGACY]     )
# [LEGACY]     async def confirm(self, interaction, button):
# [LEGACY]         if self.claimed:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "This request has already been processed.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         self.claimed = True
# [LEGACY] 
# [LEGACY]         for child in self.children:
# [LEGACY]             child.disabled = True
# [LEGACY] 
# [LEGACY]         if interaction.response.is_done():
# [LEGACY]             await interaction.edit_original_response(view=None)
# [LEGACY]         else:
# [LEGACY]             await interaction.response.edit_message(view=self)
# [LEGACY]         if (
# [LEGACY]             self.message
# [LEGACY]             and interaction.message
# [LEGACY]             and self.message.id != interaction.message.id
# [LEGACY]         ):
# [LEGACY]             try:
# [LEGACY]                 await self.message.edit(view=self)
# [LEGACY]             except discord.HTTPException:
# [LEGACY]                 log.exception("Could not disable the original route confirmation")
# [LEGACY] 
# [LEGACY]         assigned = []
# [LEGACY]         failed_route = None
# [LEGACY]         schedule_order_note = ""
# [LEGACY]         registration = _registration(self.aircraft)
# [LEGACY]         _debug_log(
# [LEGACY]             "ClaimRouteView.confirm: triggered by discord_user=%s pilot_if_user_id=%s copilot_if_user_id=%s aircraft=%s routes_to_assign=%s",
# [LEGACY]             interaction.user.id,
# [LEGACY]             self.pilot_if_user_id,
# [LEGACY]             self.copilot_if_user_id,
# [LEGACY]             registration,
# [LEGACY]             _route_ids(self.routes_to_assign),
# [LEGACY]         )
# [LEGACY]         hub = _aircraft_hub(self.aircraft)
# [LEGACY]         hubs = _aircraft_hubs(self.aircraft)
# [LEGACY]         airline = _airline_name(self.aircraft)
# [LEGACY]         cargo_aircraft = is_cargo_registration(registration)
# [LEGACY] 
# [LEGACY]         await self.cog._booking_lock.acquire()
# [LEGACY]         try:
# [LEGACY]             manager = getattr(self.cog.bot, "if_live_manager", None)
# [LEGACY] 
# [LEGACY]             if manager is None:
# [LEGACY]                 raise RuntimeError(
# [LEGACY]                     "Infinite Flight Live manager is not initialized"
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]                 aircraft_id = str(_get(self.aircraft, "id"))
# [LEGACY] 
# [LEGACY]                 try:
# [LEGACY]                     organization_schedules = (
# [LEGACY]                         await self.cog.get_organization_schedules(client)
# [LEGACY]                     )
# [LEGACY]                 except Exception as exc:
# [LEGACY] 
# [LEGACY]                     log.exception(
# [LEGACY]                         "Could not verify organization-wide aircraft bookings"
# [LEGACY]                     )
# [LEGACY]                     await interaction.edit_original_response(
# [LEGACY]                         content=(
# [LEGACY]                             "I couldn't verify your current aircraft bookings, "
# [LEGACY]                             "so nothing was assigned. Please try again shortly."
# [LEGACY]                         ),
# [LEGACY]                         embed=None,
# [LEGACY]                         view=None,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 pilot_bookings, pilot_ready = await self.cog.booked_aircraft_ids(
# [LEGACY]                     client,
# [LEGACY]                     self.pilot_if_user_id,
# [LEGACY]                     schedules=organization_schedules,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 if len(pilot_bookings - {aircraft_id}) >= MAX_BOOKED_AIRCRAFT:
# [LEGACY]                     _debug_log(
# [LEGACY]                         "ClaimRouteView.confirm: pilot %s reached booking limit %d/%d (%s)",
# [LEGACY]                         self.pilot_if_user_id,
# [LEGACY]                         len(pilot_bookings - {aircraft_id}),
# [LEGACY]                         MAX_BOOKED_AIRCRAFT,
# [LEGACY]                         sorted(pilot_bookings),
# [LEGACY]                     )
# [LEGACY]                     await interaction.edit_original_response(
# [LEGACY]                         content=(
# [LEGACY]                             "⛔ **Aircraft booking limit reached.** You already have "
# [LEGACY]                             f"{MAX_BOOKED_AIRCRAFT} other aircraft with unflown outbound routes assigned. "
# [LEGACY]                             "Flights that have taken off and return legs do not count. "
# [LEGACY]                             "Contact a Live Admin if you believe this is incorrect."
# [LEGACY]                         ),
# [LEGACY]                         embed=None,
# [LEGACY]                         view=None,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 if not pilot_ready:
# [LEGACY]                     log.warning(
# [LEGACY]                         "Booking check for pilot %s is incomplete; continuing with "
# [LEGACY]                         "known cached assignments. Global booking limit is not guaranteed.",
# [LEGACY]                         self.pilot_if_user_id,
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                 if self.copilot_if_user_id:
# [LEGACY]                     copilot_bookings, copilot_ready = (
# [LEGACY]                         await self.cog.booked_aircraft_ids(
# [LEGACY]                             client,
# [LEGACY]                             self.copilot_if_user_id,
# [LEGACY]                             schedules=organization_schedules,
# [LEGACY]                         )
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                     if len(copilot_bookings - {aircraft_id}) >= MAX_BOOKED_AIRCRAFT:
# [LEGACY]                         await interaction.edit_original_response(
# [LEGACY]                             content=(
# [LEGACY]                                 "⛔ **Co-pilot aircraft booking limit reached.** "
# [LEGACY]                                 f"{self.copilot_callsign} already has {MAX_BOOKED_AIRCRAFT} other aircraft "
# [LEGACY]                                 "with unflown outbound routes assigned. Flights that "
# [LEGACY]                                 "have taken off and return legs do not count. Choose "
# [LEGACY]                                 "another co-pilot or contact a Live Admin."
# [LEGACY]                             ),
# [LEGACY]                             embed=None,
# [LEGACY]                             view=None,
# [LEGACY]                         )
# [LEGACY]                         return
# [LEGACY] 
# [LEGACY]                     if not copilot_ready:
# [LEGACY]                         log.warning(
# [LEGACY]                             "Booking check for co-pilot %s is incomplete; continuing "
# [LEGACY]                             "with known cached assignments.",
# [LEGACY]                             self.copilot_if_user_id,
# [LEGACY]                         )
# [LEGACY] 
# [LEGACY]                 schedules = _schedules_for_aircraft(
# [LEGACY]                     _active_schedules(
# [LEGACY]                         await self.cog.get_schedules(
# [LEGACY]                             client,
# [LEGACY]                             aircraft_id,
# [LEGACY]                             force=True,
# [LEGACY]                         )
# [LEGACY]                     ),
# [LEGACY]                     aircraft_id,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 if not schedules:
# [LEGACY]                     await interaction.edit_original_response(
# [LEGACY]                         content=(
# [LEGACY]                             f"{registration} has no active scheduled "
# [LEGACY]                             f"{'cargo ' if cargo_aircraft else ''}routes. "
# [LEGACY]                             "Contact a Live Admin."
# [LEGACY]                         ),
# [LEGACY]                         embed=None,
# [LEGACY]                         view=None,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 current_first = next(
# [LEGACY]                     (
# [LEGACY]                         route
# [LEGACY]                         for route in schedules
# [LEGACY]                         if str(_get(route, "id")) == str(_get(self.schedule, "id"))
# [LEGACY]                     ),
# [LEGACY]                     None,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 if (
# [LEGACY]                     current_first is None
# [LEGACY]                     or _is_unavailable_status(current_first)
# [LEGACY]                     or (_get(current_first, "crew", []) or [])
# [LEGACY]                 ):
# [LEGACY]                     await interaction.edit_original_response(
# [LEGACY]                         content=(
# [LEGACY]                             "The route you selected is no longer available. "
# [LEGACY]                             "Nothing was assigned; run `/request-flight` again."
# [LEGACY]                         ),
# [LEGACY]                         embed=None,
# [LEGACY]                         view=None,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 if cargo_aircraft and _has_active_assignment_for_pilots(
# [LEGACY]                     schedules,
# [LEGACY]                     (self.pilot_if_user_id, self.copilot_if_user_id),
# [LEGACY]                 ):
# [LEGACY]                     await interaction.edit_original_response(
# [LEGACY]                         content=(
# [LEGACY]                             f"**{registration} cargo routes are booked two legs at "
# [LEGACY]                             "a time.** Finish your currently assigned cargo leg(s) "
# [LEGACY]                             "before booking the next pair."
# [LEGACY]                         ),
# [LEGACY]                         embed=None,
# [LEGACY]                         view=None,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 start_index = next(
# [LEGACY]                     (
# [LEGACY]                         index
# [LEGACY]                         for index, route in enumerate(schedules)
# [LEGACY]                         if str(_get(route, "id")) == str(_get(self.schedule, "id"))
# [LEGACY]                     ),
# [LEGACY]                     -1,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 valid_chains = (
# [LEGACY]                     [_build_cargo_route_chain(schedules, start_index)]
# [LEGACY]                     if cargo_aircraft
# [LEGACY]                     else _build_connected_route_chains(
# [LEGACY]                         schedules,
# [LEGACY]                         start_index,
# [LEGACY]                         hubs,
# [LEGACY]                     )
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 target_ids = _route_ids(self.routes_to_assign)
# [LEGACY]                 matched_chain = next(
# [LEGACY]                     (
# [LEGACY]                         chain
# [LEGACY]                         for chain in valid_chains
# [LEGACY]                         if _route_ids(chain) == target_ids
# [LEGACY]                     ),
# [LEGACY]                     None,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 if not matched_chain:
# [LEGACY]                     _debug_log(
# [LEGACY]                         "ClaimRouteView.confirm: matched_chain not found! target_ids=%s valid_chains=%s",
# [LEGACY]                         target_ids,
# [LEGACY]                         [_route_ids(c) for c in valid_chains],
# [LEGACY]                     )
# [LEGACY]                     if cargo_aircraft:
# [LEGACY]                         changed_route_message = (
# [LEGACY]                             "The selected cargo legs changed or are no longer "
# [LEGACY]                             "available. Nothing was assigned; run `/request-flight` "
# [LEGACY]                             "again."
# [LEGACY]                         )
# [LEGACY]                     else:
# [LEGACY]                         changed_route_message = (
# [LEGACY]                             "The selected route chain changed or no longer returns "
# [LEGACY]                             f"to the airline hub ({hub}). Nothing was assigned; "
# [LEGACY]                             "run `/request-flight` again."
# [LEGACY]                         )
# [LEGACY]                     await interaction.edit_original_response(
# [LEGACY]                         content=changed_route_message,
# [LEGACY]                         embed=None,
# [LEGACY]                         view=None,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 insertion_index, after_id = _assigned_schedule_prefix(schedules)
# [LEGACY]                 route_ids = _route_ids(matched_chain)
# [LEGACY]                 _debug_log(
# [LEGACY]                     "ClaimRouteView.confirm: aircraft=%s (%s) matched_chain=%s insertion_index=%s after_id=%s",
# [LEGACY]                     registration,
# [LEGACY]                     aircraft_id,
# [LEGACY]                     route_ids,
# [LEGACY]                     insertion_index,
# [LEGACY]                     after_id,
# [LEGACY]                 )
# [LEGACY]                 already_positioned = (
# [LEGACY]                     _route_ids(
# [LEGACY]                         schedules[
# [LEGACY]                             insertion_index : insertion_index + len(route_ids)
# [LEGACY]                         ]
# [LEGACY]                     )
# [LEGACY]                     == route_ids
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 if not already_positioned:
# [LEGACY]                     next_after_id = after_id
# [LEGACY]                     reordered_count = 0
# [LEGACY]                     for route_id in route_ids:
# [LEGACY]                         try:
# [LEGACY]                             reordered = await client.reorder_schedules(
# [LEGACY]                                 aircraft_id,
# [LEGACY]                                 route_id,
# [LEGACY]                                 after_id=next_after_id,
# [LEGACY]                             )
# [LEGACY]                         except Exception as exc:
# [LEGACY] 
# [LEGACY]                             log.exception(
# [LEGACY]                                 "Could not reorder schedule %s for aircraft %s",
# [LEGACY]                                 route_id,
# [LEGACY]                                 aircraft_id,
# [LEGACY]                             )
# [LEGACY]                             partial_reorder_note = (
# [LEGACY]                                 f" Up to {reordered_count + 1} route(s) may already "
# [LEGACY]                                 "have moved; check the schedule before retrying."
# [LEGACY]                                 if reordered_count
# [LEGACY]                                 else ""
# [LEGACY]                             )
# [LEGACY]                             await interaction.edit_original_response(
# [LEGACY]                                 content=(
# [LEGACY]                                     "I couldn't move the selected route chain beneath "
# [LEGACY]                                     "the already-assigned routes. Nothing was assigned;"
# [LEGACY]                                     f"{partial_reorder_note} please contact a Live Admin."
# [LEGACY]                                 ),
# [LEGACY]                                 embed=None,
# [LEGACY]                                 view=None,
# [LEGACY]                             )
# [LEGACY]                             return
# [LEGACY] 
# [LEGACY]                         if not reordered:
# [LEGACY]                             log.warning(
# [LEGACY]                                 "Infinite Flight did not reorder schedule %s "
# [LEGACY]                                 "for aircraft %s.",
# [LEGACY]                                 route_id,
# [LEGACY]                                 aircraft_id,
# [LEGACY]                             )
# [LEGACY]                             partial_reorder_note = (
# [LEGACY]                                 f" Up to {reordered_count} route(s) may already have "
# [LEGACY]                                 "moved; check the schedule before retrying."
# [LEGACY]                                 if reordered_count
# [LEGACY]                                 else ""
# [LEGACY]                             )
# [LEGACY]                             await interaction.edit_original_response(
# [LEGACY]                                 content=(
# [LEGACY]                                     "Infinite Flight rejected the schedule reorder. "
# [LEGACY]                                     "Nothing was assigned;"
# [LEGACY]                                     f"{partial_reorder_note} please contact a Live Admin."
# [LEGACY]                                 ),
# [LEGACY]                                 embed=None,
# [LEGACY]                                 view=None,
# [LEGACY]                             )
# [LEGACY]                             return
# [LEGACY]                         next_after_id = route_id
# [LEGACY]                         reordered_count += 1
# [LEGACY] 
# [LEGACY]                     self.cog._schedule_cache.pop(aircraft_id, None)
# [LEGACY]                     try:
# [LEGACY]                         reordered_schedules = _active_schedules(
# [LEGACY]                             await self.cog.get_schedules(
# [LEGACY]                                 client,
# [LEGACY]                                 aircraft_id,
# [LEGACY]                                 force=True,
# [LEGACY]                             )
# [LEGACY]                         )
# [LEGACY]                     except Exception as exc:
# [LEGACY] 
# [LEGACY]                         log.exception(
# [LEGACY]                             "Could not verify reordered schedules for aircraft %s",
# [LEGACY]                             aircraft_id,
# [LEGACY]                         )
# [LEGACY]                         await interaction.edit_original_response(
# [LEGACY]                             content=(
# [LEGACY]                                 "The schedule reorder was requested, but I couldn't "
# [LEGACY]                                 "verify the new order. Nothing was assigned; please "
# [LEGACY]                                 "check the aircraft schedule before retrying."
# [LEGACY]                             ),
# [LEGACY]                             embed=None,
# [LEGACY]                             view=None,
# [LEGACY]                         )
# [LEGACY]                         return
# [LEGACY] 
# [LEGACY]                     verified_index, _ = _assigned_schedule_prefix(
# [LEGACY]                         reordered_schedules
# [LEGACY]                     )
# [LEGACY]                     if (
# [LEGACY]                         _route_ids(
# [LEGACY]                             reordered_schedules[
# [LEGACY]                                 verified_index : verified_index + len(route_ids)
# [LEGACY]                             ]
# [LEGACY]                         )
# [LEGACY]                         != route_ids
# [LEGACY]                     ):
# [LEGACY]                         log.error(
# [LEGACY]                             "Schedule reorder verification failed for aircraft %s",
# [LEGACY]                             aircraft_id,
# [LEGACY]                         )
# [LEGACY]                         await interaction.edit_original_response(
# [LEGACY]                             content=(
# [LEGACY]                                 "Infinite Flight did not place the selected routes "
# [LEGACY]                                 "beneath the already-assigned routes. Nothing was "
# [LEGACY]                                 "assigned; please contact a Live Admin."
# [LEGACY]                             ),
# [LEGACY]                             embed=None,
# [LEGACY]                             view=None,
# [LEGACY]                         )
# [LEGACY]                         return
# [LEGACY] 
# [LEGACY]                 schedule_order_note = (
# [LEGACY]                     "The selected route chain is beneath all consecutive "
# [LEGACY]                     "already-assigned routes."
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 _debug_log(
# [LEGACY]                     "ClaimRouteView.confirm: starting crew assignment loop for %d route(s) on %s (pilot=%s, copilot=%s)",
# [LEGACY]                     len(matched_chain),
# [LEGACY]                     registration,
# [LEGACY]                     self.pilot_if_user_id,
# [LEGACY]                     self.copilot_if_user_id,
# [LEGACY]                 )
# [LEGACY]                 for current in matched_chain:
# [LEGACY]                     failed_route = current
# [LEGACY] 
# [LEGACY]                     if _is_unavailable_status(current) or (_get(current, "crew", []) or []):
# [LEGACY]                         break
# [LEGACY] 
# [LEGACY]                     if assigned and not _connected_routes(assigned[-1], current):
# [LEGACY]                         break
# [LEGACY] 
# [LEGACY]                     if len(assigned) >= len(self.routes_to_assign):
# [LEGACY]                         break
# [LEGACY] 
# [LEGACY]                     _debug_log(
# [LEGACY]                         "ClaimRouteView.confirm: assigning captain %s to route %s",
# [LEGACY]                         self.pilot_if_user_id,
# [LEGACY]                         _get(current, "id"),
# [LEGACY]                     )
# [LEGACY]                     updated = await client.assign_crew(
# [LEGACY]                         str(_get(current, "id")),
# [LEGACY]                         self.pilot_if_user_id,
# [LEGACY]                         0,
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                     crew = _get(updated, "crew", []) or []
# [LEGACY] 
# [LEGACY]                     if not any(
# [LEGACY]                         _crew_user_id(member) == self.pilot_if_user_id
# [LEGACY]                         for member in crew
# [LEGACY]                     ):
# [LEGACY]                         try:
# [LEGACY]                             refreshed = _active_schedules(
# [LEGACY]                                 await self.cog.get_schedules(
# [LEGACY]                                     client,
# [LEGACY]                                     aircraft_id,
# [LEGACY]                                     force=True,
# [LEGACY]                                 )
# [LEGACY]                             )
# [LEGACY]                         except Exception as exc:
# [LEGACY] 
# [LEGACY]                             log.exception(
# [LEGACY]                                 "Could not verify pilot assignment for route %s",
# [LEGACY]                                 _get(current, "id"),
# [LEGACY]                             )
# [LEGACY]                             break
# [LEGACY] 
# [LEGACY]                         match = next(
# [LEGACY]                             (
# [LEGACY]                                 item
# [LEGACY]                                 for item in refreshed
# [LEGACY]                                 if str(_get(item, "id")) == str(_get(current, "id"))
# [LEGACY]                             ),
# [LEGACY]                             None,
# [LEGACY]                         )
# [LEGACY] 
# [LEGACY]                         crew = _get(match, "crew", []) or [] if match else []
# [LEGACY] 
# [LEGACY]                     pilot_assigned = any(
# [LEGACY]                         _crew_user_id(member) == self.pilot_if_user_id
# [LEGACY]                         for member in crew
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                     if not pilot_assigned:
# [LEGACY]                         _debug_log(
# [LEGACY]                             "ClaimRouteView.confirm: pilot %s NOT confirmed in crew for route %s (crew=%s)",
# [LEGACY]                             self.pilot_if_user_id,
# [LEGACY]                             _get(current, "id"),
# [LEGACY]                             crew,
# [LEGACY]                         )
# [LEGACY]                         break
# [LEGACY] 
# [LEGACY]                     if self.copilot_if_user_id:
# [LEGACY]                         _debug_log(
# [LEGACY]                             "ClaimRouteView.confirm: assigning co-pilot %s to route %s",
# [LEGACY]                             self.copilot_if_user_id,
# [LEGACY]                             _get(current, "id"),
# [LEGACY]                         )
# [LEGACY]                         updated = await client.assign_crew(
# [LEGACY]                             str(_get(current, "id")),
# [LEGACY]                             self.copilot_if_user_id,
# [LEGACY]                             1,
# [LEGACY]                         )
# [LEGACY] 
# [LEGACY]                         crew = _get(updated, "crew", []) or []
# [LEGACY] 
# [LEGACY]                         if not any(
# [LEGACY]                             _crew_user_id(member) == self.copilot_if_user_id
# [LEGACY]                             for member in crew
# [LEGACY]                         ):
# [LEGACY]                             try:
# [LEGACY]                                 refreshed = _active_schedules(
# [LEGACY]                                     await self.cog.get_schedules(
# [LEGACY]                                         client,
# [LEGACY]                                         aircraft_id,
# [LEGACY]                                         force=True,
# [LEGACY]                                     )
# [LEGACY]                                 )
# [LEGACY]                             except Exception as exc:
# [LEGACY] 
# [LEGACY]                                 log.exception(
# [LEGACY]                                     "Could not verify co-pilot assignment for route %s",
# [LEGACY]                                     _get(current, "id"),
# [LEGACY]                                 )
# [LEGACY]                                 break
# [LEGACY] 
# [LEGACY]                             match = next(
# [LEGACY]                                 (
# [LEGACY]                                     item
# [LEGACY]                                     for item in refreshed
# [LEGACY]                                     if str(_get(item, "id")) == str(_get(current, "id"))
# [LEGACY]                                 ),
# [LEGACY]                                 None,
# [LEGACY]                             )
# [LEGACY] 
# [LEGACY]                             crew = _get(match, "crew", []) or [] if match else []
# [LEGACY] 
# [LEGACY]                         if not (
# [LEGACY]                             any(
# [LEGACY]                                 _crew_user_id(member) == self.pilot_if_user_id
# [LEGACY]                                 for member in crew
# [LEGACY]                             )
# [LEGACY]                             and any(
# [LEGACY]                                 _crew_user_id(member) == self.copilot_if_user_id
# [LEGACY]                                 for member in crew
# [LEGACY]                             )
# [LEGACY]                         ):
# [LEGACY]                             log.error(
# [LEGACY]                                 "Could not verify both pilots on route %s",
# [LEGACY]                                 _get(current, "id"),
# [LEGACY]                             )
# [LEGACY]                             break
# [LEGACY] 
# [LEGACY]                     assigned.append(current)
# [LEGACY]                     failed_route = None
# [LEGACY] 
# [LEGACY]                     if len(assigned) >= len(self.routes_to_assign):
# [LEGACY]                         break
# [LEGACY] 
# [LEGACY]             if not assigned:
# [LEGACY]                 _debug_log(
# [LEGACY]                     "ClaimRouteView.confirm: no routes assigned for aircraft=%s pilot=%s",
# [LEGACY]                     registration,
# [LEGACY]                     self.pilot_if_user_id,
# [LEGACY]                 )
# [LEGACY]                 await interaction.edit_original_response(
# [LEGACY]                     content=(
# [LEGACY]                         "I couldn't verify any route assignments. Contact a Live Admin "
# [LEGACY]                         "before retrying, especially if a pilot may have been partially assigned."
# [LEGACY]                     ),
# [LEGACY]                     embed=None,
# [LEGACY]                     view=None,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             route_lines = "\n".join(_route_text(route) for route in assigned)
# [LEGACY]             pilot_name = self.pilot.get(
# [LEGACY]                 "callsign",
# [LEGACY]                 interaction.user.display_name,
# [LEGACY]             )
# [LEGACY]             simbrief_lines = _simbrief_assignment_lines(
# [LEGACY]                 self.cog.bot,
# [LEGACY]                 self.aircraft,
# [LEGACY]                 self.pilot,
# [LEGACY]                 assigned,
# [LEGACY]             )
# [LEGACY]             copilot_line = ""
# [LEGACY] 
# [LEGACY]             if self.copilot:
# [LEGACY]                 discord_id = (
# [LEGACY]                     self.copilot.get("discordid")
# [LEGACY]                     or self.copilot.get("discord_id")
# [LEGACY]                 )
# [LEGACY]                 mention = (
# [LEGACY]                     f"<@{discord_id}>"
# [LEGACY]                     if discord_id
# [LEGACY]                     else f"**{self.copilot_callsign}**"
# [LEGACY]                 )
# [LEGACY]                 copilot_line = (
# [LEGACY]                     f"Co-pilot: {mention} · **{self.copilot_callsign}**\n"
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             leg_blocks = _route_leg_blocks(
# [LEGACY]                 self.cog.bot,
# [LEGACY]                 self.aircraft,
# [LEGACY]                 self.pilot,
# [LEGACY]                 assigned,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             dispatch_message = (
# [LEGACY]                 f"✅ **Flight assignment confirmation**\n"
# [LEGACY]                 f"Pilot: **{pilot_name}**\n"
# [LEGACY]                 f"{copilot_line}"
# [LEGACY]                 f"Aircraft: **{registration}** ({_model_label(self.aircraft)})\n"
# [LEGACY]                 + (
# [LEGACY]                     ""
# [LEGACY]                     if cargo_aircraft
# [LEGACY]                     else f"Airline hub: **{airline} · {hub}**\n"
# [LEGACY]                 )
# [LEGACY]                 + f"\n{leg_blocks}\n\n"
# [LEGACY]                 + f"Schedule: {schedule_order_note}\n\n"
# [LEGACY] 
# [LEGACY]                 + f"**Rules**\n{FLIGHT_RULES}"
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             dm_sent = False
# [LEGACY]             try:
# [LEGACY]                 _debug_log("ClaimRouteView.confirm: sending dispatch DM to pilot %s (len=%d)", interaction.user.id, len(dispatch_message))
# [LEGACY]                 await _send_dm_chunks(interaction.user, dispatch_message, suppress_embeds=True)
# [LEGACY]                 _debug_log("ClaimRouteView.confirm: dispatch DM sent to pilot %s", interaction.user.id)
# [LEGACY]                 # (chunked DM sent above)
# [LEGACY] 
# [LEGACY]                 _ = (True,
# [LEGACY]                 )
# [LEGACY]                 dm_sent = True
# [LEGACY]             except (discord.Forbidden, discord.HTTPException) as dm_exc:
# [LEGACY]                 _debug_log(
# [LEGACY]                     "ClaimRouteView.confirm: pilot DM failed for %s: %s: %s",
# [LEGACY]                     interaction.user.id,
# [LEGACY]                     type(dm_exc).__name__,
# [LEGACY]                     dm_exc,
# [LEGACY]                 )
# [LEGACY]                 log.warning("Could not send flight dispatch DM to pilot %s", interaction.user.id)
# [LEGACY] 
# [LEGACY]             if self.copilot:
# [LEGACY]                 copilot_discord_id = (
# [LEGACY]                     self.copilot.get("discordid")
# [LEGACY]                     or self.copilot.get("discord_id")
# [LEGACY]                 )
# [LEGACY]                 if copilot_discord_id and str(copilot_discord_id).isdigit():
# [LEGACY]                     try:
# [LEGACY]                         copilot_user = self.cog.bot.get_user(int(copilot_discord_id))
# [LEGACY]                         if copilot_user is None:
# [LEGACY]                             copilot_user = await self.cog.bot.fetch_user(int(copilot_discord_id))
# [LEGACY]                         if copilot_user:
# [LEGACY]                             _debug_log("ClaimRouteView.confirm: sending dispatch DM to co-pilot %s (len=%d)", copilot_discord_id, len(dispatch_message))
# [LEGACY]                             await _send_dm_chunks(copilot_user, dispatch_message, suppress_embeds=True)
# [LEGACY]                             _debug_log("ClaimRouteView.confirm: dispatch DM sent to co-pilot %s", copilot_discord_id)
# [LEGACY]             
# [LEGACY]                             _ = (True,
# [LEGACY]                             )
# [LEGACY]                     except (discord.Forbidden, discord.HTTPException) as dm_exc:
# [LEGACY]                         _debug_log(
# [LEGACY]                             "ClaimRouteView.confirm: co-pilot DM failed for %s: %s: %s",
# [LEGACY]                             copilot_discord_id,
# [LEGACY]                             type(dm_exc).__name__,
# [LEGACY]                             dm_exc,
# [LEGACY]                         )
# [LEGACY]                         log.warning("Could not send flight dispatch DM to co-pilot %s", copilot_discord_id)
# [LEGACY] 
# [LEGACY]             if failed_route is not None:
# [LEGACY]                 result = (
# [LEGACY]                     f"⚠️ **Flight partially assigned to <@{interaction.user.id}>!** "
# [LEGACY]                     f"{len(assigned)} route(s) were assigned, but the next route "
# [LEGACY]                     "couldn't be confirmed. Contact staff before retrying."
# [LEGACY]                 )
# [LEGACY]             elif dm_sent:
# [LEGACY]                 result = (
# [LEGACY]                     f"✅ **Flight assigned to <@{interaction.user.id}>!** "
# [LEGACY]                     f"Aircraft: **{registration}** ({len(assigned)} route(s)). "
# [LEGACY]                     "Dispatch briefing, SimBrief, and FlightAware links have been sent to your **DMs**."
# [LEGACY]                 )
# [LEGACY]             else:
# [LEGACY]                 result = (
# [LEGACY]                     f"✅ **Flight assigned to <@{interaction.user.id}>!** "
# [LEGACY]                     f"Aircraft: **{registration}** ({len(assigned)} route(s)). "
# [LEGACY]                     "⚠️ Could not send your dispatch briefing via DM (your DMs appear to be closed). "
# [LEGACY]                     "Please enable direct messages to receive dispatch briefings."
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             if interaction.channel is not None:
# [LEGACY]                 try:
# [LEGACY]                     await interaction.channel.send(
# [LEGACY]                         result,
# [LEGACY]                         allowed_mentions=discord.AllowedMentions(
# [LEGACY]                             users=True,
# [LEGACY]                             roles=False,
# [LEGACY]                             everyone=False,
# [LEGACY]                         ),
# [LEGACY]                     )
# [LEGACY]                 except discord.HTTPException:
# [LEGACY]                     pass
# [LEGACY] 
# [LEGACY]             await interaction.edit_original_response(
# [LEGACY]                 content=result,
# [LEGACY]                 embed=None,
# [LEGACY]                 view=None,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         except Exception as exc:
# [LEGACY] 
# [LEGACY]             log.exception("Failed to assign Infinite Flight schedule crew")
# [LEGACY]             _debug_log(
# [LEGACY]                 "ClaimRouteView.confirm: exception (aircraft=%s, pilot=%s, assigned=%d)",
# [LEGACY]                 registration,
# [LEGACY]                 self.pilot_if_user_id,
# [LEGACY]                 len(assigned),
# [LEGACY]                 exc=exc,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             message = (
# [LEGACY]                 f"⚠️ {len(assigned)} route(s) may have been assigned. Check the schedule "
# [LEGACY]                 "and contact a Live Admin before retrying."
# [LEGACY]                 if assigned
# [LEGACY]                 else (
# [LEGACY]                     "There was an error while assigning the flight. "
# [LEGACY]                     "Contact a Live Admin before retrying."
# [LEGACY]                 )
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             try:
# [LEGACY]                 await interaction.edit_original_response(
# [LEGACY]                     content=message,
# [LEGACY]                     embed=None,
# [LEGACY]                     view=None,
# [LEGACY]                 )
# [LEGACY]             except Exception as exc:
# [LEGACY] 
# [LEGACY]                 log.exception("Could not update assignment response")
# [LEGACY]         finally:
# [LEGACY]             self.cog._booking_lock.release()
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="Cancel",
# [LEGACY]         style=discord.ButtonStyle.secondary,
# [LEGACY]         row=0,
# [LEGACY]     )
# [LEGACY]     async def cancel(self, interaction, button):
# [LEGACY]         if self.claimed:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "This request has already been processed.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         self.claimed = True
# [LEGACY] 
# [LEGACY]         for child in self.children:
# [LEGACY]             child.disabled = True
# [LEGACY] 
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             content="Flight request cancelled.",
# [LEGACY]             embed=None,
# [LEGACY]             view=self,
# [LEGACY]         )
# [LEGACY]         if (
# [LEGACY]             self.message
# [LEGACY]             and interaction.message
# [LEGACY]             and self.message.id != interaction.message.id
# [LEGACY]         ):
# [LEGACY]             try:
# [LEGACY]                 await self.message.edit(
# [LEGACY]                     content="Flight request cancelled.",
# [LEGACY]                     embed=None,
# [LEGACY]                     view=self,
# [LEGACY]                 )
# [LEGACY]             except discord.HTTPException:
# [LEGACY]                 log.exception("Could not update the original route confirmation")
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class CopilotConfirmationView(discord.ui.View):
# [LEGACY]     def __init__(self, claim_view):
# [LEGACY]         super().__init__(timeout=300)
# [LEGACY]         self.claim_view = claim_view
# [LEGACY]         self.message = None
# [LEGACY] 
# [LEGACY]     async def on_timeout(self):
# [LEGACY]         for child in self.children:
# [LEGACY]             child.disabled = True
# [LEGACY]         if self.message is None:
# [LEGACY]             return
# [LEGACY]         try:
# [LEGACY]             await self.message.edit(
# [LEGACY]                 content="This flight confirmation expired. Run `/request-flight` again.",
# [LEGACY]                 view=self,
# [LEGACY]             )
# [LEGACY]         except discord.HTTPException:
# [LEGACY]             log.exception("Could not disable expired co-pilot confirmation")
# [LEGACY] 
# [LEGACY]     async def interaction_check(self, interaction):
# [LEGACY]         if str(interaction.user.id) != str(self.claim_view.pilot.get("discordid")):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Only the requesting pilot can confirm this flight.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return False
# [LEGACY]         return True
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="Confirm & Assign",
# [LEGACY]         style=discord.ButtonStyle.success,
# [LEGACY]     )
# [LEGACY]     async def confirm(self, interaction, button):
# [LEGACY]         if self.claim_view.claimed:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "This request has already been processed.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         await interaction.response.defer()
# [LEGACY]         await self.claim_view.confirm.callback(interaction)
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="Cancel",
# [LEGACY]         style=discord.ButtonStyle.secondary,
# [LEGACY]     )
# [LEGACY]     async def cancel(self, interaction, button):
# [LEGACY]         if self.claim_view.claimed:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "This request has already been processed.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         await self.claim_view.cancel.callback(interaction)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class RequestFlightCog(commands.Cog):
# [LEGACY]     def __init__(self, bot):
# [LEGACY]         self.bot = bot
# [LEGACY] 
# [LEGACY]         self._aircraft_cache = None
# [LEGACY]         self._aircraft_cache_at = 0.0
# [LEGACY]         self._aircraft_cache_lock = asyncio.Lock()
# [LEGACY] 
# [LEGACY]         self._schedule_cache = {}
# [LEGACY]         self._schedule_locks = {}
# [LEGACY]         self._schedule_scan_cursor = 0
# [LEGACY]         self._scan_lock = asyncio.Lock()
# [LEGACY]         self._rate_limit_until = 0.0
# [LEGACY]         self._booking_lock = asyncio.Lock()
# [LEGACY] 
# [LEGACY]     async def get_organization_schedules(self, client):
# [LEGACY]         """Fetch every organization schedule for an authoritative booking check."""
# [LEGACY]         schedules = []
# [LEGACY]         page_number = 1
# [LEGACY]         total_pages = 1
# [LEGACY] 
# [LEGACY]         while page_number <= total_pages:
# [LEGACY]             page = await client.list_organization_schedules(
# [LEGACY]                 ORG_ID,
# [LEGACY]                 page=page_number,
# [LEGACY]                 page_size=100,
# [LEGACY]             )
# [LEGACY]             if page is None or not hasattr(page, "items"):
# [LEGACY]                 raise RuntimeError(
# [LEGACY]                     "Infinite Flight returned an invalid organization schedule page"
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             schedules.extend(page.items or [])
# [LEGACY]             try:
# [LEGACY]                 total_pages = max(1, int(page.total_pages or 1))
# [LEGACY]             except (TypeError, ValueError) as exc:
# [LEGACY]                 raise RuntimeError(
# [LEGACY]                     "Infinite Flight returned an invalid organization page count"
# [LEGACY]                 ) from exc
# [LEGACY]             page_number += 1
# [LEGACY] 
# [LEGACY]         return schedules
# [LEGACY] 
# [LEGACY]     async def _get_fleet(self, client, force=False):
# [LEGACY]         now = time.monotonic()
# [LEGACY] 
# [LEGACY]         if (
# [LEGACY]             not force
# [LEGACY]             and self._aircraft_cache is not None
# [LEGACY]             and now - self._aircraft_cache_at < FLEET_CACHE_SECONDS
# [LEGACY]         ):
# [LEGACY]             return self._aircraft_cache
# [LEGACY] 
# [LEGACY]         async with self._aircraft_cache_lock:
# [LEGACY]             now = time.monotonic()
# [LEGACY] 
# [LEGACY]             if (
# [LEGACY]                 not force
# [LEGACY]                 and self._aircraft_cache is not None
# [LEGACY]                 and now - self._aircraft_cache_at < FLEET_CACHE_SECONDS
# [LEGACY]             ):
# [LEGACY]                 return self._aircraft_cache
# [LEGACY] 
# [LEGACY]             fleet = await client.list_organization_aircraft(ORG_ID)
# [LEGACY] 
# [LEGACY]             self._aircraft_cache = [
# [LEGACY]                 aircraft
# [LEGACY]                 for aircraft in (fleet or [])
# [LEGACY]                 if _registration(aircraft) not in RETIRED_REGISTRATIONS
# [LEGACY]                 and _get(aircraft, "id") not in (None, "")
# [LEGACY]             ]
# [LEGACY]             fleet_service = getattr(self.bot, "fleet_service", None)
# [LEGACY]             if fleet_service is not None:
# [LEGACY]                 try:
# [LEGACY]                     await fleet_service.enrich_fleet(self._aircraft_cache)
# [LEGACY]                 except Exception as exc:
# [LEGACY] 
# [LEGACY]                     log.exception(
# [LEGACY]                         "Could not enrich request-flight aircraft with VA database models."
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]             self._aircraft_cache_at = time.monotonic()
# [LEGACY]             return self._aircraft_cache
# [LEGACY] 
# [LEGACY]     async def get_schedules(self, client, aircraft_id, force=False):
# [LEGACY]         """Get schedules with caching and a shared rate-limit cooldown."""
# [LEGACY]         aircraft_id = str(aircraft_id)
# [LEGACY]         now = time.monotonic()
# [LEGACY]         cached = self._schedule_cache.get(aircraft_id)
# [LEGACY] 
# [LEGACY]         if (
# [LEGACY]             cached
# [LEGACY]             and not force
# [LEGACY]             and now - cached[0] < SCHEDULE_CACHE_SECONDS
# [LEGACY]         ):
# [LEGACY]             return cached[1]
# [LEGACY] 
# [LEGACY]         if now < self._rate_limit_until:
# [LEGACY]             if cached:
# [LEGACY]                 return cached[1]
# [LEGACY] 
# [LEGACY]             remaining = max(1, int(self._rate_limit_until - now))
# [LEGACY]             raise RuntimeError(
# [LEGACY]                 f"Infinite Flight API cooldown is active for about {remaining} more seconds, "
# [LEGACY]                 "and this aircraft has no cached schedule."
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         lock = self._schedule_locks.setdefault(
# [LEGACY]             aircraft_id,
# [LEGACY]             asyncio.Lock(),
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         async with lock:
# [LEGACY]             now = time.monotonic()
# [LEGACY]             cached = self._schedule_cache.get(aircraft_id)
# [LEGACY] 
# [LEGACY]             if (
# [LEGACY]                 cached
# [LEGACY]                 and not force
# [LEGACY]                 and now - cached[0] < SCHEDULE_CACHE_SECONDS
# [LEGACY]             ):
# [LEGACY]                 return cached[1]
# [LEGACY] 
# [LEGACY]             if now < self._rate_limit_until:
# [LEGACY]                 if cached:
# [LEGACY]                     return cached[1]
# [LEGACY] 
# [LEGACY]                 remaining = max(1, int(self._rate_limit_until - now))
# [LEGACY]                 raise RuntimeError(
# [LEGACY]                     f"Infinite Flight API cooldown is active for about {remaining} more seconds."
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             try:
# [LEGACY]                 schedules = await client.list_aircraft_schedules(aircraft_id)
# [LEGACY] 
# [LEGACY]             except Exception as exc:
# [LEGACY] 
# [LEGACY]                 error_name = type(exc).__name__.lower()
# [LEGACY]                 _debug_log("get_schedules failed for aircraft_id=%s", aircraft_id, exc=exc)
# [LEGACY]                 error_text = str(exc)
# [LEGACY] 
# [LEGACY]                 if "ratelimit" in error_name or "429" in error_text:
# [LEGACY]                     match = re.search(
# [LEGACY]                         r"try again in\s+(\d+)\s+second",
# [LEGACY]                         error_text,
# [LEGACY]                         re.IGNORECASE,
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                     cooldown_seconds = int(match.group(1)) + 2 if match else 35
# [LEGACY] 
# [LEGACY]                     self._rate_limit_until = max(
# [LEGACY]                         self._rate_limit_until,
# [LEGACY]                         time.monotonic() + cooldown_seconds,
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                     log.warning(
# [LEGACY]                         "Infinite Flight API rate limit reached; cooling down for %s seconds.",
# [LEGACY]                         cooldown_seconds,
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                     if cached:
# [LEGACY]                         return cached[1]
# [LEGACY] 
# [LEGACY]                 raise
# [LEGACY] 
# [LEGACY]             schedules = list(schedules or [])
# [LEGACY]             self._schedule_cache[aircraft_id] = (
# [LEGACY]                 time.monotonic(),
# [LEGACY]                 schedules,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             return schedules
# [LEGACY] 
# [LEGACY]     async def booked_aircraft_ids(self, client, if_user_id, schedules=None):
# [LEGACY]         """Return aircraft with unflown outbound assignments and snapshot freshness."""
# [LEGACY]         if schedules is not None:
# [LEGACY]             return _counted_booked_aircraft_ids(schedules, if_user_id), True
# [LEGACY] 
# [LEGACY]         if not ORG_ID:
# [LEGACY]             raise RuntimeError("IF_ORGANIZATION_ID is not configured")
# [LEGACY] 
# [LEGACY]         fleet = await self._get_fleet(client)
# [LEGACY] 
# [LEGACY]         aircraft_ids = [
# [LEGACY]             str(_get(aircraft, "id"))
# [LEGACY]             for aircraft in fleet
# [LEGACY]             if _get(aircraft, "id") not in (None, "")
# [LEGACY]         ]
# [LEGACY] 
# [LEGACY]         if not aircraft_ids:
# [LEGACY]             return set(), True
# [LEGACY] 
# [LEGACY]         now = time.monotonic()
# [LEGACY] 
# [LEGACY]         stale_ids = [
# [LEGACY]             aircraft_id
# [LEGACY]             for aircraft_id in aircraft_ids
# [LEGACY]             if (
# [LEGACY]                 aircraft_id not in self._schedule_cache
# [LEGACY]                 or now - self._schedule_cache[aircraft_id][0]
# [LEGACY]                 >= SCHEDULE_CACHE_SECONDS
# [LEGACY]             )
# [LEGACY]         ]
# [LEGACY] 
# [LEGACY]         if stale_ids and now >= self._rate_limit_until:
# [LEGACY]             async with self._scan_lock:
# [LEGACY]                 now = time.monotonic()
# [LEGACY] 
# [LEGACY]                 stale_ids = [
# [LEGACY]                     aircraft_id
# [LEGACY]                     for aircraft_id in aircraft_ids
# [LEGACY]                     if (
# [LEGACY]                         aircraft_id not in self._schedule_cache
# [LEGACY]                         or now - self._schedule_cache[aircraft_id][0]
# [LEGACY]                         >= SCHEDULE_CACHE_SECONDS
# [LEGACY]                     )
# [LEGACY]                 ]
# [LEGACY] 
# [LEGACY]                 if stale_ids and now >= self._rate_limit_until:
# [LEGACY]                     count = min(SCHEDULES_PER_SCAN, len(stale_ids))
# [LEGACY]                     start = self._schedule_scan_cursor % len(stale_ids)
# [LEGACY] 
# [LEGACY]                     batch = [
# [LEGACY]                         stale_ids[(start + offset) % len(stale_ids)]
# [LEGACY]                         for offset in range(count)
# [LEGACY]                     ]
# [LEGACY] 
# [LEGACY]                     self._schedule_scan_cursor = (
# [LEGACY]                         start + count
# [LEGACY]                     ) % max(1, len(stale_ids))
# [LEGACY] 
# [LEGACY]                     for aircraft_id in batch:
# [LEGACY]                         try:
# [LEGACY]                             await self.get_schedules(
# [LEGACY]                                 client,
# [LEGACY]                                 aircraft_id,
# [LEGACY]                                 force=False,
# [LEGACY]                             )
# [LEGACY]                         except Exception as exc:
# [LEGACY] 
# [LEGACY]                             log.warning(
# [LEGACY]                                 "Could not refresh schedules for aircraft %s (%s)",
# [LEGACY]                                 aircraft_id,
# [LEGACY]                                 type(exc).__name__,
# [LEGACY]                             )
# [LEGACY] 
# [LEGACY]                             if time.monotonic() < self._rate_limit_until:
# [LEGACY]                                 break
# [LEGACY] 
# [LEGACY]         target_id = str(if_user_id).strip()
# [LEGACY]         booked = set()
# [LEGACY]         missing_count = 0
# [LEGACY]         stale_count = 0
# [LEGACY]         now = time.monotonic()
# [LEGACY] 
# [LEGACY]         for aircraft_id in aircraft_ids:
# [LEGACY]             cached = self._schedule_cache.get(aircraft_id)
# [LEGACY] 
# [LEGACY]             if not cached:
# [LEGACY]                 missing_count += 1
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             if now - cached[0] >= SCHEDULE_CACHE_SECONDS:
# [LEGACY]                 stale_count += 1
# [LEGACY] 
# [LEGACY]             booked.update(
# [LEGACY]                 _counted_booked_aircraft_ids(cached[1], target_id)
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         cache_complete = missing_count == 0 and stale_count == 0
# [LEGACY] 
# [LEGACY]         if not cache_complete:
# [LEGACY]             log.info(
# [LEGACY]                 "Booking cache incomplete: %d aircraft missing snapshots, "
# [LEGACY]                 "%d aircraft with stale snapshots. Known bookings: %d.",
# [LEGACY]                 missing_count,
# [LEGACY]                 stale_count,
# [LEGACY]                 len(booked),
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         return booked, cache_complete
# [LEGACY] 
# [LEGACY]     @app_commands.command(
# [LEGACY]         name="current-assignments",
# [LEGACY]         description="View your currently assigned aircraft and routes",
# [LEGACY]     )
# [LEGACY]     async def current_assignments(self, interaction: discord.Interaction):
# [LEGACY]         await interaction.response.defer(ephemeral=True, thinking=True)
# [LEGACY] 
# [LEGACY]         if not ORG_ID:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "The bot is missing `IF_ORGANIZATION_ID`.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if pilots_model is None or manager is None:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "Pilot database or Infinite Flight services are unavailable. Contact staff.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             pilot = await pilots_model.get_pilot_by_discord_id(
# [LEGACY]                 str(interaction.user.id)
# [LEGACY]             )
# [LEGACY]             if not pilot:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "No active pilot profile is linked to your Discord account.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             if_user_id = str(pilot.get("ifuserid") or "").strip()
# [LEGACY]             if not if_user_id:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "Your pilot profile has no Infinite Flight user ID. Contact staff to update it.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]                 schedules = await self.get_organization_schedules(client)
# [LEGACY]                 fleet = await self._get_fleet(client)
# [LEGACY] 
# [LEGACY]             registration_by_aircraft = {
# [LEGACY]                 str(_get(aircraft, "id")): _registration(aircraft)
# [LEGACY]                 for aircraft in fleet
# [LEGACY]                 if _get(aircraft, "id") not in (None, "")
# [LEGACY]             }
# [LEGACY]             assignments = _current_assignments_for_pilot(
# [LEGACY]                 schedules,
# [LEGACY]                 if_user_id,
# [LEGACY]                 registration_by_aircraft,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             if not assignments:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "You have no current aircraft assignments.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             status_labels = {
# [LEGACY]                 0: "Scheduled",
# [LEGACY]                 1: "Scheduled",
# [LEGACY]                 2: "Scheduled",
# [LEGACY]                 3: "Scheduled",
# [LEGACY]                 4: "Scheduled",
# [LEGACY]                 5: "Scheduled",
# [LEGACY]                 6: "In flight",
# [LEGACY]                 7: "Diverted",
# [LEGACY]                 10: "Taxiing",
# [LEGACY]             }
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title=f"Current assignments · {pilot.get('callsign', 'Pilot')}",
# [LEGACY]                 description=(
# [LEGACY]                     f"You have **{len(assignments)} distinct aircraft** assigned. "
# [LEGACY]                     "Connected routes on the same aircraft count as one booking."
# [LEGACY]                 ),
# [LEGACY]                 color=discord.Color.blue(),
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             for aircraft_id, routes in sorted(
# [LEGACY]                 assignments.items(),
# [LEGACY]                 key=lambda item: registration_by_aircraft.get(item[0], item[0]),
# [LEGACY]             )[:25]:
# [LEGACY]                 registration = (
# [LEGACY]                     registration_by_aircraft.get(aircraft_id) or "Aircraft"
# [LEGACY]                 )
# [LEGACY]                 route_lines = []
# [LEGACY]                 for route in routes:
# [LEGACY]                     try:
# [LEGACY]                         status = int(_get(route, "status"))
# [LEGACY]                     except (TypeError, ValueError):
# [LEGACY]                         status = None
# [LEGACY]                     status_label = status_labels.get(status, "Active")
# [LEGACY]                     route_lines.append(
# [LEGACY]                         f"• **{_get(route, 'callsign') or 'Callsign unavailable'}** "
# [LEGACY]                         f"{_get(route, 'origin_icao') or '???'} → "
# [LEGACY]                         f"{_get(route, 'destination_icao') or '???'} "
# [LEGACY]                         f"· {status_label}"
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                 value = "\n".join(route_lines)
# [LEGACY]                 if len(value) > 1024:
# [LEGACY]                     value = value[:1000].rsplit("\n", 1)[0] + "\n… more routes omitted"
# [LEGACY]                 embed.add_field(
# [LEGACY]                     name=f"{registration} · {_airline_name({'registration': registration})}",
# [LEGACY]                     value=value,
# [LEGACY]                     inline=False,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             if len(assignments) > 25:
# [LEGACY]                 embed.set_footer(
# [LEGACY]                     text=f"Showing 25 of {len(assignments)} assigned aircraft."
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             await interaction.followup.send(embed=embed, ephemeral=True)
# [LEGACY]         except Exception as exc:
# [LEGACY] 
# [LEGACY]             log.exception(
# [LEGACY]                 "Could not load current assignments for Discord user %s",
# [LEGACY]                 interaction.user.id,
# [LEGACY]             )
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "I couldn't load your current assignments. Please try again shortly.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     @app_commands.command(
# [LEGACY]         name="request-flight",
# [LEGACY]         description="Choose an aircraft and a scheduled route chain to request",
# [LEGACY]     )
# [LEGACY]     async def request_flight(self, interaction: discord.Interaction):
# [LEGACY]         _debug_log("/request-flight invoked by discord_user=%s (%s)", interaction.user.id, interaction.user)
# [LEGACY]         await interaction.response.defer(
# [LEGACY]             ephemeral=True,
# [LEGACY]             thinking=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         if not ORG_ID:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "The bot is missing `IF_ORGANIZATION_ID`.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY] 
# [LEGACY]         if pilots_model is None:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "Pilot database unavailable. Contact staff.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             pilot = await pilots_model.get_pilot_by_discord_id(
# [LEGACY]                 str(interaction.user.id)
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             if not pilot:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "No active pilot profile is linked to your Discord account.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             stored_if_user_id = str(pilot.get("ifuserid") or "").strip()
# [LEGACY]             if not stored_if_user_id:
# [LEGACY]                 ifc_url = str(pilot.get("ifc") or "").strip()
# [LEGACY]                 profile_match = re.search(
# [LEGACY]                     r"/u/([^/?#]+)",
# [LEGACY]                     ifc_url,
# [LEGACY]                     re.IGNORECASE,
# [LEGACY]                 )
# [LEGACY]                 if profile_match:
# [LEGACY]                     community_username = profile_match.group(1)
# [LEGACY]                     if_api_manager = getattr(self.bot, "if_api_manager", None)
# [LEGACY]                     if if_api_manager is None:
# [LEGACY]                         await interaction.followup.send(
# [LEGACY]                             "I couldn't verify your Infinite Flight profile from "
# [LEGACY]                             "Crew Center right now. Please contact staff.",
# [LEGACY]                             ephemeral=True,
# [LEGACY]                         )
# [LEGACY]                         return
# [LEGACY] 
# [LEGACY]                     try:
# [LEGACY]                         profile_data = await if_api_manager.get_user_by_ifc_username(
# [LEGACY]                             community_username
# [LEGACY]                         )
# [LEGACY]                     except Exception as exc:
# [LEGACY] 
# [LEGACY]                         log.exception(
# [LEGACY]                             "Could not resolve the Community profile for pilot %s",
# [LEGACY]                             pilot.get("callsign", "unknown"),
# [LEGACY]                         )
# [LEGACY]                         await interaction.followup.send(
# [LEGACY]                             "I couldn't verify your Infinite Flight profile from "
# [LEGACY]                             "Crew Center right now. Please try again later.",
# [LEGACY]                             ephemeral=True,
# [LEGACY]                         )
# [LEGACY]                         return
# [LEGACY] 
# [LEGACY]                     profile = (profile_data or {}).get("result") or {}
# [LEGACY]                     resolved_username = str(
# [LEGACY]                         profile.get("discourseUsername") or ""
# [LEGACY]                     ).strip()
# [LEGACY]                     resolved_if_user_id = str(
# [LEGACY]                         profile.get("userId") or ""
# [LEGACY]                     ).strip()
# [LEGACY]                     if (
# [LEGACY]                         not resolved_if_user_id
# [LEGACY]                         or resolved_username.casefold()
# [LEGACY]                         != community_username.casefold()
# [LEGACY]                     ):
# [LEGACY]                         log.warning(
# [LEGACY]                             "Could not verify Community username %s for pilot %s",
# [LEGACY]                             community_username,
# [LEGACY]                             pilot.get("callsign", "unknown"),
# [LEGACY]                         )
# [LEGACY]                         await interaction.followup.send(
# [LEGACY]                             "I couldn't match your Crew Center Community profile "
# [LEGACY]                             "to an Infinite Flight user. Please contact staff to "
# [LEGACY]                             "check the profile link.",
# [LEGACY]                             ephemeral=True,
# [LEGACY]                         )
# [LEGACY]                         return
# [LEGACY] 
# [LEGACY]                     updated = await pilots_model.update_ifuserid_by_id(
# [LEGACY]                         pilot["id"],
# [LEGACY]                         resolved_if_user_id,
# [LEGACY]                     )
# [LEGACY]                     if updated != 1:
# [LEGACY]                         log.error(
# [LEGACY]                             "Could not update Infinite Flight user ID for pilot %s",
# [LEGACY]                             pilot.get("callsign", "unknown"),
# [LEGACY]                         )
# [LEGACY]                         await interaction.followup.send(
# [LEGACY]                             "I verified your Infinite Flight profile, but "
# [LEGACY]                             "couldn't save the updated link. Please contact staff.",
# [LEGACY]                             ephemeral=True,
# [LEGACY]                         )
# [LEGACY]                         return
# [LEGACY]                     log.info(
# [LEGACY]                         "Updated Infinite Flight profile link for pilot %s",
# [LEGACY]                         pilot.get("callsign", "unknown"),
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                     pilot["ifuserid"] = resolved_if_user_id
# [LEGACY] 
# [LEGACY]             if not pilot.get("ifuserid"):
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "Your pilot profile has no Infinite Flight user ID linked.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY] 
# [LEGACY]             if manager is None:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "Infinite Flight Live is not initialized. Contact staff.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             # Do not scan every aircraft schedule here. The user must be able
# [LEGACY]             # to choose an aircraft before any booking-cache scan is attempted.
# [LEGACY]             async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]                 aircraft = sorted(
# [LEGACY]                     await self._get_fleet(client),
# [LEGACY]                     key=_registration,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             if not aircraft:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "No aircraft were returned for Qatari Virtual.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             counts = {
# [LEGACY]                 name: sum(
# [LEGACY]                     _aircraft_category(item) == name
# [LEGACY]                     for item in aircraft
# [LEGACY]                 )
# [LEGACY]                 for name in ("Airbus", "Boeing", "Other", "Qatar Cargo")
# [LEGACY]             }
# [LEGACY]             counts["Retired"] = len(RETIRED_REGISTRATIONS)
# [LEGACY] 
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 f"Choose an aircraft category ({len(aircraft)} aircraft available): "
# [LEGACY]                 f"Airbus {counts['Airbus']} · "
# [LEGACY]                 f"Boeing {counts['Boeing']} · "
# [LEGACY]                 f"Other {counts['Other']} · "
# [LEGACY]                 f"Qatar Cargo {counts['Qatar Cargo']} · "
# [LEGACY]                 f"Retired {counts['Retired']}.\n\n"
# [LEGACY]                 f"⚠️ Maximum **{MAX_BOOKED_AIRCRAFT} aircraft with unflown outbound "
# [LEGACY]                 "routes per pilot**. Taken-off flights and return legs do not count.",
# [LEGACY]                 view=AircraftSelectView(self, pilot, aircraft),
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         except Exception as exc:
# [LEGACY] 
# [LEGACY]             log.exception("Could not load aircraft for /request-flight")
# [LEGACY]             _debug_log("/request-flight failed", exc=exc)
# [LEGACY] 
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "I couldn't load Qatari Virtual's aircraft. Please try again shortly.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def show_aircraft_route(self, interaction, pilot, aircraft):
# [LEGACY]         _debug_log("show_aircraft_route: start for pilot=%s aircraft=%s", pilot.get("callsign"), _registration(aircraft))
# [LEGACY]         await interaction.response.defer(
# [LEGACY]             ephemeral=True,
# [LEGACY]             thinking=False,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY] 
# [LEGACY]             if manager is None:
# [LEGACY]                 raise RuntimeError(
# [LEGACY]                     "Infinite Flight Live manager is not initialized"
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             aircraft_id = str(_get(aircraft, "id"))
# [LEGACY] 
# [LEGACY]             async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]                 position = await client.get_aircraft_position(aircraft_id)
# [LEGACY]                 raw_schedules = await self.get_schedules(client, aircraft_id)
# [LEGACY] 
# [LEGACY]             schedules = _schedules_for_aircraft(
# [LEGACY]                 _active_schedules(raw_schedules),
# [LEGACY]                 aircraft_id,
# [LEGACY]             )
# [LEGACY]             registration = _registration(aircraft)
# [LEGACY]             airline = _airline_name(aircraft)
# [LEGACY]             hub = _aircraft_hub(aircraft)
# [LEGACY]             hubs = _aircraft_hubs(aircraft)
# [LEGACY]             cargo_aircraft = is_cargo_registration(registration)
# [LEGACY] 
# [LEGACY]             if not schedules:
# [LEGACY]                 await interaction.edit_original_response(
# [LEGACY]                     content=(
# [LEGACY]                         f"{registration} has no active scheduled "
# [LEGACY]                         f"{'cargo ' if cargo_aircraft else ''}routes. "
# [LEGACY]                         "Contact a Live Admin."
# [LEGACY]                     ),
# [LEGACY]                     embed=None,
# [LEGACY]                     view=None,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             if cargo_aircraft and _has_active_assignment_for_pilots(
# [LEGACY]                 schedules,
# [LEGACY]                 (pilot.get("ifuserid"),),
# [LEGACY]             ):
# [LEGACY]                 await interaction.edit_original_response(
# [LEGACY]                     content=(
# [LEGACY]                         f"**{registration} cargo routes are booked two legs at a "
# [LEGACY]                         "time.** Finish your currently assigned cargo leg(s) before "
# [LEGACY]                         "booking the next pair."
# [LEGACY]                     ),
# [LEGACY]                     embed=None,
# [LEGACY]                     view=None,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             # Present complete hub-return chains, or batches of two cargo legs.
# [LEGACY]             choices = []
# [LEGACY]             seen_start_routes = set()
# [LEGACY]             included_route_ids = set()
# [LEGACY] 
# [LEGACY]             for index, route in enumerate(schedules):
# [LEGACY]                 if _is_unavailable_status(route) or (_get(route, "crew", []) or []):
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 route_key = _route_start_key(route)
# [LEGACY]                 if (
# [LEGACY]                     route_key in seen_start_routes
# [LEGACY]                     or str(_get(route, "id")) in included_route_ids
# [LEGACY]                 ):
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 chains = (
# [LEGACY]                     [_build_cargo_route_chain(schedules, index)]
# [LEGACY]                     if cargo_aircraft
# [LEGACY]                     else _build_connected_route_chains(schedules, index, hubs)
# [LEGACY]                 )
# [LEGACY]                 chains = [c for c in chains if c]
# [LEGACY] 
# [LEGACY]                 if chains:
# [LEGACY]                     for chain in chains:
# [LEGACY]                         choices.append((index, chain))
# [LEGACY]                     seen_start_routes.add(route_key)
# [LEGACY]                     longest_chain = max(chains, key=len)
# [LEGACY]                     included_route_ids.update(
# [LEGACY]                         str(_get(chain_route, "id"))
# [LEGACY]                         for chain_route in longest_chain
# [LEGACY]                         if _get(chain_route, "id") not in (None, "")
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]             _debug_log(
# [LEGACY]                 "show_aircraft_route: %s (%s) active_schedules=%d choices=%d -> %s",
# [LEGACY]                 registration,
# [LEGACY]                 aircraft_id,
# [LEGACY]                 len(schedules),
# [LEGACY]                 len(choices),
# [LEGACY]                 [(idx, len(ch), _route_ids(ch)) for idx, ch in choices],
# [LEGACY]             )
# [LEGACY]             if not choices:
# [LEGACY]                 if cargo_aircraft:
# [LEGACY]                     no_routes_message = (
# [LEGACY]                         f"**{registration} has no available cargo legs to book.** "
# [LEGACY]                         "Please ask a Live Admin to add cargo routes."
# [LEGACY]                     )
# [LEGACY]                 else:
# [LEGACY]                     no_routes_message = (
# [LEGACY]                         f"**{registration} does not have a complete connected route "
# [LEGACY]                         f"chain in its schedule that returns to a configured "
# [LEGACY]                         f"{airline} hub ({hub}).** A route may end at an airport "
# [LEGACY]                         "without a following scheduled route back to a configured hub. "
# [LEGACY]                         "Please ask a Live Admin to add the missing connecting "
# [LEGACY]                         "routes to the schedule."
# [LEGACY]                     )
# [LEGACY]                 await interaction.edit_original_response(
# [LEGACY]                     content=no_routes_message,
# [LEGACY]                     embed=None,
# [LEGACY]                     view=None,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             ground = _get(position, "is_on_ground")
# [LEGACY] 
# [LEGACY]             status = (
# [LEGACY]                 f"Aircraft state: **{_state_label(position)}** · "
# [LEGACY]                 + (
# [LEGACY]                     "On ground"
# [LEGACY]                     if ground is True
# [LEGACY]                     else "In flight"
# [LEGACY]                     if ground is False
# [LEGACY]                     else "Ground status unknown"
# [LEGACY]                 )
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title=f"Choose your route · {registration}",
# [LEGACY]                 description=(
# [LEGACY]                     f"**Aircraft:** {_model_label(aircraft)}\n"
# [LEGACY]                     + (
# [LEGACY]                         "Cargo routes do not need to return to an approved hub."
# [LEGACY]                         if cargo_aircraft
# [LEGACY]                         else (
# [LEGACY]                             f"**Airline hubs:** {airline} · **{hub}**\n\n"
# [LEGACY]                             "Choose the starting route you want. Each option "
# [LEGACY]                             "includes the connected scheduled routes that follow "
# [LEGACY]                             "it and return to the airline hub.\n\n"
# [LEGACY]                             "Only routes that are currently unassigned and have a "
# [LEGACY]                             "complete connected chain back to the hub are listed."
# [LEGACY]                         )
# [LEGACY]                     )
# [LEGACY]                 ),
# [LEGACY]                 color=discord.Color.blue(),
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="Aircraft status",
# [LEGACY]                 value=status,
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="Valid route choices",
# [LEGACY]                 value=str(len(choices)),
# [LEGACY]                 inline=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="Rules",
# [LEGACY]                 value=FLIGHT_RULES,
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="Aircraft booking limit",
# [LEGACY]                 value=(
# [LEGACY]                     "Maximum **3 aircraft with unflown outbound routes per pilot**. "
# [LEGACY]                     "Once a route takes off, its aircraft no longer counts. Return "
# [LEGACY]                     "legs do not count toward the limit."
# [LEGACY]                 ),
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             view = RouteStartView(
# [LEGACY]                 self,
# [LEGACY]                 pilot,
# [LEGACY]                 aircraft,
# [LEGACY]                 schedules,
# [LEGACY]                 choices,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             await interaction.edit_original_response(
# [LEGACY]                 content="Select the route chain you want to request:",
# [LEGACY]                 embed=embed,
# [LEGACY]                 view=view,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         except Exception as exc:
# [LEGACY] 
# [LEGACY]             log.exception(
# [LEGACY]                 "Could not inspect selected aircraft (registration=%s, aircraft_id=%s)",
# [LEGACY]                 _registration(aircraft),
# [LEGACY]                 _get(aircraft, "id"),
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             _debug_log(
# [LEGACY]                 "show_aircraft_route failed (registration=%s, aircraft_id=%s)",
# [LEGACY]                 _registration(aircraft),
# [LEGACY]                 _get(aircraft, "id"),
# [LEGACY]                 exc=exc,
# [LEGACY]             )
# [LEGACY]             error_text = str(exc)
# [LEGACY] 
# [LEGACY]             if "cooldown is active" in error_text.lower():
# [LEGACY]                 message = (
# [LEGACY]                     "⏳ Infinite Flight is temporarily rate-limited, and this aircraft "
# [LEGACY]                     "doesn't have a usable cached schedule yet. Please wait for the "
# [LEGACY]                     "cooldown to expire, then select the aircraft again."
# [LEGACY]                 )
# [LEGACY]             else:
# [LEGACY]                 message = (
# [LEGACY]                     "I couldn't inspect that aircraft's schedule right now. "
# [LEGACY]                     "Please try again shortly."
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             await interaction.edit_original_response(
# [LEGACY]                 content=f"{message}\nError type: `{type(exc).__name__}`",
# [LEGACY]                 embed=None,
# [LEGACY]                 view=None,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def show_route_confirmation(
# [LEGACY]         self,
# [LEGACY]         interaction,
# [LEGACY]         pilot,
# [LEGACY]         aircraft,
# [LEGACY]         schedules,
# [LEGACY]         start_index,
# [LEGACY]         routes,
# [LEGACY]     ):
# [LEGACY]         _debug_log("show_route_confirmation: start_index=%s routes=%s", start_index, _route_ids(routes))
# [LEGACY]         try:
# [LEGACY]             registration = _registration(aircraft)
# [LEGACY]             airline = _airline_name(aircraft)
# [LEGACY]             hub = _aircraft_hub(aircraft)
# [LEGACY]             hubs = _aircraft_hubs(aircraft)
# [LEGACY]             cargo_aircraft = is_cargo_registration(registration)
# [LEGACY] 
# [LEGACY]             if start_index < 0 or start_index >= len(schedules):
# [LEGACY]                 await interaction.response.send_message(
# [LEGACY]                     "That route selection is invalid. Please run `/request-flight` again.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             selected_route = schedules[start_index]
# [LEGACY]             if (
# [LEGACY]                 _is_unavailable_status(selected_route)
# [LEGACY]                 or (_get(selected_route, "crew", []) or [])
# [LEGACY]             ):
# [LEGACY]                 await interaction.response.send_message(
# [LEGACY]                     "That route is no longer available. Please select another route.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             valid_chains = (
# [LEGACY]                 [_build_cargo_route_chain(schedules, start_index)]
# [LEGACY]                 if cargo_aircraft
# [LEGACY]                 else _build_connected_route_chains(
# [LEGACY]                     schedules,
# [LEGACY]                     start_index,
# [LEGACY]                     hubs,
# [LEGACY]                 )
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             target_ids = _route_ids(routes)
# [LEGACY]             matched_chain = next(
# [LEGACY]                 (
# [LEGACY]                     chain
# [LEGACY]                     for chain in valid_chains
# [LEGACY]                     if _route_ids(chain) == target_ids
# [LEGACY]                 ),
# [LEGACY]                 None,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             if not matched_chain:
# [LEGACY]                 await interaction.response.send_message(
# [LEGACY]                     "The selected route chain is no longer valid. Please choose a route again.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             route_lines = "\n".join(
# [LEGACY]                 f"**{index}.** {_route_text(route)}"
# [LEGACY]                 for index, route in enumerate(routes, 1)
# [LEGACY]             )
# [LEGACY]             final_hub = str(
# [LEGACY]                 _get(routes[-1], "destination_icao", "") or ""
# [LEGACY]             ).strip().upper()
# [LEGACY]             route_policy = (
# [LEGACY]                 ""
# [LEGACY]                 if cargo_aircraft
# [LEGACY]                 else (
# [LEGACY]                     f"**Return-to-base check:** The final route returns to "
# [LEGACY]                     f"**{final_hub}**."
# [LEGACY]                 )
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             position_state = "Not checked in this step"
# [LEGACY] 
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title=f"Confirm flight request · {registration}",
# [LEGACY]                 description=(
# [LEGACY]                     f"**Aircraft model:** {_model_label(aircraft)}\n"
# [LEGACY]                     f"**Registration:** {registration}\n"
# [LEGACY]                     + (
# [LEGACY]                         ""
# [LEGACY]                         if cargo_aircraft
# [LEGACY]                         else f"**Airline hubs:** {airline} · {hub}\n"
# [LEGACY]                     )
# [LEGACY]                     + f"**Starting route:** {_route_text(selected_route)}\n"
# [LEGACY]                     + f"**Routes to be assigned:** {len(routes)}\n\n"
# [LEGACY]                     + f"**Your selected route chain**\n{route_lines}\n\n"
# [LEGACY]                     + (f"{route_policy}\n\n" if route_policy else "")
# [LEGACY]                     + "Confirm only if you want every listed route assigned to you."
# [LEGACY]                 ),
# [LEGACY]                 color=discord.Color.green(),
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="Aircraft status",
# [LEGACY]                 value=position_state,
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="Rules",
# [LEGACY]                 value=FLIGHT_RULES,
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="Co-pilot",
# [LEGACY]                 value="Not selected (solo flight)",
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             view = ClaimRouteView(
# [LEGACY]                 self,
# [LEGACY]                 pilot,
# [LEGACY]                 aircraft,
# [LEGACY]                 selected_route,
# [LEGACY]                 pilot["ifuserid"],
# [LEGACY]                 routes,
# [LEGACY]             )
# [LEGACY]             view.confirmation_embed = embed
# [LEGACY] 
# [LEGACY]             await interaction.response.edit_message(
# [LEGACY]                 content="Review your selected route chain before confirming:",
# [LEGACY]                 embed=embed,
# [LEGACY]                 view=view,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             view.message = interaction.message
# [LEGACY] 
# [LEGACY]         except Exception as exc:
# [LEGACY] 
# [LEGACY]             log.exception("Could not display route confirmation")
# [LEGACY]             _debug_log("show_route_confirmation failed for start_index=%s", start_index, exc=Exception("see traceback above"))
# [LEGACY]             if not interaction.response.is_done():
# [LEGACY]                 await interaction.response.send_message(
# [LEGACY]                     "I couldn't prepare that route confirmation. Please try again.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def setup(bot):
# [LEGACY]     await bot.add_cog(RequestFlightCog(bot))
