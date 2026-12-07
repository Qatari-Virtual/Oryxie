"""Monitor stopped-in-air assignments and offer them to the fleet.

Revamped to consume the unified LiveFleetService coordinator snapshot:
  - No independent 2-minute `get_live_fleet` polling loop
  - Never fires `get_aircraft_position` for PARKED or HANGARED aircraft
  - Uses persisted/cached positions (`_log_fleet_status_changes` never emits spurious
    location-unknown calls or raw fallback requests)
  - Caches 7-day demand flight counts for 6 hours per tail to prevent 5-page storms
  - Resolves aircraft names from `content_aircraft_id` before any API call
  - Executes recovery claims & unassignments under explicit RequestPriority
"""

import asyncio
import json
import logging
import math
import os
import random
import re
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from api.if_live_manager import (
    AircraftPersistenceState,
    IFLiveError,
    PersistentFlightCrewMemberRole,
    RequestPriority,
    ScheduledFlightStatus,
    if_live_context,
)
from cogs.airline_hubs import hubs_for_registration
from cogs.dm_logging import DM_LOG_CHANNEL_ID, post_dm_report

log = logging.getLogger("oryxie.stopped_flight_monitor")


def _debug_log(message, *args, exc=None):
    """Emit structured logs to both logger (discord.log + PM2 stdout)."""
    formatted = message % args if args else str(message)
    if exc is not None:
        log.exception("%s | %s: %s", formatted, type(exc).__name__, exc)
    else:
        log.info("[STOPPED-MONITOR] %s", formatted)


ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)
STAFF_CHANNEL_ID = int(
    os.getenv(
        "STOPPED_FLIGHT_STAFF_CHANNEL_ID",
        str(DM_LOG_CHANNEL_ID),
    )
    or DM_LOG_CHANNEL_ID
)
STATUS_LOG_CHANNEL_ID = int(
    os.getenv("AIRCRAFT_STATUS_LOG_CHANNEL_ID")
    or os.getenv("FLIGHT_TRACKER_CHANNEL_ID")
    or "0"
)
FLEET_ROLE_ID = int(os.getenv("STOPPED_FLIGHT_FLEET_ROLE_ID", "0") or 0)
EXECUTIVE_ROLE_ID = int(os.getenv("STOPPED_FLIGHT_EXECUTIVE_ROLE_ID", "0") or 0)
RECOVERY_ALERT_CHANNEL_ID = int(os.getenv("STOPPED_FLIGHT_RECOVERY_CHANNEL_ID", "0") or 0)
RECOVERY_PING_ROLE_ID = int(os.getenv("STOPPED_FLIGHT_RECOVERY_ROLE_ID", "0") or 0)
RECOVERY_ROLE_SETUP_AUTHORIZED_ROLE_ID = int(os.getenv("RECOVERY_ROLE_SETUP_AUTHORIZED_ROLE_ID", "0") or 0)
RECOVERY_OPT_IN_EMOJI_NAME = "qatari"
RECOVERY_PANEL_TITLE = "Stopped-flight recovery alerts"
QATAR_MAROON = 0x8A1538
ROUTE_EXHAUSTION_CHANNEL_ID = int(
    os.getenv("ROUTE_EXHAUSTION_CHANNEL_ID", str(DM_LOG_CHANNEL_ID))
    or DM_LOG_CHANNEL_ID
)
ROUTE_EXHAUSTION_ROLE_ID = int(os.getenv("ROUTE_EXHAUSTION_ROLE_ID", "0") or 0)
TOKEN_OWNER_ID = 1
POLL_INTERVAL_MINUTES = 2
STOPPED_POSITION_STATE = int(AircraftPersistenceState.STOPPED)
IN_FLIGHT_SCHEDULE_STATUS = 6
MAX_ETA_WARNING_ATTEMPTS = 3
ETA_WARNING_RETRY_MINUTES = 10
FLIGHT_HISTORY_DAYS = 30
RECOVERY_CANDIDATE_LIMIT = 3
DEMAND_HISTORY_DAYS = 7
MAX_DEMAND_COUNT_BEFORE_CAPPING = 11
MAX_DEMAND_HISTORY_PAGES = 5
FLIGHT_HISTORY_PAGE_SIZE = 25
MAX_FLIGHT_HISTORY_PAGES = 20
ACTIVITY_CACHE_SECONDS = 15 * 60


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _status(schedule):
    try:
        return int(_get(schedule, "status"))
    except (TypeError, ValueError):
        return None


def _has_active_routes(schedules):
    terminal_statuses = {
        int(ScheduledFlightStatus.CANCELLED),
        int(ScheduledFlightStatus.ARRIVED),
    }
    return any(_status(schedule) not in terminal_statuses for schedule in schedules or [])


def _sequence(schedule):
    try:
        return int(_get(schedule, "sequence", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _crew_members(schedule):
    return list(_get(schedule, "crew", []) or [])


def _crew_user_id(member):
    value = _get(member, "userId") or _get(member, "user_id")
    return str(value).strip() if value else ""


def _crew_role(member):
    value = _get(member, "role")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_utc(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if not value:
        return None
    if isinstance(value, (int, float)) or str(value).strip().isdigit():
        try:
            timestamp = float(value)
            if timestamp > 100_000_000_000:
                timestamp /= 1000
            return datetime.fromtimestamp(timestamp, timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _flight_timestamp(flight):
    for key in (
        "created",
        "created_at",
        "createdAt",
        "start_time",
        "startTime",
        "started_at",
        "startedAt",
        "actual_departure_utc",
        "actualDepartureUtc",
        "actual_arrival_utc",
        "actualArrivalUtc",
        "departure_time",
        "departureTime",
        "arrival_time",
        "arrivalTime",
        "flight_start_time",
        "flightStartTime",
        "flight_end_time",
        "flightEndTime",
        "timestamp",
        "date",
        "dateTime",
        "flightDate",
    ):
        timestamp = _parse_utc(_get(flight, key))
        if timestamp is not None:
            return timestamp
    return None


def _distance_nm(lat1, lon1, lat2, lon2):
    radius_nm = 3440.065
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    value = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return 2 * radius_nm * math.asin(math.sqrt(min(1.0, value)))


def _initial_bearing(lat1, lon1, lat2, lon2):
    r_lat1, r_lon1, r_lat2, r_lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlon = r_lon2 - r_lon1
    x = math.sin(dlon) * math.cos(r_lat2)
    y = math.cos(r_lat1) * math.sin(r_lat2) - (math.sin(r_lat1) * math.cos(r_lat2) * math.cos(dlon))
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def _bearing_diff(b1, b2):
    diff = abs(b1 - b2) % 360.0
    return 360.0 - diff if diff > 180.0 else diff


def _flight_progress(bot, position, destination_icao):
    airports = getattr(getattr(bot, "flightdata", None), "airports_db", None)
    if not airports:
        return None, None
    airport = airports.get(str(destination_icao or "").strip().upper())
    if not airport:
        return None, None
    try:
        dest_lat = float(airport["latitude_deg"])
        dest_lon = float(airport["longitude_deg"])
        pos_lat = float(_get(position, "latitude"))
        pos_lon = float(_get(position, "longitude"))
        if abs(pos_lat) < 1e-4 and abs(pos_lon) < 1e-4:
            return None, None
        distance = _distance_nm(pos_lat, pos_lon, dest_lat, dest_lon)
        speed = float(_get(position, "speed"))
    except (KeyError, TypeError, ValueError):
        return None, None
    if speed <= 30:
        return distance, None

    heading = _get(position, "heading")
    if heading is not None:
        try:
            h_val = float(heading)
            b_val = _initial_bearing(pos_lat, pos_lon, dest_lat, dest_lon)
            if _bearing_diff(h_val, b_val) > 75.0:
                return distance, None
        except (TypeError, ValueError):
            pass

    v_spd = _get(position, "vertical_speed")
    if v_spd is not None:
        try:
            if float(v_spd) > 300.0:
                return distance, None
        except (TypeError, ValueError):
            pass

    return distance, distance * 60 / speed


def _eta_minutes(bot, position, destination_icao):
    _, eta = _flight_progress(bot, position, destination_icao)
    return eta


def _aircraft_model(item):
    if not item:
        return ""
    for key in (
        "model",
        "aircraft_name",
        "aircraftName",
        "name",
        "title",
        "type_name",
        "typeName",
    ):
        value = _get(item, key)
        if value and str(value).strip():
            return str(value).strip()
    return ""


def _flatten_fpl_items(items):
    flat = []
    for item in items or []:
        flat.append(item)
        children = item.get("children")
        if children and isinstance(children, list):
            flat.extend(_flatten_fpl_items(children))
    return flat


def _parse_step_climbs_from_flight_plan(
    flight_plan_items,
    current_alt,
    current_lat,
    current_lon,
    current_speed,
):
    if not flight_plan_items or current_speed <= 50:
        return []

    waypoints = []
    for item in _flatten_fpl_items(flight_plan_items):
        loc = item.get("location") or {}
        lat = loc.get("latitude")
        lon = loc.get("longitude")
        if lat is not None and lon is not None:
            try:
                lat_f = float(lat)
                lon_f = float(lon)
                if abs(lat_f) < 0.01 and abs(lon_f) < 0.01:
                    continue
                waypoints.append({
                    "name": str(item.get("name") or "").strip().upper(),
                    "altitude": float(item.get("altitude", -1) or -1),
                    "lat": lat_f,
                    "lon": lon_f,
                })
            except (TypeError, ValueError):
                continue

    if len(waypoints) < 2:
        return []

    closest_idx = 0
    min_dist = float("inf")
    for i, wp in enumerate(waypoints):
        d = _distance_nm(current_lat, current_lon, wp["lat"], wp["lon"])
        if d < min_dist:
            min_dist = d
            closest_idx = i

    upcoming = waypoints[closest_idx:]
    if not upcoming:
        return []

    min_step_alt = max(24000.0, current_alt + 800.0)
    step_climbs = []
    seen_fls = set()
    last_alt = current_alt
    cum_dist = _distance_nm(current_lat, current_lon, upcoming[0]["lat"], upcoming[0]["lon"])

    for i, wp in enumerate(upcoming):
        if i > 0:
            cum_dist += _distance_nm(
                upcoming[i - 1]["lat"],
                upcoming[i - 1]["lon"],
                wp["lat"],
                wp["lon"],
            )

        wp_alt = wp["altitude"]
        if wp_alt >= min_step_alt and wp_alt >= last_alt + 800.0:
            target_fl = round(wp_alt / 100)
            if target_fl not in seen_fls:
                seen_fls.add(target_fl)
                last_alt = wp_alt
                min_remaining = cum_dist * 60 / current_speed
                now_utc = _utcnow()
                step_ts = int(now_utc.timestamp() + min_remaining * 60)
                step_dt = datetime.fromtimestamp(step_ts, tz=timezone.utc)
                step_zulu = step_dt.strftime("%H:%M") + "Z"
                if step_dt.date() != now_utc.date():
                    step_zulu = step_dt.strftime("%d %b %H:%M") + "Z"

                step_climbs.append({
                    "target_fl": target_fl,
                    "target_alt": int(wp_alt),
                    "waypoint": wp["name"] or f"Fix {i}",
                    "dist_nm": round(cum_dist),
                    "min_remaining": round(min_remaining),
                    "step_ts": step_ts,
                    "step_zulu": step_zulu,
                })

    return step_climbs


def _nearest_airport_icao(bot, position):
    explicit_icao = _get(position, "airport_icao")
    if explicit_icao:
        return str(explicit_icao).strip().upper()
    airports = getattr(getattr(bot, "flightdata", None), "airports_db", None)
    if not airports:
        return None
    try:
        latitude = float(_get(position, "latitude"))
        longitude = float(_get(position, "longitude"))
    except (TypeError, ValueError):
        return None
    if abs(latitude) < 1e-4 and abs(longitude) < 1e-4:
        return None

    nearest_icao = None
    nearest_distance = float("inf")
    for icao, airport in airports.items():
        try:
            distance = _distance_nm(
                latitude,
                longitude,
                float(airport["latitude_deg"]),
                float(airport["longitude_deg"]),
            )
        except (KeyError, TypeError, ValueError):
            continue
        if distance < nearest_distance:
            nearest_distance = distance
            nearest_icao = str(icao).upper()

    return nearest_icao if nearest_distance <= 25 else None


def _status_priority(status_text: str) -> int:
    if not status_text:
        return 0
    if status_text.startswith("ENROUTE"):
        return 100
    if status_text.startswith("STOPPED IN AIR"):
        return 90
    if status_text.startswith("TAXIING"):
        return 80
    if status_text.startswith("LANDED"):
        return 70
    if status_text.startswith("PARKED AT"):
        return 50
    if status_text.startswith("PARKED") and "LOCATION UNKNOWN" not in status_text:
        return 30
    if "LOCATION UNKNOWN" in status_text:
        return 20
    if status_text.startswith("MAINTENANCE"):
        return 10
    return 5


def _aircraft_status_text(bot, position, schedules, previous_status=None):
    try:
        state = int(_get(position, "state", -1))
    except (TypeError, ValueError):
        state = -1
    on_ground = bool(_get(position, "is_on_ground", False))
    active_schedules = sorted(
        (
            schedule
            for schedule in schedules or []
            if _status(schedule) not in {8, 9, 11}
        ),
        key=_sequence,
    )
    current_flight = _status_schedule("ENROUTE", schedules)
    completed_flight = _status_schedule("LANDED", schedules)
    taxiing_flight = next(
        (schedule for schedule in active_schedules if _status(schedule) == 10),
        None,
    )

    try:
        speed = float(_get(position, "speed", 0.0) or 0.0)
    except (TypeError, ValueError):
        speed = 0.0

    if on_ground or speed < 60:
        if speed < 60:
            on_ground = True
            if state == int(AircraftPersistenceState.IN_FLIGHT):
                state = int(AircraftPersistenceState.ON_GROUND)

    if state == int(AircraftPersistenceState.MAINTENANCE):
        return "MAINTENANCE"
    if state == STOPPED_POSITION_STATE:
        return (
            _schedule_status_text("STOPPED IN AIR", current_flight)
            if current_flight
            else "STOPPED IN AIR"
        )
    if taxiing_flight:
        return _schedule_status_text("TAXIING", taxiing_flight)
    if not on_ground:
        return _schedule_status_text("ENROUTE", current_flight)
    if state == int(AircraftPersistenceState.IN_FLIGHT) and speed >= 60:
        return _schedule_status_text("ENROUTE", current_flight)

    airport = _nearest_airport_icao(bot, position)
    if previous_status and previous_status.startswith(("ENROUTE", "TAXIING")):
        landed_flight = current_flight or completed_flight
        if landed_flight:
            previous_route = _route_details_from_status(previous_status)
            origin = previous_route[0] or str(_get(landed_flight, "origin_icao") or "").strip().upper()
            destination = previous_route[1] or str(_get(landed_flight, "destination_icao") or "").strip().upper()
            callsign = previous_route[2] or str(_get(landed_flight, "callsign") or "").strip()
            route = " → ".join(value for value in (origin, destination) if value)
            details = " ".join(value for value in (route, f"by {callsign}" if callsign else "") if value)
            landed_at = airport or destination
            diverted = bool(landed_at and destination and landed_at != destination.upper()) or _status(landed_flight) == 7
            diversion_label = " (DIVERTED)" if diverted else ""
            location = f" AT {landed_at}{diversion_label}" if landed_at else ""
            return f"LANDED{location} · {details}".strip(" ·")
    if previous_status and previous_status.startswith("LANDED"):
        if not airport and " AT " in previous_status:
            prev_airport = (
                previous_status.split(" AT ", 1)[1]
                .split(" · ", 1)[0]
                .split(" ", 1)[0]
                .strip()
                .upper()
            )
            if prev_airport and prev_airport != "LOCATION":
                airport = prev_airport
        return f"PARKED AT {airport}" if airport else "PARKED"

    if previous_status and previous_status.startswith("PARKED"):
        if on_ground and speed < 5.0 and not current_flight and not taxiing_flight:
            if previous_status.startswith("PARKED AT "):
                prev_airport = (
                    previous_status.split("PARKED AT ", 1)[1]
                    .split(" · ", 1)[0]
                    .split(" ", 1)[0]
                    .strip()
                    .upper()
                )
                if prev_airport and prev_airport != "LOCATION":
                    if not airport or airport == prev_airport:
                        return f"PARKED AT {prev_airport}"
                    airports_db = getattr(getattr(bot, "flightdata", None), "airports_db", None) or {}
                    prev_ap_data = airports_db.get(prev_airport)
                    if prev_ap_data:
                        try:
                            d_prev = _distance_nm(
                                float(_get(position, "latitude")),
                                float(_get(position, "longitude")),
                                float(prev_ap_data["latitude_deg"]),
                                float(prev_ap_data["longitude_deg"]),
                            )
                            if d_prev <= 35.0:
                                return f"PARKED AT {prev_airport}"
                        except (KeyError, TypeError, ValueError):
                            pass
                    if speed == 0.0:
                        return f"PARKED AT {prev_airport}"

    if airport:
        return f"PARKED AT {airport}"
    if previous_status and previous_status.startswith("PARKED AT "):
        return previous_status
    return "PARKED · LOCATION UNKNOWN"


def _status_schedule(status_text, schedules):
    ordered_schedules = sorted(schedules or [], key=_sequence)
    if status_text.startswith("LANDED"):
        return next(
            (schedule for schedule in reversed(ordered_schedules) if _status(schedule) == 11),
            None,
        )

    if not status_text.startswith(("ENROUTE", "STOPPED IN AIR", "TAXIING")):
        return None

    preferred_statuses = (10, 6, 7) if status_text.startswith("TAXIING") else (6, 7, 10)
    for preferred_status in preferred_statuses:
        schedule = next((item for item in ordered_schedules if _status(item) == preferred_status), None)
        if schedule:
            return schedule

    crewed_schedule = next(
        (
            schedule
            for schedule in ordered_schedules
            if _status(schedule) not in {8, 9, 11}
            and _crew_members(schedule)
            and _get(schedule, "origin_icao")
            and _get(schedule, "destination_icao")
        ),
        None,
    )
    if crewed_schedule:
        return crewed_schedule

    return next(
        (
            schedule
            for schedule in ordered_schedules
            if _status(schedule) not in {8, 9, 11}
            and _get(schedule, "origin_icao")
            and _get(schedule, "destination_icao")
        ),
        None,
    )


def _route_details_from_status(status_text):
    _, _, details = str(status_text or "").partition(" ")
    if " · " in details:
        details = details.split(" · ", 1)[1]
    route, separator, callsign = details.partition(" by ")
    origin, arrow, destination = route.partition(" → ")
    if not arrow:
        return "", "", ""
    return (
        origin.strip().upper(),
        destination.strip().upper(),
        callsign.strip() if separator else "",
    )


def _schedule_status_text(status, schedule):
    if not schedule:
        return status
    origin = str(_get(schedule, "origin_icao", "") or "").strip().upper()
    destination = str(_get(schedule, "destination_icao", "") or "").strip().upper()
    callsign = str(_get(schedule, "callsign", "") or "").strip()
    route = " → ".join(value for value in (origin, destination) if value)
    details = " ".join(value for value in (route, f"by {callsign}" if callsign else "") if value)
    return f"{status} {details}".strip()


def _status_log_line(registration, status_text, schedule, pilot):
    status, _, location = status_text.partition(" ")
    if status == "LANDED":
        landed_at = ""
        if location.upper().startswith("AT "):
            landed_at = location[3:].split(" · ", 1)[0].strip()
        if not landed_at:
            landed_at = _get(schedule, "destination_icao") or location.split(" → ")[-1]
        landed_at = str(landed_at).split(" by ", 1)[0].strip().upper()
        description = f"Landed at {landed_at}"
    elif status == "ENROUTE":
        description = "Enroute"
    elif status == "PARKED":
        if location.startswith("AT "):
            airport = location.strip()
            while airport.upper().startswith("AT "):
                airport = airport[3:].strip()
            description = f"Parked at {airport}" if airport else "Parked"
        elif location.startswith("·"):
            description = "Parked · Location unknown"
        else:
            description = "Parked"
    elif status_text.startswith("STOPPED IN AIR"):
        description = "Stopped in air"
    else:
        description = status.replace("_", " ").title()

    status_origin, status_destination, _ = _route_details_from_status(status_text)
    origin = status_origin or str(_get(schedule, "origin_icao") or "").strip().upper()
    destination = status_destination or str(_get(schedule, "destination_icao") or "").strip().upper()
    if origin and destination:
        description += f", Route: {origin} -> {destination}"

    if pilot:
        discord_id = str(pilot.get("discordid") or "").strip()
        callsign = str(pilot.get("callsign") or "").strip()
        # User pings intentionally disabled to avoid spamming pilots
        if callsign:
            description += f" by {callsign}"
        elif discord_id:
            description += f" by Pilot ({discord_id})"

    return f"• **{registration}** — {description}"


def _demand_level(flight_count):
    if flight_count <= 3:
        return "Low"
    if flight_count <= 5:
        return "Medium"
    if flight_count <= 8:
        return "High"
    return "Very High"


def _recent_schedule_flight_count(schedules, cutoff):
    completed_flights = [schedule for schedule in schedules or [] if _status(schedule) == 11]
    if not completed_flights:
        return None
    timestamps = [
        _parse_utc(
            _get(schedule, "actual_arrival_utc")
            or _get(schedule, "actualArrivalUtc")
            or _get(schedule, "actual_departure_utc")
            or _get(schedule, "actualDepartureUtc")
        )
        for schedule in completed_flights
    ]
    if any(timestamp is None for timestamp in timestamps):
        return None
    return sum(timestamp >= cutoff for timestamp in timestamps)


class StoppedFlightClaimView(discord.ui.View):
    def __init__(self, cog, schedule_id):
        super().__init__(timeout=None)
        self.cog = cog
        self.schedule_id = str(schedule_id)
        button = discord.ui.Button(
            label="Claim this flight",
            style=discord.ButtonStyle.success,
            custom_id=f"stopped-flight:claim:{self.schedule_id}",
        )
        button.callback = self.claim
        self.add_item(button)

    async def claim(self, interaction):
        await self.cog.claim_stopped_flight(interaction, self.schedule_id)


class LiveFlightCompletedView(discord.ui.View):
    def __init__(
        self,
        bot: commands.Bot,
        registration: str,
        schedule: Any,
        pilot_discord_id: int,
    ):
        super().__init__(timeout=86400)
        self.bot = bot
        self.registration = registration
        self.schedule = schedule
        self.pilot_discord_id = pilot_discord_id
        self.origin_icao = str(_get(schedule, "origin_icao") or "").strip().upper()
        self.destination_icao = str(_get(schedule, "destination_icao") or "").strip().upper()
        self.callsign = str(_get(schedule, "callsign") or registration).strip().upper()

    @discord.ui.button(
        label="File PIREP (ACARS)",
        style=discord.ButtonStyle.success,
        custom_id="btn_live_flight_acars_file",
    )
    async def file_pirep_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.pilot_discord_id:
            await interaction.response.send_message(
                "This flight tracker was initiated for a different pilot.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        pirep_service = getattr(self.bot, "pirep_filing_service", None)
        if not pirep_service:
            await interaction.followup.send("PIREP filing service is currently unavailable.", ephemeral=True)
            return

        result = await pirep_service.fetch_if_flights(interaction.user.id)
        if not result or not result.get("success"):
            error_msg = (result or {}).get("error") or "Could not fetch flight data from Infinite Flight."
            await interaction.followup.send(error_msg, ephemeral=True)
            return

        flights = result.get("flights") or []
        if not flights:
            await interaction.followup.send(
                "No recent flights found in your Infinite Flight logbook. Please allow 1-2 minutes for Infinite Flight to sync your logbook and try again.",
                ephemeral=True,
            )
            return

        matched_flight = next(
            (
                f for f in flights
                if str(f.get("departure") or "").upper() == self.origin_icao
                and str(f.get("arrival") or "").upper() == self.destination_icao
            ),
            None,
        )
        if not matched_flight:
            matched_flight = next(
                (f for f in flights if str(f.get("arrival") or "").upper() == self.destination_icao),
                None,
            )
        if not matched_flight:
            matched_flight = flights[0]

        duration_str = matched_flight.get("duration") or "00:00"
        try:
            parts = duration_str.split(":")
            hours = int(parts[0])
            minutes = int(parts[1])
        except (ValueError, IndexError):
            hours = 0
            minutes = 0

        view = LivePirepConfirmationView(
            bot=self.bot,
            registration=self.registration,
            origin_icao=self.origin_icao or str(matched_flight.get("departure") or "???"),
            destination_icao=self.destination_icao or str(matched_flight.get("arrival") or "???"),
            callsign=self.callsign,
            duration_str=duration_str,
            total_duration_hours=hours,
            total_duration_minutes=minutes,
            pilot1_user=interaction.user,
            parent_view=self,
            parent_message=interaction.message,
        )
        embed = view.build_confirmation_embed()
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


class LivePirepConfirmationView(discord.ui.View):
    def __init__(
        self,
        bot: commands.Bot,
        registration: str,
        origin_icao: str,
        destination_icao: str,
        callsign: str,
        duration_str: str,
        total_duration_hours: int,
        total_duration_minutes: int,
        pilot1_user: Any,
        parent_view: Optional[discord.ui.View] = None,
        parent_message: Optional[discord.Message] = None,
    ):
        super().__init__(timeout=600)
        self.bot = bot
        self.registration = registration
        self.origin_icao = origin_icao
        self.destination_icao = destination_icao
        self.callsign = callsign
        self.duration_str = duration_str
        self.hours = total_duration_hours
        self.minutes = total_duration_minutes
        self.pilot1_user = pilot1_user
        self.pilot2_user: Optional[Any] = None
        self.parent_view = parent_view
        self.parent_message = parent_message

    def build_confirmation_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=f"Live Fleet PIREP · {self.registration}",
            color=discord.Color(QATAR_MAROON),
        )
        embed.description = (
            f"**{self.origin_icao}** -> **{self.destination_icao}** · **{self.registration}** · **{self.callsign}**\n"
            f"Flight Duration: **{self.duration_str}** ({self.hours}h {self.minutes}m)\n\n"
        )
        if self.pilot2_user:
            total_min = self.hours * 60 + self.minutes
            split_min = total_min // 2
            p1_min = split_min + (1 if total_min % 2 == 1 else 0)
            p1_h, p1_m = divmod(p1_min, 60)
            p2_h, p2_m = divmod(split_min, 60)
            embed.description += (
                f"Pilot 1 (PIC): {self.pilot1_user.mention} — **{p1_h:02d}:{p1_m:02d}**\n"
                f"Pilot 2 (Co-Pilot): {self.pilot2_user.mention} — **{p2_h:02d}:{p2_m:02d}**\n"
                f"-# 50/50 split flight hours applied"
            )
        else:
            embed.description += (
                f"Pilot: {self.pilot1_user.mention} — **{self.duration_str}** (100%)\n"
                f"-# Single pilot flight"
            )
        return embed

    @discord.ui.button(
        label="Confirm & File PIREP",
        style=discord.ButtonStyle.success,
        custom_id="btn_confirm_file_live_pirep",
    )
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.pilot1_user.id:
            await interaction.response.send_message("You cannot confirm this PIREP.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        pirep_service = getattr(self.bot, "pirep_filing_service", None)
        if not pirep_service:
            await interaction.followup.send("PIREP filing service is currently unavailable.", ephemeral=True)
            return

        frame_data = {"name": self.registration}
        pilot2_id = self.pilot2_user.id if self.pilot2_user else None
        pilot2_name = getattr(self.pilot2_user, "display_name", None) if self.pilot2_user else None

        result = await pirep_service.submit_fleet_pirep(
            pilot1_discord_id=self.pilot1_user.id,
            pilot2_discord_id=pilot2_id,
            frame_data=frame_data,
            dep_icao=self.origin_icao,
            arr_icao=self.destination_icao,
            total_duration_hours=self.hours,
            total_duration_minutes=self.minutes,
            pilot1_name=self.pilot1_user.display_name,
            pilot2_name=pilot2_name,
        )

        p1_res = (result or {}).get("pilot1_result") or {}
        if not p1_res.get("success", False):
            err = (result or {}).get("error") or p1_res.get("error") or "Unknown submission error from CrewCenter."
            await interaction.followup.send(f"Failed to submit PIREP: {err}", ephemeral=True)
            return

        for item in self.children:
            item.disabled = True

        success_embed = discord.Embed(
            title="Fleet PIREP Filed Successfully",
            description=(
                f"**{self.origin_icao}** -> **{self.destination_icao}** · **{self.registration}**\n"
                f"Total Duration: **{self.duration_str}**\n\n"
                f"Pilot 1: {self.pilot1_user.mention} ({p1_res.get('duration', self.duration_str)} credited)\n"
            ),
            color=discord.Color.green(),
        )
        if self.pilot2_user:
            p2_res = (result or {}).get("pilot2_result") or {}
            success_embed.description += f"Pilot 2: {self.pilot2_user.mention} ({p2_res.get('duration', 'N/A')} credited)\n"

        await interaction.edit_original_response(content=None, embed=success_embed, view=self)
        if self.parent_view and self.parent_message:
            try:
                for child in self.parent_view.children:
                    child.disabled = True
                await self.parent_message.edit(view=self.parent_view)
            except Exception:
                pass

    @discord.ui.button(
        label="Add Co-Pilot (50/50 Split)",
        style=discord.ButtonStyle.secondary,
        custom_id="btn_add_copilot_live_pirep",
    )
    async def add_copilot_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.pilot1_user.id:
            await interaction.response.send_message("Only the primary pilot can add a co-pilot.", ephemeral=True)
            return
        view = LivePirepUserSelectView(parent_confirmation=self)
        await interaction.response.edit_message(
            content="Select your co-pilot from the dropdown below to split hours 50/50:",
            embed=None,
            view=view,
        )

    @discord.ui.button(
        label="Cancel",
        style=discord.ButtonStyle.danger,
        custom_id="btn_cancel_live_pirep",
    )
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="PIREP filing cancelled.", embed=None, view=self)


class LivePirepUserSelectView(discord.ui.View):
    def __init__(self, parent_confirmation: LivePirepConfirmationView):
        super().__init__(timeout=300)
        self.parent = parent_confirmation

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="Select a co-pilot...",
        min_values=1,
        max_values=1,
    )
    async def select_user(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        selected_user = select.values[0]
        if selected_user.id == self.parent.pilot1_user.id:
            await interaction.response.send_message("You cannot select yourself as the co-pilot.", ephemeral=True)
            return
        self.parent.pilot2_user = selected_user
        await interaction.response.edit_message(content=None, embed=self.parent.build_confirmation_embed(), view=self.parent)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary)
    async def back_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content=None, embed=self.parent.build_confirmation_embed(), view=self.parent)


class StoppedFlightMonitor(commands.Cog):
    """Unified coordinator consumer for stopped airborne incidents, status logs, and DM trackers."""

    CONSUMER_NAME = "stopped_flight_monitor"

    def __init__(self, bot):
        self.bot = bot
        self._registered_views = set()
        self._activity_cache = {}
        self._warned_status_logging_disabled = False
        self._warned_route_exhaustion_role_disabled = False
        self._status_log_initialized = False
        self._tables_checked = False
        self._live_flight_trackers = {}
        self._live_flight_trackers_loaded = False
        self._flight_plan_cache = {}
        self._register_with_coordinator()

    def _register_with_coordinator(self) -> None:
        manager = getattr(self.bot, "if_live_manager", None)
        fleet_service = getattr(manager, "fleet_service", None) if manager else None
        if fleet_service is not None and hasattr(fleet_service, "register_consumer"):
            fleet_service.register_consumer(self.CONSUMER_NAME, self.on_fleet_snapshot)
            try:
                fleet_service.start_coordinator()
            except Exception:
                pass

    def cog_unload(self):
        manager = getattr(self.bot, "if_live_manager", None)
        fleet_service = getattr(manager, "fleet_service", None) if manager else None
        if fleet_service is not None and hasattr(fleet_service, "unregister_consumer"):
            fleet_service.unregister_consumer(self.CONSUMER_NAME)

    @app_commands.command(
        name="setup_recovery_role",
        description="Post the opt-in panel for stopped-flight alert pings.",
    )
    @app_commands.checks.has_role(RECOVERY_ROLE_SETUP_AUTHORIZED_ROLE_ID)
    async def setup_recovery_role(self, interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None or interaction.channel is None:
            await interaction.response.send_message("Run this command in a server text channel.", ephemeral=True)
            return
        role = guild.get_role(RECOVERY_PING_ROLE_ID)
        emoji = discord.utils.get(guild.emojis, name=RECOVERY_OPT_IN_EMOJI_NAME)
        if role is None:
            await interaction.response.send_message(
                f"The configured recovery alert role `{RECOVERY_PING_ROLE_ID}` was not found in this server.",
                ephemeral=True,
            )
            return
        bot_member = guild.me
        if bot_member is None or not bot_member.guild_permissions.manage_roles or bot_member.top_role <= role:
            await interaction.response.send_message(
                "I need Manage Roles permission, and my highest role must be above the recovery alert role.",
                ephemeral=True,
            )
            return
        if emoji is None or not emoji.available:
            await interaction.response.send_message(
                f"The server custom emoji `:{RECOVERY_OPT_IN_EMOJI_NAME}:` is unavailable.",
                ephemeral=True,
            )
            return
        try:
            embed = discord.Embed(
                title=RECOVERY_PANEL_TITLE,
                description=(
                    f"React with {emoji} to get the recovery alert role "
                    f"({role.mention}). Remove your reaction to opt out."
                ),
                color=discord.Color(QATAR_MAROON),
            )
            message = await interaction.channel.send(embed=embed)
            await message.add_reaction(emoji)
        except Exception:
            log.exception("Could not publish stopped-flight recovery role panel.")
            await interaction.response.send_message(
                "I couldn't publish the recovery opt-in panel. Check the bot's channel permissions and try again.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"Recovery alert opt-in is set up in {interaction.channel.mention}.",
            ephemeral=True,
        )

    @app_commands.command(
        name="track-flight",
        description="Get a live flight tracking DM with automatic updates and time to TOD (Zulu time).",
    )
    @app_commands.describe(
        registration="Aircraft registration (e.g. A7-BCB). If omitted, finds your active flight.",
    )
    async def track_flight(
        self,
        interaction: discord.Interaction,
        registration: Optional[str] = None,
    ):
        await interaction.response.defer(ephemeral=True)
        manager = getattr(self.bot, "if_live_manager", None)
        if not manager or not ORG_ID:
            await interaction.followup.send("Live fleet tracking service is currently unavailable.", ephemeral=True)
            return

        try:
            with if_live_context("StoppedMonitor.track_flight", RequestPriority.HIGH):
                fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
        except Exception as exc:
            log.exception("Could not retrieve live fleet snapshot for /track-flight")
            await interaction.followup.send(f"Error querying live fleet: {exc}", ephemeral=True)
            return

        positions = fleet_snapshot.to_positions_dict()
        schedules_by_aircraft = fleet_snapshot.schedules_by_aircraft
        matched_ac = None
        pilot_data = None

        if registration and registration.strip():
            reg_clean = registration.strip().upper().replace("-", "")
            matched_ac = next(
                (
                    ac for ac in fleet_snapshot
                    if (ac.registration or "").upper().replace("-", "") == reg_clean
                    or (ac.registration or "").upper() == registration.strip().upper()
                ),
                None,
            )
            if matched_ac is None:
                await interaction.followup.send(f"Aircraft `{registration}` was not found in the live fleet.", ephemeral=True)
                return
        else:
            try:
                pilot_ident = await self.bot.pilots_model.identify_pilot(interaction.user)
                if pilot_ident and pilot_ident.get("success"):
                    pilot_data = pilot_ident.get("pilot_data")
                if not pilot_data:
                    pilot_data = await self.bot.pilots_model.get_pilot_by_discord_id(str(interaction.user.id))
            except Exception:
                pilot_data = None

            if not pilot_data:
                await interaction.followup.send(
                    "No linked pilot profile was found for your Discord account. "
                    "Please specify an aircraft registration (e.g. `/track-flight registration:A7-BCB`).",
                    ephemeral=True,
                )
                return

            if_user_id = str(pilot_data.get("ifuserid") or "").strip()
            for ac in fleet_snapshot:
                ac_pos = positions.get(ac.aircraft_id)
                last_pilot = str(getattr(ac, "last_pilot_id", "") or (_get(ac_pos, "last_pilot_id") if ac_pos else "") or "").strip()
                if if_user_id and last_pilot == if_user_id:
                    matched_ac = ac
                    break
                for s in schedules_by_aircraft.get(ac.aircraft_id, []):
                    if any(_crew_user_id(m) == if_user_id for m in _crew_members(s)):
                        matched_ac = ac
                        break
                if matched_ac:
                    break

            if matched_ac is None:
                await interaction.followup.send(
                    "No active flight was detected for your account. "
                    "Please specify an aircraft registration (e.g. `/track-flight registration:A7-BCB`).",
                    ephemeral=True,
                )
                return

        target_aircraft_id = matched_ac.aircraft_id
        target_registration = matched_ac.registration
        pos = positions.get(target_aircraft_id)
        ac_schedules = schedules_by_aircraft.get(target_aircraft_id, [])
        active_sched = next((s for s in ac_schedules if _status(s) == IN_FLIGHT_SCHEDULE_STATUS), None)
        if active_sched is None and ac_schedules:
            active_sched = ac_schedules[0]
        if active_sched is None:
            active_sched = {
                "id": target_aircraft_id,
                "aircraft_id": target_aircraft_id,
                "callsign": target_registration,
                "origin_icao": "???",
                "destination_icao": "???",
            }

        pos_state = int(_get(pos, "state", -1)) if pos else -1
        is_ground = bool(_get(pos, "is_on_ground", False)) if pos else False
        spd = float(_get(pos, "speed", 0.0)) if pos else 0.0

        if pos_state == STOPPED_POSITION_STATE or (not is_ground and spd < 30 and pos_state != 1):
            flight_status = "STOPPED"
        elif is_ground and spd < 30:
            flight_status = "LANDED"
        else:
            flight_status = "ENROUTE"

        target_pilot = pilot_data
        if not target_pilot:
            crew = _crew_members(active_sched)
            pilot_id_candidate = _crew_user_id(crew[0]) if crew else str(_get(pos, "last_pilot_id") or "").strip()
            if pilot_id_candidate:
                try:
                    target_pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(pilot_id_candidate)
                except Exception:
                    target_pilot = None

        v2_flight_id = str(_get(pos, "v2_flight_id") or getattr(matched_ac, "v2_flight_id", "") or "").strip()
        step_climbs = None
        fpl_items = []
        if v2_flight_id and flight_status == "ENROUTE" and pos:
            fpl_items = await self._get_flight_plan_items(v2_flight_id)
            if fpl_items:
                step_climbs = _parse_step_climbs_from_flight_plan(
                    fpl_items,
                    float(_get(pos, "altitude", 0.0) or 0.0),
                    float(_get(pos, "latitude", 0.0) or 0.0),
                    float(_get(pos, "longitude", 0.0) or 0.0),
                    float(_get(pos, "speed", 0.0) or 0.0),
                )
            else:
                step_climbs = []

        target_destination = str(_get(active_sched, "destination_icao") or "").strip().upper()
        dist_nm, eta_m = _flight_progress(self.bot, pos, target_destination)
        is_approach = (eta_m is not None and eta_m <= 40) or (dist_nm is not None and dist_nm <= 150)

        map_file = await self._generate_flight_map_file(
            schedule=active_sched,
            position=pos,
            flight_plan_items=fpl_items,
            registration=target_registration,
            focus_approach=is_approach,
        )
        has_map = map_file is not None

        embed = self._build_live_flight_embed(
            registration=target_registration,
            schedule=active_sched,
            position=pos,
            status=flight_status,
            pilot=target_pilot,
            step_climbs=step_climbs,
            has_map=has_map,
        )

        completed_view = (
            LiveFlightCompletedView(
                bot=self.bot,
                registration=target_registration,
                schedule=active_sched,
                pilot_discord_id=interaction.user.id,
            )
            if flight_status == "LANDED"
            else None
        )

        try:
            if map_file:
                msg = await interaction.user.send(embed=embed, file=map_file, view=completed_view)
            else:
                msg = await interaction.user.send(embed=embed, view=completed_view)
        except discord.Forbidden:
            await interaction.followup.send(
                "Could not send you a direct message. Please check your Discord privacy settings.",
                ephemeral=True,
            )
            return

        now_ts = int(_utcnow().timestamp())
        tracker_data = {
            "schedule_id": str(_get(active_sched, "id") or target_aircraft_id),
            "aircraft_id": str(target_aircraft_id),
            "registration": str(target_registration),
            "discord_user_id": str(interaction.user.id),
            "channel_id": str(msg.channel.id),
            "message_id": str(msg.id),
            "origin_icao": str(_get(active_sched, "origin_icao") or ""),
            "destination_icao": str(_get(active_sched, "destination_icao") or ""),
            "callsign": str(_get(active_sched, "callsign") or target_registration),
            "status": "enroute",
            "v2_flight_id": v2_flight_id,
            "last_map_ts": now_ts if has_map else 0,
            "has_map": has_map,
            "is_approach": is_approach,
        }
        self._live_flight_trackers[str(target_aircraft_id)] = tracker_data

        model = getattr(self.bot, "stopped_flight_model", None)
        if model and hasattr(model, "save_live_flight_tracker"):
            res = model.save_live_flight_tracker(**tracker_data)
            if asyncio.iscoroutine(res):
                await res

        callsign_str = str(_get(active_sched, "callsign") or target_registration)
        await interaction.followup.send(
            f"Sent live flight tracker for **{target_registration}** ({callsign_str}) "
            "to your DMs! It will update automatically with the fleet sync cycle.",
            ephemeral=True,
        )

    @track_flight.autocomplete("registration")
    async def track_flight_registration_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        # Autocomplete reads strictly from warm RAM snapshot (0 API calls)
        manager = getattr(self.bot, "if_live_manager", None)
        fleet_service = getattr(manager, "fleet_service", None) if manager else None
        fleet_snapshot = getattr(fleet_service, "_cached_snapshot", None) if fleet_service else None
        if not fleet_snapshot:
            return []
        choices = []
        curr_clean = current.strip().upper().replace("-", "")
        for ac in fleet_snapshot:
            reg = ac.registration or ""
            if not curr_clean or curr_clean in reg.upper().replace("-", ""):
                label = f"{reg} ({ac.formatted_status or 'Available'})"[:100]
                choices.append(app_commands.Choice(name=label, value=reg))
                if len(choices) >= 25:
                    break
        return choices

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        await self._handle_recovery_role_reaction(payload, add_role=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload):
        await self._handle_recovery_role_reaction(payload, add_role=False)

    async def _handle_recovery_role_reaction(self, payload, add_role):
        bot_user = self.bot.user
        if bot_user and int(payload.user_id) == int(bot_user.id):
            return
        if payload.guild_id is None:
            return
        guild = self.bot.get_guild(int(payload.guild_id))
        if guild is None:
            return
        emoji_id = getattr(payload.emoji, "id", None)
        emoji = discord.utils.get(guild.emojis, name=RECOVERY_OPT_IN_EMOJI_NAME)
        if emoji is None or str(emoji_id or "") != str(emoji.id):
            return
        channel = self.bot.get_channel(int(payload.channel_id))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(payload.channel_id))
            except (discord.Forbidden, discord.HTTPException):
                return
        try:
            message = await channel.fetch_message(int(payload.message_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return
        if (
            not bot_user
            or str(message.author.id) != str(bot_user.id)
            or not any(
                embed.title == RECOVERY_PANEL_TITLE
                and f"<@&{RECOVERY_PING_ROLE_ID}>" in (embed.description or "")
                for embed in message.embeds
            )
        ):
            return
        role = guild.get_role(RECOVERY_PING_ROLE_ID)
        if role is None:
            return
        member = getattr(payload, "member", None) if add_role else None
        if member is None and guild:
            try:
                member = await guild.fetch_member(int(payload.user_id))
            except Exception:
                return
        if member is None or member.bot:
            return
        try:
            if add_role:
                await member.add_roles(role, reason="Opted in to stopped-flight recovery alerts")
            else:
                await member.remove_roles(role, reason="Opted out of stopped-flight recovery alerts")
        except (discord.Forbidden, discord.HTTPException):
            pass

    async def on_fleet_snapshot(self, fleet_snapshot) -> None:
        """Coordinator callback consuming the shared selective LiveFleetSnapshot."""
        await self.monitor_stopped_flights(fleet_snapshot=fleet_snapshot)

    async def monitor_stopped_flights(self, fleet_snapshot=None):
        if not ORG_ID or not all((GUILD_ID, STAFF_CHANNEL_ID, FLEET_ROLE_ID, EXECUTIVE_ROLE_ID)):
            return
        model = getattr(self.bot, "stopped_flight_model", None)
        manager = getattr(self.bot, "if_live_manager", None)
        if model is None or manager is None:
            return

        try:
            if not self._tables_checked:
                try:
                    await model.ensure_tables()
                except Exception as exc:
                    log.warning("[STOPPED-MONITOR] ensure_tables skipped/failed (%s); continuing with existing tables.", exc)
                self._tables_checked = True

            await self._register_active_views(model)
            if not self._live_flight_trackers_loaded:
                if hasattr(model, "get_active_live_flight_trackers"):
                    self._live_flight_trackers = await model.get_active_live_flight_trackers()
                self._live_flight_trackers_loaded = True

            if fleet_snapshot is None:
                fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)

            schedules = list(getattr(fleet_snapshot, "all_schedules", []) or [])
            schedules_by_aircraft = getattr(fleet_snapshot, "schedules_by_aircraft", {}) or {}
            positions = fleet_snapshot.to_positions_dict()
            fleet = getattr(fleet_snapshot, "fleet_list", None) or list(fleet_snapshot) or []
            registrations = {ac.aircraft_id: ac.registration for ac in fleet_snapshot}

            for ac in fleet_snapshot:
                await model.sync_route_availability(
                    ac.aircraft_id,
                    ac.registration,
                    ac.has_active_routes,
                )

            active = [s for s in schedules if _status(s) == IN_FLIGHT_SCHEDULE_STATUS]
            processed_aircraft = set()
            for schedule in active:
                aircraft_id = str(_get(schedule, "aircraft_id") or "")
                schedule_id = str(_get(schedule, "id") or "")
                if not aircraft_id or not schedule_id:
                    continue
                if not _crew_members(schedule):
                    existing = await model.get_incident(schedule_id)
                    if not existing:
                        continue
                ac_state = fleet_snapshot.get(aircraft_id)
                position = positions.get(aircraft_id)
                if position is None or (ac_state and getattr(ac_state, "position_stale", False) and abs(float(_get(position, "latitude", 0.0) or 0.0)) < 1e-4):
                    continue
                try:
                    await self._process_schedule(
                        manager,
                        model,
                        schedule,
                        position,
                        registrations.get(aircraft_id, "Unknown aircraft"),
                    )
                    processed_aircraft.add(aircraft_id)
                except Exception:
                    log.exception("Stopped-flight monitoring failed for schedule %s", schedule_id)

            # Evaluate STOPPED aircraft from snapshot (skipping PARKED & HANGARED completely)
            for ac_state in fleet_snapshot:
                aircraft_id = ac_state.aircraft_id
                if aircraft_id in processed_aircraft:
                    continue
                if getattr(ac_state, "is_hangared", False) or getattr(ac_state, "is_parked", False):
                    continue
                position = positions.get(aircraft_id)
                try:
                    state = int(_get(position, "state", -1))
                except (TypeError, ValueError):
                    continue
                if state != STOPPED_POSITION_STATE and not getattr(ac_state, "is_stopped", False):
                    continue

                aircraft_schedules = schedules_by_aircraft.get(aircraft_id, [])
                schedule = None
                for candidate in aircraft_schedules:
                    candidate_id = str(_get(candidate, "id") or "")
                    if not candidate_id:
                        continue
                    incident = await model.get_incident(candidate_id)
                    if incident and incident.get("lifecycle") != "claimed":
                        schedule = candidate
                        break
                if schedule is None:
                    schedule = _status_schedule("STOPPED IN AIR", aircraft_schedules)
                if schedule is None:
                    schedule = next(
                        (
                            candidate
                            for candidate in reversed(sorted(aircraft_schedules, key=_sequence))
                            if _get(candidate, "id") and _get(candidate, "origin_icao") and _get(candidate, "destination_icao")
                        ),
                        None,
                    )
                if schedule is None:
                    continue
                try:
                    await self._process_schedule(
                        manager,
                        model,
                        schedule,
                        position,
                        registrations.get(aircraft_id, "Unknown aircraft"),
                    )
                except Exception:
                    log.exception(
                        "Stopped-flight monitoring failed for stopped aircraft %s schedule %s",
                        aircraft_id,
                        str(_get(schedule, "id") or ""),
                    )

            await self._close_inactive_incidents(model, positions, fleet_snapshot=fleet_snapshot)
            await self._send_route_exhaustion_alerts(manager, model, schedules_by_aircraft)
            await self._log_fleet_status_changes(
                model,
                fleet_snapshot,
                fleet,
                schedules_by_aircraft,
                position_cache=positions,
            )
            await self._update_live_flight_trackers(
                model,
                fleet,
                positions,
                schedules_by_aircraft,
            )
        except Exception:
            log.exception("[STOPPED-MONITOR] Monitoring cycle failed.")

    async def _send_route_exhaustion_alerts(
        self,
        manager,
        model,
        schedules_by_aircraft=None,
    ):
        if not ROUTE_EXHAUSTION_CHANNEL_ID:
            return
        if not ROUTE_EXHAUSTION_ROLE_ID and not self._warned_route_exhaustion_role_disabled:
            self._warned_route_exhaustion_role_disabled = True
        pending = await model.list_pending_route_exhaustion_alerts()
        for aircraft in pending:
            try:
                try:
                    recent_flights = await self._recent_aircraft_flight_count(
                        manager,
                        str(aircraft["aircraft_id"]),
                        (schedules_by_aircraft or {}).get(str(aircraft["aircraft_id"]), []),
                    )
                    if recent_flights is None:
                        demand_label = "Demand unknown"
                    else:
                        demand_level = _demand_level(recent_flights)
                        flight_word = "flight" if recent_flights == 1 else "flights"
                        flight_count_label = (
                            "11+"
                            if recent_flights >= MAX_DEMAND_COUNT_BEFORE_CAPPING
                            else str(recent_flights)
                        )
                        demand_label = f"{demand_level} Demand · {flight_count_label} {flight_word} in 7 days"
                except Exception:
                    demand_label = "Demand unknown"

                channel = self.bot.get_channel(ROUTE_EXHAUSTION_CHANNEL_ID)
                if channel is None:
                    channel = await self.bot.fetch_channel(ROUTE_EXHAUSTION_CHANNEL_ID)
                await channel.send(
                    (f"<@&{ROUTE_EXHAUSTION_ROLE_ID}> " if ROUTE_EXHAUSTION_ROLE_ID else "")
                    + f"**Scheduled routes finished for {aircraft['registration']} · ({demand_label}).** "
                    "Please add more routes.",
                    allowed_mentions=discord.AllowedMentions(roles=bool(ROUTE_EXHAUSTION_ROLE_ID)),
                )
                await model.mark_route_exhaustion_alert_sent(aircraft["aircraft_id"])
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Could not post route exhaustion alert for aircraft %s", aircraft["aircraft_id"])

    async def _recent_aircraft_flight_count(
        self,
        manager,
        aircraft_id,
        schedules=None,
    ):
        cutoff = _utcnow() - timedelta(days=DEMAND_HISTORY_DAYS)
        fleet_service = getattr(manager, "fleet_service", None)
        if fleet_service is not None and hasattr(fleet_service, "get_cached_demand_count"):
            cached = fleet_service.get_cached_demand_count(str(aircraft_id))
            if cached is not None:
                return cached

        schedule_count = _recent_schedule_flight_count(schedules, cutoff)
        # Check remaining LOW budget before spending multi-page flight history calls
        if hasattr(manager, "available_low_budget") and manager.available_low_budget() < 2:
            return schedule_count

        count = 0
        unparseable_flight_found = False
        try:
            async with await manager.get_client(
                TOKEN_OWNER_ID,
                caller="StoppedMonitor.demand_check",
                priority=RequestPriority.LOW,
            ) as client:
                for page_number in range(1, MAX_DEMAND_HISTORY_PAGES + 1):
                    page = await client.list_aircraft_flights(
                        aircraft_id,
                        page=page_number,
                        page_size=FLIGHT_HISTORY_PAGE_SIZE,
                    )
                    flights = _get(page, "items")
                    if not isinstance(flights, list):
                        raise RuntimeError(f"Invalid flight history for {aircraft_id}")
                    if not flights:
                        if unparseable_flight_found:
                            raise RuntimeError(f"Unparseable flight timestamps for {aircraft_id}")
                        if fleet_service is not None:
                            fleet_service.set_cached_demand_count(str(aircraft_id), count)
                        return count

                    older_flight_found = False
                    for flight in flights:
                        created = _flight_timestamp(flight)
                        if created is None:
                            unparseable_flight_found = True
                            continue
                        if created < cutoff:
                            older_flight_found = True
                            continue
                        count += 1
                        if count >= MAX_DEMAND_COUNT_BEFORE_CAPPING:
                            if fleet_service is not None:
                                fleet_service.set_cached_demand_count(str(aircraft_id), MAX_DEMAND_COUNT_BEFORE_CAPPING)
                            return MAX_DEMAND_COUNT_BEFORE_CAPPING

                    if older_flight_found or page_number >= int(_get(page, "total_pages", 0) or 0):
                        if unparseable_flight_found and count < MAX_DEMAND_COUNT_BEFORE_CAPPING:
                            raise RuntimeError(f"Incomplete flight timestamps for {aircraft_id}")
                        if fleet_service is not None:
                            fleet_service.set_cached_demand_count(str(aircraft_id), count)
                        return count

            raise RuntimeError(f"Could not resolve 7-day count within {MAX_DEMAND_HISTORY_PAGES} pages")
        except (IFLiveError, aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            if schedule_count is not None:
                return schedule_count
            log.debug("[STOPPED-MONITOR] Demand check skipped for %s: %s", aircraft_id, exc)
            return None

    async def _log_fleet_status_changes(
        self,
        model,
        fleet_snapshot,
        fleet,
        schedules_by_aircraft,
        position_cache=None,
    ):
        if not STATUS_LOG_CHANNEL_ID:
            if not self._warned_status_logging_disabled:
                log.warning("Aircraft status logging is disabled; set AIRCRAFT_STATUS_LOG_CHANNEL_ID to enable it.")
                self._warned_status_logging_disabled = True
            return {}

        if not await model.has_aircraft_status_table():
            return {}

        previous_statuses = await model.get_aircraft_statuses()
        previous_by_reg = {}
        if hasattr(model, "get_aircraft_statuses_by_reg"):
            try:
                previous_by_reg = await model.get_aircraft_statuses_by_reg()
            except Exception:
                pass

        current_statuses = {}
        reg_to_aid = {}
        positions = position_cache if position_cache is not None else {}
        expected_aircraft_ids = {
            str(_get(aircraft, "id") or _get(aircraft, "aircraft_id") or "")
            for aircraft in fleet or []
            if _get(aircraft, "id") or _get(aircraft, "aircraft_id")
        }

        for aircraft in fleet or []:
            aircraft_id = str(_get(aircraft, "id") or _get(aircraft, "aircraft_id") or "")
            if not aircraft_id:
                continue
            ac_state = fleet_snapshot.get(aircraft_id) if fleet_snapshot else None
            position = positions.get(aircraft_id)
            if position is None:
                continue
            lat = float(_get(position, "latitude", 0.0) or 0.0)
            lon = float(_get(position, "longitude", 0.0) or 0.0)
            # Never emit bogus PARKED · LOCATION UNKNOWN for stale/uninitialized tails
            if abs(lat) < 1e-4 and abs(lon) < 1e-4 and getattr(ac_state, "position_stale", False):
                continue

            registration = str(_get(aircraft, "registration") or "Unknown aircraft")
            norm_reg = registration.replace("-", "").strip().upper()
            prev_status = previous_statuses.get(aircraft_id)
            if prev_status is None and norm_reg in previous_by_reg:
                prev_status = previous_by_reg[norm_reg]

            status_text = _aircraft_status_text(
                self.bot,
                position,
                schedules_by_aircraft.get(aircraft_id, []),
                previous_status=prev_status,
            )

            if not norm_reg or norm_reg == "UNKNOWNAIRCRAFT":
                current_statuses[aircraft_id] = (registration, status_text)
                continue

            if norm_reg not in reg_to_aid:
                reg_to_aid[norm_reg] = aircraft_id
                current_statuses[aircraft_id] = (registration, status_text)
            else:
                existing_aid = reg_to_aid[norm_reg]
                _, existing_status = current_statuses[existing_aid]
                if _status_priority(status_text) > _status_priority(existing_status):
                    del current_statuses[existing_aid]
                    reg_to_aid[norm_reg] = aircraft_id
                    current_statuses[aircraft_id] = (registration, status_text)

        if not self._status_log_initialized:
            for aircraft_id, (registration, status_text) in current_statuses.items():
                await model.set_aircraft_status(aircraft_id, registration, status_text)
            if current_statuses or not expected_aircraft_ids:
                self._status_log_initialized = True
                log.info("[STOPPED-MONITOR] Established aircraft status baseline for %d aircraft.", len(current_statuses))
            return positions

        changed = []
        for aircraft_id, (registration, status_text) in current_statuses.items():
            norm_reg = registration.replace("-", "").strip().upper()
            prev_status = previous_statuses.get(aircraft_id)
            if prev_status is None and norm_reg in previous_by_reg:
                prev_status = previous_by_reg[norm_reg]
            if prev_status is None or prev_status != status_text:
                changed.append((aircraft_id, registration, status_text))
        if not changed:
            return positions

        channel = self.bot.get_channel(STATUS_LOG_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(STATUS_LOG_CHANNEL_ID)
            except (discord.Forbidden, discord.HTTPException):
                return positions

        pilot_cache = {}
        rendered_lines = {}
        resolved_pilots = {}
        for aircraft_id, registration, status_text in changed:
            schedule = _status_schedule(status_text, schedules_by_aircraft.get(aircraft_id, []))
            crew = _crew_members(schedule) if schedule else []
            pilot = None
            candidate_uids = [_crew_user_id(member) for member in crew]
            if not candidate_uids and not status_text.startswith("PARKED"):
                last_pid = str(_get(positions.get(aircraft_id), "last_pilot_id") or "").strip()
                if last_pid:
                    candidate_uids.append(last_pid)
            for if_user_id in list(dict.fromkeys(u for u in candidate_uids if u)):
                if if_user_id not in pilot_cache:
                    try:
                        pilot_cache[if_user_id] = await self.bot.pilots_model.get_pilot_by_ifuserid(if_user_id)
                    except Exception:
                        pilot_cache[if_user_id] = None
                candidate = pilot_cache[if_user_id]
                if candidate:
                    pilot = candidate
                    if candidate.get("discordid"):
                        break
            rendered_lines[aircraft_id] = _status_log_line(registration, status_text, schedule, pilot)
            resolved_pilots[aircraft_id] = (schedule, pilot)

        seen_reg_norm = set()
        unique_changed = []
        for entry in changed:
            norm = entry[1].replace("-", "").strip().upper()
            if norm not in seen_reg_norm:
                seen_reg_norm.add(norm)
                unique_changed.append(entry)

        chunks = []
        current_entries = []
        current_length = 0
        for entry in unique_changed:
            line = rendered_lines[entry[0]]
            if current_entries and current_length + len(line) + 1 > 1800:
                chunks.append(current_entries)
                current_entries = []
                current_length = 0
            current_entries.append(entry)
            current_length += len(line) + 1
        if current_entries:
            chunks.append(current_entries)

        for chunk in chunks:
            content = "\n".join(rendered_lines[eid] for eid, _, _ in chunk)
            try:
                await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                break
            for aircraft_id, registration, status_text in chunk:
                await model.set_aircraft_status(aircraft_id, registration, status_text)
                prev_status = previous_statuses.get(aircraft_id) or ""
                if status_text.startswith("ENROUTE") and not prev_status.startswith("ENROUTE"):
                    sch, plt = resolved_pilots.get(aircraft_id, (None, None))
                    if sch and plt:
                        try:
                            await self._start_live_flight_tracker(
                                model, aircraft_id, registration, sch, positions.get(aircraft_id), plt
                            )
                        except Exception:
                            log.exception("Could not start live flight tracker for %s", registration)
            await asyncio.sleep(0.5)
        return positions

    async def _register_active_views(self, model):
        rows = await model.list_claimable_incidents()
        for row in rows or []:
            schedule_id = str(row["schedule_id"])
            if schedule_id not in self._registered_views:
                self.bot.add_view(StoppedFlightClaimView(self, schedule_id))
                self._registered_views.add(schedule_id)

    async def _process_schedule(self, manager, model, schedule, position, registration):
        schedule_id = str(_get(schedule, "id"))
        aircraft_id = str(_get(schedule, "aircraft_id"))
        crew = _crew_members(schedule)
        crew_ids = list(dict.fromkeys(filter(None, map(_crew_user_id, crew))))
        row = await model.get_incident(schedule_id)
        if row is None:
            await model.create_incident(
                schedule_id=schedule_id,
                aircraft_id=aircraft_id,
                registration=registration,
                callsign=str(_get(schedule, "callsign") or "Unknown flight"),
                origin_icao=str(_get(schedule, "origin_icao") or ""),
                destination_icao=str(_get(schedule, "destination_icao") or ""),
                original_crew_json=json.dumps(crew_ids),
            )
            row = await model.get_incident(schedule_id)
        if row is None:
            return
        stopped_airborne = int(_get(position, "state", -1)) == STOPPED_POSITION_STATE
        if row["lifecycle"] == "claimed":
            return
        if row["lifecycle"] in {"completed", "resumed"}:
            if not stopped_airborne:
                return
            await model.update_incident(
                schedule_id,
                {
                    "lifecycle": "monitoring",
                    "stopped_since": _utcnow(),
                    "original_crew_json": (json.dumps(crew_ids) if crew_ids else row.get("original_crew_json") or "[]"),
                    "one_hour_sent": 0,
                    "two_hour_sent": 0,
                    "three_hour_sent": 0,
                    "four_hour_sent": 0,
                },
                expected_lifecycle=row["lifecycle"],
            )
            row = await model.get_incident(schedule_id)
            if row is None or row["lifecycle"] != "monitoring":
                return
            await self._announce_new_stopped_aircraft(row)

        original_ids = json.loads(row["original_crew_json"] or "[]")
        executive_ids = set(await self._executive_crew_ids(original_ids)) if row["lifecycle"] in {"available", "claiming"} else set()
        if row["lifecycle"] == "available" and set(crew_ids) - executive_ids:
            claimant_discord_id = ""
            claimant_if_id = next(uid for uid in crew_ids if uid not in executive_ids)
            pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(claimant_if_id)
            if pilot:
                claimant_discord_id = str(pilot.get("discordid") or "")
            await model.update_incident(
                schedule_id,
                {"lifecycle": "claimed", "claim_user_id": claimant_discord_id or None},
                expected_lifecycle="available",
            )
            await self._expire_claim_messages(
                model,
                schedule_id,
                (
                    f"This flight was claimed by <@{claimant_discord_id}> ({pilot.get('callsign')})."
                    if claimant_discord_id and pilot and pilot.get("callsign")
                    else "This flight has already been claimed by another pilot."
                ),
            )
            return
        if row["lifecycle"] == "claiming":
            if set(crew_ids) - executive_ids:
                await model.update_incident(schedule_id, {"lifecycle": "claimed"}, expected_lifecycle="claiming")
                await self._expire_claim_messages(
                    model, schedule_id, "This flight has already been claimed by another Fleet pilot."
                )
            return

        if not row["stopped_since"]:
            await model.update_incident(
                schedule_id,
                {
                    "registration": registration,
                    "callsign": str(_get(schedule, "callsign") or "Unknown flight"),
                    "origin_icao": str(_get(schedule, "origin_icao") or ""),
                    "destination_icao": str(_get(schedule, "destination_icao") or ""),
                    "original_crew_json": (json.dumps(crew_ids) if crew_ids else row.get("original_crew_json") or "[]"),
                },
                expected_lifecycle=row["lifecycle"],
            )

        if stopped_airborne and not row["stopped_since"]:
            values = {
                "stopped_since": _utcnow(),
                "original_crew_json": (json.dumps(crew_ids) if crew_ids else row.get("original_crew_json") or "[]"),
            }
            if row["lifecycle"] == "monitoring":
                values.update({"one_hour_sent": 0, "two_hour_sent": 0, "three_hour_sent": 0, "four_hour_sent": 0})
            await model.update_incident(schedule_id, values, expected_lifecycle=row["lifecycle"])
            row = await model.get_incident(schedule_id)
            if row is not None:
                await self._announce_new_stopped_aircraft(row)
        elif row["stopped_since"] and not stopped_airborne:
            if row["lifecycle"] == "available":
                await model.update_incident(schedule_id, {"lifecycle": "resumed"}, expected_lifecycle="available")
                await self._expire_claim_messages(
                    model,
                    schedule_id,
                    "Aircraft resumed; this claim is no longer available.",
                    reply_text="This claim is no longer available because the aircraft resumed. The original pilot should be noted for any 50/50 PIREP tracking.",
                )
                return
            await model.update_incident(
                schedule_id,
                {"stopped_since": None, "lifecycle": "monitoring", "one_hour_sent": 0, "two_hour_sent": 0, "three_hour_sent": 0, "four_hour_sent": 0},
                expected_lifecycle="monitoring",
            )
            return

        row = await model.get_incident(schedule_id)
        if row is None:
            return
        if not row["eta_warning_sent"] and not stopped_airborne:
            eta = _eta_minutes(self.bot, position, _get(schedule, "destination_icao"))
            if eta is not None and 0 <= eta <= 40:
                attempt_started = await model.try_start_eta_warning_attempt(
                    schedule_id, _utcnow(), retry_after_minutes=ETA_WARNING_RETRY_MINUTES, max_attempts=MAX_ETA_WARNING_ATTEMPTS
                )
                if attempt_started:
                    orig_list = json.loads(row.get("original_crew_json") or "[]")
                    target_ids = list(dict.fromkeys([*(crew_ids or []), *(orig_list if isinstance(orig_list, list) else [])]))
                    sent = await self._send_eta_warning(row, target_ids, eta)
                    if sent:
                        await model.update_incident(schedule_id, {"eta_warning_sent": 1})

        stopped_since = _parse_utc(row.get("stopped_since"))
        if stopped_since is None:
            return
        elapsed = _utcnow() - stopped_since
        original_ids = json.loads(row["original_crew_json"] or "[]")
        if elapsed >= timedelta(hours=6) and not row["one_hour_sent"]:
            executive_ids = None
            if row["lifecycle"] == "monitoring":
                executive_ids = set(await self._executive_crew_ids(original_ids))
                row = await self._unassign_and_alert(manager, model, schedule, row, executive_ids=executive_ids)
                if not row:
                    return
            if row["lifecycle"] == "available" and not row["one_hour_sent"]:
                if executive_ids is None:
                    executive_ids = set(await self._executive_crew_ids(original_ids))
                if set(original_ids).intersection(executive_ids):
                    await model.update_incident(schedule_id, {"one_hour_sent": 1}, expected_lifecycle="available")
                    row = await model.get_incident(schedule_id)
                    if row is None:
                        return
                elif await self._send_public_recovery_offer(model, row):
                    await model.update_incident(schedule_id, {"one_hour_sent": 1}, expected_lifecycle="available")
                    row = await model.get_incident(schedule_id)
                    if row is None:
                        return
        if elapsed >= timedelta(hours=7) and not row["two_hour_sent"] and bool(row.get("one_hour_sent")):
            try:
                wave_sent = await self._send_pilot_wave(model, row, wave=2)
            except Exception as exc:
                wave_sent = False
                await self._send_dm_recipient_report(
                    row, "7-hour follow-up", [], notes=[f"The recovery DM wave failed ({type(exc).__name__}); see bot logs."]
                )
            if wave_sent:
                await model.update_incident(schedule_id, {"two_hour_sent": 1}, expected_lifecycle="available")
        if elapsed >= timedelta(hours=8) and not row["three_hour_sent"] and bool(row.get("two_hour_sent")):
            try:
                wave_sent = await self._send_pilot_wave(model, row, wave=3)
            except Exception as exc:
                wave_sent = False
                await self._send_dm_recipient_report(
                    row, "8-hour follow-up", [], notes=[f"The recovery DM wave failed ({type(exc).__name__}); see bot logs."]
                )
            if wave_sent:
                await model.update_incident(schedule_id, {"three_hour_sent": 1}, expected_lifecycle="available")
        if elapsed >= timedelta(hours=9) and not row["four_hour_sent"] and bool(row.get("three_hour_sent")):
            await self._send_staff_alert(row, elapsed)
            await model.update_incident(schedule_id, {"four_hour_sent": 1}, expected_lifecycle="available")

    async def _send_eta_warning(self, row, if_user_ids, eta):
        sent_any = False
        delivered_recipients = []
        failed_recipients = []
        target_ids = list(if_user_ids or [])
        if not target_ids:
            try:
                target_ids = json.loads(row.get("original_crew_json") or "[]")
            except Exception:
                target_ids = []
        for if_user_id in target_ids:
            try:
                pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(if_user_id)
            except Exception:
                failed_recipients.append(f"Could not look up the pilot linked to IF user `{if_user_id}`.")
                continue
            discord_id = str((pilot or {}).get("discordid") or "")
            if not discord_id.isdigit():
                failed_recipients.append(
                    f"No valid Discord account is linked to {(pilot or {}).get('callsign') or 'the pilot'} (IF user `{if_user_id}`)."
                )
                continue
            try:
                user = self.bot.get_user(int(discord_id)) or await self.bot.fetch_user(int(discord_id))
                # DM message intentionally commented out to avoid spamming users
            except discord.Forbidden:
                failed_recipients.append(f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'}): Discord rejected the DM.")
            except Exception:
                failed_recipients.append(f"Could not process arrival warning for <@{discord_id}>.")
        if delivered_recipients or failed_recipients:
            await self._send_dm_recipient_report(
                row, "40-minute arrival warning", delivered_recipients, failed_recipients=failed_recipients
            )
        return sent_any

    async def _unassign_and_alert(self, manager, model, schedule, row, executive_ids=None):
        schedule_id = str(row["schedule_id"])
        original_ids = json.loads(row["original_crew_json"] or "[]")
        current_ids = {_crew_user_id(member) for member in _crew_members(schedule)}
        try:
            if executive_ids is None:
                executive_ids = await self._executive_crew_ids(original_ids)
            removable_ids = [uid for uid in original_ids if uid not in executive_ids]
            if removable_ids:
                async with await manager.get_client(
                    TOKEN_OWNER_ID,
                    caller="StoppedMonitor.unassign",
                    priority=RequestPriority.LOW,
                ) as client:
                    last_updated = None
                    for if_user_id in removable_ids:
                        if if_user_id in current_ids:
                            last_updated = await client.remove_crew(schedule_id, if_user_id)
                    if last_updated is None:
                        refreshed_schedules = await client.list_aircraft_schedules(str(row["aircraft_id"]))
                        last_updated = next((s for s in refreshed_schedules or [] if str(_get(s, "id")) == schedule_id), None)
                    remaining = {_crew_user_id(m) for m in _crew_members(last_updated)} if last_updated else set()
                    if not last_updated or remaining.intersection(removable_ids):
                        raise RuntimeError("Infinite Flight did not confirm removal of the non-Executive crew")
        except Exception:
            log.exception("Could not unassign crew from stopped flight %s", schedule_id)
            await self._send_dm_recipient_report(
                row,
                "6-hour recovery attempt failed",
                [],
                notes=["The bot could not verify removal of the original crew, so it did not offer the flight to recovery pilots."],
            )
            return None

        await model.update_incident(schedule_id, {"lifecycle": "available"}, expected_lifecycle="monitoring")
        row = await model.get_incident(schedule_id)
        delivered_recipients = []
        failed_recipients = []
        for if_user_id in removable_ids:
            try:
                recipient = await self._notify_unassigned_pilot(model, row, if_user_id, failed_recipients)
            except Exception:
                failed_recipients.append(f"Unexpected error prevented removal notice for IF user `{if_user_id}`.")
                recipient = None
            if recipient:
                delivered_recipients.append(recipient)
        if delivered_recipients or failed_recipients or removable_ids:
            await self._send_dm_recipient_report(
                row,
                "6-hour crew removal notice",
                delivered_recipients,
                failed_recipients=failed_recipients,
                notes=[f"{len(removable_ids)} non-Executive crew member(s) were eligible for removal notices."],
            )
        executive_recipients = []
        executive_failures = []
        for if_user_id in sorted(set(executive_ids).intersection(current_ids)):
            try:
                recipient = await self._notify_executive_pilot(model, row, if_user_id, executive_failures)
            except Exception:
                recipient = None
            if recipient:
                executive_recipients.append(recipient)
        await self._send_dm_recipient_report(
            row,
            "6-hour Executive warning",
            executive_recipients,
            failed_recipients=executive_failures,
            notes=["Executive crew members remain assigned and were not removed."],
        )
        return row

    async def _original_pilot_callsign(self, row):
        if not isinstance(row, dict):
            return None
        try:
            crew_ids = json.loads(str(row.get("original_crew_json") or "[]"))
        except (TypeError, ValueError):
            return None
        if not isinstance(crew_ids, list):
            return None
        for if_user_id in crew_ids:
            if not if_user_id:
                continue
            try:
                pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(str(if_user_id))
            except Exception:
                continue
            callsign = str((pilot or {}).get("callsign") or "").strip().upper()
            if callsign:
                return callsign
        return None

    async def _send_public_recovery_offer(self, model, row):
        if row.get("alert_message_id"):
            return True
        if not RECOVERY_ALERT_CHANNEL_ID:
            return False
        original_pilot_callsign = await self._original_pilot_callsign(row)
        aircraft_id = str(row.get("aircraft_id") or "").strip()
        aircraft_name = ""
        aircraft_map = getattr(self.bot, "aircraft_name_map", None) or {}
        if aircraft_map:
            aircraft_name = str(aircraft_map.get(aircraft_id) or "").strip()
            if not aircraft_name:
                fleet_service = getattr(getattr(self.bot, "if_live_manager", None), "fleet_service", None)
                snap = getattr(fleet_service, "_cached_snapshot", None) if fleet_service else None
                ac_state = snap.get(aircraft_id) if snap else None
                if ac_state and ac_state.content_aircraft_id:
                    aircraft_name = str(aircraft_map.get(ac_state.content_aircraft_id) or "").strip()

        aircraft_line = f"**Aircraft:** {row['registration']}" + (f" — {aircraft_name}" if aircraft_name else "") + "\n"
        try:
            channel = self.bot.get_channel(RECOVERY_ALERT_CHANNEL_ID) or await self.bot.fetch_channel(RECOVERY_ALERT_CHANNEL_ID)
            original_line = f"Original pilot: **{original_pilot_callsign}**\n" if original_pilot_callsign else ""
            embed = discord.Embed(
                title="Stopped flight available to claim",
                description=(
                    f"{aircraft_line}**Flight:** {row['callsign']}\n{original_line}**Route:** {row['origin_icao']} → {row['destination_icao']}\n\n"
                    "Stopped in the air for at least 6 hours. Any Fleet pilot may claim it with the button below. Recovery assignments bypass the normal three-aircraft limit."
                ).strip(),
                color=discord.Color(QATAR_MAROON),
            )
            message = await channel.send(
                embed=embed,
                view=self._claim_view(str(row["schedule_id"])),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await model.update_incident(
                row["schedule_id"],
                {"alert_channel_id": str(channel.id), "alert_message_id": str(message.id)},
                expected_lifecycle="available",
            )
            return True
        except (discord.Forbidden, discord.HTTPException):
            log.exception("Could not post public stopped-flight offer for schedule %s.", row["schedule_id"])
            return False

    async def _announce_new_stopped_aircraft(self, row):
        message = (
            f"**New stopped aircraft detected**\n"
            f"**{row['registration']} · {row['callsign']}** ({row['origin_icao']} → {row['destination_icao']})\n"
            "IF Live reports it stopped airborne. The recovery timer starts now; the public offer is due after 6 hours and pilot DMs after 7 hours."
        )
        await post_dm_report(self.bot, message, log, f"new stopped-aircraft detection for schedule {row['schedule_id']}")

    async def _executive_crew_ids(self, if_user_ids, required=True):
        if not if_user_ids:
            return set()
        guild = self.bot.get_guild(GUILD_ID)
        role = guild.get_role(EXECUTIVE_ROLE_ID) if guild else None
        if guild is None or role is None:
            if not required:
                return set()
            raise RuntimeError("The configured guild or Executive role is unavailable")
        executive_ids = set()
        for if_user_id in if_user_ids:
            pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(str(if_user_id))
            discord_id = str((pilot or {}).get("discordid") or "")
            if not discord_id:
                continue
            member = guild.get_member(int(discord_id))
            if member is None:
                try:
                    member = await guild.fetch_member(int(discord_id))
                except discord.NotFound:
                    continue
            if member and role in member.roles:
                executive_ids.add(str(if_user_id))
        return executive_ids

    async def _notify_executive_pilot(self, model, row, if_user_id, failed_recipients=None):
        failed_recipients = failed_recipients if failed_recipients is not None else []
        try:
            pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(if_user_id)
        except Exception:
            failed_recipients.append(f"Could not look up Executive linked to IF user `{if_user_id}`.")
            return None
        discord_id = str((pilot or {}).get("discordid") or "")
        if not discord_id.isdigit():
            failed_recipients.append(f"No valid Discord account linked to Executive (IF user `{if_user_id}`).")
            return None
        try:
            _ = self.bot.get_user(int(discord_id)) or await self.bot.fetch_user(int(discord_id))
            # DM message intentionally commented out to avoid spamming users
            return None
        except Exception:
            failed_recipients.append(f"<@{discord_id}> could not be DM'd.")
            return None

    async def _notify_unassigned_pilot(self, model, row, if_user_id, failed_recipients=None):
        failed_recipients = failed_recipients if failed_recipients is not None else []
        try:
            pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(if_user_id)
        except Exception:
            failed_recipients.append(f"Could not look up pilot for IF user `{if_user_id}`.")
            return None
        discord_id = str((pilot or {}).get("discordid") or "")
        if not discord_id.isdigit():
            failed_recipients.append(f"No valid Discord account linked to IF user `{if_user_id}`.")
            return None
        try:
            _ = self.bot.get_user(int(discord_id)) or await self.bot.fetch_user(int(discord_id))
            # DM message intentionally commented out to avoid spamming users
            return None
        except Exception:
            failed_recipients.append(f"<@{discord_id}> could not be DM'd.")
            return None

    async def _record_dm_event_safely(self, model, **event):
        try:
            await model.record_dm_event(**event)
        except Exception:
            log.exception("Could not persist stopped-flight DM delivery record for schedule %s", event.get("schedule_id"))

    async def _recent_live_flight_activity(self, if_user_id):
        now = _utcnow()
        cached = self._activity_cache.get(if_user_id)
        if cached and now - cached[0] < timedelta(seconds=ACTIVITY_CACHE_SECONDS):
            val = cached[1]
            if isinstance(val, (tuple, list)):
                return int(val[0]), int(val[1])
            return int(val), int(val)

        api = getattr(self.bot, "if_api_manager", None)
        if api is None:
            raise RuntimeError("Infinite Flight public API manager is unavailable")
        cutoff_30d = now - timedelta(days=FLIGHT_HISTORY_DAYS)
        cutoff_7d = now - timedelta(days=7)
        count_7d = 0
        count_30d = 0
        for page_index in range(MAX_FLIGHT_HISTORY_PAGES):
            response = await api.get_user_flights_page(if_user_id, page_index=page_index, page_size=FLIGHT_HISTORY_PAGE_SIZE)
            if not isinstance(response, dict) or response.get("errorCode") != 0:
                raise RuntimeError(f"Error loading v2 history for {if_user_id}")
            result = response.get("result")
            flights = (result or {}).get("data") or []
            stop = False
            for flight in flights:
                created = _parse_utc(_get(flight, "created"))
                if created is None:
                    continue
                if created < cutoff_30d:
                    stop = True
                    continue
                if float(_get(flight, "totalTime", 0) or 0) > 0:
                    count_30d += 1
                    if created >= cutoff_7d:
                        count_7d += 1
            if stop or not (result or {}).get("hasNextPage") or not flights:
                break
        res = (count_7d, count_30d)
        self._activity_cache[if_user_id] = (now, res)
        return res

    async def _recent_live_flight_count(self, if_user_id):
        activity = await self._recent_live_flight_activity(if_user_id)
        return activity[1]

    async def _send_pilot_wave(self, model, row, wave):
        guild = self.bot.get_guild(GUILD_ID)
        fleet_role = guild.get_role(FLEET_ROLE_ID) if guild else None
        if guild is None or fleet_role is None:
            raise RuntimeError("Configured guild or fleet role is unavailable")
        original_ids = json.loads(row.get("original_crew_json") or "[]")
        executive_crew_ids = await self._executive_crew_ids(original_ids, required=False)
        contacted_rows = await model.get_dm_events(row["schedule_id"], delivered_only=True, recovery_only=True)
        contacted = {str(item["if_user_id"]) for item in contacted_rows or []}
        recent_dm_counts = {}
        try:
            if hasattr(model, "get_recent_recovery_dm_counts"):
                recent_dm_counts = await model.get_recent_recovery_dm_counts(hours=24)
        except Exception:
            pass

        pilots = await model.get_active_pilots()
        by_discord = {
            str(pilot["discordid"]): pilot
            for pilot in pilots or []
            if pilot.get("discordid") and pilot.get("ifuserid")
        }
        candidates = []
        activity_check_failures = 0
        role_member_count = 0
        linked_pilot_count = 0
        recent_activity_count = 0
        offline_filtered_count = 0
        exclusion_counts = {
            "missing_link": 0,
            "already_contacted": 0,
            "no_recent_flights": 0,
            "activity_check_failed": 0,
            "assigned_executive": 0,
        }
        exclusion_examples = {reason: [] for reason in exclusion_counts}

        def record_exclusion(reason, member, pilot=None):
            exclusion_counts[reason] += 1
            if len(exclusion_examples[reason]) >= 5:
                return
            callsign = (pilot or {}).get("callsign")
            identity = f"{member.display_name}"
            if callsign and str(callsign).casefold() not in identity.casefold():
                identity += f" ({callsign})"
            exclusion_examples[reason].append(identity)

        for member in fleet_role.members:
            if member.bot:
                continue
            role_member_count += 1
            if member.status not in (discord.Status.online, discord.Status.idle, discord.Status.dnd):
                offline_filtered_count += 1
                continue
            pilot = by_discord.get(str(member.id))
            if not pilot:
                record_exclusion("missing_link", member)
                continue
            nickname = str(member.nick or "")
            callsign_match = re.search(r"QRV\d{3,}", nickname, re.IGNORECASE)
            if callsign_match:
                current_callsign = str(pilot.get("callsign") or "").upper()
                new_callsign = callsign_match.group(0).upper()
                if current_callsign != new_callsign:
                    sync_result = await self.bot.pilots_model.sync_callsign_by_discord_id(str(member.id), new_callsign)
                    if sync_result == "updated":
                        pilot["callsign"] = new_callsign
            linked_pilot_count += 1
            if_user_id = str(pilot["ifuserid"])
            if if_user_id in executive_crew_ids:
                record_exclusion("assigned_executive", member, pilot)
                continue
            if if_user_id in contacted:
                record_exclusion("already_contacted", member, pilot)
                continue

            had_cached_score = if_user_id in self._activity_cache
            try:
                flights_7d, flights_30d = await self._recent_live_flight_activity(if_user_id)
            except Exception:
                activity_check_failures += 1
                record_exclusion("activity_check_failed", member, pilot)
                continue
            if flights_30d:
                candidates.append({
                    "member": member,
                    "pilot": pilot,
                    "if_user_id": if_user_id,
                    "flight_count": flights_30d,
                    "flights_7d": flights_7d,
                    "flights_30d": flights_30d,
                    "is_hook": (flights_7d == 0 and flights_30d > 0),
                    "recent_dm_count": recent_dm_counts.get(if_user_id, 0),
                })
                recent_activity_count += 1
            else:
                record_exclusion("no_recent_flights", member, pilot)
            if not had_cached_score:
                await asyncio.sleep(1.05)

        active_candidates = [c for c in candidates if not c["is_hook"]]
        hook_candidates = [c for c in candidates if c["is_hook"]]
        hook_target = 1 if hook_candidates else 0
        active_target = min(len(active_candidates), RECOVERY_CANDIDATE_LIMIT - hook_target)
        if active_target + hook_target < RECOVERY_CANDIDATE_LIMIT:
            hook_target = min(len(hook_candidates), RECOVERY_CANDIDATE_LIMIT - active_target)

        def _weighted_pick(pool, k):
            if not pool or k <= 0:
                return []
            if len(pool) <= k:
                res = list(pool)
                random.shuffle(res)
                return res
            scored = []
            for item in pool:
                base_act = math.sqrt(max(1, item["flights_7d"] if not item["is_hook"] else item["flights_30d"]))
                dm_penalty = 1.0 + 3.0 * item["recent_dm_count"]
                effective_weight = max(base_act / dm_penalty, 0.0001)
                scored.append((max(random.random(), 1e-9) ** (1.0 / effective_weight), item))
            scored.sort(key=lambda x: x[0], reverse=True)
            return [item for _, item in scored[:k]]

        selected_active = _weighted_pick(active_candidates, active_target)
        selected_hook = _weighted_pick(hook_candidates, hook_target)
        selected = selected_active + selected_hook
        random.shuffle(selected)

        for if_user_id in sorted(executive_crew_ids):
            if str(if_user_id) in contacted:
                continue
            try:
                pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(str(if_user_id))
                discord_id = str((pilot or {}).get("discordid") or "")
                if not discord_id.isdigit():
                    continue
                user = self.bot.get_user(int(discord_id)) or await self.bot.fetch_user(int(discord_id))
                message = await user.send(
                    f"**Executive stopped-flight notice · {row['registration']}**\n"
                    f"Flight: **{row['callsign']}** ({row['origin_icao']} → {row['destination_icao']})\n"
                    "You remain assigned because you hold the Executive role. This is a status notice for the stopped-flight recovery process."
                )
                await self._record_dm_event_safely(
                    model,
                    schedule_id=row["schedule_id"],
                    if_user_id=str(if_user_id),
                    discord_user_id=discord_id,
                    wave=wave,
                    channel_id=str(message.channel.id),
                    message_id=str(message.id),
                )
            except Exception:
                pass

        delivered_recipients = []
        failed_recipients = []
        for candidate in selected:
            try:
                incident_state = await model.get_incident_state(row["schedule_id"])
            except Exception:
                failed_recipients.append("Stopped sending because recovery claim state could not be verified.")
                break
            if not incident_state or incident_state["lifecycle"] != "available":
                break
            member = candidate["member"]
            # Recovery pilot DMs intentionally commented out to prevent DM spam
            try:
                incident_state = await model.get_incident_state(row["schedule_id"])
                if incident_state and incident_state["lifecycle"] != "available":
                    break
            except Exception:
                failed_recipients.append(f"Could not verify state for <@{member.id}>.")
            await asyncio.sleep(0.25)

        wave_labels = {1: "6-hour recovery alert", 2: "7-hour follow-up", 3: "8-hour follow-up"}
        diagnostic_notes = [
            f"Candidate check: {role_member_count} non-bot Fleet-role members, {offline_filtered_count} offline, {linked_pilot_count} linked, {recent_activity_count} active in 30d, {len(selected)} selected."
        ]
        return await self._send_dm_recipient_report(
            row, wave_labels.get(wave, f"Wave {wave}"), delivered_recipients, failed_recipients=failed_recipients, notes=diagnostic_notes
        )

    async def _send_dm_recipient_report(self, row, event_label, recipients, failed_recipients=None, notes=None):
        recipient_list = "\n".join(f"• {recipient}" for recipient in recipients) or "No eligible pilots received a DM."
        sections = [recipient_list]
        if failed_recipients:
            sections.append("**Not delivered:**\n" + "\n".join(f"• {item}" for item in failed_recipients))
        if notes:
            sections.append("**Selection / delivery notes:**\n" + "\n".join(f"• {item}" for item in notes))
        return await post_dm_report(
            self.bot,
            f"**Stopped-flight DM report · {event_label}**\n**{row['registration']} · {row['callsign']}** ({row['origin_icao']} → {row['destination_icao']})\n" + "\n".join(sections),
            log,
            f"stopped-flight schedule {row['schedule_id']}",
        )

    async def _send_staff_alert(self, row, elapsed):
        channel = self.bot.get_channel(STAFF_CHANNEL_ID) or await self.bot.fetch_channel(STAFF_CHANNEL_ID)
        hours = max(4, int(elapsed.total_seconds() // 3600))
        await channel.send(
            f"**Stopped flight unresolved for {hours} hours**\n"
            f"Aircraft: **{row['registration']}** · Flight: **{row['callsign']}**\n"
            f"Route: **{row['origin_icao']} → {row['destination_icao']}**\n"
            "Non-Executive crew were removed after 6 hours; no recovery pilot has claimed the flight."
        )

    def _claim_view(self, schedule_id):
        schedule_id = str(schedule_id)
        if schedule_id not in self._registered_views:
            view = StoppedFlightClaimView(self, schedule_id)
            self.bot.add_view(view)
            self._registered_views.add(schedule_id)
            return view
        return StoppedFlightClaimView(self, schedule_id)

    async def _expire_claim_messages(self, model, schedule_id, content, reply_text=None):
        incident = await model.get_incident(schedule_id)
        if incident and incident.get("alert_channel_id") and incident.get("alert_message_id"):
            await self._edit_claim_message(incident["alert_channel_id"], incident["alert_message_id"], content, reply_text=reply_text)
        events = await model.get_dm_events(schedule_id, with_message_ids=True)
        for event in events or []:
            await self._edit_claim_message(event["channel_id"], event["message_id"], content, reply_text=reply_text)

    def _strike_out_claim_message(self, content):
        text = str(content or "").strip()
        if not text:
            return text
        if text.startswith("~~") and text.endswith("~~"):
            return text
        return f"~~{text}~~"

    async def _reply_to_claim_message(self, channel_id, message_id, content):
        try:
            channel = self.bot.get_channel(int(channel_id)) or await self.bot.fetch_channel(int(channel_id))
            message = await channel.fetch_message(int(message_id))
            await message.reply(str(content).strip(), allowed_mentions=discord.AllowedMentions.none(), mention_author=False)
        except Exception:
            pass

    async def _edit_claim_message(self, channel_id, message_id, content, reply_text=None):
        try:
            channel = self.bot.get_channel(int(channel_id)) or await self.bot.fetch_channel(int(channel_id))
            message = await channel.fetch_message(int(message_id))
            await message.edit(content=self._strike_out_claim_message(content), embed=None, view=None)
            if reply_text and str(reply_text).strip():
                await channel.send(str(reply_text).strip(), reference=message.to_reference(), allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            pass

    async def _close_inactive_incidents(self, model, positions, fleet_snapshot=None):
        rows = await model.list_incidents(("monitoring", "available"))
        for row in rows or []:
            schedule_id = str(row["schedule_id"])
            aircraft_id = str(row["aircraft_id"])
            position = positions.get(aircraft_id)
            if not position:
                continue
            ac_state = fleet_snapshot.get(aircraft_id) if fleet_snapshot else None
            # Never close a stopped incident from stale/unverified coords
            if ac_state is not None and getattr(ac_state, "position_stale", False):
                continue
            try:
                state = int(_get(position, "state", -1))
            except (TypeError, ValueError):
                continue
            if state == STOPPED_POSITION_STATE or (ac_state is not None and getattr(ac_state, "is_stopped", False)):
                continue
            await model.update_incident(schedule_id, {"lifecycle": "completed"}, expected_lifecycle=row["lifecycle"])
            if row["lifecycle"] == "available":
                await self._expire_claim_messages(
                    model,
                    schedule_id,
                    "This flight is no longer available to claim.",
                    reply_text="This claim expired because the aircraft is no longer available to claim.",
                )

    async def _claim_member(self, interaction):
        guild = interaction.guild or self.bot.get_guild(GUILD_ID)
        if guild is None:
            return None
        member = interaction.user
        if interaction.guild is None:
            member = guild.get_member(interaction.user.id)
            if member is None:
                try:
                    member = await guild.fetch_member(interaction.user.id)
                except discord.HTTPException:
                    return None
        fleet_role = guild.get_role(FLEET_ROLE_ID)
        return member if fleet_role and fleet_role in member.roles else None

    async def claim_stopped_flight(self, interaction, schedule_id):
        _debug_log("claim_stopped_flight: user=%s schedule=%s", interaction.user.id, schedule_id)
        member = await self._claim_member(interaction)
        if member is None:
            await interaction.response.send_message("Only a member of the fleet role can claim this recovery flight.", ephemeral=interaction.guild is not None)
            return
        model = getattr(self.bot, "stopped_flight_model", None)
        if model is None:
            await interaction.response.send_message("The booking service is unavailable. Please try again later.", ephemeral=interaction.guild is not None)
            return
        if not await model.try_claim(schedule_id, str(member.id)):
            await interaction.response.send_message("This recovery flight has already been claimed or is no longer available.", ephemeral=interaction.guild is not None)
            return

        incident = await model.get_incident(schedule_id)
        pilot = await self.bot.pilots_model.get_pilot_by_discord_id(str(member.id))
        if not pilot or not pilot.get("ifuserid"):
            await model.release_claim(schedule_id)
            await interaction.response.send_message("Your Discord account is not linked to an active Infinite Flight pilot.", ephemeral=interaction.guild is not None)
            return

        try:
            manager = self.bot.if_live_manager
            with if_live_context("StoppedMonitor.claim_recovery", RequestPriority.HIGH):
                ac_state = None
                if hasattr(manager, "get_live_fleet"):
                    fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
                    ac_state = fleet_snapshot.get(incident["aircraft_id"]) if fleet_snapshot else None
                    if ac_state is not None and not ac_state.is_stopped:
                        raise RuntimeError("The stopped flight is no longer claimable")

                async with await manager.get_client(TOKEN_OWNER_ID, caller="StoppedMonitor.claim_recovery", priority=RequestPriority.HIGH) as client:
                    if ac_state is None:
                        position = await client.get_aircraft_position(incident["aircraft_id"])
                        state_val = int(_get(position, "state", -1))
                        is_ground = bool(_get(position, "is_on_ground", False))
                        if is_ground or state_val not in (STOPPED_POSITION_STATE, int(AircraftPersistenceState.IN_FLIGHT)):
                            raise RuntimeError("The stopped flight is no longer claimable")

                    schedules = (getattr(ac_state, "schedules", None) or []) if ac_state else await client.list_aircraft_schedules(incident["aircraft_id"])
                    current = next((s for s in schedules or [] if str(_get(s, "id")) == str(schedule_id)), None)
                    current_crew = _crew_members(current) if current else []
                    used_roles = {_crew_role(crew) for crew in current_crew}
                    assignment_role = next(
                        (int(r) for r in (PersistentFlightCrewMemberRole.CAPTAIN, PersistentFlightCrewMemberRole.FIRST_OFFICER) if int(r) not in used_roles),
                        None,
                    )
                    if not current or assignment_role is None:
                        raise RuntimeError("The stopped flight is no longer claimable")
                    result = await client.assign_crew(str(schedule_id), str(pilot["ifuserid"]), assignment_role)
                    if not any(_crew_user_id(c) == str(pilot["ifuserid"]) for c in _crew_members(result)):
                        raise RuntimeError("Infinite Flight did not confirm the assignment")
        except Exception as exc:
            log.exception("Could not assign stopped-flight recovery schedule %s", schedule_id)
            await model.release_claim(schedule_id)
            message = (
                "The flight could not be claimed because it is no longer available. Please refresh or contact a Live Admin."
                if isinstance(exc, RuntimeError)
                else "The assignment service failed. Please try again or contact a Live Admin."
            )
            await interaction.response.send_message(message, ephemeral=interaction.guild is not None)
            return

        await model.confirm_claim(schedule_id, str(member.id))
        original_pilot_callsign = await self._original_pilot_callsign(incident)
        claim_text = (
            f"This recovery flight was claimed by <@{member.id}> ({pilot.get('callsign') or 'Pilot'}). "
            f"Original assigned pilot: **{original_pilot_callsign or 'Unknown'}**."
        )
        reply_text = (
            f"This recovery flight is now claimed by <@{member.id}> ({pilot.get('callsign') or 'Pilot'}). "
            f"Original assigned pilot: **{original_pilot_callsign or 'Unknown'}**. "
            "The new pilot is assigned as the First Officer when available."
        )
        await self._expire_claim_messages(model, schedule_id, claim_text, reply_text=reply_text)
        await interaction.response.send_message(
            f"**Flight booked.** You are assigned to {incident['registration']} · {incident['callsign']}. "
            "This recovery assignment bypasses the normal aircraft booking limit.",
            ephemeral=interaction.guild is not None,
        )

    async def _start_live_flight_tracker(self, model, aircraft_id, registration, schedule, position, pilot):
        if not pilot:
            return
        discord_id = str(pilot.get("discordid") or "").strip()
        if not discord_id.isdigit():
            return
        schedule_id = str(_get(schedule, "id") or "")
        if not schedule_id:
            return
        if str(aircraft_id) in self._live_flight_trackers and self._live_flight_trackers[str(aircraft_id)].get("schedule_id") == schedule_id:
            return

        try:
            user = self.bot.get_user(int(discord_id)) or await self.bot.fetch_user(int(discord_id))
            if not user:
                return
            v2_flight_id = str(_get(position, "v2_flight_id") or "").strip()
            step_climbs = None
            fpl_items = []
            if v2_flight_id and position:
                fpl_items = await self._get_flight_plan_items(v2_flight_id)
                step_climbs = (
                    _parse_step_climbs_from_flight_plan(
                        fpl_items,
                        float(_get(position, "altitude", 0.0) or 0.0),
                        float(_get(position, "latitude", 0.0) or 0.0),
                        float(_get(position, "longitude", 0.0) or 0.0),
                        float(_get(position, "speed", 0.0) or 0.0),
                    )
                    if fpl_items
                    else []
                )
            dest_icao = str(_get(schedule, "destination_icao") or "").strip().upper()
            dist_nm, eta_m = _flight_progress(self.bot, position, dest_icao)
            is_approach = (eta_m is not None and eta_m <= 40) or (dist_nm is not None and dist_nm <= 150)
            map_file = await self._generate_flight_map_file(
                schedule=schedule, position=position, flight_plan_items=fpl_items, registration=registration, focus_approach=is_approach
            )
            has_map = map_file is not None
            embed = self._build_live_flight_embed(
                registration=registration, schedule=schedule, position=position, status="ENROUTE", pilot=pilot, step_climbs=step_climbs, has_map=has_map
            )
            msg = await user.send(embed=embed, file=map_file) if map_file else await user.send(embed=embed)
            now_ts = int(_utcnow().timestamp())
            tracker_data = {
                "schedule_id": schedule_id,
                "aircraft_id": str(aircraft_id),
                "registration": str(registration),
                "discord_user_id": str(discord_id),
                "channel_id": str(msg.channel.id),
                "message_id": str(msg.id),
                "origin_icao": str(_get(schedule, "origin_icao") or "").strip().upper(),
                "destination_icao": dest_icao,
                "callsign": str(_get(schedule, "callsign") or registration).strip().upper(),
                "status": "enroute",
                "v2_flight_id": v2_flight_id,
                "last_map_ts": now_ts if has_map else 0,
                "has_map": has_map,
                "is_approach": is_approach,
            }
            self._live_flight_trackers[str(aircraft_id)] = tracker_data
            if hasattr(model, "save_live_flight_tracker"):
                res = model.save_live_flight_tracker(**tracker_data)
                if asyncio.iscoroutine(res):
                    await res
        except Exception:
            log.exception("Failed to send live flight tracker for aircraft %s schedule %s", aircraft_id, schedule_id)

    async def _get_flight_plan_items(self, v2_flight_id: str) -> list:
        if not v2_flight_id:
            return []
        if v2_flight_id in self._flight_plan_cache:
            return self._flight_plan_cache[v2_flight_id]
        if_api = getattr(self.bot, "if_api_manager", None)
        if not if_api or not hasattr(if_api, "get_flight_plan"):
            return []
        try:
            res = if_api.get_flight_plan(v2_flight_id)
            if asyncio.iscoroutine(res):
                res = await res
            if res and isinstance(res, dict):
                items = res.get("result", {}).get("flightPlanItems") or []
                self._flight_plan_cache[v2_flight_id] = items
                return items
        except Exception:
            pass
        return []

    async def _generate_flight_map_file(self, schedule: Any, position: Any, flight_plan_items: Optional[list] = None, registration: Optional[str] = None, focus_approach: bool = False) -> Optional[discord.File]:
        map_service = getattr(self.bot, "route_map_service", None)
        if not map_service or not position:
            return None
        dep = str(_get(schedule, "origin_icao") or "").strip().upper()
        arr = str(_get(schedule, "destination_icao") or "").strip().upper()
        if not dep or not arr or dep == "???" or arr == "???":
            return None
        try:
            curr_lat = float(_get(position, "latitude")) if _get(position, "latitude") is not None else None
            curr_lon = float(_get(position, "longitude")) if _get(position, "longitude") is not None else None
            if curr_lat is not None and curr_lon is not None and abs(curr_lat) < 0.01 and abs(curr_lon) < 0.01:
                curr_lat = curr_lon = None
            res = map_service.create_route_map(
                dep=dep,
                arr=arr,
                flight_plan_waypoints=_flatten_fpl_items(flight_plan_items),
                current_lat=curr_lat,
                current_lon=curr_lon,
                heading=float(_get(position, "heading", 0.0) or 0.0),
                registration=str(registration or _get(schedule, "callsign") or "").strip().upper(),
                focus_approach=focus_approach,
            )
            buf = await res if asyncio.iscoroutine(res) else res
            if buf and hasattr(buf, "read") and not hasattr(buf, "_mock_return_value"):
                if hasattr(buf, "seek"):
                    buf.seek(0)
                return discord.File(buf, filename="flight_map.png")
        except Exception:
            pass
        return None

    def _build_live_flight_embed(self, registration: str, schedule: Any, position: Any, status: str = "ENROUTE", pilot: Optional[Dict[str, Any]] = None, step_climbs: Optional[List[Dict[str, Any]]] = None, has_map: bool = False) -> discord.Embed:
        origin = str(_get(schedule, "origin_icao") or "???").strip().upper()
        destination = str(_get(schedule, "destination_icao") or "???").strip().upper()
        callsign = str(_get(schedule, "callsign") or registration).strip().upper()

        airports = getattr(getattr(self.bot, "flightdata", None), "airports_db", None) or {}
        orig_apt = airports.get(origin)
        dest_apt = airports.get(destination)
        orig_label = (orig_apt.get("municipality") or orig_apt.get("name") or "").strip() if orig_apt else ""
        dest_label = (dest_apt.get("municipality") or dest_apt.get("name") or "").strip() if dest_apt else ""
        route_desc = f"**{origin}**" + (f" *({orig_label})*" if orig_label else "") + f" -> **{destination}**" + (f" *({dest_label})*" if dest_label else "") + f" · **{registration}**"
        pilot_callsign = str((pilot or {}).get("callsign") or "").strip()
        if pilot_callsign:
            route_desc += f" · **{pilot_callsign}**"

        alt = float(_get(position, "altitude", 0.0) or 0.0)
        speed = float(_get(position, "speed", 0.0) or 0.0)
        vs = float(_get(position, "vertical_speed", 0.0) or 0.0)
        fl = round(alt / 100)
        alt_str = f"FL{fl} ({int(alt):,} ft)" if alt >= 10000 else f"{int(alt):,} ft"
        spd_str = f"{int(speed)} kts"
        phase = "Enroute (Climbing)" if vs > 300 else ("Enroute (Descending)" if vs < -300 else "Enroute")
        distance, eta = _flight_progress(self.bot, position, destination)
        dist_str = f"{int(distance):,} NM" if distance is not None else "Calculating..."
        now_utc = _utcnow()
        now_ts = int(now_utc.timestamp())

        if status == "LANDED":
            return discord.Embed(
                title=f"Flight Completed · {callsign}",
                description=f"{route_desc}\n\nWelcome to **{destination}**! The flight has ended and aircraft is parked.",
                color=discord.Color.green(),
                timestamp=now_utc,
            )
        if status == "STOPPED":
            stopped_at = _parse_utc(_get(position, "updated_at")) or now_utc
            stopped_zulu = stopped_at.strftime("%H:%M") + "Z"
            stopped_ts = int(stopped_at.timestamp())
            embed = discord.Embed(
                title=f"Aircraft Paused at TOD · {callsign}",
                description=f"{route_desc}\n**Paused at TOD** · **{alt_str}** · **{spd_str}** · **{dist_str}**",
                color=discord.Color.orange(),
                timestamp=now_utc,
            )
            embed.add_field(
                name="ARRIVAL WINDOW",
                value=f"Paused since **{stopped_zulu}** (<t:{stopped_ts}:R>)\n-# Resume flight within 6 hours to prevent recovery unassignment",
                inline=False,
            )
            if has_map:
                embed.set_image(url="attachment://flight_map.png")
            return embed

        if eta is not None:
            eta_ts = now_ts + int(eta * 60)
            eta_dt = datetime.fromtimestamp(eta_ts, tz=timezone.utc)
            eta_zulu = eta_dt.strftime("%H:%M") + "Z" if eta_dt.date() == now_utc.date() else eta_dt.strftime("%d %b %H:%M") + "Z"
            eta_val = f"**{eta_zulu}** (<t:{eta_ts}:R>)\n-# Local: <t:{eta_ts}:t>"
            if eta > 40:
                color = discord.Color(QATAR_MAROON)
                title = f"Live Flight Tracker · {callsign}"
                tod_ts = now_ts + int((eta - 40) * 60)
                tod_dt = datetime.fromtimestamp(tod_ts, tz=timezone.utc)
                tod_zulu = tod_dt.strftime("%H:%M") + "Z" if tod_dt.date() == now_utc.date() else tod_dt.strftime("%d %b %H:%M") + "Z"
                tod_val = f"**{tod_zulu}** (<t:{tod_ts}:R>)\n-# Take controls ~40m prior"
            else:
                color = discord.Color.gold()
                title = f"Within Arrival Window · {callsign}"
                tod_val = f"**Take controls now!**\n-# Within arrival window (<t:{eta_ts}:R>)"
        else:
            color = discord.Color(QATAR_MAROON)
            title = f"Live Flight Tracker · {callsign}"
            tod_val = eta_val = "Calculating...\n-# Based on ground speed"

        embed = discord.Embed(
            title=title,
            description=f"{route_desc}\n**{phase}** · **{alt_str}** · **{spd_str}** · **{dist_str}**",
            color=color,
            timestamp=now_utc,
        )
        if step_climbs:
            sc_lines = [
                f"**FL{sc['target_fl']} at {sc['waypoint']}** · **Immediate / NOW!** ({sc['step_zulu']})"
                if sc["min_remaining"] <= 10
                else f"**FL{sc['target_fl']} at {sc['waypoint']}** · {sc['step_zulu']} (<t:{sc['step_ts']}:R>)"
                for sc in step_climbs
            ]
            embed.add_field(name="STEP CLIMBS", value="\n".join(sc_lines) + "\n-# Adjust autopilot altitude at waypoint", inline=False)
        embed.add_field(name="TOP OF DESCENT (TOD)", value=tod_val, inline=True)
        embed.add_field(name="ESTIMATED ARRIVAL", value=eta_val, inline=True)
        if has_map:
            embed.set_image(url="attachment://flight_map.png")
        return embed

    async def _update_live_flight_trackers(self, model, fleet, positions, schedules_by_aircraft):
        if not self._live_flight_trackers:
            return
        completed_ids = []
        for aircraft_id, tracker in list(self._live_flight_trackers.items()):
            try:
                schedule_id = tracker.get("schedule_id")
                registration = tracker.get("registration", "Aircraft")
                channel_id = tracker.get("channel_id")
                message_id = tracker.get("message_id")
                if not channel_id or not message_id:
                    continue

                position = positions.get(aircraft_id)
                aircraft_schedules = schedules_by_aircraft.get(aircraft_id, [])
                current_schedule = next((s for s in aircraft_schedules if str(_get(s, "id") or "") == schedule_id), None)

                if current_schedule is None:
                    status = "LANDED"
                    completed_ids.append(aircraft_id)
                else:
                    pos_state = int(_get(position, "state", -1)) if position else -1
                    is_ground = bool(_get(position, "is_on_ground", False)) if position else False
                    speed = float(_get(position, "speed", 0.0)) if position else 0.0
                    if pos_state == STOPPED_POSITION_STATE or (not is_ground and speed < 30 and pos_state != 1):
                        status = "STOPPED"
                    elif is_ground and speed < 30:
                        status = "LANDED"
                        completed_ids.append(aircraft_id)
                    else:
                        status = "ENROUTE"

                channel = self.bot.get_channel(int(channel_id))
                if channel is None:
                    try:
                        channel = await self.bot.fetch_channel(int(channel_id))
                    except Exception:
                        channel = None

                if channel:
                    try:
                        v2_flight_id = str(_get(position, "v2_flight_id") or tracker.get("v2_flight_id") or "").strip()
                        if v2_flight_id and not tracker.get("v2_flight_id"):
                            tracker["v2_flight_id"] = v2_flight_id
                        fpl_items = []
                        step_climbs = None
                        if v2_flight_id and status in ("ENROUTE", "STOPPED") and position:
                            fpl_items = await self._get_flight_plan_items(v2_flight_id)
                            step_climbs = (
                                _parse_step_climbs_from_flight_plan(
                                    fpl_items,
                                    float(_get(position, "altitude", 0.0) or 0.0),
                                    float(_get(position, "latitude", 0.0) or 0.0),
                                    float(_get(position, "longitude", 0.0) or 0.0),
                                    float(_get(position, "speed", 0.0) or 0.0),
                                )
                                if fpl_items and status == "ENROUTE"
                                else []
                            )

                        dest_icao = str(_get(current_schedule or tracker, "destination_icao") or "").strip().upper()
                        dist_nm, eta_m = _flight_progress(self.bot, position, dest_icao)
                        is_approach = (eta_m is not None and eta_m <= 40) or (dist_nm is not None and dist_nm <= 150)
                        was_approach = bool(tracker.get("is_approach", False))
                        now_ts = int(_utcnow().timestamp())
                        last_map_ts = int(tracker.get("last_map_ts") or 0)
                        has_map = bool(tracker.get("has_map", False))
                        if status == "ENROUTE" and tracker.get("is_stopped_map"):
                            tracker["is_stopped_map"] = False
                        is_stopped = status == "STOPPED"
                        should_refresh_map = position is not None and (
                            (status == "ENROUTE" and (last_map_ts == 0 or (is_approach and not was_approach) or (now_ts - last_map_ts >= 900)))
                            or (is_stopped and not tracker.get("is_stopped_map", False))
                        )

                        map_file = None
                        if should_refresh_map:
                            focus_map = is_approach or is_stopped
                            map_file = await self._generate_flight_map_file(
                                schedule=current_schedule or tracker, position=position, flight_plan_items=fpl_items, registration=registration, focus_approach=focus_map
                            )
                            if map_file:
                                tracker["last_map_ts"] = now_ts
                                tracker["has_map"] = True
                                tracker["is_approach"] = focus_map
                                if is_stopped:
                                    tracker["is_stopped_map"] = True
                                has_map = True
                        elif is_approach != was_approach:
                            tracker["is_approach"] = is_approach

                        completed_view = None
                        if status == "LANDED":
                            has_map = False
                            discord_user_id = tracker.get("discord_user_id")
                            if discord_user_id:
                                completed_view = LiveFlightCompletedView(
                                    bot=self.bot, registration=registration, schedule=current_schedule or tracker, pilot_discord_id=int(discord_user_id)
                                )

                        msg = await channel.fetch_message(int(message_id))
                        embed = self._build_live_flight_embed(
                            registration=registration,
                            schedule=current_schedule or tracker,
                            position=position,
                            status=status,
                            step_climbs=step_climbs,
                            has_map=has_map,
                        )
                        if status == "LANDED":
                            await msg.edit(embed=embed, view=completed_view)
                        elif map_file:
                            await msg.edit(embed=embed, attachments=[map_file])
                        else:
                            await msg.edit(embed=embed)
                    except (discord.NotFound, discord.Forbidden):
                        completed_ids.append(aircraft_id)

                if status == "LANDED" and hasattr(model, "update_live_flight_tracker_status"):
                    await model.update_live_flight_tracker_status(schedule_id, "completed")
            except Exception:
                log.exception("Error updating live flight tracker for aircraft %s", aircraft_id)

        for ac_id in completed_ids:
            self._live_flight_trackers.pop(ac_id, None)


async def setup(bot):
    await bot.add_cog(StoppedFlightMonitor(bot))

# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] """Monitor stopped-in-air assignments and offer them to the fleet."""
# [LEGACY] 
# [LEGACY] import asyncio
# [LEGACY] import json
# [LEGACY] import logging
# [LEGACY] import math
# [LEGACY] import os
# [LEGACY] import random
# [LEGACY] import re
# [LEGACY] import traceback
# [LEGACY] from datetime import datetime, timedelta, timezone
# [LEGACY] from typing import Any, Dict, List, Optional
# [LEGACY] 
# [LEGACY] import aiohttp
# [LEGACY] import discord
# [LEGACY] from discord import app_commands
# [LEGACY] from discord.ext import commands, tasks
# [LEGACY] 
# [LEGACY] from api.if_live_manager import (
# [LEGACY]     AircraftPersistenceState,
# [LEGACY]     IFLiveError,
# [LEGACY]     PersistentFlightCrewMemberRole,
# [LEGACY]     ScheduledFlightStatus,
# [LEGACY] )
# [LEGACY] from cogs.airline_hubs import hubs_for_registration
# [LEGACY] from cogs.dm_logging import DM_LOG_CHANNEL_ID, post_dm_report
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
# [LEGACY]             f"[{ts} UTC] [ERROR][stopped_flight_monitor] {formatted} | {type(exc).__name__}: {exc}\n{tb}",
# [LEGACY]             flush=True,
# [LEGACY]         )
# [LEGACY]         log.exception(formatted)
# [LEGACY]     else:
# [LEGACY]         print(f"[{ts} UTC] [DEBUG][stopped_flight_monitor] {formatted}", flush=True)
# [LEGACY]         log.info(formatted)
# [LEGACY] 
# [LEGACY] ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
# [LEGACY] GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)
# [LEGACY] STAFF_CHANNEL_ID = int(
# [LEGACY]     os.getenv(
# [LEGACY]         "STOPPED_FLIGHT_STAFF_CHANNEL_ID",
# [LEGACY]         str(DM_LOG_CHANNEL_ID),
# [LEGACY]     )
# [LEGACY]     or DM_LOG_CHANNEL_ID
# [LEGACY] )
# [LEGACY] STATUS_LOG_CHANNEL_ID = int(
# [LEGACY]     os.getenv("AIRCRAFT_STATUS_LOG_CHANNEL_ID")
# [LEGACY]     or os.getenv("FLIGHT_TRACKER_CHANNEL_ID")
# [LEGACY]     or "0"
# [LEGACY] )
# [LEGACY] FLEET_ROLE_ID = int(
# [LEGACY]     os.getenv("STOPPED_FLIGHT_FLEET_ROLE_ID", "0") or 0
# [LEGACY] )
# [LEGACY] EXECUTIVE_ROLE_ID = int(
# [LEGACY]     os.getenv("STOPPED_FLIGHT_EXECUTIVE_ROLE_ID", "0") or 0
# [LEGACY] )
# [LEGACY] RECOVERY_ALERT_CHANNEL_ID = int(
# [LEGACY]     os.getenv("STOPPED_FLIGHT_RECOVERY_CHANNEL_ID", "0") or 0
# [LEGACY] )
# [LEGACY] RECOVERY_PING_ROLE_ID = int(
# [LEGACY]     os.getenv("STOPPED_FLIGHT_RECOVERY_ROLE_ID", "0") or 0
# [LEGACY] )
# [LEGACY] RECOVERY_ROLE_SETUP_AUTHORIZED_ROLE_ID = int(
# [LEGACY]     os.getenv("RECOVERY_ROLE_SETUP_AUTHORIZED_ROLE_ID", "0") or 0
# [LEGACY] )
# [LEGACY] RECOVERY_OPT_IN_EMOJI_NAME = "qatari"
# [LEGACY] RECOVERY_PANEL_TITLE = "Stopped-flight recovery alerts"
# [LEGACY] QATAR_MAROON = 0x8A1538
# [LEGACY] ROUTE_EXHAUSTION_CHANNEL_ID = int(
# [LEGACY]     os.getenv("ROUTE_EXHAUSTION_CHANNEL_ID", str(DM_LOG_CHANNEL_ID))
# [LEGACY]     or DM_LOG_CHANNEL_ID
# [LEGACY] )
# [LEGACY] ROUTE_EXHAUSTION_ROLE_ID = int(
# [LEGACY]     os.getenv("ROUTE_EXHAUSTION_ROLE_ID", "0") or 0
# [LEGACY] )
# [LEGACY] TOKEN_OWNER_ID = 1
# [LEGACY] POLL_INTERVAL_MINUTES = 2
# [LEGACY] STOPPED_POSITION_STATE = int(AircraftPersistenceState.STOPPED)
# [LEGACY] IN_FLIGHT_SCHEDULE_STATUS = 6
# [LEGACY] MAX_ETA_WARNING_ATTEMPTS = 3
# [LEGACY] ETA_WARNING_RETRY_MINUTES = 10
# [LEGACY] FLIGHT_HISTORY_DAYS = 30
# [LEGACY] RECOVERY_CANDIDATE_LIMIT = 3
# [LEGACY] DEMAND_HISTORY_DAYS = 7
# [LEGACY] MAX_DEMAND_COUNT_BEFORE_CAPPING = 11
# [LEGACY] MAX_DEMAND_HISTORY_PAGES = 5
# [LEGACY] FLIGHT_HISTORY_PAGE_SIZE = 25
# [LEGACY] MAX_FLIGHT_HISTORY_PAGES = 20
# [LEGACY] ACTIVITY_CACHE_SECONDS = 15 * 60
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _get(obj, key, default=None):
# [LEGACY]     return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _status(schedule):
# [LEGACY]     try:
# [LEGACY]         return int(_get(schedule, "status"))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _has_active_routes(schedules):
# [LEGACY]     terminal_statuses = {
# [LEGACY]         int(ScheduledFlightStatus.CANCELLED),
# [LEGACY]         int(ScheduledFlightStatus.ARRIVED),
# [LEGACY]     }
# [LEGACY]     return any(
# [LEGACY]         _status(schedule) not in terminal_statuses
# [LEGACY]         for schedule in schedules or []
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _sequence(schedule):
# [LEGACY]     try:
# [LEGACY]         return int(_get(schedule, "sequence", 0) or 0)
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return 0
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _crew_members(schedule):
# [LEGACY]     return list(_get(schedule, "crew", []) or [])
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _crew_user_id(member):
# [LEGACY]     value = _get(member, "userId") or _get(member, "user_id")
# [LEGACY]     return str(value).strip() if value else ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _crew_role(member):
# [LEGACY]     value = _get(member, "role")
# [LEGACY]     try:
# [LEGACY]         return int(value)
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _utcnow():
# [LEGACY]     return datetime.now(timezone.utc).replace(tzinfo=None)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _parse_utc(value):
# [LEGACY]     if isinstance(value, datetime):
# [LEGACY]         return value.replace(tzinfo=None)
# [LEGACY]     if not value:
# [LEGACY]         return None
# [LEGACY]     if isinstance(value, (int, float)) or str(value).strip().isdigit():
# [LEGACY]         try:
# [LEGACY]             timestamp = float(value)
# [LEGACY]             if timestamp > 100_000_000_000:
# [LEGACY]                 timestamp /= 1000
# [LEGACY]             return datetime.fromtimestamp(timestamp, timezone.utc).replace(
# [LEGACY]                 tzinfo=None
# [LEGACY]             )
# [LEGACY]         except (OverflowError, OSError, ValueError):
# [LEGACY]             return None
# [LEGACY]     try:
# [LEGACY]         return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(
# [LEGACY]             tzinfo=None
# [LEGACY]         )
# [LEGACY]     except ValueError:
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _flight_timestamp(flight):
# [LEGACY]     for key in (
# [LEGACY]         "created",
# [LEGACY]         "created_at",
# [LEGACY]         "createdAt",
# [LEGACY]         "start_time",
# [LEGACY]         "startTime",
# [LEGACY]         "started_at",
# [LEGACY]         "startedAt",
# [LEGACY]         "actual_departure_utc",
# [LEGACY]         "actualDepartureUtc",
# [LEGACY]         "actual_arrival_utc",
# [LEGACY]         "actualArrivalUtc",
# [LEGACY]         "departure_time",
# [LEGACY]         "departureTime",
# [LEGACY]         "arrival_time",
# [LEGACY]         "arrivalTime",
# [LEGACY]         "flight_start_time",
# [LEGACY]         "flightStartTime",
# [LEGACY]         "flight_end_time",
# [LEGACY]         "flightEndTime",
# [LEGACY]         "timestamp",
# [LEGACY]         "date",
# [LEGACY]         "dateTime",
# [LEGACY]         "flightDate",
# [LEGACY]     ):
# [LEGACY]         timestamp = _parse_utc(_get(flight, key))
# [LEGACY]         if timestamp is not None:
# [LEGACY]             return timestamp
# [LEGACY]     return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _distance_nm(lat1, lon1, lat2, lon2):
# [LEGACY]     radius_nm = 3440.065
# [LEGACY]     lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
# [LEGACY]     dlat = lat2 - lat1
# [LEGACY]     dlon = lon2 - lon1
# [LEGACY]     value = (
# [LEGACY]         math.sin(dlat / 2) ** 2
# [LEGACY]         + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
# [LEGACY]     )
# [LEGACY]     return 2 * radius_nm * math.asin(math.sqrt(min(1.0, value)))
# [LEGACY] 
# [LEGACY] 
# [LEGACY] # OLD CODE:
# [LEGACY] # def _flight_progress(bot, position, destination_icao):
# [LEGACY] #     airports = getattr(getattr(bot, "flightdata", None), "airports_db", None)
# [LEGACY] #     if not airports:
# [LEGACY] #         return None, None
# [LEGACY] #     airport = airports.get(str(destination_icao or "").strip().upper())
# [LEGACY] #     if not airport:
# [LEGACY] #         return None, None
# [LEGACY] #     try:
# [LEGACY] #         distance = _distance_nm(
# [LEGACY] #             float(_get(position, "latitude")),
# [LEGACY] #             float(_get(position, "longitude")),
# [LEGACY] #             float(airport["latitude_deg"]),
# [LEGACY] #             float(airport["longitude_deg"]),
# [LEGACY] #         )
# [LEGACY] #         speed = float(_get(position, "speed"))
# [LEGACY] #     except (KeyError, TypeError, ValueError):
# [LEGACY] #         return None, None
# [LEGACY] #     if speed <= 30:
# [LEGACY] #         return distance, None
# [LEGACY] #     return distance, distance * 60 / speed
# [LEGACY] 
# [LEGACY] # NEW CODE: Direction-aware and climb-aware flight progress & ETA
# [LEGACY] def _initial_bearing(lat1, lon1, lat2, lon2):
# [LEGACY]     r_lat1, r_lon1, r_lat2, r_lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
# [LEGACY]     dlon = r_lon2 - r_lon1
# [LEGACY]     x = math.sin(dlon) * math.cos(r_lat2)
# [LEGACY]     y = math.cos(r_lat1) * math.sin(r_lat2) - (math.sin(r_lat1) * math.cos(r_lat2) * math.cos(dlon))
# [LEGACY]     return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _bearing_diff(b1, b2):
# [LEGACY]     diff = abs(b1 - b2) % 360.0
# [LEGACY]     return 360.0 - diff if diff > 180.0 else diff
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _flight_progress(bot, position, destination_icao):
# [LEGACY]     airports = getattr(getattr(bot, "flightdata", None), "airports_db", None)
# [LEGACY]     if not airports:
# [LEGACY]         return None, None
# [LEGACY]     airport = airports.get(str(destination_icao or "").strip().upper())
# [LEGACY]     if not airport:
# [LEGACY]         return None, None
# [LEGACY]     try:
# [LEGACY]         dest_lat = float(airport["latitude_deg"])
# [LEGACY]         dest_lon = float(airport["longitude_deg"])
# [LEGACY]         pos_lat = float(_get(position, "latitude"))
# [LEGACY]         pos_lon = float(_get(position, "longitude"))
# [LEGACY]         distance = _distance_nm(pos_lat, pos_lon, dest_lat, dest_lon)
# [LEGACY]         speed = float(_get(position, "speed"))
# [LEGACY]     except (KeyError, TypeError, ValueError):
# [LEGACY]         return None, None
# [LEGACY]     if speed <= 30:
# [LEGACY]         return distance, None
# [LEGACY] 
# [LEGACY]     # Direction check: If the aircraft has a valid heading and is flying away from
# [LEGACY]     # the destination airport (bearing difference > 75 degrees), it is outbound/departing,
# [LEGACY]     # not arriving.
# [LEGACY]     heading = _get(position, "heading")
# [LEGACY]     if heading is not None:
# [LEGACY]         try:
# [LEGACY]             h_val = float(heading)
# [LEGACY]             b_val = _initial_bearing(pos_lat, pos_lon, dest_lat, dest_lon)
# [LEGACY]             if _bearing_diff(h_val, b_val) > 75.0:
# [LEGACY]                 # Flying away from destination airport
# [LEGACY]                 return distance, None
# [LEGACY]         except (TypeError, ValueError):
# [LEGACY]             pass
# [LEGACY] 
# [LEGACY]     # Climb check: If the aircraft is actively climbing (vertical speed > 300 fpm),
# [LEGACY]     # it is departing/in climb phase, not on approach or at top of descent.
# [LEGACY]     v_spd = _get(position, "vertical_speed")
# [LEGACY]     if v_spd is not None:
# [LEGACY]         try:
# [LEGACY]             if float(v_spd) > 300.0:
# [LEGACY]                 return distance, None
# [LEGACY]         except (TypeError, ValueError):
# [LEGACY]             pass
# [LEGACY] 
# [LEGACY]     return distance, distance * 60 / speed
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _eta_minutes(bot, position, destination_icao):
# [LEGACY]     _, eta = _flight_progress(bot, position, destination_icao)
# [LEGACY]     return eta
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _aircraft_model(item):
# [LEGACY]     if not item:
# [LEGACY]         return ""
# [LEGACY]     for key in (
# [LEGACY]         "model",
# [LEGACY]         "aircraft_name",
# [LEGACY]         "aircraftName",
# [LEGACY]         "name",
# [LEGACY]         "title",
# [LEGACY]         "type_name",
# [LEGACY]         "typeName",
# [LEGACY]     ):
# [LEGACY]         value = _get(item, key)
# [LEGACY]         if value and str(value).strip():
# [LEGACY]             return str(value).strip()
# [LEGACY]     return ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _flatten_fpl_items(items):
# [LEGACY]     flat = []
# [LEGACY]     for item in items or []:
# [LEGACY]         flat.append(item)
# [LEGACY]         children = item.get("children")
# [LEGACY]         if children and isinstance(children, list):
# [LEGACY]             flat.extend(_flatten_fpl_items(children))
# [LEGACY]     return flat
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _parse_step_climbs_from_flight_plan(
# [LEGACY]     flight_plan_items,
# [LEGACY]     current_alt,
# [LEGACY]     current_lat,
# [LEGACY]     current_lon,
# [LEGACY]     current_speed,
# [LEGACY] ):
# [LEGACY]     if not flight_plan_items or current_speed <= 50:
# [LEGACY]         return []
# [LEGACY] 
# [LEGACY]     waypoints = []
# [LEGACY]     for item in _flatten_fpl_items(flight_plan_items):
# [LEGACY]         loc = item.get("location") or {}
# [LEGACY]         lat = loc.get("latitude")
# [LEGACY]         lon = loc.get("longitude")
# [LEGACY]         if lat is not None and lon is not None:
# [LEGACY]             try:
# [LEGACY]                 lat_f = float(lat)
# [LEGACY]                 lon_f = float(lon)
# [LEGACY]                 if abs(lat_f) < 0.01 and abs(lon_f) < 0.01:
# [LEGACY]                     continue
# [LEGACY]                 waypoints.append({
# [LEGACY]                     "name": str(item.get("name") or "").strip().upper(),
# [LEGACY]                     "altitude": float(item.get("altitude", -1) or -1),
# [LEGACY]                     "lat": lat_f,
# [LEGACY]                     "lon": lon_f,
# [LEGACY]                 })
# [LEGACY]             except (TypeError, ValueError):
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]     if len(waypoints) < 2:
# [LEGACY]         return []
# [LEGACY] 
# [LEGACY]     closest_idx = 0
# [LEGACY]     min_dist = float("inf")
# [LEGACY]     for i, wp in enumerate(waypoints):
# [LEGACY]         d = _distance_nm(current_lat, current_lon, wp["lat"], wp["lon"])
# [LEGACY]         if d < min_dist:
# [LEGACY]             min_dist = d
# [LEGACY]             closest_idx = i
# [LEGACY] 
# [LEGACY]     upcoming = waypoints[closest_idx:]
# [LEGACY]     if not upcoming:
# [LEGACY]         return []
# [LEGACY] 
# [LEGACY]     min_step_alt = max(24000.0, current_alt + 800.0)
# [LEGACY]     step_climbs = []
# [LEGACY]     seen_fls = set()
# [LEGACY]     last_alt = current_alt
# [LEGACY] 
# [LEGACY]     cum_dist = _distance_nm(current_lat, current_lon, upcoming[0]["lat"], upcoming[0]["lon"])
# [LEGACY] 
# [LEGACY]     for i, wp in enumerate(upcoming):
# [LEGACY]         if i > 0:
# [LEGACY]             cum_dist += _distance_nm(
# [LEGACY]                 upcoming[i - 1]["lat"],
# [LEGACY]                 upcoming[i - 1]["lon"],
# [LEGACY]                 wp["lat"],
# [LEGACY]                 wp["lon"],
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         wp_alt = wp["altitude"]
# [LEGACY]         if wp_alt >= min_step_alt and wp_alt >= last_alt + 800.0:
# [LEGACY]             target_fl = round(wp_alt / 100)
# [LEGACY]             if target_fl not in seen_fls:
# [LEGACY]                 seen_fls.add(target_fl)
# [LEGACY]                 last_alt = wp_alt
# [LEGACY] 
# [LEGACY]                 min_remaining = cum_dist * 60 / current_speed
# [LEGACY]                 now_utc = _utcnow()
# [LEGACY]                 step_ts = int(now_utc.timestamp() + min_remaining * 60)
# [LEGACY]                 step_dt = datetime.fromtimestamp(step_ts, tz=timezone.utc)
# [LEGACY]                 step_zulu = step_dt.strftime("%H:%M") + "Z"
# [LEGACY]                 if step_dt.date() != now_utc.date():
# [LEGACY]                     step_zulu = step_dt.strftime("%d %b %H:%M") + "Z"
# [LEGACY] 
# [LEGACY]                 step_climbs.append({
# [LEGACY]                     "target_fl": target_fl,
# [LEGACY]                     "target_alt": int(wp_alt),
# [LEGACY]                     "waypoint": wp["name"] or f"Fix {i}",
# [LEGACY]                     "dist_nm": round(cum_dist),
# [LEGACY]                     "min_remaining": round(min_remaining),
# [LEGACY]                     "step_ts": step_ts,
# [LEGACY]                     "step_zulu": step_zulu,
# [LEGACY]                 })
# [LEGACY] 
# [LEGACY]     return step_climbs
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _nearest_airport_icao(bot, position):
# [LEGACY]     airports = getattr(getattr(bot, "flightdata", None), "airports_db", None)
# [LEGACY]     if not airports:
# [LEGACY]         return None
# [LEGACY]     try:
# [LEGACY]         latitude = float(_get(position, "latitude"))
# [LEGACY]         longitude = float(_get(position, "longitude"))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     nearest_icao = None
# [LEGACY]     nearest_distance = float("inf")
# [LEGACY]     for icao, airport in airports.items():
# [LEGACY]         try:
# [LEGACY]             distance = _distance_nm(
# [LEGACY]                 latitude,
# [LEGACY]                 longitude,
# [LEGACY]                 float(airport["latitude_deg"]),
# [LEGACY]                 float(airport["longitude_deg"]),
# [LEGACY]             )
# [LEGACY]         except (KeyError, TypeError, ValueError):
# [LEGACY]             continue
# [LEGACY]         if distance < nearest_distance:
# [LEGACY]             nearest_distance = distance
# [LEGACY]             nearest_icao = str(icao).upper()
# [LEGACY] 
# [LEGACY]     return nearest_icao if nearest_distance <= 25 else None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _status_priority(status_text: str) -> int:
# [LEGACY]     """Return priority for status deduplication; active states take precedence over parked states."""
# [LEGACY]     if not status_text:
# [LEGACY]         return 0
# [LEGACY]     if status_text.startswith("ENROUTE"):
# [LEGACY]         return 100
# [LEGACY]     if status_text.startswith("STOPPED IN AIR"):
# [LEGACY]         return 90
# [LEGACY]     if status_text.startswith("TAXIING"):
# [LEGACY]         return 80
# [LEGACY]     if status_text.startswith("LANDED"):
# [LEGACY]         return 70
# [LEGACY]     if status_text.startswith("PARKED AT"):
# [LEGACY]         return 50
# [LEGACY]     if status_text.startswith("PARKED") and "LOCATION UNKNOWN" not in status_text:
# [LEGACY]         return 30
# [LEGACY]     if "LOCATION UNKNOWN" in status_text:
# [LEGACY]         return 20
# [LEGACY]     if status_text.startswith("MAINTENANCE"):
# [LEGACY]         return 10
# [LEGACY]     return 5
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _aircraft_status_text(bot, position, schedules, previous_status=None):
# [LEGACY]     try:
# [LEGACY]         state = int(_get(position, "state", -1))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         state = -1
# [LEGACY]     on_ground = bool(_get(position, "is_on_ground", False))
# [LEGACY]     active_schedules = sorted(
# [LEGACY]         (
# [LEGACY]             schedule
# [LEGACY]             for schedule in schedules or []
# [LEGACY]             if _status(schedule) not in {8, 9, 11}
# [LEGACY]         ),
# [LEGACY]         key=_sequence,
# [LEGACY]     )
# [LEGACY]     current_flight = _status_schedule("ENROUTE", schedules)
# [LEGACY]     completed_flight = _status_schedule("LANDED", schedules)
# [LEGACY]     taxiing_flight = next(
# [LEGACY]         (schedule for schedule in active_schedules if _status(schedule) == 10),
# [LEGACY]         None,
# [LEGACY]     )
# [LEGACY] 
# [LEGACY]     speed = 0.0
# [LEGACY]     try:
# [LEGACY]         speed = float(_get(position, "speed", 0.0) or 0.0)
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         speed = 0.0
# [LEGACY] 
# [LEGACY]     # Ground check: airliners do not fly under 50 knots.
# [LEGACY]     # An aircraft on the ground with speed < 60 kts cannot be ENROUTE.
# [LEGACY]     if on_ground or speed < 60:
# [LEGACY]         if speed < 60:
# [LEGACY]             on_ground = True
# [LEGACY]             if state == int(AircraftPersistenceState.IN_FLIGHT):
# [LEGACY]                 state = int(AircraftPersistenceState.ON_GROUND)
# [LEGACY] 
# [LEGACY]     if state == int(AircraftPersistenceState.MAINTENANCE):
# [LEGACY]         return "MAINTENANCE"
# [LEGACY]     if state == STOPPED_POSITION_STATE:
# [LEGACY]         return (
# [LEGACY]             _schedule_status_text("STOPPED IN AIR", current_flight)
# [LEGACY]             if current_flight
# [LEGACY]             else "STOPPED IN AIR"
# [LEGACY]         )
# [LEGACY]     if taxiing_flight:
# [LEGACY]         return _schedule_status_text("TAXIING", taxiing_flight)
# [LEGACY]     if not on_ground:
# [LEGACY]         return _schedule_status_text("ENROUTE", current_flight)
# [LEGACY]     if state == int(AircraftPersistenceState.IN_FLIGHT) and speed >= 60:
# [LEGACY]         return _schedule_status_text("ENROUTE", current_flight)
# [LEGACY] 
# [LEGACY]     airport = _nearest_airport_icao(bot, position)
# [LEGACY]     if previous_status and previous_status.startswith(("ENROUTE", "TAXIING")):
# [LEGACY]         landed_flight = current_flight or completed_flight
# [LEGACY]         if landed_flight:
# [LEGACY]             previous_route = _route_details_from_status(previous_status)
# [LEGACY]             origin = previous_route[0] or str(
# [LEGACY]                 _get(landed_flight, "origin_icao") or ""
# [LEGACY]             ).strip().upper()
# [LEGACY]             destination = previous_route[1] or str(
# [LEGACY]                 _get(landed_flight, "destination_icao") or ""
# [LEGACY]             ).strip().upper()
# [LEGACY]             callsign = previous_route[2] or str(
# [LEGACY]                 _get(landed_flight, "callsign") or ""
# [LEGACY]             ).strip()
# [LEGACY]             route = " → ".join(
# [LEGACY]                 value for value in (origin, destination) if value
# [LEGACY]             )
# [LEGACY]             details = " ".join(
# [LEGACY]                 value
# [LEGACY]                 for value in (
# [LEGACY]                     route,
# [LEGACY]                     f"by {callsign}" if callsign else "",
# [LEGACY]                 )
# [LEGACY]                 if value
# [LEGACY]             )
# [LEGACY]             landed_at = airport or destination
# [LEGACY]             diverted = bool(
# [LEGACY]                 landed_at
# [LEGACY]                 and destination
# [LEGACY]                 and landed_at != destination.upper()
# [LEGACY]             ) or _status(landed_flight) == 7
# [LEGACY]             diversion_label = " (DIVERTED)" if diverted else ""
# [LEGACY]             location = (
# [LEGACY]                 f" AT {landed_at}{diversion_label}" if landed_at else ""
# [LEGACY]             )
# [LEGACY]             return f"LANDED{location} · {details}".strip(" ·")
# [LEGACY]     if previous_status and previous_status.startswith("LANDED"):
# [LEGACY]         if not airport and " AT " in previous_status:
# [LEGACY]             prev_airport = (
# [LEGACY]                 previous_status.split(" AT ", 1)[1]
# [LEGACY]                 .split(" · ", 1)[0]
# [LEGACY]                 .split(" ", 1)[0]
# [LEGACY]                 .strip()
# [LEGACY]                 .upper()
# [LEGACY]             )
# [LEGACY]             if prev_airport and prev_airport != "LOCATION":
# [LEGACY]                 airport = prev_airport
# [LEGACY]         return f"PARKED AT {airport}" if airport else "PARKED"
# [LEGACY]     # Anti-flap hysteresis for stationary parked aircraft:
# [LEGACY]     # A stationary aircraft on the ground (speed < 5 kts) cannot hop between airports
# [LEGACY]     # without an active taxiing or enroute flight.
# [LEGACY]     if previous_status and previous_status.startswith("PARKED"):
# [LEGACY]         if on_ground and speed < 5.0 and not current_flight and not taxiing_flight:
# [LEGACY]             if previous_status.startswith("PARKED AT "):
# [LEGACY]                 prev_airport = (
# [LEGACY]                     previous_status.split("PARKED AT ", 1)[1]
# [LEGACY]                     .split(" · ", 1)[0]
# [LEGACY]                     .split(" ", 1)[0]
# [LEGACY]                     .strip()
# [LEGACY]                     .upper()
# [LEGACY]                 )
# [LEGACY]                 if prev_airport and prev_airport != "LOCATION":
# [LEGACY]                     if not airport or airport == prev_airport:
# [LEGACY]                         return f"PARKED AT {prev_airport}"
# [LEGACY]                     # Allow minor GPS coordinate drift near airport perimeter (<= 35 NM)
# [LEGACY]                     airports_db = getattr(getattr(bot, "flightdata", None), "airports_db", None) or {}
# [LEGACY]                     prev_ap_data = airports_db.get(prev_airport)
# [LEGACY]                     if prev_ap_data:
# [LEGACY]                         try:
# [LEGACY]                             d_prev = _distance_nm(
# [LEGACY]                                 float(_get(position, "latitude")),
# [LEGACY]                                 float(_get(position, "longitude")),
# [LEGACY]                                 float(prev_ap_data["latitude_deg"]),
# [LEGACY]                                 float(prev_ap_data["longitude_deg"]),
# [LEGACY]                             )
# [LEGACY]                             if d_prev <= 35.0:
# [LEGACY]                                 return f"PARKED AT {prev_airport}"
# [LEGACY]                         except (KeyError, TypeError, ValueError):
# [LEGACY]                             pass
# [LEGACY]                     # If ground speed is 0.0 and no active movement, suppress position flapping
# [LEGACY]                     if speed == 0.0:
# [LEGACY]                         return f"PARKED AT {prev_airport}"
# [LEGACY] 
# [LEGACY]     if airport:
# [LEGACY]         return f"PARKED AT {airport}"
# [LEGACY]     if previous_status and previous_status.startswith("PARKED AT "):
# [LEGACY]         return previous_status
# [LEGACY]     return "PARKED · LOCATION UNKNOWN"
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _status_schedule(status_text, schedules):
# [LEGACY]     ordered_schedules = sorted(schedules or [], key=_sequence)
# [LEGACY]     if status_text.startswith("LANDED"):
# [LEGACY]         return next(
# [LEGACY]             (
# [LEGACY]                 schedule
# [LEGACY]                 for schedule in reversed(ordered_schedules)
# [LEGACY]                 if _status(schedule) == 11
# [LEGACY]             ),
# [LEGACY]             None,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     if not status_text.startswith(
# [LEGACY]         ("ENROUTE", "STOPPED IN AIR", "TAXIING")
# [LEGACY]     ):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     preferred_statuses = (
# [LEGACY]         (10, 6, 7)
# [LEGACY]         if status_text.startswith("TAXIING")
# [LEGACY]         else (6, 7, 10)
# [LEGACY]     )
# [LEGACY]     for preferred_status in preferred_statuses:
# [LEGACY]         schedule = next(
# [LEGACY]             (
# [LEGACY]                 item
# [LEGACY]                 for item in ordered_schedules
# [LEGACY]                 if _status(item) == preferred_status
# [LEGACY]             ),
# [LEGACY]             None,
# [LEGACY]         )
# [LEGACY]         if schedule:
# [LEGACY]             return schedule
# [LEGACY] 
# [LEGACY]     crewed_schedule = next(
# [LEGACY]         (
# [LEGACY]             schedule
# [LEGACY]             for schedule in ordered_schedules
# [LEGACY]             if _status(schedule) not in {8, 9, 11}
# [LEGACY]             and _crew_members(schedule)
# [LEGACY]             and _get(schedule, "origin_icao")
# [LEGACY]             and _get(schedule, "destination_icao")
# [LEGACY]         ),
# [LEGACY]         None,
# [LEGACY]     )
# [LEGACY]     if crewed_schedule:
# [LEGACY]         return crewed_schedule
# [LEGACY] 
# [LEGACY]     return next(
# [LEGACY]         (
# [LEGACY]             schedule
# [LEGACY]             for schedule in ordered_schedules
# [LEGACY]             if _status(schedule) not in {8, 9, 11}
# [LEGACY]             and _get(schedule, "origin_icao")
# [LEGACY]             and _get(schedule, "destination_icao")
# [LEGACY]         ),
# [LEGACY]         None,
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_details_from_status(status_text):
# [LEGACY]     _, _, details = str(status_text or "").partition(" ")
# [LEGACY]     if " · " in details:
# [LEGACY]         details = details.split(" · ", 1)[1]
# [LEGACY]     route, separator, callsign = details.partition(" by ")
# [LEGACY]     origin, arrow, destination = route.partition(" → ")
# [LEGACY]     if not arrow:
# [LEGACY]         return "", "", ""
# [LEGACY]     return (
# [LEGACY]         origin.strip().upper(),
# [LEGACY]         destination.strip().upper(),
# [LEGACY]         callsign.strip() if separator else "",
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _schedule_status_text(status, schedule):
# [LEGACY]     if not schedule:
# [LEGACY]         return status
# [LEGACY]     origin = str(_get(schedule, "origin_icao", "") or "").strip().upper()
# [LEGACY]     destination = str(
# [LEGACY]         _get(schedule, "destination_icao", "") or ""
# [LEGACY]     ).strip().upper()
# [LEGACY]     callsign = str(_get(schedule, "callsign", "") or "").strip()
# [LEGACY]     route = " → ".join(value for value in (origin, destination) if value)
# [LEGACY]     details = " ".join(
# [LEGACY]         value
# [LEGACY]         for value in (route, f"by {callsign}" if callsign else "")
# [LEGACY]         if value
# [LEGACY]     )
# [LEGACY]     return f"{status} {details}".strip()
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _status_log_line(registration, status_text, schedule, pilot):
# [LEGACY]     status, _, location = status_text.partition(" ")
# [LEGACY]     if status == "LANDED":
# [LEGACY]         landed_at = ""
# [LEGACY]         if location.upper().startswith("AT "):
# [LEGACY]             landed_at = location[3:].split(" · ", 1)[0].strip()
# [LEGACY]         if not landed_at:
# [LEGACY]             landed_at = _get(schedule, "destination_icao") or location.split(" → ")[-1]
# [LEGACY]         landed_at = str(landed_at).split(" by ", 1)[0].strip().upper()
# [LEGACY]         description = f"Landed at {landed_at}"
# [LEGACY]     elif status == "ENROUTE":
# [LEGACY]         description = "Enroute"
# [LEGACY]     elif status == "PARKED":
# [LEGACY]         if location.startswith("AT "):
# [LEGACY]             airport = location.strip()
# [LEGACY]             while airport.upper().startswith("AT "):
# [LEGACY]                 airport = airport[3:].strip()
# [LEGACY]             description = f"Parked at {airport}" if airport else "Parked"
# [LEGACY]         elif location.startswith("·"):
# [LEGACY]             description = "Parked · Location unknown"
# [LEGACY]         else:
# [LEGACY]             description = "Parked"
# [LEGACY]     elif status_text.startswith("STOPPED IN AIR"):
# [LEGACY]         description = "Stopped in air"
# [LEGACY]     else:
# [LEGACY]         description = status.replace("_", " ").title()
# [LEGACY] 
# [LEGACY]     status_origin, status_destination, _ = _route_details_from_status(
# [LEGACY]         status_text
# [LEGACY]     )
# [LEGACY]     origin = status_origin or str(
# [LEGACY]         _get(schedule, "origin_icao") or ""
# [LEGACY]     ).strip().upper()
# [LEGACY]     destination = status_destination or str(
# [LEGACY]         _get(schedule, "destination_icao") or ""
# [LEGACY]     ).strip().upper()
# [LEGACY]     if origin and destination:
# [LEGACY]         description += f", Route: {origin} -> {destination}"
# [LEGACY] 
# [LEGACY]     if pilot:
# [LEGACY]         discord_id = str(pilot.get("discordid") or "").strip()
# [LEGACY]         callsign = str(pilot.get("callsign") or "").strip()
# [LEGACY]         # Commented out user pings in fleet-logs to avoid spamming users
# [LEGACY]         # if discord_id:
# [LEGACY]         #     description += f" by <@{discord_id}>"
# [LEGACY]         #     if callsign:
# [LEGACY]         #         description += f" ({callsign})"
# [LEGACY]         # elif callsign:
# [LEGACY]         #     description += f" by {callsign}"
# [LEGACY]         if callsign:
# [LEGACY]             description += f" by {callsign}"
# [LEGACY]         elif discord_id:
# [LEGACY]             description += f" by Pilot ({discord_id})"
# [LEGACY] 
# [LEGACY]     return f"• **{registration}** — {description}"
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _demand_level(flight_count):
# [LEGACY]     if flight_count <= 3:
# [LEGACY]         return "Low"
# [LEGACY]     if flight_count <= 5:
# [LEGACY]         return "Medium"
# [LEGACY]     if flight_count <= 8:
# [LEGACY]         return "High"
# [LEGACY]     return "Very High"
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _recent_schedule_flight_count(schedules, cutoff):
# [LEGACY]     completed_flights = [
# [LEGACY]         schedule for schedule in schedules or [] if _status(schedule) == 11
# [LEGACY]     ]
# [LEGACY]     if not completed_flights:
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     timestamps = [
# [LEGACY]         _parse_utc(
# [LEGACY]             _get(schedule, "actual_arrival_utc")
# [LEGACY]             or _get(schedule, "actualArrivalUtc")
# [LEGACY]             or _get(schedule, "actual_departure_utc")
# [LEGACY]             or _get(schedule, "actualDepartureUtc")
# [LEGACY]         )
# [LEGACY]         for schedule in completed_flights
# [LEGACY]     ]
# [LEGACY]     if any(timestamp is None for timestamp in timestamps):
# [LEGACY]         return None
# [LEGACY]     return sum(timestamp >= cutoff for timestamp in timestamps)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class StoppedFlightClaimView(discord.ui.View):
# [LEGACY]     def __init__(self, cog, schedule_id):
# [LEGACY]         super().__init__(timeout=None)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.schedule_id = str(schedule_id)
# [LEGACY]         button = discord.ui.Button(
# [LEGACY]             label="Claim this flight",
# [LEGACY]             style=discord.ButtonStyle.success,
# [LEGACY]             custom_id=f"stopped-flight:claim:{self.schedule_id}",
# [LEGACY]         )
# [LEGACY]         button.callback = self.claim
# [LEGACY]         self.add_item(button)
# [LEGACY] 
# [LEGACY]     async def claim(self, interaction):
# [LEGACY]         await self.cog.claim_stopped_flight(interaction, self.schedule_id)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class LiveFlightCompletedView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         bot: commands.Bot,
# [LEGACY]         registration: str,
# [LEGACY]         schedule: Any,
# [LEGACY]         pilot_discord_id: int,
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=86400)
# [LEGACY]         self.bot = bot
# [LEGACY]         self.registration = registration
# [LEGACY]         self.schedule = schedule
# [LEGACY]         self.pilot_discord_id = pilot_discord_id
# [LEGACY]         self.origin_icao = str(_get(schedule, "origin_icao") or "").strip().upper()
# [LEGACY]         self.destination_icao = str(_get(schedule, "destination_icao") or "").strip().upper()
# [LEGACY]         self.callsign = str(_get(schedule, "callsign") or registration).strip().upper()
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="File PIREP (ACARS)",
# [LEGACY]         style=discord.ButtonStyle.success,
# [LEGACY]         custom_id="btn_live_flight_acars_file",
# [LEGACY]     )
# [LEGACY]     async def file_pirep_button(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.pilot_discord_id:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "This flight tracker was initiated for a different pilot.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY]         pirep_service = getattr(self.bot, "pirep_filing_service", None)
# [LEGACY]         if not pirep_service:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "PIREP filing service is currently unavailable.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         result = await pirep_service.fetch_if_flights(interaction.user.id)
# [LEGACY]         if not result or not result.get("success"):
# [LEGACY]             error_msg = (result or {}).get("error") or "Could not fetch flight data from Infinite Flight."
# [LEGACY]             await interaction.followup.send(error_msg, ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         flights = result.get("flights") or []
# [LEGACY]         if not flights:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "No recent flights found in your Infinite Flight logbook. Please allow 1-2 minutes for Infinite Flight to sync your logbook and try again.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         matched_flight = next(
# [LEGACY]             (
# [LEGACY]                 f for f in flights
# [LEGACY]                 if str(f.get("departure") or "").upper() == self.origin_icao
# [LEGACY]                 and str(f.get("arrival") or "").upper() == self.destination_icao
# [LEGACY]             ),
# [LEGACY]             None,
# [LEGACY]         )
# [LEGACY]         if not matched_flight:
# [LEGACY]             matched_flight = next(
# [LEGACY]                 (
# [LEGACY]                     f for f in flights
# [LEGACY]                     if str(f.get("arrival") or "").upper() == self.destination_icao
# [LEGACY]                 ),
# [LEGACY]                 None,
# [LEGACY]             )
# [LEGACY]         if not matched_flight:
# [LEGACY]             matched_flight = flights[0]
# [LEGACY] 
# [LEGACY]         duration_str = matched_flight.get("duration") or "00:00"
# [LEGACY]         try:
# [LEGACY]             parts = duration_str.split(":")
# [LEGACY]             hours = int(parts[0])
# [LEGACY]             minutes = int(parts[1])
# [LEGACY]         except (ValueError, IndexError):
# [LEGACY]             hours = 0
# [LEGACY]             minutes = 0
# [LEGACY] 
# [LEGACY]         view = LivePirepConfirmationView(
# [LEGACY]             bot=self.bot,
# [LEGACY]             registration=self.registration,
# [LEGACY]             origin_icao=self.origin_icao or str(matched_flight.get("departure") or "???"),
# [LEGACY]             destination_icao=self.destination_icao or str(matched_flight.get("arrival") or "???"),
# [LEGACY]             callsign=self.callsign,
# [LEGACY]             duration_str=duration_str,
# [LEGACY]             total_duration_hours=hours,
# [LEGACY]             total_duration_minutes=minutes,
# [LEGACY]             pilot1_user=interaction.user,
# [LEGACY]             parent_view=self,
# [LEGACY]             parent_message=interaction.message,
# [LEGACY]         )
# [LEGACY]         embed = view.build_confirmation_embed()
# [LEGACY]         await interaction.followup.send(embed=embed, view=view, ephemeral=True)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class LivePirepConfirmationView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         bot: commands.Bot,
# [LEGACY]         registration: str,
# [LEGACY]         origin_icao: str,
# [LEGACY]         destination_icao: str,
# [LEGACY]         callsign: str,
# [LEGACY]         duration_str: str,
# [LEGACY]         total_duration_hours: int,
# [LEGACY]         total_duration_minutes: int,
# [LEGACY]         pilot1_user: Any,
# [LEGACY]         parent_view: Optional[discord.ui.View] = None,
# [LEGACY]         parent_message: Optional[discord.Message] = None,
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=600)
# [LEGACY]         self.bot = bot
# [LEGACY]         self.registration = registration
# [LEGACY]         self.origin_icao = origin_icao
# [LEGACY]         self.destination_icao = destination_icao
# [LEGACY]         self.callsign = callsign
# [LEGACY]         self.duration_str = duration_str
# [LEGACY]         self.hours = total_duration_hours
# [LEGACY]         self.minutes = total_duration_minutes
# [LEGACY]         self.pilot1_user = pilot1_user
# [LEGACY]         self.pilot2_user: Optional[Any] = None
# [LEGACY]         self.parent_view = parent_view
# [LEGACY]         self.parent_message = parent_message
# [LEGACY] 
# [LEGACY]     def build_confirmation_embed(self) -> discord.Embed:
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=f"Live Fleet PIREP · {self.registration}",
# [LEGACY]             color=discord.Color(QATAR_MAROON),
# [LEGACY]         )
# [LEGACY]         embed.description = (
# [LEGACY]             f"**{self.origin_icao}** -> **{self.destination_icao}** · **{self.registration}** · **{self.callsign}**\n"
# [LEGACY]             f"Flight Duration: **{self.duration_str}** ({self.hours}h {self.minutes}m)\n\n"
# [LEGACY]         )
# [LEGACY]         if self.pilot2_user:
# [LEGACY]             total_min = self.hours * 60 + self.minutes
# [LEGACY]             split_min = total_min // 2
# [LEGACY]             p1_min = split_min + (1 if total_min % 2 == 1 else 0)
# [LEGACY]             p1_h, p1_m = divmod(p1_min, 60)
# [LEGACY]             p2_h, p2_m = divmod(split_min, 60)
# [LEGACY]             embed.description += (
# [LEGACY]                 f"Pilot 1 (PIC): {self.pilot1_user.mention} — **{p1_h:02d}:{p1_m:02d}**\n"
# [LEGACY]                 f"Pilot 2 (Co-Pilot): {self.pilot2_user.mention} — **{p2_h:02d}:{p2_m:02d}**\n"
# [LEGACY]                 f"-# 50/50 split flight hours applied"
# [LEGACY]             )
# [LEGACY]         else:
# [LEGACY]             embed.description += (
# [LEGACY]                 f"Pilot: {self.pilot1_user.mention} — **{self.duration_str}** (100%)\n"
# [LEGACY]                 f"-# Single pilot flight"
# [LEGACY]             )
# [LEGACY]         return embed
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="Confirm & File PIREP",
# [LEGACY]         style=discord.ButtonStyle.success,
# [LEGACY]         custom_id="btn_confirm_file_live_pirep",
# [LEGACY]     )
# [LEGACY]     async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.pilot1_user.id:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "You cannot confirm this PIREP.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY]         pirep_service = getattr(self.bot, "pirep_filing_service", None)
# [LEGACY]         if not pirep_service:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "PIREP filing service is currently unavailable.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         frame_data = {"name": self.registration}
# [LEGACY]         pilot2_id = self.pilot2_user.id if self.pilot2_user else None
# [LEGACY]         pilot2_name = getattr(self.pilot2_user, "display_name", None) if self.pilot2_user else None
# [LEGACY] 
# [LEGACY]         result = await pirep_service.submit_fleet_pirep(
# [LEGACY]             pilot1_discord_id=self.pilot1_user.id,
# [LEGACY]             pilot2_discord_id=pilot2_id,
# [LEGACY]             frame_data=frame_data,
# [LEGACY]             dep_icao=self.origin_icao,
# [LEGACY]             arr_icao=self.destination_icao,
# [LEGACY]             total_duration_hours=self.hours,
# [LEGACY]             total_duration_minutes=self.minutes,
# [LEGACY]             pilot1_name=self.pilot1_user.display_name,
# [LEGACY]             pilot2_name=pilot2_name,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         p1_res = (result or {}).get("pilot1_result") or {}
# [LEGACY]         p1_success = p1_res.get("success", False)
# [LEGACY] 
# [LEGACY]         if not p1_success:
# [LEGACY]             err = result.get("error") or p1_res.get("error") or "Unknown submission error from CrewCenter."
# [LEGACY]             await interaction.followup.send(f"Failed to submit PIREP: {err}", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         for item in self.children:
# [LEGACY]             item.disabled = True
# [LEGACY] 
# [LEGACY]         success_embed = discord.Embed(
# [LEGACY]             title="Fleet PIREP Filed Successfully",
# [LEGACY]             description=(
# [LEGACY]                 f"**{self.origin_icao}** -> **{self.destination_icao}** · **{self.registration}**\n"
# [LEGACY]                 f"Total Duration: **{self.duration_str}**\n\n"
# [LEGACY]                 f"Pilot 1: {self.pilot1_user.mention} ({p1_res.get('duration', self.duration_str)} credited)\n"
# [LEGACY]             ),
# [LEGACY]             color=discord.Color.green(),
# [LEGACY]         )
# [LEGACY]         if self.pilot2_user:
# [LEGACY]             p2_res = (result or {}).get("pilot2_result") or {}
# [LEGACY]             success_embed.description += (
# [LEGACY]                 f"Pilot 2: {self.pilot2_user.mention} ({p2_res.get('duration', 'N/A')} credited)\n"
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         await interaction.edit_original_response(content=None, embed=success_embed, view=self)
# [LEGACY] 
# [LEGACY]         if self.parent_view and self.parent_message:
# [LEGACY]             try:
# [LEGACY]                 for child in self.parent_view.children:
# [LEGACY]                     child.disabled = True
# [LEGACY]                 await self.parent_message.edit(view=self.parent_view)
# [LEGACY]             except Exception:
# [LEGACY]                 pass
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="Add Co-Pilot (50/50 Split)",
# [LEGACY]         style=discord.ButtonStyle.secondary,
# [LEGACY]         custom_id="btn_add_copilot_live_pirep",
# [LEGACY]     )
# [LEGACY]     async def add_copilot_button(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.pilot1_user.id:
# [LEGACY]             await interaction.response.send_message("Only the primary pilot can add a co-pilot.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         view = LivePirepUserSelectView(parent_confirmation=self)
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             content="Select your co-pilot from the dropdown below to split hours 50/50:",
# [LEGACY]             embed=None,
# [LEGACY]             view=view,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="Cancel",
# [LEGACY]         style=discord.ButtonStyle.danger,
# [LEGACY]         custom_id="btn_cancel_live_pirep",
# [LEGACY]     )
# [LEGACY]     async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         for item in self.children:
# [LEGACY]             item.disabled = True
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             content="PIREP filing cancelled.",
# [LEGACY]             embed=None,
# [LEGACY]             view=self,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class LivePirepUserSelectView(discord.ui.View):
# [LEGACY]     def __init__(self, parent_confirmation: LivePirepConfirmationView):
# [LEGACY]         super().__init__(timeout=300)
# [LEGACY]         self.parent = parent_confirmation
# [LEGACY] 
# [LEGACY]     @discord.ui.select(
# [LEGACY]         cls=discord.ui.UserSelect,
# [LEGACY]         placeholder="Select a co-pilot...",
# [LEGACY]         min_values=1,
# [LEGACY]         max_values=1,
# [LEGACY]     )
# [LEGACY]     async def select_user(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
# [LEGACY]         selected_user = select.values[0]
# [LEGACY]         if selected_user.id == self.parent.pilot1_user.id:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "You cannot select yourself as the co-pilot.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         self.parent.pilot2_user = selected_user
# [LEGACY]         embed = self.parent.build_confirmation_embed()
# [LEGACY]         await interaction.response.edit_message(content=None, embed=embed, view=self.parent)
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary)
# [LEGACY]     async def back_button(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         embed = self.parent.build_confirmation_embed()
# [LEGACY]         await interaction.response.edit_message(content=None, embed=embed, view=self.parent)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class StoppedFlightMonitor(commands.Cog):
# [LEGACY]     def __init__(self, bot):
# [LEGACY]         self.bot = bot
# [LEGACY]         self._registered_views = set()
# [LEGACY]         self._activity_cache = {}
# [LEGACY]         self._warned_status_logging_disabled = False
# [LEGACY]         self._warned_route_exhaustion_role_disabled = False
# [LEGACY]         self._status_log_initialized = False
# [LEGACY]         self._live_flight_trackers = {}
# [LEGACY]         self._flight_plan_cache = {}
# [LEGACY]         self.monitor_stopped_flights.start()
# [LEGACY] 
# [LEGACY]     def cog_unload(self):
# [LEGACY]         self.monitor_stopped_flights.cancel()
# [LEGACY] 
# [LEGACY]     @app_commands.command(
# [LEGACY]         name="setup_recovery_role",
# [LEGACY]         description="Post the opt-in panel for stopped-flight alert pings.",
# [LEGACY]     )
# [LEGACY]     @app_commands.checks.has_role(RECOVERY_ROLE_SETUP_AUTHORIZED_ROLE_ID)
# [LEGACY]     async def setup_recovery_role(self, interaction: discord.Interaction):
# [LEGACY]         guild = interaction.guild
# [LEGACY]         if guild is None or interaction.channel is None:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Run this command in a server text channel.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         role = guild.get_role(RECOVERY_PING_ROLE_ID)
# [LEGACY]         emoji = discord.utils.get(
# [LEGACY]             guild.emojis,
# [LEGACY]             name=RECOVERY_OPT_IN_EMOJI_NAME,
# [LEGACY]         )
# [LEGACY]         if role is None:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 f"The configured recovery alert role `{RECOVERY_PING_ROLE_ID}` "
# [LEGACY]                 "was not found in this server.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         bot_member = guild.me
# [LEGACY]         if (
# [LEGACY]             bot_member is None
# [LEGACY]             or not bot_member.guild_permissions.manage_roles
# [LEGACY]             or bot_member.top_role <= role
# [LEGACY]         ):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "I need Manage Roles permission, and my highest role must be "
# [LEGACY]                 "above the recovery alert role.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         if emoji is None or not emoji.available:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 f"The server custom emoji `:{RECOVERY_OPT_IN_EMOJI_NAME}:` "
# [LEGACY]                 "is unavailable.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         try:
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title=RECOVERY_PANEL_TITLE,
# [LEGACY]                 description=(
# [LEGACY]                     f"React with {emoji} to get the recovery alert role "
# [LEGACY]                     f"({role.mention}). Remove your reaction to opt out."
# [LEGACY]                 ),
# [LEGACY]                 color=discord.Color(QATAR_MAROON),
# [LEGACY]             )
# [LEGACY]             message = await interaction.channel.send(
# [LEGACY]                 embed=embed,
# [LEGACY]             )
# [LEGACY]             await message.add_reaction(emoji)
# [LEGACY]         except (discord.Forbidden, discord.HTTPException):
# [LEGACY]             log.exception(
# [LEGACY]                 "Could not publish stopped-flight recovery role panel."
# [LEGACY]             )
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "I couldn't post the opt-in message or add its reaction. "
# [LEGACY]                 "Check my channel permissions and try again.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Could not publish stopped-flight recovery role panel.")
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "I couldn't publish the recovery opt-in panel. Check the bot's "
# [LEGACY]                 "channel permissions and try again.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         await interaction.response.send_message(
# [LEGACY]             f"Recovery alert opt-in is set up in {interaction.channel.mention}.",
# [LEGACY]             ephemeral=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     @app_commands.command(
# [LEGACY]         name="track-flight",
# [LEGACY]         description="Get a live flight tracking DM with automatic updates and time to TOD (Zulu time).",
# [LEGACY]     )
# [LEGACY]     @app_commands.describe(
# [LEGACY]         registration="Aircraft registration (e.g. A7-BCB). If omitted, finds your active flight.",
# [LEGACY]     )
# [LEGACY]     async def track_flight(
# [LEGACY]         self,
# [LEGACY]         interaction: discord.Interaction,
# [LEGACY]         registration: Optional[str] = None,
# [LEGACY]     ):
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY] 
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if not manager or not ORG_ID:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "Live fleet tracking service is currently unavailable.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.exception("Could not retrieve live fleet snapshot for /track-flight")
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 f"Error querying live fleet: {exc}",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         positions = fleet_snapshot.to_positions_dict()
# [LEGACY]         schedules_by_aircraft = fleet_snapshot.schedules_by_aircraft
# [LEGACY] 
# [LEGACY]         matched_ac = None
# [LEGACY]         pilot_data = None
# [LEGACY] 
# [LEGACY]         if registration and registration.strip():
# [LEGACY]             reg_clean = registration.strip().upper().replace("-", "")
# [LEGACY]             matched_ac = next(
# [LEGACY]                 (
# [LEGACY]                     ac for ac in fleet_snapshot
# [LEGACY]                     if (ac.registration or "").upper().replace("-", "") == reg_clean
# [LEGACY]                     or (ac.registration or "").upper() == registration.strip().upper()
# [LEGACY]                 ),
# [LEGACY]                 None,
# [LEGACY]             )
# [LEGACY]             if matched_ac is None:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     f"Aircraft `{registration}` was not found in the live fleet.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY]         else:
# [LEGACY]             # Look up the caller's linked pilot account
# [LEGACY]             try:
# [LEGACY]                 pilot_ident = await self.bot.pilots_model.identify_pilot(interaction.user)
# [LEGACY]                 if pilot_ident and pilot_ident.get("success"):
# [LEGACY]                     pilot_data = pilot_ident.get("pilot_data")
# [LEGACY]                 if not pilot_data:
# [LEGACY]                     pilot_data = await self.bot.pilots_model.get_pilot_by_discord_id(
# [LEGACY]                         str(interaction.user.id)
# [LEGACY]                     )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Could not look up pilot for /track-flight")
# [LEGACY]                 pilot_data = None
# [LEGACY] 
# [LEGACY]             if not pilot_data:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "No linked pilot profile was found for your Discord account. "
# [LEGACY]                     "Please specify an aircraft registration (e.g. `/track-flight registration:A7-BCB`).",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             if_user_id = str(pilot_data.get("ifuserid") or "").strip()
# [LEGACY] 
# [LEGACY]             # Search fleet for an active aircraft piloted by this user
# [LEGACY]             for ac in fleet_snapshot:
# [LEGACY]                 ac_pos = positions.get(ac.aircraft_id)
# [LEGACY]                 last_pilot = str(getattr(ac, "last_pilot_id", "") or (_get(ac_pos, "last_pilot_id") if ac_pos else "") or "").strip()
# [LEGACY]                 if if_user_id and last_pilot == if_user_id:
# [LEGACY]                     matched_ac = ac
# [LEGACY]                     break
# [LEGACY] 
# [LEGACY]                 # Also check active schedule crew
# [LEGACY]                 for s in schedules_by_aircraft.get(ac.aircraft_id, []):
# [LEGACY]                     crew = _crew_members(s)
# [LEGACY]                     if any(str(_crew_user_id(m) or "").strip() == if_user_id for m in crew):
# [LEGACY]                         matched_ac = ac
# [LEGACY]                         break
# [LEGACY]                 if matched_ac:
# [LEGACY]                     break
# [LEGACY] 
# [LEGACY]             if matched_ac is None:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "No active flight was detected for your account. "
# [LEGACY]                     "Please specify an aircraft registration (e.g. `/track-flight registration:A7-BCB`).",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]         target_aircraft_id = matched_ac.aircraft_id
# [LEGACY]         target_registration = matched_ac.registration
# [LEGACY]         pos = positions.get(target_aircraft_id)
# [LEGACY] 
# [LEGACY]         ac_schedules = schedules_by_aircraft.get(target_aircraft_id, [])
# [LEGACY]         active_sched = next(
# [LEGACY]             (s for s in ac_schedules if _status(s) == IN_FLIGHT_SCHEDULE_STATUS),
# [LEGACY]             None,
# [LEGACY]         )
# [LEGACY]         if active_sched is None and ac_schedules:
# [LEGACY]             active_sched = ac_schedules[0]
# [LEGACY]         if active_sched is None:
# [LEGACY]             active_sched = {
# [LEGACY]                 "id": target_aircraft_id,
# [LEGACY]                 "aircraft_id": target_aircraft_id,
# [LEGACY]                 "callsign": target_registration,
# [LEGACY]                 "origin_icao": "???",
# [LEGACY]                 "destination_icao": "???",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         pos_state = int(_get(pos, "state", -1)) if pos else -1
# [LEGACY]         is_ground = bool(_get(pos, "is_on_ground", False)) if pos else False
# [LEGACY]         spd = float(_get(pos, "speed", 0.0)) if pos else 0.0
# [LEGACY] 
# [LEGACY]         if pos_state == STOPPED_POSITION_STATE or (not is_ground and spd < 30 and pos_state != 1):
# [LEGACY]             flight_status = "STOPPED"
# [LEGACY]         elif is_ground and spd < 30:
# [LEGACY]             flight_status = "LANDED"
# [LEGACY]         else:
# [LEGACY]             flight_status = "ENROUTE"
# [LEGACY] 
# [LEGACY]         target_pilot = pilot_data
# [LEGACY]         if not target_pilot:
# [LEGACY]             crew = _crew_members(active_sched)
# [LEGACY]             pilot_id_candidate = _crew_user_id(crew[0]) if crew else str(_get(pos, "last_pilot_id") or "").strip()
# [LEGACY]             if pilot_id_candidate:
# [LEGACY]                 try:
# [LEGACY]                     target_pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(pilot_id_candidate)
# [LEGACY]                 except Exception:
# [LEGACY]                     target_pilot = None
# [LEGACY] 
# [LEGACY]         v2_flight_id = str(_get(pos, "v2_flight_id") or getattr(matched_ac, "v2_flight_id", "") or "").strip()
# [LEGACY]         step_climbs = None
# [LEGACY]         fpl_items = []
# [LEGACY]         if v2_flight_id and flight_status == "ENROUTE" and pos:
# [LEGACY]             fpl_items = await self._get_flight_plan_items(v2_flight_id)
# [LEGACY]             if fpl_items:
# [LEGACY]                 step_climbs = _parse_step_climbs_from_flight_plan(
# [LEGACY]                     fpl_items,
# [LEGACY]                     float(_get(pos, "altitude", 0.0) or 0.0),
# [LEGACY]                     float(_get(pos, "latitude", 0.0) or 0.0),
# [LEGACY]                     float(_get(pos, "longitude", 0.0) or 0.0),
# [LEGACY]                     float(_get(pos, "speed", 0.0) or 0.0),
# [LEGACY]                 )
# [LEGACY]             else:
# [LEGACY]                 step_climbs = []
# [LEGACY] 
# [LEGACY]         target_destination = str(_get(active_sched, "destination_icao") or "").strip().upper()
# [LEGACY]         dist_nm, eta_m = _flight_progress(self.bot, pos, target_destination)
# [LEGACY]         is_approach = (eta_m is not None and eta_m <= 40) or (dist_nm is not None and dist_nm <= 150)
# [LEGACY] 
# [LEGACY]         map_file = await self._generate_flight_map_file(
# [LEGACY]             schedule=active_sched,
# [LEGACY]             position=pos,
# [LEGACY]             flight_plan_items=fpl_items,
# [LEGACY]             registration=target_registration,
# [LEGACY]             focus_approach=is_approach,
# [LEGACY]         )
# [LEGACY]         has_map = map_file is not None
# [LEGACY] 
# [LEGACY]         embed = self._build_live_flight_embed(
# [LEGACY]             registration=target_registration,
# [LEGACY]             schedule=active_sched,
# [LEGACY]             position=pos,
# [LEGACY]             status=flight_status,
# [LEGACY]             pilot=target_pilot,
# [LEGACY]             step_climbs=step_climbs,
# [LEGACY]             has_map=has_map,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         completed_view = None
# [LEGACY]         if flight_status == "LANDED":
# [LEGACY]             completed_view = LiveFlightCompletedView(
# [LEGACY]                 bot=self.bot,
# [LEGACY]                 registration=target_registration,
# [LEGACY]                 schedule=active_sched,
# [LEGACY]                 pilot_discord_id=interaction.user.id,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             if map_file:
# [LEGACY]                 msg = await interaction.user.send(embed=embed, file=map_file, view=completed_view)
# [LEGACY]             else:
# [LEGACY]                 msg = await interaction.user.send(embed=embed, view=completed_view)
# [LEGACY]         except discord.Forbidden:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "Could not send you a direct message. Please check your Discord privacy "
# [LEGACY]                 "settings to allow direct messages from server members.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         now_ts = int(_utcnow().timestamp())
# [LEGACY]         tracker_data = {
# [LEGACY]             "schedule_id": str(_get(active_sched, "id") or target_aircraft_id),
# [LEGACY]             "aircraft_id": str(target_aircraft_id),
# [LEGACY]             "registration": str(target_registration),
# [LEGACY]             "discord_user_id": str(interaction.user.id),
# [LEGACY]             "channel_id": str(msg.channel.id),
# [LEGACY]             "message_id": str(msg.id),
# [LEGACY]             "origin_icao": str(_get(active_sched, "origin_icao") or ""),
# [LEGACY]             "destination_icao": str(_get(active_sched, "destination_icao") or ""),
# [LEGACY]             "callsign": str(_get(active_sched, "callsign") or target_registration),
# [LEGACY]             "status": "enroute",
# [LEGACY]             "v2_flight_id": v2_flight_id,
# [LEGACY]             "last_map_ts": now_ts if has_map else 0,
# [LEGACY]             "has_map": has_map,
# [LEGACY]             "is_approach": is_approach,
# [LEGACY]         }
# [LEGACY]         if not hasattr(self, "_live_flight_trackers"):
# [LEGACY]             self._live_flight_trackers = {}
# [LEGACY]         self._live_flight_trackers[str(target_aircraft_id)] = tracker_data
# [LEGACY] 
# [LEGACY]         model = getattr(self.bot, "stopped_flight_model", None)
# [LEGACY]         if model and hasattr(model, "save_live_flight_tracker"):
# [LEGACY]             res = model.save_live_flight_tracker(**tracker_data)
# [LEGACY]             if asyncio.iscoroutine(res):
# [LEGACY]                 await res
# [LEGACY] 
# [LEGACY]         callsign_str = str(_get(active_sched, "callsign") or target_registration)
# [LEGACY]         await interaction.followup.send(
# [LEGACY]             f"Sent live flight tracker for **{target_registration}** ({callsign_str}) "
# [LEGACY]             "to your DMs! It will update automatically every ~2 minutes.",
# [LEGACY]             ephemeral=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     @track_flight.autocomplete("registration")
# [LEGACY]     async def track_flight_registration_autocomplete(
# [LEGACY]         self,
# [LEGACY]         interaction: discord.Interaction,
# [LEGACY]         current: str,
# [LEGACY]     ) -> list[app_commands.Choice[str]]:
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if not manager or not ORG_ID:
# [LEGACY]             return []
# [LEGACY]         try:
# [LEGACY]             fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
# [LEGACY]             choices = []
# [LEGACY]             curr_clean = current.strip().upper().replace("-", "")
# [LEGACY]             for ac in fleet_snapshot:
# [LEGACY]                 reg = ac.registration or ""
# [LEGACY]                 reg_clean = reg.upper().replace("-", "")
# [LEGACY]                 if not curr_clean or curr_clean in reg_clean:
# [LEGACY]                     status_desc = ac.formatted_status or "Available"
# [LEGACY]                     label = f"{reg} ({status_desc})"[:100]
# [LEGACY]                     choices.append(app_commands.Choice(name=label, value=reg))
# [LEGACY]                     if len(choices) >= 25:
# [LEGACY]                         break
# [LEGACY]             return choices
# [LEGACY]         except Exception:
# [LEGACY]             return []
# [LEGACY] 
# [LEGACY]     @commands.Cog.listener()
# [LEGACY]     async def on_raw_reaction_add(self, payload):
# [LEGACY]         await self._handle_recovery_role_reaction(payload, add_role=True)
# [LEGACY] 
# [LEGACY]     @commands.Cog.listener()
# [LEGACY]     async def on_raw_reaction_remove(self, payload):
# [LEGACY]         await self._handle_recovery_role_reaction(payload, add_role=False)
# [LEGACY] 
# [LEGACY]     async def _handle_recovery_role_reaction(self, payload, add_role):
# [LEGACY]         bot_user = self.bot.user
# [LEGACY]         if bot_user and int(payload.user_id) == int(bot_user.id):
# [LEGACY]             return
# [LEGACY]         if payload.guild_id is None:
# [LEGACY]             return
# [LEGACY]         guild = self.bot.get_guild(int(payload.guild_id))
# [LEGACY]         if guild is None:
# [LEGACY]             return
# [LEGACY]         emoji_id = getattr(payload.emoji, "id", None)
# [LEGACY]         emoji = discord.utils.get(
# [LEGACY]             guild.emojis,
# [LEGACY]             name=RECOVERY_OPT_IN_EMOJI_NAME,
# [LEGACY]         )
# [LEGACY]         if emoji is None or str(emoji_id or "") != str(emoji.id):
# [LEGACY]             return
# [LEGACY]         channel = self.bot.get_channel(int(payload.channel_id))
# [LEGACY]         if channel is None:
# [LEGACY]             try:
# [LEGACY]                 channel = await self.bot.fetch_channel(int(payload.channel_id))
# [LEGACY]             except (discord.Forbidden, discord.HTTPException):
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not access channel %s for recovery role reaction.",
# [LEGACY]                     payload.channel_id,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY]         try:
# [LEGACY]             message = await channel.fetch_message(int(payload.message_id))
# [LEGACY]         except (discord.NotFound, discord.Forbidden, discord.HTTPException):
# [LEGACY]             log.exception(
# [LEGACY]                 "Could not inspect message %s for recovery role reaction.",
# [LEGACY]                 payload.message_id,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         if (
# [LEGACY]             not bot_user
# [LEGACY]             or str(message.author.id) != str(bot_user.id)
# [LEGACY]             or not any(
# [LEGACY]                 embed.title == RECOVERY_PANEL_TITLE
# [LEGACY]                 and f"<@&{RECOVERY_PING_ROLE_ID}>" in (embed.description or "")
# [LEGACY]                 for embed in message.embeds
# [LEGACY]             )
# [LEGACY]         ):
# [LEGACY]             return
# [LEGACY]         role = guild.get_role(RECOVERY_PING_ROLE_ID)
# [LEGACY]         if role is None:
# [LEGACY]             log.error(
# [LEGACY]                 "Recovery opt-in role %s is not available in guild %s.",
# [LEGACY]                 RECOVERY_PING_ROLE_ID,
# [LEGACY]                 guild.id,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         member = getattr(payload, "member", None) if add_role else None
# [LEGACY]         if member is None and guild:
# [LEGACY]             try:
# [LEGACY]                 member = await guild.fetch_member(int(payload.user_id))
# [LEGACY]             except discord.NotFound:
# [LEGACY]                 return
# [LEGACY]             except discord.HTTPException:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not fetch member %s for recovery role reaction.",
# [LEGACY]                     payload.user_id,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY]         if member is None or member.bot:
# [LEGACY]             return
# [LEGACY]         try:
# [LEGACY]             if add_role:
# [LEGACY]                 await member.add_roles(
# [LEGACY]                     role,
# [LEGACY]                     reason="Opted in to stopped-flight recovery alerts",
# [LEGACY]                 )
# [LEGACY]             else:
# [LEGACY]                 await member.remove_roles(
# [LEGACY]                     role,
# [LEGACY]                     reason="Opted out of stopped-flight recovery alerts",
# [LEGACY]                 )
# [LEGACY]         except (discord.Forbidden, discord.HTTPException):
# [LEGACY]             log.exception(
# [LEGACY]                 "Could not %s recovery alert role for member %s.",
# [LEGACY]                 "add" if add_role else "remove",
# [LEGACY]                 payload.user_id,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     @tasks.loop(minutes=POLL_INTERVAL_MINUTES)
# [LEGACY]     async def monitor_stopped_flights(self):
# [LEGACY]         if not ORG_ID:
# [LEGACY]             log.error("IF_ORGANIZATION_ID is not configured; stopped-flight monitoring is disabled.")
# [LEGACY]             return
# [LEGACY]         if not all((GUILD_ID, STAFF_CHANNEL_ID, FLEET_ROLE_ID, EXECUTIVE_ROLE_ID)):
# [LEGACY]             log.error(
# [LEGACY]                 "Stopped-flight monitoring requires guild, staff, and "
# [LEGACY]                 "fleet and Executive role IDs."
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         model = getattr(self.bot, "stopped_flight_model", None)
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if model is None or manager is None:
# [LEGACY]             log.error("Stopped-flight monitoring requires database and Live API services.")
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             await model.ensure_tables()
# [LEGACY]             await self._register_active_views(model)
# [LEGACY]             if not getattr(self, "_live_flight_trackers_loaded", False):
# [LEGACY]                 if hasattr(model, "get_active_live_flight_trackers"):
# [LEGACY]                     self._live_flight_trackers = await model.get_active_live_flight_trackers()
# [LEGACY]                 self._live_flight_trackers_loaded = True
# [LEGACY]             # Query LiveFleetService for consolidated fleet, schedules, and positions
# [LEGACY]             fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
# [LEGACY]             schedules = fleet_snapshot.all_schedules
# [LEGACY]             schedules_by_aircraft = fleet_snapshot.schedules_by_aircraft
# [LEGACY]             positions = fleet_snapshot.to_positions_dict()
# [LEGACY]             fleet = (
# [LEGACY]                 getattr(fleet_snapshot, "fleet_list", None)
# [LEGACY]                 or list(fleet_snapshot)
# [LEGACY]                 or []
# [LEGACY]             )
# [LEGACY]             registrations = {
# [LEGACY]                 ac.aircraft_id: ac.registration
# [LEGACY]                 for ac in fleet_snapshot
# [LEGACY]             }
# [LEGACY]             for ac in fleet_snapshot:
# [LEGACY]                 await model.sync_route_availability(
# [LEGACY]                     ac.aircraft_id,
# [LEGACY]                     ac.registration,
# [LEGACY]                     ac.has_active_routes,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY] 
# [LEGACY]                 active = [
# [LEGACY]                     schedule
# [LEGACY]                     for schedule in schedules
# [LEGACY]                     if _status(schedule) == IN_FLIGHT_SCHEDULE_STATUS
# [LEGACY]                 ]
# [LEGACY]                 processed_aircraft = set()
# [LEGACY]                 for schedule in active:
# [LEGACY]                     aircraft_id = str(_get(schedule, "aircraft_id") or "")
# [LEGACY]                     schedule_id = str(_get(schedule, "id") or "")
# [LEGACY]                     if not aircraft_id or not schedule_id:
# [LEGACY]                         continue
# [LEGACY]                     if not _crew_members(schedule):
# [LEGACY]                         existing = await model.get_incident(schedule_id)
# [LEGACY]                         if not existing:
# [LEGACY]                             continue
# [LEGACY]                     try:
# [LEGACY]                         position = positions.get(aircraft_id)
# [LEGACY]                         if position is None:
# [LEGACY]                             position = await client.get_aircraft_position(aircraft_id)
# [LEGACY]                             positions[aircraft_id] = position
# [LEGACY]                         await self._process_schedule(
# [LEGACY]                             client,
# [LEGACY]                             model,
# [LEGACY]                             schedule,
# [LEGACY]                             position,
# [LEGACY]                             registrations.get(aircraft_id, "Unknown aircraft"),
# [LEGACY]                         )
# [LEGACY]                         processed_aircraft.add(aircraft_id)
# [LEGACY]                     except Exception:
# [LEGACY]                         log.exception(
# [LEGACY]                             "Stopped-flight monitoring failed for schedule %s",
# [LEGACY]                             schedule_id,
# [LEGACY]                         )
# [LEGACY]                 for aircraft_id, position in positions.items():
# [LEGACY]                     if aircraft_id in processed_aircraft:
# [LEGACY]                         continue
# [LEGACY]                     try:
# [LEGACY]                         state = int(_get(position, "state", -1))
# [LEGACY]                     except (TypeError, ValueError):
# [LEGACY]                         continue
# [LEGACY]                     if state != STOPPED_POSITION_STATE:
# [LEGACY]                         continue
# [LEGACY]                     aircraft_schedules = schedules_by_aircraft.get(aircraft_id, [])
# [LEGACY]                     schedule = None
# [LEGACY]                     # Prefer the schedule already associated with an incident,
# [LEGACY]                     # so its stopped timer survives changes to schedule status.
# [LEGACY]                     for candidate in aircraft_schedules:
# [LEGACY]                         candidate_id = str(_get(candidate, "id") or "")
# [LEGACY]                         if not candidate_id:
# [LEGACY]                             continue
# [LEGACY]                         incident = await model.get_incident(candidate_id)
# [LEGACY]                         if incident and incident.get("lifecycle") != "claimed":
# [LEGACY]                             schedule = candidate
# [LEGACY]                             break
# [LEGACY]                     # For a newly detected STOPPED aircraft, choose the current
# [LEGACY]                     # route using schedule details only; STOPPED position state
# [LEGACY]                     # above is the detection gate, not IN_FLIGHT schedule status.
# [LEGACY]                     if schedule is None:
# [LEGACY]                         schedule = _status_schedule(
# [LEGACY]                             "STOPPED IN AIR",
# [LEGACY]                             aircraft_schedules,
# [LEGACY]                         )
# [LEGACY]                     if schedule is None:
# [LEGACY]                         # A STOPPED position is authoritative even if IF has
# [LEGACY]                         # marked the corresponding schedule terminal. Use its
# [LEGACY]                         # latest route record to create and track the incident.
# [LEGACY]                         schedule = next(
# [LEGACY]                             (
# [LEGACY]                                 candidate
# [LEGACY]                                 for candidate in reversed(
# [LEGACY]                                     sorted(aircraft_schedules, key=_sequence)
# [LEGACY]                                 )
# [LEGACY]                                 if _get(candidate, "id")
# [LEGACY]                                 and _get(candidate, "origin_icao")
# [LEGACY]                                 and _get(candidate, "destination_icao")
# [LEGACY]                             ),
# [LEGACY]                             None,
# [LEGACY]                         )
# [LEGACY]                     if schedule is None:
# [LEGACY]                         log.warning(
# [LEGACY]                             "Aircraft %s is STOPPED airborne, but IF Live returned "
# [LEGACY]                             "no usable schedule for recovery tracking.",
# [LEGACY]                             aircraft_id,
# [LEGACY]                         )
# [LEGACY]                         continue
# [LEGACY]                     try:
# [LEGACY]                         await self._process_schedule(
# [LEGACY]                             client,
# [LEGACY]                             model,
# [LEGACY]                             schedule,
# [LEGACY]                             position,
# [LEGACY]                             registrations.get(aircraft_id, "Unknown aircraft"),
# [LEGACY]                         )
# [LEGACY]                     except Exception:
# [LEGACY]                         log.exception(
# [LEGACY]                             "Stopped-flight monitoring failed for stopped aircraft %s schedule %s",
# [LEGACY]                             aircraft_id,
# [LEGACY]                             str(_get(schedule, "id") or ""),
# [LEGACY]                         )
# [LEGACY]                 await self._close_inactive_incidents(model, positions)
# [LEGACY]                 await self._send_route_exhaustion_alerts(
# [LEGACY]                     client,
# [LEGACY]                     model,
# [LEGACY]                     schedules_by_aircraft,
# [LEGACY]                 )
# [LEGACY]                 await self._log_fleet_status_changes(
# [LEGACY]                     client,
# [LEGACY]                     model,
# [LEGACY]                     fleet,
# [LEGACY]                     schedules_by_aircraft,
# [LEGACY]                     position_cache=positions,
# [LEGACY]                 )
# [LEGACY]                 await self._update_live_flight_trackers(
# [LEGACY]                     client,
# [LEGACY]                     model,
# [LEGACY]                     fleet,
# [LEGACY]                     positions,
# [LEGACY]                     schedules_by_aircraft,
# [LEGACY]                 )
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Stopped-flight monitoring cycle failed.")
# [LEGACY] 
# [LEGACY]     @monitor_stopped_flights.before_loop
# [LEGACY]     async def before_monitor_stopped_flights(self):
# [LEGACY]         await self.bot.wait_until_ready()
# [LEGACY] 
# [LEGACY]     async def _send_route_exhaustion_alerts(
# [LEGACY]         self,
# [LEGACY]         client,
# [LEGACY]         model,
# [LEGACY]         schedules_by_aircraft=None,
# [LEGACY]     ):
# [LEGACY]         if not ROUTE_EXHAUSTION_CHANNEL_ID:
# [LEGACY]             log.error("Route exhaustion alerts require a channel ID.")
# [LEGACY]             return
# [LEGACY]         if (
# [LEGACY]             not ROUTE_EXHAUSTION_ROLE_ID
# [LEGACY]             and not self._warned_route_exhaustion_role_disabled
# [LEGACY]         ):
# [LEGACY]             log.warning(
# [LEGACY]                 "ROUTE_EXHAUSTION_ROLE_ID is not configured; route-exhaustion "
# [LEGACY]                 "alerts will be posted without a role mention."
# [LEGACY]             )
# [LEGACY]             self._warned_route_exhaustion_role_disabled = True
# [LEGACY]         pending = await model.list_pending_route_exhaustion_alerts()
# [LEGACY]         for aircraft in pending:
# [LEGACY]             try:
# [LEGACY]                 try:
# [LEGACY]                     recent_flights = await self._recent_aircraft_flight_count(
# [LEGACY]                         client,
# [LEGACY]                         str(aircraft["aircraft_id"]),
# [LEGACY]                         (schedules_by_aircraft or {}).get(
# [LEGACY]                             str(aircraft["aircraft_id"]),
# [LEGACY]                             [],
# [LEGACY]                         ),
# [LEGACY]                     )
# [LEGACY]                     if recent_flights is None:
# [LEGACY]                         demand_label = "Demand unknown"
# [LEGACY]                     else:
# [LEGACY]                         demand_level = _demand_level(recent_flights)
# [LEGACY]                         flight_word = "flight" if recent_flights == 1 else "flights"
# [LEGACY]                         flight_count_label = (
# [LEGACY]                             "11+"
# [LEGACY]                             if recent_flights >= MAX_DEMAND_COUNT_BEFORE_CAPPING
# [LEGACY]                             else str(recent_flights)
# [LEGACY]                         )
# [LEGACY]                         demand_label = (
# [LEGACY]                             f"{demand_level} Demand · {flight_count_label} "
# [LEGACY]                             f"{flight_word} in 7 days"
# [LEGACY]                         )
# [LEGACY]                 except Exception:
# [LEGACY]                     log.exception(
# [LEGACY]                         "Could not determine recent demand for aircraft %s",
# [LEGACY]                         aircraft["aircraft_id"],
# [LEGACY]                     )
# [LEGACY]                     demand_label = "Demand unknown"
# [LEGACY] 
# [LEGACY]                 channel = self.bot.get_channel(ROUTE_EXHAUSTION_CHANNEL_ID)
# [LEGACY]                 if channel is None:
# [LEGACY]                     channel = await self.bot.fetch_channel(
# [LEGACY]                         ROUTE_EXHAUSTION_CHANNEL_ID
# [LEGACY]                     )
# [LEGACY]                 await channel.send(
# [LEGACY]                     (
# [LEGACY]                         f"<@&{ROUTE_EXHAUSTION_ROLE_ID}> "
# [LEGACY]                         if ROUTE_EXHAUSTION_ROLE_ID
# [LEGACY]                         else ""
# [LEGACY]                     )
# [LEGACY]                     + f"**Scheduled routes finished "
# [LEGACY]                     f"for {aircraft['registration']} · ({demand_label}).** "
# [LEGACY]                     "Please add more routes.",
# [LEGACY]                     allowed_mentions=discord.AllowedMentions(
# [LEGACY]                         roles=bool(ROUTE_EXHAUSTION_ROLE_ID)
# [LEGACY]                     ),
# [LEGACY]                 )
# [LEGACY]                 await model.mark_route_exhaustion_alert_sent(
# [LEGACY]                     aircraft["aircraft_id"]
# [LEGACY]                 )
# [LEGACY]             except (discord.Forbidden, discord.HTTPException):
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not post route exhaustion alert for aircraft %s",
# [LEGACY]                     aircraft["aircraft_id"],
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]     async def _recent_aircraft_flight_count(
# [LEGACY]         self,
# [LEGACY]         client,
# [LEGACY]         aircraft_id,
# [LEGACY]         schedules=None,
# [LEGACY]     ):
# [LEGACY]         cutoff = _utcnow() - timedelta(days=DEMAND_HISTORY_DAYS)
# [LEGACY]         count = 0
# [LEGACY]         unparseable_flight_found = False
# [LEGACY]         try:
# [LEGACY]             for page_number in range(1, MAX_DEMAND_HISTORY_PAGES + 1):
# [LEGACY]                 page = await client.list_aircraft_flights(
# [LEGACY]                     aircraft_id,
# [LEGACY]                     page=page_number,
# [LEGACY]                     page_size=FLIGHT_HISTORY_PAGE_SIZE,
# [LEGACY]                 )
# [LEGACY]                 flights = _get(page, "items")
# [LEGACY]                 if not isinstance(flights, list):
# [LEGACY]                     raise RuntimeError(
# [LEGACY]                         f"Infinite Flight returned invalid flight history for {aircraft_id}"
# [LEGACY]                     )
# [LEGACY]                 if not flights:
# [LEGACY]                     if unparseable_flight_found:
# [LEGACY]                         raise RuntimeError(
# [LEGACY]                             f"Infinite Flight returned flight records without usable "
# [LEGACY]                             f"timestamps for aircraft {aircraft_id}"
# [LEGACY]                         )
# [LEGACY]                     return count
# [LEGACY] 
# [LEGACY]                 older_flight_found = False
# [LEGACY]                 for flight in flights:
# [LEGACY]                     created = _flight_timestamp(flight)
# [LEGACY]                     if created is None:
# [LEGACY]                         unparseable_flight_found = True
# [LEGACY]                         continue
# [LEGACY]                     if created < cutoff:
# [LEGACY]                         older_flight_found = True
# [LEGACY]                         continue
# [LEGACY]                     count += 1
# [LEGACY]                     if count >= MAX_DEMAND_COUNT_BEFORE_CAPPING:
# [LEGACY]                         return MAX_DEMAND_COUNT_BEFORE_CAPPING
# [LEGACY] 
# [LEGACY]                 if older_flight_found or page_number >= int(
# [LEGACY]                     _get(page, "total_pages", 0) or 0
# [LEGACY]                 ):
# [LEGACY]                     if (
# [LEGACY]                         unparseable_flight_found
# [LEGACY]                         and count < MAX_DEMAND_COUNT_BEFORE_CAPPING
# [LEGACY]                     ):
# [LEGACY]                         raise RuntimeError(
# [LEGACY]                             f"Could not determine whether all flights occurred within "
# [LEGACY]                             f"the last {DEMAND_HISTORY_DAYS} days for aircraft {aircraft_id}"
# [LEGACY]                         )
# [LEGACY]                     return count
# [LEGACY] 
# [LEGACY]             raise RuntimeError(
# [LEGACY]                 f"Could not determine seven-day flight count for aircraft {aircraft_id} "
# [LEGACY]                 f"within {MAX_DEMAND_HISTORY_PAGES} pages"
# [LEGACY]             )
# [LEGACY]         except (
# [LEGACY]             IFLiveError,
# [LEGACY]             aiohttp.ClientError,
# [LEGACY]             asyncio.TimeoutError,
# [LEGACY]             RuntimeError,
# [LEGACY]         ) as exc:
# [LEGACY]             schedule_count = _recent_schedule_flight_count(schedules, cutoff)
# [LEGACY]             if schedule_count is not None:
# [LEGACY]                 log.warning(
# [LEGACY]                     "Using completed schedule history for demand on aircraft %s "
# [LEGACY]                     "because flight history was unavailable: %s",
# [LEGACY]                     aircraft_id,
# [LEGACY]                     exc,
# [LEGACY]                 )
# [LEGACY]                 return schedule_count
# [LEGACY]             raise
# [LEGACY] 
# [LEGACY]     async def _log_fleet_status_changes(
# [LEGACY]         self,
# [LEGACY]         client,
# [LEGACY]         model,
# [LEGACY]         fleet,
# [LEGACY]         schedules_by_aircraft,
# [LEGACY]         position_cache=None,
# [LEGACY]     ):
# [LEGACY]         if not STATUS_LOG_CHANNEL_ID:
# [LEGACY]             if not self._warned_status_logging_disabled:
# [LEGACY]                 log.warning(
# [LEGACY]                     "Aircraft status logging is disabled; set "
# [LEGACY]                     "AIRCRAFT_STATUS_LOG_CHANNEL_ID to enable it."
# [LEGACY]                 )
# [LEGACY]                 self._warned_status_logging_disabled = True
# [LEGACY]             return {}
# [LEGACY] 
# [LEGACY]         if not await model.has_aircraft_status_table():
# [LEGACY]             log.error(
# [LEGACY]                 "Aircraft status logging is disabled because "
# [LEGACY]                 "if_aircraft_status_logs is missing; apply "
# [LEGACY]                 "database/stopped_flight_monitor_mysql_schema.sql."
# [LEGACY]             )
# [LEGACY]             return {}
# [LEGACY] 
# [LEGACY]         previous_statuses = await model.get_aircraft_statuses()
# [LEGACY]         previous_by_reg = {}
# [LEGACY]         if hasattr(model, "get_aircraft_statuses_by_reg"):
# [LEGACY]             try:
# [LEGACY]                 previous_by_reg = await model.get_aircraft_statuses_by_reg()
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Could not load previous aircraft statuses by registration.")
# [LEGACY] 
# [LEGACY]         current_statuses = {}
# [LEGACY]         reg_to_aid = {}
# [LEGACY]         positions = position_cache if position_cache is not None else {}
# [LEGACY]         expected_aircraft_ids = {
# [LEGACY]             str(_get(aircraft, "id") or _get(aircraft, "aircraft_id") or "")
# [LEGACY]             for aircraft in fleet or []
# [LEGACY]             if _get(aircraft, "id") or _get(aircraft, "aircraft_id")
# [LEGACY]         }
# [LEGACY]         for aircraft in fleet or []:
# [LEGACY]             aircraft_id = str(_get(aircraft, "id") or _get(aircraft, "aircraft_id") or "")
# [LEGACY]             if not aircraft_id:
# [LEGACY]                 continue
# [LEGACY]             position = positions.get(aircraft_id)
# [LEGACY]             if position is None:
# [LEGACY]                 try:
# [LEGACY]                     position = await client.get_aircraft_position(aircraft_id)
# [LEGACY]                 except Exception:
# [LEGACY]                     log.exception(
# [LEGACY]                         "Could not load position for aircraft status log %s",
# [LEGACY]                         aircraft_id,
# [LEGACY]                     )
# [LEGACY]                     continue
# [LEGACY]                 positions[aircraft_id] = position
# [LEGACY]             registration = str(
# [LEGACY]                 _get(aircraft, "registration") or "Unknown aircraft"
# [LEGACY]             )
# [LEGACY]             norm_reg = registration.replace("-", "").strip().upper()
# [LEGACY]             prev_status = previous_statuses.get(aircraft_id)
# [LEGACY]             if prev_status is None and norm_reg in previous_by_reg:
# [LEGACY]                 prev_status = previous_by_reg[norm_reg]
# [LEGACY] 
# [LEGACY]             status_text = _aircraft_status_text(
# [LEGACY]                 self.bot,
# [LEGACY]                 position,
# [LEGACY]                 schedules_by_aircraft.get(aircraft_id, []),
# [LEGACY]                 previous_status=prev_status,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             if not norm_reg or norm_reg == "UNKNOWNAIRCRAFT":
# [LEGACY]                 current_statuses[aircraft_id] = (registration, status_text)
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             if norm_reg not in reg_to_aid:
# [LEGACY]                 reg_to_aid[norm_reg] = aircraft_id
# [LEGACY]                 current_statuses[aircraft_id] = (registration, status_text)
# [LEGACY]             else:
# [LEGACY]                 existing_aid = reg_to_aid[norm_reg]
# [LEGACY]                 _, existing_status = current_statuses[existing_aid]
# [LEGACY]                 if _status_priority(status_text) > _status_priority(existing_status):
# [LEGACY]                     del current_statuses[existing_aid]
# [LEGACY]                     reg_to_aid[norm_reg] = aircraft_id
# [LEGACY]                     current_statuses[aircraft_id] = (registration, status_text)
# [LEGACY] 
# [LEGACY]         if not getattr(self, "_status_log_initialized", False):
# [LEGACY]             for aircraft_id, (registration, status_text) in current_statuses.items():
# [LEGACY]                 await model.set_aircraft_status(
# [LEGACY]                     aircraft_id,
# [LEGACY]                     registration,
# [LEGACY]                     status_text,
# [LEGACY]                 )
# [LEGACY]             if current_statuses or not expected_aircraft_ids:
# [LEGACY]                 self._status_log_initialized = True
# [LEGACY]                 if expected_aircraft_ids.issubset(current_statuses):
# [LEGACY]                     log.info(
# [LEGACY]                         "Established the initial aircraft status baseline for %s "
# [LEGACY]                         "aircraft; startup status messages were suppressed.",
# [LEGACY]                         len(current_statuses),
# [LEGACY]                     )
# [LEGACY]                 else:
# [LEGACY]                     log.warning(
# [LEGACY]                         "Established a partial aircraft status baseline (%s of %s "
# [LEGACY]                         "positions). Aircraft first seen on later polls will be logged.",
# [LEGACY]                         len(current_statuses),
# [LEGACY]                         len(expected_aircraft_ids),
# [LEGACY]                     )
# [LEGACY]             elif expected_aircraft_ids:
# [LEGACY]                 log.warning(
# [LEGACY]                     "Could not establish an aircraft status baseline: no positions "
# [LEGACY]                     "were available from %s aircraft.",
# [LEGACY]                     len(expected_aircraft_ids),
# [LEGACY]                 )
# [LEGACY]             return positions
# [LEGACY] 
# [LEGACY]         changed = []
# [LEGACY]         for aircraft_id, (registration, status_text) in current_statuses.items():
# [LEGACY]             norm_reg = registration.replace("-", "").strip().upper()
# [LEGACY]             prev_status = previous_statuses.get(aircraft_id)
# [LEGACY]             if prev_status is None and norm_reg in previous_by_reg:
# [LEGACY]                 prev_status = previous_by_reg[norm_reg]
# [LEGACY]             if prev_status is None or prev_status != status_text:
# [LEGACY]                 changed.append((aircraft_id, registration, status_text))
# [LEGACY]         if not changed:
# [LEGACY]             return positions
# [LEGACY] 
# [LEGACY]         channel = self.bot.get_channel(STATUS_LOG_CHANNEL_ID)
# [LEGACY]         if channel is None:
# [LEGACY]             try:
# [LEGACY]                 channel = await self.bot.fetch_channel(STATUS_LOG_CHANNEL_ID)
# [LEGACY]             except (discord.Forbidden, discord.HTTPException):
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not access aircraft status log channel %s",
# [LEGACY]                     STATUS_LOG_CHANNEL_ID,
# [LEGACY]                 )
# [LEGACY]                 return positions
# [LEGACY]         pilot_cache = {}
# [LEGACY]         rendered_lines = {}
# [LEGACY]         resolved_pilots = {}
# [LEGACY]         for aircraft_id, registration, status_text in changed:
# [LEGACY]             schedule = _status_schedule(
# [LEGACY]                 status_text,
# [LEGACY]                 schedules_by_aircraft.get(aircraft_id, []),
# [LEGACY]             )
# [LEGACY]             crew = _crew_members(schedule) if schedule else []
# [LEGACY]             pilot = None
# [LEGACY]             candidate_uids = [_crew_user_id(member) for member in crew]
# [LEGACY]             # Only fall back to last_pilot_id for active flights, landings, or when an active schedule exists
# [LEGACY]             if not candidate_uids and not status_text.startswith("PARKED"):
# [LEGACY]                 last_pid = str(_get(positions.get(aircraft_id), "last_pilot_id") or "").strip()
# [LEGACY]                 if last_pid:
# [LEGACY]                     candidate_uids.append(last_pid)
# [LEGACY]             if_user_ids = list(dict.fromkeys(u for u in candidate_uids if u))
# [LEGACY]             for if_user_id in if_user_ids:
# [LEGACY]                 if if_user_id not in pilot_cache:
# [LEGACY]                     try:
# [LEGACY]                         pilot_cache[if_user_id] = (
# [LEGACY]                             await self.bot.pilots_model.get_pilot_by_ifuserid(
# [LEGACY]                                 if_user_id
# [LEGACY]                             )
# [LEGACY]                         )
# [LEGACY]                     except Exception:
# [LEGACY]                         log.exception(
# [LEGACY]                             "Could not resolve pilot %s for aircraft status log.",
# [LEGACY]                             if_user_id,
# [LEGACY]                         )
# [LEGACY]                         pilot_cache[if_user_id] = None
# [LEGACY]                 candidate = pilot_cache[if_user_id]
# [LEGACY]                 if candidate:
# [LEGACY]                     pilot = candidate
# [LEGACY]                     if candidate.get("discordid"):
# [LEGACY]                         break
# [LEGACY]             rendered_lines[aircraft_id] = _status_log_line(
# [LEGACY]                 registration,
# [LEGACY]                 status_text,
# [LEGACY]                 schedule,
# [LEGACY]                 pilot,
# [LEGACY]             )
# [LEGACY]             resolved_pilots[aircraft_id] = (schedule, pilot)
# [LEGACY] 
# [LEGACY]         # Guarantee no duplicate registration entries in the output post
# [LEGACY]         seen_reg_norm = set()
# [LEGACY]         unique_changed = []
# [LEGACY]         for entry in changed:
# [LEGACY]             aircraft_id, registration, status_text = entry
# [LEGACY]             norm = registration.replace("-", "").strip().upper()
# [LEGACY]             if norm in seen_reg_norm:
# [LEGACY]                 continue
# [LEGACY]             seen_reg_norm.add(norm)
# [LEGACY]             unique_changed.append(entry)
# [LEGACY] 
# [LEGACY]         chunks = []
# [LEGACY]         current_entries = []
# [LEGACY]         current_length = 0
# [LEGACY]         for entry in unique_changed:
# [LEGACY]             aircraft_id, registration, status_text = entry
# [LEGACY]             line = rendered_lines[aircraft_id]
# [LEGACY]             if current_entries and current_length + len(line) + 1 > 1800:
# [LEGACY]                 chunks.append(current_entries)
# [LEGACY]                 current_entries = []
# [LEGACY]                 current_length = 0
# [LEGACY]             current_entries.append(entry)
# [LEGACY]             current_length += len(line) + 1
# [LEGACY]         if current_entries:
# [LEGACY]             chunks.append(current_entries)
# [LEGACY] 
# [LEGACY]         for chunk in chunks:
# [LEGACY]             content = "\n".join(
# [LEGACY]                 rendered_lines[aircraft_id]
# [LEGACY]                 for aircraft_id, _, _ in chunk
# [LEGACY]             )
# [LEGACY]             try:
# [LEGACY]                 await channel.send(
# [LEGACY]                     content,
# [LEGACY]                     # allowed_mentions=discord.AllowedMentions(users=True),
# [LEGACY]                     allowed_mentions=discord.AllowedMentions.none(),
# [LEGACY]                 )
# [LEGACY]             except discord.HTTPException:
# [LEGACY]                 log.exception("Could not post aircraft status updates.")
# [LEGACY]                 break
# [LEGACY]             for aircraft_id, registration, status_text in chunk:
# [LEGACY]                 await model.set_aircraft_status(
# [LEGACY]                     aircraft_id,
# [LEGACY]                     registration,
# [LEGACY]                     status_text,
# [LEGACY]                 )
# [LEGACY]                 prev_status = previous_statuses.get(aircraft_id) or ""
# [LEGACY]                 if status_text.startswith("ENROUTE") and not prev_status.startswith("ENROUTE"):
# [LEGACY]                     sch, plt = resolved_pilots.get(aircraft_id, (None, None))
# [LEGACY]                     if sch and plt:
# [LEGACY]                         try:
# [LEGACY]                             await self._start_live_flight_tracker(
# [LEGACY]                                 model,
# [LEGACY]                                 aircraft_id,
# [LEGACY]                                 registration,
# [LEGACY]                                 sch,
# [LEGACY]                                 positions.get(aircraft_id),
# [LEGACY]                                 plt,
# [LEGACY]                             )
# [LEGACY]                         except Exception:
# [LEGACY]                             log.exception(
# [LEGACY]                                 "Could not start live flight tracker for %s",
# [LEGACY]                                 registration,
# [LEGACY]                             )
# [LEGACY]             log.info(
# [LEGACY]                 "Posted aircraft status changes for %s aircraft to channel %s.",
# [LEGACY]                 len(chunk),
# [LEGACY]                 STATUS_LOG_CHANNEL_ID,
# [LEGACY]             )
# [LEGACY]             await asyncio.sleep(0.5)
# [LEGACY]         return positions
# [LEGACY] 
# [LEGACY]     async def _register_active_views(self, model):
# [LEGACY]         rows = await model.list_claimable_incidents()
# [LEGACY]         for row in rows or []:
# [LEGACY]             schedule_id = str(row["schedule_id"])
# [LEGACY]             if schedule_id not in self._registered_views:
# [LEGACY]                 self.bot.add_view(StoppedFlightClaimView(self, schedule_id))
# [LEGACY]                 self._registered_views.add(schedule_id)
# [LEGACY] 
# [LEGACY]     async def _get_organization_schedules(self, client):
# [LEGACY]         schedules = []
# [LEGACY]         page_number = 1
# [LEGACY]         total_pages = 1
# [LEGACY]         while page_number <= total_pages:
# [LEGACY]             page = await client.list_organization_schedules(
# [LEGACY]                 ORG_ID, page=page_number, page_size=100
# [LEGACY]             )
# [LEGACY]             if page is None or not hasattr(page, "items"):
# [LEGACY]                 raise RuntimeError("Infinite Flight returned an invalid schedule page")
# [LEGACY]             schedules.extend(page.items or [])
# [LEGACY]             total_pages = max(1, int(page.total_pages or 1))
# [LEGACY]             page_number += 1
# [LEGACY]         return schedules
# [LEGACY] 
# [LEGACY]     async def _process_schedule(
# [LEGACY]         self, client, model, schedule, position, registration
# [LEGACY]     ):
# [LEGACY]         schedule_id = str(_get(schedule, "id"))
# [LEGACY]         aircraft_id = str(_get(schedule, "aircraft_id"))
# [LEGACY]         crew = _crew_members(schedule)
# [LEGACY]         crew_ids = list(dict.fromkeys(filter(None, map(_crew_user_id, crew))))
# [LEGACY]         row = await model.get_incident(schedule_id)
# [LEGACY]         if row is None:
# [LEGACY]             await model.create_incident(
# [LEGACY]                 schedule_id=schedule_id,
# [LEGACY]                 aircraft_id=aircraft_id,
# [LEGACY]                 registration=registration,
# [LEGACY]                 callsign=str(_get(schedule, "callsign") or "Unknown flight"),
# [LEGACY]                 origin_icao=str(_get(schedule, "origin_icao") or ""),
# [LEGACY]                 destination_icao=str(_get(schedule, "destination_icao") or ""),
# [LEGACY]                 original_crew_json=json.dumps(crew_ids),
# [LEGACY]             )
# [LEGACY]             row = await model.get_incident(schedule_id)
# [LEGACY]         if row is None:
# [LEGACY]             return
# [LEGACY]         stopped_airborne = (
# [LEGACY]             int(_get(position, "state", -1)) == STOPPED_POSITION_STATE
# [LEGACY]         )
# [LEGACY]         log.debug(
# [LEGACY]             "_process_schedule: schedule_id=%s registration=%s state=%s (stopped_airborne=%s) lifecycle=%s stopped_since=%s",
# [LEGACY]             schedule_id,
# [LEGACY]             registration,
# [LEGACY]             _get(position, "state", -1),
# [LEGACY]             stopped_airborne,
# [LEGACY]             row.get("lifecycle"),
# [LEGACY]             row.get("stopped_since"),
# [LEGACY]         )
# [LEGACY]         if row["lifecycle"] == "claimed":
# [LEGACY]             return
# [LEGACY]         if row["lifecycle"] in {"completed", "resumed"}:
# [LEGACY]             if not stopped_airborne:
# [LEGACY]                 return
# [LEGACY]             # Older monitor cycles could close incidents based on schedule
# [LEGACY]             # status before seeing the aircraft's STOPPED position. Reopen
# [LEGACY]             # those stale rows from the live API state and start a fresh timer.
# [LEGACY]             await model.update_incident(
# [LEGACY]                 schedule_id,
# [LEGACY]                 {
# [LEGACY]                     "lifecycle": "monitoring",
# [LEGACY]                     "stopped_since": _utcnow(),
# [LEGACY]                     "original_crew_json": (
# [LEGACY]                         json.dumps(crew_ids)
# [LEGACY]                         if crew_ids
# [LEGACY]                         else row.get("original_crew_json") or "[]"
# [LEGACY]                     ),
# [LEGACY]                     "one_hour_sent": 0,
# [LEGACY]                     "two_hour_sent": 0,
# [LEGACY]                     "three_hour_sent": 0,
# [LEGACY]                     "four_hour_sent": 0,
# [LEGACY]                 },
# [LEGACY]                 expected_lifecycle=row["lifecycle"],
# [LEGACY]             )
# [LEGACY]             row = await model.get_incident(schedule_id)
# [LEGACY]             if row is None or row["lifecycle"] != "monitoring":
# [LEGACY]                 return
# [LEGACY]             log.info(
# [LEGACY]                 "Reopened stopped-flight incident %s from current IF Live STOPPED state.",
# [LEGACY]                 schedule_id,
# [LEGACY]             )
# [LEGACY]             await self._announce_new_stopped_aircraft(row)
# [LEGACY]         original_ids = json.loads(row["original_crew_json"] or "[]")
# [LEGACY]         executive_ids = set(
# [LEGACY]             await self._executive_crew_ids(original_ids)
# [LEGACY]         ) if row["lifecycle"] in {"available", "claiming"} else set()
# [LEGACY]         if row["lifecycle"] == "available" and set(crew_ids) - executive_ids:
# [LEGACY]             claimant_discord_id = ""
# [LEGACY]             claimant_if_id = next(
# [LEGACY]                 if_user_id
# [LEGACY]                 for if_user_id in crew_ids
# [LEGACY]                 if if_user_id not in executive_ids
# [LEGACY]             )
# [LEGACY]             pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(claimant_if_id)
# [LEGACY]             if pilot:
# [LEGACY]                 claimant_discord_id = str(pilot.get("discordid") or "")
# [LEGACY]             await model.update_incident(
# [LEGACY]                 schedule_id,
# [LEGACY]                 {"lifecycle": "claimed", "claim_user_id": claimant_discord_id or None},
# [LEGACY]                 expected_lifecycle="available",
# [LEGACY]             )
# [LEGACY]             await self._expire_claim_messages(
# [LEGACY]                 model,
# [LEGACY]                 schedule_id,
# [LEGACY]                 (
# [LEGACY]                     f"This flight was claimed by <@{claimant_discord_id}> "
# [LEGACY]                     f"({pilot.get('callsign')})."
# [LEGACY]                     if claimant_discord_id and pilot and pilot.get("callsign")
# [LEGACY]                     else "This flight has already been claimed by another pilot."
# [LEGACY]                 ),
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         if row["lifecycle"] == "claiming":
# [LEGACY]             if set(crew_ids) - executive_ids:
# [LEGACY]                 await model.update_incident(
# [LEGACY]                     schedule_id,
# [LEGACY]                     {"lifecycle": "claimed"},
# [LEGACY]                     expected_lifecycle="claiming",
# [LEGACY]                 )
# [LEGACY]                 await self._expire_claim_messages(
# [LEGACY]                     model,
# [LEGACY]                     schedule_id,
# [LEGACY]                     "This flight has already been claimed by another Fleet pilot.",
# [LEGACY]                 )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if not row["stopped_since"]:
# [LEGACY]             await model.update_incident(
# [LEGACY]                 schedule_id,
# [LEGACY]                 {
# [LEGACY]                     "registration": registration,
# [LEGACY]                     "callsign": str(_get(schedule, "callsign") or "Unknown flight"),
# [LEGACY]                     "origin_icao": str(_get(schedule, "origin_icao") or ""),
# [LEGACY]                     "destination_icao": str(_get(schedule, "destination_icao") or ""),
# [LEGACY]                     "original_crew_json": (
# [LEGACY]                         json.dumps(crew_ids)
# [LEGACY]                         if crew_ids
# [LEGACY]                         else row.get("original_crew_json") or "[]"
# [LEGACY]                     ),
# [LEGACY]                 },
# [LEGACY]                 expected_lifecycle=row["lifecycle"],
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         if stopped_airborne and not row["stopped_since"]:
# [LEGACY]             log.info(
# [LEGACY]                 "Detected stopped airborne aircraft! Setting stopped_since for schedule %s (%s, registration %s)",
# [LEGACY]                 schedule_id,
# [LEGACY]                 _get(schedule, "callsign"),
# [LEGACY]                 registration,
# [LEGACY]             )
# [LEGACY]             values = {
# [LEGACY]                 "stopped_since": _utcnow(),
# [LEGACY]                 "original_crew_json": (
# [LEGACY]                     json.dumps(crew_ids)
# [LEGACY]                     if crew_ids
# [LEGACY]                     else row.get("original_crew_json") or "[]"
# [LEGACY]                 ),
# [LEGACY]             }
# [LEGACY]             if row["lifecycle"] == "monitoring":
# [LEGACY]                 values.update(
# [LEGACY]                     {
# [LEGACY]                         "one_hour_sent": 0,
# [LEGACY]                         "two_hour_sent": 0,
# [LEGACY]                         "three_hour_sent": 0,
# [LEGACY]                         "four_hour_sent": 0,
# [LEGACY]                     }
# [LEGACY]                 )
# [LEGACY]             await model.update_incident(
# [LEGACY]                 schedule_id,
# [LEGACY]                 values,
# [LEGACY]                 expected_lifecycle=row["lifecycle"],
# [LEGACY]             )
# [LEGACY]             row = await model.get_incident(schedule_id)
# [LEGACY]             if row is not None:
# [LEGACY]                 await self._announce_new_stopped_aircraft(row)
# [LEGACY]         elif row["stopped_since"] and not stopped_airborne:
# [LEGACY]             if row["lifecycle"] == "available":
# [LEGACY]                 await model.update_incident(
# [LEGACY]                     schedule_id,
# [LEGACY]                     {"lifecycle": "resumed"},
# [LEGACY]                     expected_lifecycle="available",
# [LEGACY]                 )
# [LEGACY]                 await self._expire_claim_messages(
# [LEGACY]                     model,
# [LEGACY]                     schedule_id,
# [LEGACY]                     "Aircraft resumed; this claim is no longer available.",
# [LEGACY]                     reply_text=(
# [LEGACY]                         "This claim is no longer available because the aircraft resumed. "
# [LEGACY]                         "The original pilot should be noted for any 50/50 PIREP tracking."
# [LEGACY]                     ),
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY]             await model.update_incident(
# [LEGACY]                 schedule_id,
# [LEGACY]                 {
# [LEGACY]                     "stopped_since": None,
# [LEGACY]                     "lifecycle": "monitoring",
# [LEGACY]                     "one_hour_sent": 0,
# [LEGACY]                     "two_hour_sent": 0,
# [LEGACY]                     "three_hour_sent": 0,
# [LEGACY]                     "four_hour_sent": 0,
# [LEGACY]                 },
# [LEGACY]                 expected_lifecycle="monitoring",
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         row = await model.get_incident(schedule_id)
# [LEGACY]         if row is None:
# [LEGACY]             return
# [LEGACY]         if not row["eta_warning_sent"] and not stopped_airborne:
# [LEGACY]             eta = _eta_minutes(
# [LEGACY]                 self.bot, position, _get(schedule, "destination_icao")
# [LEGACY]             )
# [LEGACY]             if eta is not None and 0 <= eta <= 40:
# [LEGACY]                 attempt_started = await model.try_start_eta_warning_attempt(
# [LEGACY]                     schedule_id,
# [LEGACY]                     _utcnow(),
# [LEGACY]                     retry_after_minutes=ETA_WARNING_RETRY_MINUTES,
# [LEGACY]                     max_attempts=MAX_ETA_WARNING_ATTEMPTS,
# [LEGACY]                 )
# [LEGACY]                 if attempt_started:
# [LEGACY]                     target_ids = list(dict.fromkeys([*(crew_ids or []), *(json.loads(row.get("original_crew_json") or "[]") if isinstance(json.loads(row.get("original_crew_json") or "[]"), list) else [])]))
# [LEGACY]                     sent = await self._send_eta_warning(
# [LEGACY]                         row,
# [LEGACY]                         target_ids,
# [LEGACY]                         eta,
# [LEGACY]                     )
# [LEGACY]                     if sent:
# [LEGACY]                         await model.update_incident(
# [LEGACY]                             schedule_id, {"eta_warning_sent": 1}
# [LEGACY]                         )
# [LEGACY] 
# [LEGACY]         stopped_since = _parse_utc(row.get("stopped_since"))
# [LEGACY]         if stopped_since is None:
# [LEGACY]             return
# [LEGACY]         elapsed = _utcnow() - stopped_since
# [LEGACY]         original_ids = json.loads(row["original_crew_json"] or "[]")
# [LEGACY]         if elapsed >= timedelta(hours=6) and not row["one_hour_sent"]:
# [LEGACY]             executive_ids = None
# [LEGACY]             _debug_log(
# [LEGACY]                 "_process_schedule: 6h threshold reached for schedule=%s (%s) lifecycle=%s elapsed=%s",
# [LEGACY]                 schedule_id,
# [LEGACY]                 row.get("registration"),
# [LEGACY]                 row.get("lifecycle"),
# [LEGACY]                 elapsed,
# [LEGACY]             )
# [LEGACY]             if row["lifecycle"] == "monitoring":
# [LEGACY]                 executive_ids = set(
# [LEGACY]                     await self._executive_crew_ids(original_ids)
# [LEGACY]                 )
# [LEGACY]                 row = await self._unassign_and_alert(
# [LEGACY]                     client,
# [LEGACY]                     model,
# [LEGACY]                     schedule,
# [LEGACY]                     row,
# [LEGACY]                     executive_ids=executive_ids,
# [LEGACY]                 )
# [LEGACY]                 if not row:
# [LEGACY]                     return
# [LEGACY]             if row["lifecycle"] == "available" and not row["one_hour_sent"]:
# [LEGACY]                 if executive_ids is None:
# [LEGACY]                     executive_ids = set(
# [LEGACY]                         await self._executive_crew_ids(original_ids)
# [LEGACY]                     )
# [LEGACY]                 if set(original_ids).intersection(executive_ids):
# [LEGACY]                     await model.update_incident(
# [LEGACY]                         schedule_id,
# [LEGACY]                         {"one_hour_sent": 1},
# [LEGACY]                         expected_lifecycle="available",
# [LEGACY]                     )
# [LEGACY]                     row = await model.get_incident(schedule_id)
# [LEGACY]                     if row is None:
# [LEGACY]                         return
# [LEGACY]                     log.info(
# [LEGACY]                         "Skipped the 6-hour public recovery offer for %s "
# [LEGACY]                         "because its original crew includes an Executive.",
# [LEGACY]                         schedule_id,
# [LEGACY]                     )
# [LEGACY]                 elif await self._send_public_recovery_offer(model, row):
# [LEGACY]                     await model.update_incident(
# [LEGACY]                         schedule_id,
# [LEGACY]                         {"one_hour_sent": 1},
# [LEGACY]                         expected_lifecycle="available",
# [LEGACY]                     )
# [LEGACY]                     row = await model.get_incident(schedule_id)
# [LEGACY]                     if row is None:
# [LEGACY]                         return
# [LEGACY]         if elapsed >= timedelta(hours=7) and not row["two_hour_sent"] and bool(row.get("one_hour_sent")):
# [LEGACY]             _debug_log("_process_schedule: 7h wave 2 triggered for schedule=%s", schedule_id)
# [LEGACY]             wave_sent = True
# [LEGACY]             try:
# [LEGACY]                 wave_sent = await self._send_pilot_wave(model, row, wave=2)
# [LEGACY]             except Exception as exc:
# [LEGACY]                 wave_sent = False
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not send two-hour recovery DMs for %s",
# [LEGACY]                     schedule_id,
# [LEGACY]                 )
# [LEGACY]                 await self._send_dm_recipient_report(
# [LEGACY]                     row,
# [LEGACY]                     "7-hour follow-up",
# [LEGACY]                     [],
# [LEGACY]                     notes=[
# [LEGACY]                         "The recovery DM wave failed "
# [LEGACY]                         f"({type(exc).__name__}); see bot logs for details."
# [LEGACY]                     ],
# [LEGACY]                 )
# [LEGACY]             if wave_sent:
# [LEGACY]                 await model.update_incident(
# [LEGACY]                     schedule_id,
# [LEGACY]                     {"two_hour_sent": 1},
# [LEGACY]                     expected_lifecycle="available",
# [LEGACY]                 )
# [LEGACY]         if elapsed >= timedelta(hours=8) and not row["three_hour_sent"] and bool(row.get("two_hour_sent")):
# [LEGACY]             _debug_log("_process_schedule: 8h wave 3 triggered for schedule=%s", schedule_id)
# [LEGACY]             wave_sent = True
# [LEGACY]             try:
# [LEGACY]                 wave_sent = await self._send_pilot_wave(model, row, wave=3)
# [LEGACY]             except Exception as exc:
# [LEGACY]                 wave_sent = False
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not send three-hour recovery DMs for %s",
# [LEGACY]                     schedule_id,
# [LEGACY]                 )
# [LEGACY]                 await self._send_dm_recipient_report(
# [LEGACY]                     row,
# [LEGACY]                     "8-hour follow-up",
# [LEGACY]                     [],
# [LEGACY]                     notes=[
# [LEGACY]                         "The recovery DM wave failed "
# [LEGACY]                         f"({type(exc).__name__}); see bot logs for details."
# [LEGACY]                     ],
# [LEGACY]                 )
# [LEGACY]             if wave_sent:
# [LEGACY]                 await model.update_incident(
# [LEGACY]                     schedule_id,
# [LEGACY]                     {"three_hour_sent": 1},
# [LEGACY]                     expected_lifecycle="available",
# [LEGACY]                 )
# [LEGACY]         if elapsed >= timedelta(hours=9) and not row["four_hour_sent"] and bool(row.get("three_hour_sent")):
# [LEGACY]             _debug_log("_process_schedule: 9h staff alert triggered for schedule=%s", schedule_id)
# [LEGACY]             await self._send_staff_alert(row, elapsed)
# [LEGACY]             await model.update_incident(
# [LEGACY]                 schedule_id,
# [LEGACY]                 {"four_hour_sent": 1},
# [LEGACY]                 expected_lifecycle="available",
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def _send_eta_warning(self, row, if_user_ids, eta):
# [LEGACY]         sent_any = False
# [LEGACY]         delivered_recipients = []
# [LEGACY]         failed_recipients = []
# [LEGACY]         target_ids = list(if_user_ids or [])
# [LEGACY]         if not target_ids:
# [LEGACY]             try:
# [LEGACY]                 target_ids = json.loads(row.get("original_crew_json") or "[]")
# [LEGACY]             except Exception:
# [LEGACY]                 target_ids = []
# [LEGACY]         for if_user_id in target_ids:
# [LEGACY]             try:
# [LEGACY]                 pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(
# [LEGACY]                     if_user_id
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not look up pilot for ETA warning, IF user %s",
# [LEGACY]                     if_user_id,
# [LEGACY]                 )
# [LEGACY]                 failed_recipients.append(
# [LEGACY]                     f"Could not look up the pilot linked to IF user `{if_user_id}`."
# [LEGACY]                 )
# [LEGACY]                 continue
# [LEGACY]             discord_id = str((pilot or {}).get("discordid") or "")
# [LEGACY]             if not discord_id.isdigit():
# [LEGACY]                 failed_recipients.append(
# [LEGACY]                     f"No valid Discord account is linked to "
# [LEGACY]                     f"{(pilot or {}).get('callsign') or 'the pilot'} "
# [LEGACY]                     f"(IF user `{if_user_id}`)."
# [LEGACY]                 )
# [LEGACY]                 continue
# [LEGACY]             try:
# [LEGACY]                 user = self.bot.get_user(int(discord_id))
# [LEGACY]                 if user is None:
# [LEGACY]                     user = await self.bot.fetch_user(int(discord_id))
# [LEGACY]                 # DM message commented out to avoid spamming users
# [LEGACY]                 # await user.send(
# [LEGACY]                 #     f"**{row['registration']} is within about 40 minutes of "
# [LEGACY]                 #     f"{row['destination_icao']}** (estimated {max(1, round(eta))} min). "
# [LEGACY]                 #     "If the aircraft is stopped in the air, it will be unassigned "
# [LEGACY]                 #     "after 6 hours stopped."
# [LEGACY]                 # )
# [LEGACY]                 # sent_any = True
# [LEGACY]                 # delivered_recipients.append(
# [LEGACY]                 #     f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'})"
# [LEGACY]                 # )
# [LEGACY]             except discord.Forbidden as exc:
# [LEGACY]                 if getattr(exc, "code", None) == 50278:
# [LEGACY]                     reason = (
# [LEGACY]                         "Discord says this account shares no server with the bot. "
# [LEGACY]                         "Verify the linked Discord account and make sure it is a "
# [LEGACY]                         "member of this server."
# [LEGACY]                     )
# [LEGACY]                     log.warning(
# [LEGACY]                         "Cannot send 40-minute arrival warning to IF user %s "
# [LEGACY]                         "(Discord %s): no mutual guild.",
# [LEGACY]                         if_user_id,
# [LEGACY]                         discord_id,
# [LEGACY]                     )
# [LEGACY]                 else:
# [LEGACY]                     reason = (
# [LEGACY]                         "Discord rejected the DM. Check the linked account's "
# [LEGACY]                         "privacy settings."
# [LEGACY]                     )
# [LEGACY]                     log.warning(
# [LEGACY]                         "Discord rejected 40-minute arrival warning to IF user %s "
# [LEGACY]                         "(Discord %s), error code %s.",
# [LEGACY]                         if_user_id,
# [LEGACY]                         discord_id,
# [LEGACY]                         getattr(exc, "code", "unknown"),
# [LEGACY]                     )
# [LEGACY]                 failed_recipients.append(
# [LEGACY]                     f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'}): "
# [LEGACY]                     f"{reason}"
# [LEGACY]                 )
# [LEGACY]             except discord.HTTPException:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not send 40-minute arrival warning to IF user %s",
# [LEGACY]                     if_user_id,
# [LEGACY]                 )
# [LEGACY]                 failed_recipients.append(
# [LEGACY]                     f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'}) "
# [LEGACY]                     "could not be DM'd; Discord failed to deliver the message."
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Unexpected error sending 40-minute arrival warning to IF user %s",
# [LEGACY]                     if_user_id,
# [LEGACY]                 )
# [LEGACY]                 failed_recipients.append(
# [LEGACY]                     f"An unexpected error prevented the arrival warning for "
# [LEGACY]                     f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'})."
# [LEGACY]                 )
# [LEGACY]         if delivered_recipients or failed_recipients:
# [LEGACY]             await self._send_dm_recipient_report(
# [LEGACY]                 row,
# [LEGACY]                 "40-minute arrival warning",
# [LEGACY]                 delivered_recipients,
# [LEGACY]                 failed_recipients=failed_recipients,
# [LEGACY]             )
# [LEGACY]         return sent_any
# [LEGACY] 
# [LEGACY]     async def _unassign_and_alert(
# [LEGACY]         self,
# [LEGACY]         client,
# [LEGACY]         model,
# [LEGACY]         schedule,
# [LEGACY]         row,
# [LEGACY]         executive_ids=None,
# [LEGACY]     ):
# [LEGACY]         schedule_id = str(row["schedule_id"])
# [LEGACY]         original_ids = json.loads(row["original_crew_json"] or "[]")
# [LEGACY]         current_ids = {_crew_user_id(member) for member in _crew_members(schedule)}
# [LEGACY]         try:
# [LEGACY]             if executive_ids is None:
# [LEGACY]                 executive_ids = await self._executive_crew_ids(original_ids)
# [LEGACY]             removable_ids = [
# [LEGACY]                 if_user_id
# [LEGACY]                 for if_user_id in original_ids
# [LEGACY]                 if if_user_id not in executive_ids
# [LEGACY]             ]
# [LEGACY]             if removable_ids:
# [LEGACY]                 for if_user_id in removable_ids:
# [LEGACY]                     if if_user_id in current_ids:
# [LEGACY]                         await client.remove_crew(schedule_id, if_user_id)
# [LEGACY]                 refreshed_schedules = await client.list_aircraft_schedules(
# [LEGACY]                     str(row["aircraft_id"])
# [LEGACY]                 )
# [LEGACY]                 refreshed = next(
# [LEGACY]                     (
# [LEGACY]                         item
# [LEGACY]                         for item in refreshed_schedules or []
# [LEGACY]                         if str(_get(item, "id")) == schedule_id
# [LEGACY]                     ),
# [LEGACY]                     None,
# [LEGACY]                 )
# [LEGACY]                 remaining = {
# [LEGACY]                     _crew_user_id(member)
# [LEGACY]                     for member in _crew_members(refreshed)
# [LEGACY]                 } if refreshed else set()
# [LEGACY]                 if not refreshed or remaining.intersection(removable_ids):
# [LEGACY]                     raise RuntimeError(
# [LEGACY]                         "Infinite Flight did not confirm removal of the "
# [LEGACY]                         "non-Executive crew"
# [LEGACY]                     )
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Could not unassign crew from stopped flight %s", schedule_id)
# [LEGACY]             _debug_log("_unassign_and_alert failed for schedule=%s", schedule_id, exc=Exception("see traceback above"))
# [LEGACY]             await self._send_dm_recipient_report(
# [LEGACY]                 row,
# [LEGACY]                 "6-hour recovery attempt failed",
# [LEGACY]                 [],
# [LEGACY]                 notes=[
# [LEGACY]                     "The bot could not verify removal of the original crew, "
# [LEGACY]                     "so it did not offer the flight to recovery pilots."
# [LEGACY]                 ],
# [LEGACY]             )
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         await model.update_incident(
# [LEGACY]             schedule_id,
# [LEGACY]             {"lifecycle": "available"},
# [LEGACY]             expected_lifecycle="monitoring",
# [LEGACY]         )
# [LEGACY]         row = await model.get_incident(schedule_id)
# [LEGACY]         delivered_recipients = []
# [LEGACY]         failed_recipients = []
# [LEGACY]         for if_user_id in removable_ids:
# [LEGACY]             try:
# [LEGACY]                 recipient = await self._notify_unassigned_pilot(
# [LEGACY]                     model,
# [LEGACY]                     row,
# [LEGACY]                     if_user_id,
# [LEGACY]                     failed_recipients,
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not process the crew-removal DM for IF user %s "
# [LEGACY]                     "on schedule %s",
# [LEGACY]                     if_user_id,
# [LEGACY]                     schedule_id,
# [LEGACY]                 )
# [LEGACY]                 failed_recipients.append(
# [LEGACY]                     f"An unexpected error prevented the removal notice for "
# [LEGACY]                     f"IF user `{if_user_id}`."
# [LEGACY]                 )
# [LEGACY]                 recipient = None
# [LEGACY]             if recipient:
# [LEGACY]                 delivered_recipients.append(recipient)
# [LEGACY]         if delivered_recipients or failed_recipients or removable_ids:
# [LEGACY]             await self._send_dm_recipient_report(
# [LEGACY]                 row,
# [LEGACY]                 "6-hour crew removal notice",
# [LEGACY]                 delivered_recipients,
# [LEGACY]                 failed_recipients=failed_recipients,
# [LEGACY]                 notes=[
# [LEGACY]                     f"{len(removable_ids)} non-Executive crew member(s) "
# [LEGACY]                     "were eligible for removal notices."
# [LEGACY]                 ],
# [LEGACY]             )
# [LEGACY]         executive_recipients = []
# [LEGACY]         executive_failures = []
# [LEGACY]         for if_user_id in sorted(set(executive_ids).intersection(current_ids)):
# [LEGACY]             try:
# [LEGACY]                 recipient = await self._notify_executive_pilot(
# [LEGACY]                     model,
# [LEGACY]                     row,
# [LEGACY]                     if_user_id,
# [LEGACY]                     executive_failures,
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not process the Executive warning DM for IF user %s "
# [LEGACY]                     "on schedule %s",
# [LEGACY]                     if_user_id,
# [LEGACY]                     schedule_id,
# [LEGACY]                 )
# [LEGACY]                 executive_failures.append(
# [LEGACY]                     f"An unexpected error prevented the Executive warning for "
# [LEGACY]                     f"IF user `{if_user_id}`."
# [LEGACY]                 )
# [LEGACY]                 recipient = None
# [LEGACY]             if recipient:
# [LEGACY]                 executive_recipients.append(recipient)
# [LEGACY]         await self._send_dm_recipient_report(
# [LEGACY]             row,
# [LEGACY]             "6-hour Executive warning",
# [LEGACY]             executive_recipients,
# [LEGACY]             failed_recipients=executive_failures,
# [LEGACY]             notes=[
# [LEGACY]                 "Executive crew members remain assigned and were not removed."
# [LEGACY]             ],
# [LEGACY]         )
# [LEGACY]         return row
# [LEGACY] 
# [LEGACY]     async def _original_pilot_callsign(self, row):
# [LEGACY]         if not isinstance(row, dict):
# [LEGACY]             return None
# [LEGACY]         crew_ids = []
# [LEGACY]         try:
# [LEGACY]             crew_ids = json.loads(str(row.get("original_crew_json") or "[]"))
# [LEGACY]         except (TypeError, ValueError):
# [LEGACY]             crew_ids = []
# [LEGACY]         if not isinstance(crew_ids, list):
# [LEGACY]             return None
# [LEGACY]         for if_user_id in crew_ids:
# [LEGACY]             if not if_user_id:
# [LEGACY]                 continue
# [LEGACY]             try:
# [LEGACY]                 pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(str(if_user_id))
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not resolve original pilot callsign for schedule %s",
# [LEGACY]                     row.get("schedule_id"),
# [LEGACY]                 )
# [LEGACY]                 continue
# [LEGACY]             callsign = str((pilot or {}).get("callsign") or "").strip().upper()
# [LEGACY]             if callsign:
# [LEGACY]                 return callsign
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     async def _send_public_recovery_offer(self, model, row):
# [LEGACY]         if row.get("alert_message_id"):
# [LEGACY]             return True
# [LEGACY]         if not RECOVERY_ALERT_CHANNEL_ID:
# [LEGACY]             log.error(
# [LEGACY]                 "Public stopped-flight offers require recovery channel ID."
# [LEGACY]             )
# [LEGACY]             return False
# [LEGACY]         # Role ping commented out to prevent spam in stopped-flights
# [LEGACY]         # if not RECOVERY_PING_ROLE_ID:
# [LEGACY]         #     log.error(
# [LEGACY]         #         "Public stopped-flight offers require recovery channel and role IDs."
# [LEGACY]         #     )
# [LEGACY]         #     return False
# [LEGACY]         # guild = self.bot.get_guild(GUILD_ID)
# [LEGACY]         # role = guild.get_role(RECOVERY_PING_ROLE_ID) if guild else None
# [LEGACY]         # if role is None:
# [LEGACY]         #     log.error(
# [LEGACY]         #         "Cannot post stopped-flight offer: recovery ping role %s is unavailable.",
# [LEGACY]         #         RECOVERY_PING_ROLE_ID,
# [LEGACY]         #     )
# [LEGACY]         #     return False
# [LEGACY]         original_pilot_callsign = await self._original_pilot_callsign(row)
# [LEGACY]         aircraft_id = str(row.get("aircraft_id") or "").strip()
# [LEGACY]         aircraft_name = ""
# [LEGACY]         aircraft_map = getattr(self.bot, "aircraft_name_map", None)
# [LEGACY]         if isinstance(aircraft_map, dict) and aircraft_map:
# [LEGACY]             aircraft_name = str(aircraft_map.get(aircraft_id) or "").strip()
# [LEGACY]         if not aircraft_name and aircraft_id and getattr(self.bot, "if_live_manager", None):
# [LEGACY]             try:
# [LEGACY]                 manager = self.bot.if_live_manager
# [LEGACY]                 if hasattr(manager, "get_aircraft"):
# [LEGACY]                     aircraft = await manager.get_aircraft(aircraft_id)
# [LEGACY]                     aircraft_name = str(getattr(aircraft, "name", "") or "").strip()
# [LEGACY]             except Exception:
# [LEGACY]                 log.debug(
# [LEGACY]                     "Could not resolve aircraft model for stopped-flight asset %s",
# [LEGACY]                     aircraft_id,
# [LEGACY]                     exc_info=True,
# [LEGACY]                 )
# [LEGACY]         aircraft_line = (
# [LEGACY]             f"**Aircraft:** {row['registration']}"
# [LEGACY]             + (f" — {aircraft_name}" if aircraft_name else "")
# [LEGACY]             + "\n"
# [LEGACY]         )
# [LEGACY]         try:
# [LEGACY]             channel = self.bot.get_channel(RECOVERY_ALERT_CHANNEL_ID)
# [LEGACY]             if channel is None:
# [LEGACY]                 channel = await self.bot.fetch_channel(RECOVERY_ALERT_CHANNEL_ID)
# [LEGACY]             original_line = (
# [LEGACY]                 f"Original pilot: **{original_pilot_callsign}**\n"
# [LEGACY]                 if original_pilot_callsign
# [LEGACY]                 else ""
# [LEGACY]             )
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title="Stopped flight available to claim",
# [LEGACY]                 description=(
# [LEGACY]                     f"{aircraft_line}"
# [LEGACY]                     f"**Flight:** {row['callsign']}\n"
# [LEGACY]                     f"{original_line}"
# [LEGACY]                     f"**Route:** {row['origin_icao']} → {row['destination_icao']}\n\n"
# [LEGACY]                     "Stopped in the air for at least 6 hours. Any Fleet pilot may "
# [LEGACY]                     "claim it with the button below. Recovery assignments bypass the "
# [LEGACY]                     "normal three-aircraft limit."
# [LEGACY]                 ).strip(),
# [LEGACY]                 color=discord.Color(QATAR_MAROON),
# [LEGACY]             )
# [LEGACY]             # Role ping commented out to prevent spam in stopped-flights
# [LEGACY]             message = await channel.send(
# [LEGACY]                 # f"<@&{RECOVERY_PING_ROLE_ID}>",
# [LEGACY]                 embed=embed,
# [LEGACY]                 view=self._claim_view(str(row["schedule_id"])),
# [LEGACY]                 allowed_mentions=discord.AllowedMentions.none(),
# [LEGACY]             )
# [LEGACY]             await model.update_incident(
# [LEGACY]                 row["schedule_id"],
# [LEGACY]                 {
# [LEGACY]                     "alert_channel_id": str(channel.id),
# [LEGACY]                     "alert_message_id": str(message.id),
# [LEGACY]                 },
# [LEGACY]                 expected_lifecycle="available",
# [LEGACY]             )
# [LEGACY]             log.info(
# [LEGACY]                 "Posted public stopped-flight offer for %s to channel %s.",
# [LEGACY]                 row["schedule_id"],
# [LEGACY]                 channel.id,
# [LEGACY]             )
# [LEGACY]             return True
# [LEGACY]         except (discord.Forbidden, discord.HTTPException):
# [LEGACY]             log.exception(
# [LEGACY]                 "Could not post public stopped-flight offer for schedule %s.",
# [LEGACY]                 row["schedule_id"],
# [LEGACY]             )
# [LEGACY]             await self._send_dm_recipient_report(
# [LEGACY]                 row,
# [LEGACY]                 "6-hour public recovery offer failed",
# [LEGACY]                 [],
# [LEGACY]                 notes=[
# [LEGACY]                     "Could not post the public recovery alert. The bot will retry "
# [LEGACY]                     "on the next monitor cycle; recovery DMs are scheduled at two hours."
# [LEGACY]                 ],
# [LEGACY]             )
# [LEGACY]             return False
# [LEGACY] 
# [LEGACY]     async def _announce_new_stopped_aircraft(self, row):
# [LEGACY]         message = (
# [LEGACY]             f"**New stopped aircraft detected**\n"
# [LEGACY]             f"**{row['registration']} · {row['callsign']}** "
# [LEGACY]             f"({row['origin_icao']} → {row['destination_icao']})\n"
# [LEGACY]             "IF Live reports it stopped airborne. The recovery timer starts now; "
# [LEGACY]             "the public offer is due after 6 hours and pilot DMs after 7 hours."
# [LEGACY]         )
# [LEGACY]         log.warning(
# [LEGACY]             "New stopped-aircraft incident detected: %s · %s (%s → %s), "
# [LEGACY]             "schedule %s; recovery timer started.",
# [LEGACY]             row["registration"],
# [LEGACY]             row["callsign"],
# [LEGACY]             row["origin_icao"],
# [LEGACY]             row["destination_icao"],
# [LEGACY]             row["schedule_id"],
# [LEGACY]         )
# [LEGACY]         await post_dm_report(
# [LEGACY]             self.bot,
# [LEGACY]             message,
# [LEGACY]             log,
# [LEGACY]             f"new stopped-aircraft detection for schedule {row['schedule_id']}",
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def _executive_crew_ids(self, if_user_ids, required=True):
# [LEGACY]         if not if_user_ids:
# [LEGACY]             return set()
# [LEGACY]         guild = self.bot.get_guild(GUILD_ID)
# [LEGACY]         role = guild.get_role(EXECUTIVE_ROLE_ID) if guild else None
# [LEGACY]         if guild is None or role is None:
# [LEGACY]             if not required:
# [LEGACY]                 return set()
# [LEGACY]             raise RuntimeError(
# [LEGACY]                 "The configured guild or Executive role is unavailable"
# [LEGACY]             )
# [LEGACY]         executive_ids = set()
# [LEGACY]         for if_user_id in if_user_ids:
# [LEGACY]             pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(
# [LEGACY]                 str(if_user_id)
# [LEGACY]             )
# [LEGACY]             discord_id = str((pilot or {}).get("discordid") or "")
# [LEGACY]             if not discord_id:
# [LEGACY]                 continue
# [LEGACY]             member = guild.get_member(int(discord_id))
# [LEGACY]             if member is None:
# [LEGACY]                 try:
# [LEGACY]                     member = await guild.fetch_member(int(discord_id))
# [LEGACY]                 except discord.NotFound:
# [LEGACY]                     continue
# [LEGACY]             if member is None:
# [LEGACY]                 continue
# [LEGACY]             if role in member.roles:
# [LEGACY]                 executive_ids.add(str(if_user_id))
# [LEGACY]         return executive_ids
# [LEGACY] 
# [LEGACY]     async def _notify_executive_pilot(
# [LEGACY]         self,
# [LEGACY]         model,
# [LEGACY]         row,
# [LEGACY]         if_user_id,
# [LEGACY]         failed_recipients=None,
# [LEGACY]     ):
# [LEGACY]         failed_recipients = failed_recipients if failed_recipients is not None else []
# [LEGACY]         try:
# [LEGACY]             pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(if_user_id)
# [LEGACY]         except Exception:
# [LEGACY]             log.exception(
# [LEGACY]                 "Could not look up Executive for stopped-flight warning DM, IF user %s",
# [LEGACY]                 if_user_id,
# [LEGACY]             )
# [LEGACY]             failed_recipients.append(
# [LEGACY]                 f"Could not look up the Executive linked to IF user `{if_user_id}`."
# [LEGACY]             )
# [LEGACY]             return None
# [LEGACY]         discord_id = str((pilot or {}).get("discordid") or "")
# [LEGACY]         if not discord_id.isdigit():
# [LEGACY]             failed_recipients.append(
# [LEGACY]                 f"No valid Discord account is linked to the Executive "
# [LEGACY]                 f"(IF user `{if_user_id}`)."
# [LEGACY]             )
# [LEGACY]             return None
# [LEGACY]         try:
# [LEGACY]             user = self.bot.get_user(int(discord_id))
# [LEGACY]             if user is None:
# [LEGACY]                 user = await self.bot.fetch_user(int(discord_id))
# [LEGACY]             # DM message commented out to avoid spamming users
# [LEGACY]             # message = await user.send(
# [LEGACY]             #     f"**Stopped-flight notice · {row['registration']}**\n"
# [LEGACY]             #     f"Flight: **{row['callsign']}** "
# [LEGACY]             #     f"({row['origin_icao']} → {row['destination_icao']})\n"
# [LEGACY]             #     "The aircraft has been stopped in the air for 6 hours. "
# [LEGACY]             #     "Because you hold the Executive role, you will remain assigned; "
# [LEGACY]             #     "the bot will not unassign you. Non-Executive crew will be removed, "
# [LEGACY]             #     "and eligible recovery pilots will be notified."
# [LEGACY]             # )
# [LEGACY]             # await self._record_dm_event_safely(
# [LEGACY]             #     model,
# [LEGACY]             #     schedule_id=row["schedule_id"],
# [LEGACY]             #     if_user_id=if_user_id,
# [LEGACY]             #     discord_user_id=discord_id,
# [LEGACY]             #     wave=0,
# [LEGACY]             #     channel_id=str(message.channel.id),
# [LEGACY]             #     message_id=str(message.id),
# [LEGACY]             # )
# [LEGACY]             # return f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'})"
# [LEGACY]             return None
# [LEGACY]         except (discord.Forbidden, discord.HTTPException):
# [LEGACY]             log.exception(
# [LEGACY]                 "Stopped-flight Executive warning DM failed for IF user %s.",
# [LEGACY]                 if_user_id,
# [LEGACY]             )
# [LEGACY]             failed_recipients.append(
# [LEGACY]                 f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'}) "
# [LEGACY]                 "could not be DM'd; Discord rejected the message."
# [LEGACY]             )
# [LEGACY]         except Exception:
# [LEGACY]             log.exception(
# [LEGACY]                 "Unexpected error sending stopped-flight Executive warning "
# [LEGACY]                 "to IF user %s",
# [LEGACY]                 if_user_id,
# [LEGACY]             )
# [LEGACY]             failed_recipients.append(
# [LEGACY]                 f"An unexpected error prevented the Executive warning for "
# [LEGACY]                 f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'})."
# [LEGACY]             )
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     async def _notify_unassigned_pilot(
# [LEGACY]         self,
# [LEGACY]         model,
# [LEGACY]         row,
# [LEGACY]         if_user_id,
# [LEGACY]         failed_recipients=None,
# [LEGACY]     ):
# [LEGACY]         failed_recipients = failed_recipients if failed_recipients is not None else []
# [LEGACY]         try:
# [LEGACY]             pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(if_user_id)
# [LEGACY]         except Exception:
# [LEGACY]             log.exception(
# [LEGACY]                 "Could not look up pilot for stopped-flight removal DM, IF user %s",
# [LEGACY]                 if_user_id,
# [LEGACY]             )
# [LEGACY]             failed_recipients.append(
# [LEGACY]                 f"Could not look up the pilot linked to IF user `{if_user_id}`."
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         discord_id = str((pilot or {}).get("discordid") or "")
# [LEGACY]         if not discord_id.isdigit():
# [LEGACY]             log.warning("No Discord user linked to removed crew member %s", if_user_id)
# [LEGACY]             failed_recipients.append(
# [LEGACY]                 f"No valid Discord account is linked to removed crew member "
# [LEGACY]                 f"{(pilot or {}).get('callsign') or 'Unknown pilot'} "
# [LEGACY]                 f"(IF user `{if_user_id}`)."
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         try:
# [LEGACY]             user = self.bot.get_user(int(discord_id))
# [LEGACY]             if user is None:
# [LEGACY]                 user = await self.bot.fetch_user(int(discord_id))
# [LEGACY]             original_pilot_callsign = await self._original_pilot_callsign(row)
# [LEGACY]             # DM message commented out to avoid spamming users
# [LEGACY]             # message = await user.send(
# [LEGACY]             #     f"Your assignment on "
# [LEGACY]             #     f"**{row['registration']} · {row['callsign']}** "
# [LEGACY]             #     f"({row['origin_icao']} → {row['destination_icao']}) was "
# [LEGACY]             #     "removed because the aircraft remained stopped in the air "
# [LEGACY]             #     "for 6 hours. Another pilot will land the aircraft, and you can "
# [LEGACY]             #     "continue the next leg if it is booked. "
# [LEGACY]             #     f"The original assigned pilot on this flight was "
# [LEGACY]             #     f"**{original_pilot_callsign or 'Unknown'}**. Flight hours "
# [LEGACY]             #     "for this flight will be split 50/50 between you and the "
# [LEGACY]             #     "recovery pilot."
# [LEGACY]             # )
# [LEGACY]             # await self._record_dm_event_safely(
# [LEGACY]             #     model,
# [LEGACY]             #     schedule_id=row["schedule_id"],
# [LEGACY]             #     if_user_id=if_user_id,
# [LEGACY]             #     discord_user_id=discord_id,
# [LEGACY]             #     wave=0,
# [LEGACY]             #     channel_id=str(message.channel.id),
# [LEGACY]             #     message_id=str(message.id),
# [LEGACY]             # )
# [LEGACY]             # return f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'})"
# [LEGACY]             return None
# [LEGACY]         except (discord.Forbidden, discord.HTTPException):
# [LEGACY]             log.exception(
# [LEGACY]                 "Stopped-flight crew notice DM failed after one attempt for "
# [LEGACY]                 "IF user %s.",
# [LEGACY]                 if_user_id,
# [LEGACY]             )
# [LEGACY]             failed_recipients.append(
# [LEGACY]                 f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'}) "
# [LEGACY]                 "could not be DM'd; Discord rejected the message."
# [LEGACY]             )
# [LEGACY]         except Exception:
# [LEGACY]             log.exception(
# [LEGACY]                 "Unexpected error sending stopped-flight removal DM to IF user %s",
# [LEGACY]                 if_user_id,
# [LEGACY]             )
# [LEGACY]             failed_recipients.append(
# [LEGACY]                 f"An unexpected error prevented the removal notice for "
# [LEGACY]                 f"<@{discord_id}> ({pilot.get('callsign') or 'Pilot'})."
# [LEGACY]             )
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     async def _record_dm_event_safely(self, model, **event):
# [LEGACY]         try:
# [LEGACY]             await model.record_dm_event(**event)
# [LEGACY]         except Exception:
# [LEGACY]             log.exception(
# [LEGACY]                 "Could not persist stopped-flight DM delivery record for "
# [LEGACY]                 "schedule %s and IF user %s",
# [LEGACY]                 event.get("schedule_id"),
# [LEGACY]                 event.get("if_user_id"),
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def _recent_live_flight_activity(self, if_user_id):
# [LEGACY]         now = _utcnow()
# [LEGACY]         cached = self._activity_cache.get(if_user_id)
# [LEGACY]         if cached and now - cached[0] < timedelta(seconds=ACTIVITY_CACHE_SECONDS):
# [LEGACY]             val = cached[1]
# [LEGACY]             if isinstance(val, (tuple, list)):
# [LEGACY]                 return int(val[0]), int(val[1])
# [LEGACY]             return int(val), int(val)
# [LEGACY] 
# [LEGACY]         api = getattr(self.bot, "if_api_manager", None)
# [LEGACY]         if api is None:
# [LEGACY]             raise RuntimeError("Infinite Flight public API manager is unavailable")
# [LEGACY]         cutoff_30d = now - timedelta(days=FLIGHT_HISTORY_DAYS)
# [LEGACY]         cutoff_7d = now - timedelta(days=7)
# [LEGACY]         count_7d = 0
# [LEGACY]         count_30d = 0
# [LEGACY]         for page_index in range(MAX_FLIGHT_HISTORY_PAGES):
# [LEGACY]             response = await api.get_user_flights_page(
# [LEGACY]                 if_user_id,
# [LEGACY]                 page_index=page_index,
# [LEGACY]                 page_size=FLIGHT_HISTORY_PAGE_SIZE,
# [LEGACY]             )
# [LEGACY]             if not isinstance(response, dict) or response.get("errorCode") != 0:
# [LEGACY]                 raise RuntimeError(
# [LEGACY]                     f"Infinite Flight returned an error loading history for {if_user_id}"
# [LEGACY]                 )
# [LEGACY]             result = response.get("result")
# [LEGACY]             if not isinstance(result, dict):
# [LEGACY]                 raise RuntimeError(
# [LEGACY]                     f"Infinite Flight returned invalid history for {if_user_id}"
# [LEGACY]                 )
# [LEGACY]             flights = result.get("data") or []
# [LEGACY]             if not isinstance(flights, list):
# [LEGACY]                 raise RuntimeError("Infinite Flight returned invalid user flight history")
# [LEGACY]             stop = False
# [LEGACY]             for flight in flights:
# [LEGACY]                 created = _parse_utc(_get(flight, "created"))
# [LEGACY]                 if created is None:
# [LEGACY]                     continue
# [LEGACY]                 if created < cutoff_30d:
# [LEGACY]                     stop = True
# [LEGACY]                     continue
# [LEGACY]                 if float(_get(flight, "totalTime", 0) or 0) > 0:
# [LEGACY]                     count_30d += 1
# [LEGACY]                     if created >= cutoff_7d:
# [LEGACY]                         count_7d += 1
# [LEGACY]             if stop or not result.get("hasNextPage") or not flights:
# [LEGACY]                 break
# [LEGACY]         res = (count_7d, count_30d)
# [LEGACY]         self._activity_cache[if_user_id] = (now, res)
# [LEGACY]         return res
# [LEGACY] 
# [LEGACY]     async def _recent_live_flight_count(self, if_user_id):
# [LEGACY]         activity = await self._recent_live_flight_activity(if_user_id)
# [LEGACY]         return activity[1]
# [LEGACY] 
# [LEGACY]     async def _send_pilot_wave(self, model, row, wave):
# [LEGACY]         guild = self.bot.get_guild(GUILD_ID)
# [LEGACY]         fleet_role = guild.get_role(FLEET_ROLE_ID) if guild else None
# [LEGACY]         if guild is None or fleet_role is None:
# [LEGACY]             raise RuntimeError(
# [LEGACY]                 "Cannot send stopped-flight wave: configured guild or fleet "
# [LEGACY]                 "role is unavailable"
# [LEGACY]             )
# [LEGACY]         original_ids = json.loads(row.get("original_crew_json") or "[]")
# [LEGACY]         executive_crew_ids = await self._executive_crew_ids(
# [LEGACY]             original_ids,
# [LEGACY]             required=False,
# [LEGACY]         )
# [LEGACY]         contacted_rows = await model.get_dm_events(
# [LEGACY]             row["schedule_id"],
# [LEGACY]             delivered_only=True,
# [LEGACY]             recovery_only=True,
# [LEGACY]         )
# [LEGACY]         contacted = {str(item["if_user_id"]) for item in contacted_rows or []}
# [LEGACY]         recent_dm_counts = {}
# [LEGACY]         try:
# [LEGACY]             if hasattr(model, "get_recent_recovery_dm_counts"):
# [LEGACY]                 recent_dm_counts = await model.get_recent_recovery_dm_counts(hours=24)
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Could not retrieve 24-hour recovery DM frequency counts")
# [LEGACY] 
# [LEGACY]         pilots = await model.get_active_pilots()
# [LEGACY]         by_discord = {
# [LEGACY]             str(pilot["discordid"]): pilot
# [LEGACY]             for pilot in pilots or []
# [LEGACY]             if pilot.get("discordid") and pilot.get("ifuserid")
# [LEGACY]         }
# [LEGACY]         candidates = []
# [LEGACY]         activity_check_failures = 0
# [LEGACY]         role_member_count = 0
# [LEGACY]         linked_pilot_count = 0
# [LEGACY]         recent_activity_count = 0
# [LEGACY]         offline_filtered_count = 0
# [LEGACY]         exclusion_counts = {
# [LEGACY]             "missing_link": 0,
# [LEGACY]             "already_contacted": 0,
# [LEGACY]             "no_recent_flights": 0,
# [LEGACY]             "activity_check_failed": 0,
# [LEGACY]             "assigned_executive": 0,
# [LEGACY]         }
# [LEGACY]         exclusion_examples = {reason: [] for reason in exclusion_counts}
# [LEGACY] 
# [LEGACY]         def record_exclusion(reason, member, pilot=None):
# [LEGACY]             exclusion_counts[reason] += 1
# [LEGACY]             if len(exclusion_examples[reason]) >= 5:
# [LEGACY]                 return
# [LEGACY]             callsign = (pilot or {}).get("callsign")
# [LEGACY]             identity = f"{member.display_name}"
# [LEGACY]             if callsign and str(callsign).casefold() not in identity.casefold():
# [LEGACY]                 identity += f" ({callsign})"
# [LEGACY]             exclusion_examples[reason].append(identity)
# [LEGACY] 
# [LEGACY]         for member in fleet_role.members:
# [LEGACY]             if member.bot:
# [LEGACY]                 continue
# [LEGACY]             role_member_count += 1
# [LEGACY]             if member.status not in (discord.Status.online, discord.Status.idle, discord.Status.dnd):
# [LEGACY]                 offline_filtered_count += 1
# [LEGACY]                 continue
# [LEGACY]             pilot = by_discord.get(str(member.id))
# [LEGACY]             if not pilot:
# [LEGACY]                 record_exclusion("missing_link", member)
# [LEGACY]                 continue
# [LEGACY]             nickname = str(member.nick or "")
# [LEGACY]             callsign_match = re.search(r"QRV\d{3,}", nickname, re.IGNORECASE)
# [LEGACY]             if callsign_match:
# [LEGACY]                 current_callsign = str(pilot.get("callsign") or "").upper()
# [LEGACY]                 new_callsign = callsign_match.group(0).upper()
# [LEGACY]                 if current_callsign != new_callsign:
# [LEGACY]                     sync_result = await self.bot.pilots_model.sync_callsign_by_discord_id(
# [LEGACY]                         str(member.id),
# [LEGACY]                         new_callsign,
# [LEGACY]                     )
# [LEGACY]                     if sync_result == "updated":
# [LEGACY]                         pilot["callsign"] = new_callsign
# [LEGACY]                     elif sync_result == "callsign_conflict":
# [LEGACY]                         log.warning(
# [LEGACY]                             "Could not sync callsign %s for linked pilot %s "
# [LEGACY]                             "during recovery-wave selection; the callsign "
# [LEGACY]                             "belongs to another pilot record.",
# [LEGACY]                             new_callsign,
# [LEGACY]                             member.id,
# [LEGACY]                         )
# [LEGACY]             linked_pilot_count += 1
# [LEGACY]             if_user_id = str(pilot["ifuserid"])
# [LEGACY]             if if_user_id in executive_crew_ids:
# [LEGACY]                 record_exclusion("assigned_executive", member, pilot)
# [LEGACY]                 continue
# [LEGACY]             if if_user_id in contacted:
# [LEGACY]                 record_exclusion("already_contacted", member, pilot)
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             had_cached_score = if_user_id in self._activity_cache
# [LEGACY]             try:
# [LEGACY]                 flights_7d, flights_30d = await self._recent_live_flight_activity(if_user_id)
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not check Live flight history for %s",
# [LEGACY]                     pilot.get("callsign", if_user_id),
# [LEGACY]                 )
# [LEGACY]                 activity_check_failures += 1
# [LEGACY]                 record_exclusion("activity_check_failed", member, pilot)
# [LEGACY]                 continue
# [LEGACY]             if flights_30d:
# [LEGACY]                 candidates.append(
# [LEGACY]                     {
# [LEGACY]                         "member": member,
# [LEGACY]                         "pilot": pilot,
# [LEGACY]                         "if_user_id": if_user_id,
# [LEGACY]                         "flight_count": flights_30d,
# [LEGACY]                         "flights_7d": flights_7d,
# [LEGACY]                         "flights_30d": flights_30d,
# [LEGACY]                         "is_hook": (flights_7d == 0 and flights_30d > 0),
# [LEGACY]                         "recent_dm_count": recent_dm_counts.get(if_user_id, 0),
# [LEGACY]                     }
# [LEGACY]                 )
# [LEGACY]                 recent_activity_count += 1
# [LEGACY]             else:
# [LEGACY]                 record_exclusion("no_recent_flights", member, pilot)
# [LEGACY]             if not had_cached_score:
# [LEGACY]                 await asyncio.sleep(1.05)
# [LEGACY] 
# [LEGACY]         # Separate into active pilots (flew in last 7d) and re-engagement hook pilots (flew in last 30d, but not 7d)
# [LEGACY]         active_candidates = [c for c in candidates if not c["is_hook"]]
# [LEGACY]         hook_candidates = [c for c in candidates if c["is_hook"]]
# [LEGACY] 
# [LEGACY]         # Target slot allocation: 1 slot for re-engagement hook pilot, up to 2 for active pilots
# [LEGACY]         hook_target = 1 if hook_candidates else 0
# [LEGACY]         active_target = min(len(active_candidates), RECOVERY_CANDIDATE_LIMIT - hook_target)
# [LEGACY]         if active_target + hook_target < RECOVERY_CANDIDATE_LIMIT:
# [LEGACY]             hook_target = min(len(hook_candidates), RECOVERY_CANDIDATE_LIMIT - active_target)
# [LEGACY] 
# [LEGACY]         def _weighted_pick(pool, k):
# [LEGACY]             if not pool or k <= 0:
# [LEGACY]                 return []
# [LEGACY]             if len(pool) <= k:
# [LEGACY]                 res = list(pool)
# [LEGACY]                 random.shuffle(res)
# [LEGACY]                 return res
# [LEGACY]             # Weighted sampling without replacement (A-Res):
# [LEGACY]             # Scale down weight aggressively if the pilot received recovery DMs in the last 24h
# [LEGACY]             scored = []
# [LEGACY]             for item in pool:
# [LEGACY]                 base_act = math.sqrt(max(1, item["flights_7d"] if not item["is_hook"] else item["flights_30d"]))
# [LEGACY]                 dm_penalty = 1.0 + 3.0 * item["recent_dm_count"]
# [LEGACY]                 effective_weight = max(base_act / dm_penalty, 0.0001)
# [LEGACY]                 rnd = max(random.random(), 1e-9)
# [LEGACY]                 score = rnd ** (1.0 / effective_weight)
# [LEGACY]                 scored.append((score, item))
# [LEGACY]             scored.sort(key=lambda x: x[0], reverse=True)
# [LEGACY]             return [item for _, item in scored[:k]]
# [LEGACY] 
# [LEGACY]         selected_active = _weighted_pick(active_candidates, active_target)
# [LEGACY]         selected_hook = _weighted_pick(hook_candidates, hook_target)
# [LEGACY]         selected = selected_active + selected_hook
# [LEGACY]         random.shuffle(selected)
# [LEGACY] 
# [LEGACY]         executive_status_sent = 0
# [LEGACY]         for if_user_id in sorted(executive_crew_ids):
# [LEGACY]             if str(if_user_id) in contacted:
# [LEGACY]                 continue
# [LEGACY]             try:
# [LEGACY]                 pilot = await self.bot.pilots_model.get_pilot_by_ifuserid(str(if_user_id))
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not look up original Executive pilot for stopped-flight status DM, IF user %s",
# [LEGACY]                     if_user_id,
# [LEGACY]                 )
# [LEGACY]                 continue
# [LEGACY]             discord_id = str((pilot or {}).get("discordid") or "")
# [LEGACY]             if not discord_id.isdigit():
# [LEGACY]                 continue
# [LEGACY]             try:
# [LEGACY]                 user = self.bot.get_user(int(discord_id))
# [LEGACY]                 if user is None:
# [LEGACY]                     user = await self.bot.fetch_user(int(discord_id))
# [LEGACY]                 message = await user.send(
# [LEGACY]                     f"**Executive stopped-flight notice · {row['registration']}**\n"
# [LEGACY]                     f"Flight: **{row['callsign']}** ({row['origin_icao']} → {row['destination_icao']})\n"
# [LEGACY]                     "You remain assigned because you hold the Executive role. "
# [LEGACY]                     "The bot did not unassign you and did not post the public recovery offer. "
# [LEGACY]                     "This is a status notice for the stopped-flight recovery process."
# [LEGACY]                 )
# [LEGACY]                 executive_status_sent += 1
# [LEGACY]                 await self._record_dm_event_safely(
# [LEGACY]                     model,
# [LEGACY]                     schedule_id=row["schedule_id"],
# [LEGACY]                     if_user_id=str(if_user_id),
# [LEGACY]                     discord_user_id=discord_id,
# [LEGACY]                     wave=wave,
# [LEGACY]                     channel_id=str(message.channel.id),
# [LEGACY]                     message_id=str(message.id),
# [LEGACY]                 )
# [LEGACY]             except (discord.Forbidden, discord.HTTPException):
# [LEGACY]                 log.warning(
# [LEGACY]                     "Could not DM Executive pilot %s about stopped flight %s; continuing.",
# [LEGACY]                     if_user_id,
# [LEGACY]                     row["schedule_id"],
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Unexpected error sending executive status DM for IF user %s on schedule %s",
# [LEGACY]                     if_user_id,
# [LEGACY]                     row["schedule_id"],
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]         delivered_recipients = []
# [LEGACY]         failed_recipients = []
# [LEGACY]         for candidate in selected:
# [LEGACY]             try:
# [LEGACY]                 incident_state = await model.get_incident_state(row["schedule_id"])
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Could not verify recovery status before DM wave for %s",
# [LEGACY]                     row["schedule_id"],
# [LEGACY]                 )
# [LEGACY]                 failed_recipients.append(
# [LEGACY]                     "Stopped sending because the bot could not verify whether "
# [LEGACY]                     "the flight had already been claimed."
# [LEGACY]                 )
# [LEGACY]                 break
# [LEGACY]             if not incident_state or incident_state["lifecycle"] != "available":
# [LEGACY]                 break
# [LEGACY]             member = candidate["member"]
# [LEGACY]             try:
# [LEGACY]                 retained_executive_text = (
# [LEGACY]                     "Non-Executive crew were removed; an Executive remains "
# [LEGACY]                     "assigned. "
# [LEGACY]                     if executive_crew_ids
# [LEGACY]                     else "The previous crew was removed. "
# [LEGACY]                 )
# [LEGACY]                 original_pilot_callsign = await self._original_pilot_callsign(row)
# [LEGACY]                 # Recovery DM wave commented out to avoid DM spam
# [LEGACY]                 # message = await member.send(
# [LEGACY]                 #     f"**Stopped flight available now**\n"
# [LEGACY]                 #     f"**{row['registration']} · {row['callsign']}**\n"
# [LEGACY]                 #     f"Original assigned pilot: **{original_pilot_callsign or 'Unknown'}**\n"
# [LEGACY]                 #     f"Route: **{row['origin_icao']} → {row['destination_icao']}**\n"
# [LEGACY]                 #     "The aircraft has been stopped in the air for at least 6 hours. "
# [LEGACY] 
# [LEGACY]                 #     f"{retained_executive_text}"
# [LEGACY]                 #     "Claiming this recovery "
# [LEGACY]                 #     "flight does **not** count toward your normal three-aircraft "
# [LEGACY]                 #     "booking limit. Flight hours for this flight will be split "
# [LEGACY]                 #     "50/50 between you and the original assigned pilot.",
# [LEGACY]                 #     view=self._claim_view(str(row["schedule_id"])),
# [LEGACY]                 # )
# [LEGACY]                 # delivered_recipients.append(
# [LEGACY]                 #     f"<@{member.id}> ({candidate['pilot'].get('callsign') or 'Pilot'})"
# [LEGACY]                 # )
# [LEGACY]                 # await self._record_dm_event_safely(
# [LEGACY]                 #     model,
# [LEGACY]                 #     schedule_id=row["schedule_id"],
# [LEGACY]                 #     if_user_id=candidate["if_user_id"],
# [LEGACY]                 #     discord_user_id=str(member.id),
# [LEGACY]                 #     wave=wave,
# [LEGACY]                 #     flight_count_7d=candidate["flight_count"],
# [LEGACY]                 #     channel_id=str(message.channel.id),
# [LEGACY]                 #     message_id=str(message.id),
# [LEGACY]                 # )
# [LEGACY]                 try:
# [LEGACY]                     incident_state = await model.get_incident_state(row["schedule_id"])
# [LEGACY]                 except Exception:
# [LEGACY]                     log.exception(
# [LEGACY]                         "Could not recheck recovery status after DM for %s",
# [LEGACY]                         row["schedule_id"],
# [LEGACY]                     )
# [LEGACY]                     failed_recipients.append(
# [LEGACY]                         f"Could not verify whether <@{member.id}>'s claim buttons "
# [LEGACY]                         "remain active."
# [LEGACY]                     )
# [LEGACY]                     continue
# [LEGACY]                 if incident_state and incident_state["lifecycle"] != "available":
# [LEGACY]                     claimant = incident_state.get("claim_user_id")
# [LEGACY]                     booked_text = (
# [LEGACY]                         f"This flight was booked by <@{claimant}>."
# [LEGACY]                         if claimant and str(claimant).isdigit()
# [LEGACY]                         else "This flight has already been booked."
# [LEGACY]                     )
# [LEGACY]                     await self._edit_claim_message(
# [LEGACY]                         str(message.channel.id), str(message.id), booked_text
# [LEGACY]                     )
# [LEGACY]                     break
# [LEGACY]             except (discord.Forbidden, discord.HTTPException):
# [LEGACY]                 log.warning(
# [LEGACY]                     "Could not DM recovery pilot %s about stopped flight %s; "
# [LEGACY]                     "continuing to the next eligible pilot.",
# [LEGACY]                     member.id,
# [LEGACY]                     row["schedule_id"],
# [LEGACY]                     exc_info=True,
# [LEGACY]                 )
# [LEGACY]                 failed_recipients.append(
# [LEGACY]                     f"<@{member.id}> ({candidate['pilot'].get('callsign') or 'Pilot'}) "
# [LEGACY]                     "could not be DM'd; Discord rejected the message."
# [LEGACY]                 )
# [LEGACY]                 await self._record_dm_event_safely(
# [LEGACY]                     model,
# [LEGACY]                     schedule_id=row["schedule_id"],
# [LEGACY]                     if_user_id=candidate["if_user_id"],
# [LEGACY]                     discord_user_id=str(member.id),
# [LEGACY]                     wave=wave,
# [LEGACY]                     flight_count_7d=candidate["flight_count"],
# [LEGACY]                     delivery_status="failed",
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Unexpected error processing recovery DM for pilot %s "
# [LEGACY]                     "on schedule %s",
# [LEGACY]                     member.id,
# [LEGACY]                     row["schedule_id"],
# [LEGACY]                 )
# [LEGACY]                 failed_recipients.append(
# [LEGACY]                     f"An unexpected error prevented the recovery DM for "
# [LEGACY]                     f"<@{member.id}> "
# [LEGACY]                     f"({candidate['pilot'].get('callsign') or 'Pilot'})."
# [LEGACY]                 )
# [LEGACY]                 await self._record_dm_event_safely(
# [LEGACY]                     model,
# [LEGACY]                     schedule_id=row["schedule_id"],
# [LEGACY]                     if_user_id=candidate["if_user_id"],
# [LEGACY]                     discord_user_id=str(member.id),
# [LEGACY]                     wave=wave,
# [LEGACY]                     flight_count_7d=candidate["flight_count"],
# [LEGACY]                     delivery_status="failed",
# [LEGACY]                 )
# [LEGACY]             await asyncio.sleep(0.5)
# [LEGACY]         wave_labels = {
# [LEGACY]             1: "6-hour recovery alert",
# [LEGACY]             2: "7-hour follow-up",
# [LEGACY]             3: "8-hour follow-up",
# [LEGACY]         }
# [LEGACY]         diagnostic_notes = [
# [LEGACY]             (
# [LEGACY]                 "Candidate check: "
# [LEGACY]                 f"{role_member_count} non-bot Fleet-role members, "
# [LEGACY]                 f"{offline_filtered_count} offline (filtered out), "
# [LEGACY]                 f"{linked_pilot_count} with active linked pilot records, "
# [LEGACY]                 f"{recent_activity_count} with recent 30-day flights, "
# [LEGACY]                 f"{activity_check_failures} flight-history checks failed, "
# [LEGACY]                 f"{len(candidates)} eligible pilots "
# [LEGACY]                 f"({len(active_candidates)} active in 7d, {len(hook_candidates)} re-engagement in 30d), "
# [LEGACY]                 f"{len(selected)} selected "
# [LEGACY]                 f"({len(selected_active)} active, {len(selected_hook)} re-engagement; maximum "
# [LEGACY]                 f"{RECOVERY_CANDIDATE_LIMIT})."
# [LEGACY]             )
# [LEGACY]         ]
# [LEGACY]         if len(candidates) > len(selected):
# [LEGACY]             diagnostic_notes.append(
# [LEGACY]                 f"{len(candidates) - len(selected)} eligible pilots were not "
# [LEGACY]                 "contacted because the recovery DM wave is capped."
# [LEGACY]             )
# [LEGACY]         deprioritized_count = sum(1 for c in candidates if c["recent_dm_count"] > 0)
# [LEGACY]         if deprioritized_count:
# [LEGACY]             diagnostic_notes.append(
# [LEGACY]                 f"{deprioritized_count} candidates deprioritized to prevent spamming "
# [LEGACY]                 "(already received recovery DMs in the last 24 hours)."
# [LEGACY]             )
# [LEGACY]         exclusion_labels = {
# [LEGACY]             "missing_link": "no active linked pilot record",
# [LEGACY]             "already_contacted": "already received this recovery flight DM",
# [LEGACY]             "no_recent_flights": "no Live flights in the 30-day activity window",
# [LEGACY]             "activity_check_failed": "Live activity check failed",
# [LEGACY]             "assigned_executive": "Executive remains assigned to this flight",
# [LEGACY]         }
# [LEGACY]         for reason, count in exclusion_counts.items():
# [LEGACY]             if not count:
# [LEGACY]                 continue
# [LEGACY]             examples = ", ".join(exclusion_examples[reason])
# [LEGACY]             detail = f"{count} {exclusion_labels[reason]}"
# [LEGACY]             if examples:
# [LEGACY]                 detail += f" (e.g. {examples})"
# [LEGACY]             diagnostic_notes.append(detail + ".")
# [LEGACY]         report_posted = await self._send_dm_recipient_report(
# [LEGACY]             row,
# [LEGACY]             wave_labels.get(wave, f"Wave {wave}"),
# [LEGACY]             delivered_recipients,
# [LEGACY]             failed_recipients=failed_recipients,
# [LEGACY]             notes=diagnostic_notes,
# [LEGACY]         )
# [LEGACY]         if not report_posted:
# [LEGACY]             log.error(
# [LEGACY]                 "Staff report for stopped-flight wave %s on schedule %s "
# [LEGACY]                 "could not be posted; the wave will be retried.",
# [LEGACY]                 wave,
# [LEGACY]                 row["schedule_id"],
# [LEGACY]             )
# [LEGACY]         log.info(
# [LEGACY]             "Stopped-flight wave %s for schedule %s sent to %s eligible pilots.",
# [LEGACY]             wave,
# [LEGACY]             row["schedule_id"],
# [LEGACY]             len(delivered_recipients),
# [LEGACY]         )
# [LEGACY]         return report_posted
# [LEGACY] 
# [LEGACY]     async def _send_dm_recipient_report(
# [LEGACY]         self,
# [LEGACY]         row,
# [LEGACY]         event_label,
# [LEGACY]         recipients,
# [LEGACY]         failed_recipients=None,
# [LEGACY]         notes=None,
# [LEGACY]     ):
# [LEGACY]         recipient_list = "\n".join(f"• {recipient}" for recipient in recipients)
# [LEGACY]         if not recipient_list:
# [LEGACY]             recipient_list = "No eligible pilots received a DM."
# [LEGACY]         sections = [recipient_list]
# [LEGACY]         if failed_recipients:
# [LEGACY]             sections.append(
# [LEGACY]                 "**Not delivered:**\n"
# [LEGACY]                 + "\n".join(f"• {item}" for item in failed_recipients)
# [LEGACY]             )
# [LEGACY]         if notes:
# [LEGACY]             sections.append(
# [LEGACY]                 "**Selection / delivery notes:**\n"
# [LEGACY]                 + "\n".join(f"• {item}" for item in notes)
# [LEGACY]             )
# [LEGACY]         return await post_dm_report(
# [LEGACY]             self.bot,
# [LEGACY]             (
# [LEGACY]                 f"**Stopped-flight DM report · {event_label}**\n"
# [LEGACY]                 f"**{row['registration']} · {row['callsign']}** "
# [LEGACY]                 f"({row['origin_icao']} → {row['destination_icao']})\n"
# [LEGACY]                 + "\n".join(sections)
# [LEGACY]             ),
# [LEGACY]             log,
# [LEGACY]             f"stopped-flight schedule {row['schedule_id']}",
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def _send_staff_alert(self, row, elapsed):
# [LEGACY]         channel = self.bot.get_channel(STAFF_CHANNEL_ID)
# [LEGACY]         if channel is None:
# [LEGACY]             channel = await self.bot.fetch_channel(STAFF_CHANNEL_ID)
# [LEGACY]         hours = max(4, int(elapsed.total_seconds() // 3600))
# [LEGACY]         await channel.send(
# [LEGACY]             f"**Stopped flight unresolved for {hours} hours**\n"
# [LEGACY]             f"Aircraft: **{row['registration']}** · Flight: **{row['callsign']}**\n"
# [LEGACY]             f"Route: **{row['origin_icao']} → {row['destination_icao']}**\n"
# [LEGACY]             "Non-Executive crew were removed after 6 hours; no recovery pilot "
# [LEGACY]             "has claimed the flight."
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     def _claim_view(self, schedule_id):
# [LEGACY]         schedule_id = str(schedule_id)
# [LEGACY]         if schedule_id not in self._registered_views:
# [LEGACY]             view = StoppedFlightClaimView(self, schedule_id)
# [LEGACY]             self.bot.add_view(view)
# [LEGACY]             self._registered_views.add(schedule_id)
# [LEGACY]             return view
# [LEGACY]         return StoppedFlightClaimView(self, schedule_id)
# [LEGACY] 
# [LEGACY]     async def _expire_claim_messages(self, model, schedule_id, content, reply_text=None):
# [LEGACY]         incident = await model.get_incident(schedule_id)
# [LEGACY]         if incident and incident.get("alert_channel_id") and incident.get("alert_message_id"):
# [LEGACY]             await self._edit_claim_message(
# [LEGACY]                 incident["alert_channel_id"],
# [LEGACY]                 incident["alert_message_id"],
# [LEGACY]                 content,
# [LEGACY]                 reply_text=reply_text,
# [LEGACY]             )
# [LEGACY]         events = await model.get_dm_events(
# [LEGACY]             schedule_id, with_message_ids=True
# [LEGACY]         )
# [LEGACY]         for event in events or []:
# [LEGACY]             await self._edit_claim_message(
# [LEGACY]                 event["channel_id"],
# [LEGACY]                 event["message_id"],
# [LEGACY]                 content,
# [LEGACY]                 reply_text=reply_text,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     def _strike_out_claim_message(self, content):
# [LEGACY]         text = str(content or "").strip()
# [LEGACY]         if not text:
# [LEGACY]             return text
# [LEGACY]         if text.startswith("~~") and text.endswith("~~"):
# [LEGACY]             return text
# [LEGACY]         return f"~~{text}~~"
# [LEGACY] 
# [LEGACY]     async def _reply_to_claim_message(self, channel_id, message_id, content):
# [LEGACY]         try:
# [LEGACY]             channel = self.bot.get_channel(int(channel_id))
# [LEGACY]             if channel is None:
# [LEGACY]                 channel = await self.bot.fetch_channel(int(channel_id))
# [LEGACY]             message = await channel.fetch_message(int(message_id))
# [LEGACY]             await message.reply(
# [LEGACY]                 str(content).strip(),
# [LEGACY]                 allowed_mentions=discord.AllowedMentions.none(),
# [LEGACY]                 mention_author=False,
# [LEGACY]             )
# [LEGACY]         except (discord.NotFound, discord.Forbidden, discord.HTTPException):
# [LEGACY]             log.warning(
# [LEGACY]                 "Could not reply to stopped-flight claim message %s", message_id,
# [LEGACY]                 exc_info=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def _edit_claim_message(self, channel_id, message_id, content, reply_text=None):
# [LEGACY]         try:
# [LEGACY]             channel = self.bot.get_channel(int(channel_id))
# [LEGACY]             if channel is None:
# [LEGACY]                 channel = await self.bot.fetch_channel(int(channel_id))
# [LEGACY]             message = await channel.fetch_message(int(message_id))
# [LEGACY]             await message.edit(
# [LEGACY]                 content=self._strike_out_claim_message(content),
# [LEGACY]                 embed=None,
# [LEGACY]                 view=None,
# [LEGACY]             )
# [LEGACY]             if reply_text and str(reply_text).strip():
# [LEGACY]                 await channel.send(
# [LEGACY]                     str(reply_text).strip(),
# [LEGACY]                     reference=message.to_reference(),
# [LEGACY]                     allowed_mentions=discord.AllowedMentions.none(),
# [LEGACY]                 )
# [LEGACY]         except (discord.NotFound, discord.Forbidden, discord.HTTPException):
# [LEGACY]             log.warning(
# [LEGACY]                 "Could not expire stopped-flight claim message %s", message_id,
# [LEGACY]                 exc_info=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def _close_inactive_incidents(self, model, positions):
# [LEGACY]         rows = await model.list_incidents(("monitoring", "available"))
# [LEGACY]         for row in rows or []:
# [LEGACY]             schedule_id = str(row["schedule_id"])
# [LEGACY]             aircraft_id = str(row["aircraft_id"])
# [LEGACY]             position = positions.get(aircraft_id)
# [LEGACY]             if not position:
# [LEGACY]                 continue
# [LEGACY]             try:
# [LEGACY]                 state = int(_get(position, "state", -1))
# [LEGACY]             except (TypeError, ValueError):
# [LEGACY]                 continue
# [LEGACY]             if state == STOPPED_POSITION_STATE:
# [LEGACY]                 continue
# [LEGACY]             await model.update_incident(
# [LEGACY]                 schedule_id,
# [LEGACY]                 {"lifecycle": "completed"},
# [LEGACY]                 expected_lifecycle=row["lifecycle"],
# [LEGACY]             )
# [LEGACY]             if row["lifecycle"] == "available":
# [LEGACY]                 await self._expire_claim_messages(
# [LEGACY]                     model,
# [LEGACY]                     schedule_id,
# [LEGACY]                     "This flight is no longer available to claim.",
# [LEGACY]                     reply_text=(
# [LEGACY]                         "This claim expired because the aircraft is no longer available to claim."
# [LEGACY]                     ),
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]     async def _claim_member(self, interaction):
# [LEGACY]         guild = interaction.guild or self.bot.get_guild(GUILD_ID)
# [LEGACY]         if guild is None:
# [LEGACY]             return None
# [LEGACY]         member = interaction.user
# [LEGACY]         if interaction.guild is None:
# [LEGACY]             member = guild.get_member(interaction.user.id)
# [LEGACY]             if member is None:
# [LEGACY]                 try:
# [LEGACY]                     member = await guild.fetch_member(interaction.user.id)
# [LEGACY]                 except discord.HTTPException:
# [LEGACY]                     return None
# [LEGACY]         fleet_role = guild.get_role(FLEET_ROLE_ID)
# [LEGACY]         return member if fleet_role and fleet_role in member.roles else None
# [LEGACY] 
# [LEGACY]     async def claim_stopped_flight(self, interaction, schedule_id):
# [LEGACY]         _debug_log("claim_stopped_flight: user=%s schedule=%s", interaction.user.id, schedule_id)
# [LEGACY]         member = await self._claim_member(interaction)
# [LEGACY]         if member is None:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Only a member of the fleet role can claim this recovery flight.",
# [LEGACY]                 ephemeral=interaction.guild is not None,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         model = getattr(self.bot, "stopped_flight_model", None)
# [LEGACY]         if model is None:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "The booking service is unavailable. Please try again later.",
# [LEGACY]                 ephemeral=interaction.guild is not None,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         if not await model.try_claim(schedule_id, str(member.id)):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "This recovery flight has already been claimed or is no longer available.",
# [LEGACY]                 ephemeral=interaction.guild is not None,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         incident = await model.get_incident(schedule_id)
# [LEGACY]         pilot = await self.bot.pilots_model.get_pilot_by_discord_id(str(member.id))
# [LEGACY]         if not pilot or not pilot.get("ifuserid"):
# [LEGACY]             await model.release_claim(schedule_id)
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "Your Discord account is not linked to an active Infinite Flight pilot.",
# [LEGACY]                 ephemeral=interaction.guild is not None,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             manager = self.bot.if_live_manager
# [LEGACY]             ac_state = None
# [LEGACY]             if hasattr(manager, "get_live_fleet") and asyncio.iscoroutinefunction(manager.get_live_fleet):
# [LEGACY]                 fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
# [LEGACY]                 ac_state = fleet_snapshot.get(incident["aircraft_id"]) if fleet_snapshot else None
# [LEGACY]                 if ac_state is not None and not ac_state.is_stopped:
# [LEGACY]                     raise RuntimeError("The stopped flight is no longer claimable")
# [LEGACY] 
# [LEGACY]             async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]                 if ac_state is None:
# [LEGACY]                     position = await client.get_aircraft_position(incident["aircraft_id"])
# [LEGACY]                     # Allow either STOPPED (4) or IN_FLIGHT (2) if not in live session
# [LEGACY]                     state_val = int(_get(position, "state", -1))
# [LEGACY]                     is_ground = bool(_get(position, "is_on_ground", False))
# [LEGACY]                     if is_ground or state_val not in (STOPPED_POSITION_STATE, int(AircraftPersistenceState.IN_FLIGHT)):
# [LEGACY]                         raise RuntimeError("The stopped flight is no longer claimable")
# [LEGACY] 
# [LEGACY]                 schedules = (getattr(ac_state, "schedules", None) or []) if ac_state else await client.list_aircraft_schedules(incident["aircraft_id"])
# [LEGACY]                 current = next(
# [LEGACY]                     (
# [LEGACY]                         schedule
# [LEGACY]                         for schedule in schedules or []
# [LEGACY]                         if str(_get(schedule, "id")) == str(schedule_id)
# [LEGACY]                     ),
# [LEGACY]                     None,
# [LEGACY]                 )
# [LEGACY]                 current_crew = _crew_members(current) if current else []
# [LEGACY]                 used_roles = {
# [LEGACY]                     _crew_role(crew)
# [LEGACY]                     for crew in current_crew
# [LEGACY]                 }
# [LEGACY]                 assignment_role = next(
# [LEGACY]                     (
# [LEGACY]                         int(role)
# [LEGACY]                         for role in (
# [LEGACY]                             PersistentFlightCrewMemberRole.CAPTAIN,
# [LEGACY]                             PersistentFlightCrewMemberRole.FIRST_OFFICER,
# [LEGACY]                         )
# [LEGACY]                         if int(role) not in used_roles
# [LEGACY]                     ),
# [LEGACY]                     None,
# [LEGACY]                 )
# [LEGACY]                 if not current or assignment_role is None:
# [LEGACY]                     raise RuntimeError("The stopped flight is no longer claimable")
# [LEGACY]                 result = await client.assign_crew(
# [LEGACY]                     str(schedule_id), str(pilot["ifuserid"]), assignment_role
# [LEGACY]                 )
# [LEGACY]                 assigned = any(
# [LEGACY]                     _crew_user_id(crew) == str(pilot["ifuserid"])
# [LEGACY]                     for crew in _crew_members(result)
# [LEGACY]                 )
# [LEGACY]                 if not assigned:
# [LEGACY]                     raise RuntimeError("Infinite Flight did not confirm the assignment")
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.exception("Could not assign stopped-flight recovery schedule %s", schedule_id)
# [LEGACY]             _debug_log("claim_stopped_flight failed for schedule=%s", schedule_id, exc=exc)
# [LEGACY]             await model.release_claim(schedule_id)
# [LEGACY]             message = (
# [LEGACY]                 "The flight could not be claimed because it is no longer available. "
# [LEGACY]                 "Please refresh or contact a Live Admin."
# [LEGACY]                 if isinstance(exc, RuntimeError)
# [LEGACY]                 else "The assignment service failed. Please try again or contact a Live Admin."
# [LEGACY]             )
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 message,
# [LEGACY]                 ephemeral=interaction.guild is not None,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await model.confirm_claim(schedule_id, str(member.id))
# [LEGACY]         original_pilot_callsign = await self._original_pilot_callsign(incident)
# [LEGACY]         claim_text = (
# [LEGACY]             f"This recovery flight was claimed by <@{member.id}> "
# [LEGACY]             f"({pilot.get('callsign') or 'Pilot'}). "
# [LEGACY]             f"Original assigned pilot: **{original_pilot_callsign or 'Unknown'}**. "
# [LEGACY]             "This message is for the current recovery claim only."
# [LEGACY]         )
# [LEGACY]         reply_text = (
# [LEGACY]             f"This recovery flight is now claimed by <@{member.id}> "
# [LEGACY]             f"({pilot.get('callsign') or 'Pilot'}). "
# [LEGACY]             f"Original assigned pilot: **{original_pilot_callsign or 'Unknown'}**. "
# [LEGACY]             "The new pilot is assigned as the First Officer when available. "
# [LEGACY]             "Any 50/50 PIREP tracking should use the original assigned pilot as the reference."
# [LEGACY]         )
# [LEGACY]         await self._expire_claim_messages(
# [LEGACY]             model,
# [LEGACY]             schedule_id,
# [LEGACY]             claim_text,
# [LEGACY]             reply_text=reply_text,
# [LEGACY]         )
# [LEGACY]         await interaction.response.send_message(
# [LEGACY]             f"**Flight booked.** You are assigned to "
# [LEGACY]             f"{incident['registration']} · {incident['callsign']}. "
# [LEGACY]             "This recovery assignment bypasses the normal aircraft booking limit.",
# [LEGACY]             ephemeral=interaction.guild is not None,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def _start_live_flight_tracker(
# [LEGACY]         self,
# [LEGACY]         model,
# [LEGACY]         aircraft_id,
# [LEGACY]         registration,
# [LEGACY]         schedule,
# [LEGACY]         position,
# [LEGACY]         pilot,
# [LEGACY]     ):
# [LEGACY]         if not hasattr(self, "_live_flight_trackers"):
# [LEGACY]             self._live_flight_trackers = {}
# [LEGACY]         if not pilot:
# [LEGACY]             return
# [LEGACY]         discord_id = str(pilot.get("discordid") or "").strip()
# [LEGACY]         if not discord_id.isdigit():
# [LEGACY]             return
# [LEGACY]         schedule_id = str(_get(schedule, "id") or "")
# [LEGACY]         if not schedule_id:
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if str(aircraft_id) in self._live_flight_trackers:
# [LEGACY]             existing = self._live_flight_trackers[str(aircraft_id)]
# [LEGACY]             if existing.get("schedule_id") == schedule_id:
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             user = self.bot.get_user(int(discord_id))
# [LEGACY]             if user is None:
# [LEGACY]                 user = await self.bot.fetch_user(int(discord_id))
# [LEGACY]             if not user:
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             v2_flight_id = str(_get(position, "v2_flight_id") or "").strip()
# [LEGACY]             step_climbs = None
# [LEGACY]             fpl_items = []
# [LEGACY]             if v2_flight_id and position:
# [LEGACY]                 fpl_items = await self._get_flight_plan_items(v2_flight_id)
# [LEGACY]                 if fpl_items:
# [LEGACY]                     step_climbs = _parse_step_climbs_from_flight_plan(
# [LEGACY]                         fpl_items,
# [LEGACY]                         float(_get(position, "altitude", 0.0) or 0.0),
# [LEGACY]                         float(_get(position, "latitude", 0.0) or 0.0),
# [LEGACY]                         float(_get(position, "longitude", 0.0) or 0.0),
# [LEGACY]                         float(_get(position, "speed", 0.0) or 0.0),
# [LEGACY]                     )
# [LEGACY]                 else:
# [LEGACY]                     step_climbs = []
# [LEGACY] 
# [LEGACY]             dest_icao = str(_get(schedule, "destination_icao") or "").strip().upper()
# [LEGACY]             dist_nm, eta_m = _flight_progress(self.bot, position, dest_icao)
# [LEGACY]             is_approach = (eta_m is not None and eta_m <= 40) or (dist_nm is not None and dist_nm <= 150)
# [LEGACY] 
# [LEGACY]             map_file = await self._generate_flight_map_file(
# [LEGACY]                 schedule=schedule,
# [LEGACY]                 position=position,
# [LEGACY]                 flight_plan_items=fpl_items,
# [LEGACY]                 registration=registration,
# [LEGACY]                 focus_approach=is_approach,
# [LEGACY]             )
# [LEGACY]             has_map = map_file is not None
# [LEGACY] 
# [LEGACY]             embed = self._build_live_flight_embed(
# [LEGACY]                 registration=registration,
# [LEGACY]                 schedule=schedule,
# [LEGACY]                 position=position,
# [LEGACY]                 status="ENROUTE",
# [LEGACY]                 pilot=pilot,
# [LEGACY]                 step_climbs=step_climbs,
# [LEGACY]                 has_map=has_map,
# [LEGACY]             )
# [LEGACY]             if map_file:
# [LEGACY]                 msg = await user.send(embed=embed, file=map_file)
# [LEGACY]             else:
# [LEGACY]                 msg = await user.send(embed=embed)
# [LEGACY]             origin_icao = str(_get(schedule, "origin_icao") or "").strip().upper()
# [LEGACY]             destination_icao = str(_get(schedule, "destination_icao") or "").strip().upper()
# [LEGACY]             callsign = str(_get(schedule, "callsign") or registration).strip().upper()
# [LEGACY]             now_ts = int(_utcnow().timestamp())
# [LEGACY]             tracker_data = {
# [LEGACY]                 "schedule_id": schedule_id,
# [LEGACY]                 "aircraft_id": str(aircraft_id),
# [LEGACY]                 "registration": str(registration),
# [LEGACY]                 "discord_user_id": str(discord_id),
# [LEGACY]                 "channel_id": str(msg.channel.id),
# [LEGACY]                 "message_id": str(msg.id),
# [LEGACY]                 "origin_icao": origin_icao,
# [LEGACY]                 "destination_icao": destination_icao,
# [LEGACY]                 "callsign": callsign,
# [LEGACY]                 "status": "enroute",
# [LEGACY]                 "v2_flight_id": v2_flight_id,
# [LEGACY]                 "last_map_ts": now_ts if has_map else 0,
# [LEGACY]                 "has_map": has_map,
# [LEGACY]                 "is_approach": is_approach,
# [LEGACY]             }
# [LEGACY]             self._live_flight_trackers[str(aircraft_id)] = tracker_data
# [LEGACY]             if hasattr(model, "save_live_flight_tracker"):
# [LEGACY]                 res = model.save_live_flight_tracker(**tracker_data)
# [LEGACY]                 if asyncio.iscoroutine(res):
# [LEGACY]                     await res
# [LEGACY]             log.info(
# [LEGACY]                 "Sent live flight tracker DM for %s (%s) to pilot <@%s>",
# [LEGACY]                 registration,
# [LEGACY]                 callsign,
# [LEGACY]                 discord_id,
# [LEGACY]             )
# [LEGACY]         except discord.Forbidden:
# [LEGACY]             log.warning(
# [LEGACY]                 "Cannot DM live flight tracker to pilot %s: DMs closed or forbidden.",
# [LEGACY]                 discord_id,
# [LEGACY]             )
# [LEGACY]         except Exception:
# [LEGACY]             log.exception(
# [LEGACY]                 "Failed to send live flight tracker for aircraft %s schedule %s",
# [LEGACY]                 aircraft_id,
# [LEGACY]                 schedule_id,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def _get_flight_plan_items(self, v2_flight_id: str) -> list:
# [LEGACY]         if not v2_flight_id:
# [LEGACY]             return []
# [LEGACY]         if not hasattr(self, "_flight_plan_cache"):
# [LEGACY]             self._flight_plan_cache = {}
# [LEGACY]         cached = self._flight_plan_cache.get(v2_flight_id)
# [LEGACY]         if cached is not None:
# [LEGACY]             return cached
# [LEGACY]         if_api = getattr(self.bot, "if_api_manager", None)
# [LEGACY]         if not if_api or not hasattr(if_api, "get_flight_plan"):
# [LEGACY]             return []
# [LEGACY]         try:
# [LEGACY]             res = if_api.get_flight_plan(v2_flight_id)
# [LEGACY]             if asyncio.iscoroutine(res):
# [LEGACY]                 res = await res
# [LEGACY]             if res and isinstance(res, dict):
# [LEGACY]                 items = res.get("result", {}).get("flightPlanItems") or []
# [LEGACY]                 self._flight_plan_cache[v2_flight_id] = items
# [LEGACY]                 return items
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Could not fetch flight plan for flight %s", v2_flight_id)
# [LEGACY]         return []
# [LEGACY] 
# [LEGACY]     async def _generate_flight_map_file(
# [LEGACY]         self,
# [LEGACY]         schedule: Any,
# [LEGACY]         position: Any,
# [LEGACY]         flight_plan_items: Optional[list] = None,
# [LEGACY]         registration: Optional[str] = None,
# [LEGACY]         focus_approach: bool = False,
# [LEGACY]     ) -> Optional[discord.File]:
# [LEGACY]         map_service = getattr(self.bot, "route_map_service", None)
# [LEGACY]         if not map_service or not position:
# [LEGACY]             return None
# [LEGACY]         dep = str(_get(schedule, "origin_icao") or "").strip().upper()
# [LEGACY]         arr = str(_get(schedule, "destination_icao") or "").strip().upper()
# [LEGACY]         if not dep or not arr or dep == "???" or arr == "???":
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             curr_lat_val = _get(position, "latitude")
# [LEGACY]             curr_lon_val = _get(position, "longitude")
# [LEGACY]             curr_lat = float(curr_lat_val) if curr_lat_val is not None else None
# [LEGACY]             curr_lon = float(curr_lon_val) if curr_lon_val is not None else None
# [LEGACY]             if curr_lat is not None and curr_lon is not None:
# [LEGACY]                 if abs(curr_lat) < 0.01 and abs(curr_lon) < 0.01:
# [LEGACY]                     curr_lat = None
# [LEGACY]                     curr_lon = None
# [LEGACY]             heading = float(_get(position, "heading", 0.0) or 0.0)
# [LEGACY]             reg = str(registration or _get(schedule, "callsign") or "").strip().upper()
# [LEGACY]             res = map_service.create_route_map(
# [LEGACY]                 dep=dep,
# [LEGACY]                 arr=arr,
# [LEGACY]                 flight_plan_waypoints=_flatten_fpl_items(flight_plan_items),
# [LEGACY]                 current_lat=curr_lat,
# [LEGACY]                 current_lon=curr_lon,
# [LEGACY]                 heading=heading,
# [LEGACY]                 registration=reg,
# [LEGACY]                 focus_approach=focus_approach,
# [LEGACY]             )
# [LEGACY]             buf = await res if asyncio.iscoroutine(res) else res
# [LEGACY]             if buf and hasattr(buf, "read") and not hasattr(buf, "_mock_return_value"):
# [LEGACY]                 if hasattr(buf, "seek"):
# [LEGACY]                     buf.seek(0)
# [LEGACY]                 return discord.File(buf, filename="flight_map.png")
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Could not generate flight map for %s (%s -> %s)", registration, dep, arr)
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     def _build_live_flight_embed(
# [LEGACY]         self,
# [LEGACY]         registration: str,
# [LEGACY]         schedule: Any,
# [LEGACY]         position: Any,
# [LEGACY]         status: str = "ENROUTE",
# [LEGACY]         pilot: Optional[Dict[str, Any]] = None,
# [LEGACY]         step_climbs: Optional[List[Dict[str, Any]]] = None,
# [LEGACY]         has_map: bool = False,
# [LEGACY]     ) -> discord.Embed:
# [LEGACY]         origin = str(_get(schedule, "origin_icao") or "???").strip().upper()
# [LEGACY]         destination = str(_get(schedule, "destination_icao") or "???").strip().upper()
# [LEGACY]         callsign = str(_get(schedule, "callsign") or registration).strip().upper()
# [LEGACY] 
# [LEGACY]         airports = getattr(getattr(self.bot, "flightdata", None), "airports_db", None) or {}
# [LEGACY]         orig_apt = airports.get(origin)
# [LEGACY]         dest_apt = airports.get(destination)
# [LEGACY]         orig_name = (orig_apt.get("name") or "").strip() if orig_apt else ""
# [LEGACY]         dest_name = (dest_apt.get("name") or "").strip() if dest_apt else ""
# [LEGACY] 
# [LEGACY]         orig_label = orig_apt.get("municipality") or orig_name if orig_apt else ""
# [LEGACY]         dest_label = dest_apt.get("municipality") or dest_name if dest_apt else ""
# [LEGACY] 
# [LEGACY]         orig_label_str = f" *({orig_label})*" if orig_label else ""
# [LEGACY]         dest_label_str = f" *({dest_label})*" if dest_label else ""
# [LEGACY]         route_desc = f"**{origin}**{orig_label_str} -> **{destination}**{dest_label_str} · **{registration}**"
# [LEGACY] 
# [LEGACY]         pilot_callsign = str((pilot or {}).get("callsign") or "").strip()
# [LEGACY]         if pilot_callsign:
# [LEGACY]             route_desc += f" · **{pilot_callsign}**"
# [LEGACY] 
# [LEGACY]         alt = float(_get(position, "altitude", 0.0) or 0.0)
# [LEGACY]         speed = float(_get(position, "speed", 0.0) or 0.0)
# [LEGACY]         vs = float(_get(position, "vertical_speed", 0.0) or 0.0)
# [LEGACY] 
# [LEGACY]         fl = round(alt / 100)
# [LEGACY]         alt_str = f"FL{fl} ({int(alt):,} ft)" if alt >= 10000 else f"{int(alt):,} ft"
# [LEGACY]         spd_str = f"{int(speed)} kts"
# [LEGACY] 
# [LEGACY]         if vs > 300:
# [LEGACY]             phase = "Enroute (Climbing)"
# [LEGACY]         elif vs < -300:
# [LEGACY]             phase = "Enroute (Descending)"
# [LEGACY]         else:
# [LEGACY]             phase = "Enroute"
# [LEGACY] 
# [LEGACY]         distance, eta = _flight_progress(self.bot, position, destination)
# [LEGACY]         dist_str = f"{int(distance):,} NM" if distance is not None else "Calculating..."
# [LEGACY] 
# [LEGACY]         now_utc = _utcnow()
# [LEGACY]         now_ts = int(now_utc.timestamp())
# [LEGACY] 
# [LEGACY]         if status == "LANDED":
# [LEGACY]             color = discord.Color.green()
# [LEGACY]             title = f"Flight Completed · {callsign}"
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title=title,
# [LEGACY]                 description=f"{route_desc}\n\nWelcome to **{destination}**! The flight has ended and aircraft is parked.",
# [LEGACY]                 color=color,
# [LEGACY]                 timestamp=now_utc,
# [LEGACY]             )
# [LEGACY]             return embed
# [LEGACY]         elif status == "STOPPED":
# [LEGACY]             color = discord.Color.orange()
# [LEGACY]             title = f"Aircraft Paused at TOD · {callsign}"
# [LEGACY]             stopped_at = _parse_utc(_get(position, "updated_at")) or now_utc
# [LEGACY]             stopped_zulu = stopped_at.strftime("%H:%M") + "Z"
# [LEGACY]             stopped_ts = int(stopped_at.timestamp())
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title=title,
# [LEGACY]                 description=f"{route_desc}\n**Paused at TOD** · **{alt_str}** · **{spd_str}** · **{dist_str}**",
# [LEGACY]                 color=color,
# [LEGACY]                 timestamp=now_utc,
# [LEGACY]             )
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="ARRIVAL WINDOW",
# [LEGACY]                 value=f"Paused since **{stopped_zulu}** (<t:{stopped_ts}:R>)\n-# Resume flight within 6 hours to prevent recovery unassignment",
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY]             if has_map:
# [LEGACY]                 embed.set_image(url="attachment://flight_map.png")
# [LEGACY]             return embed
# [LEGACY] 
# [LEGACY]         # ENROUTE status
# [LEGACY]         if eta is not None:
# [LEGACY]             eta_ts = now_ts + int(eta * 60)
# [LEGACY]             eta_dt = datetime.fromtimestamp(eta_ts, tz=timezone.utc)
# [LEGACY]             eta_zulu = eta_dt.strftime("%H:%M") + "Z"
# [LEGACY]             if eta_dt.date() != now_utc.date():
# [LEGACY]                 eta_zulu = eta_dt.strftime("%d %b %H:%M") + "Z"
# [LEGACY]             eta_val = f"**{eta_zulu}** (<t:{eta_ts}:R>)\n-# Local: <t:{eta_ts}:t>"
# [LEGACY] 
# [LEGACY]             if eta > 40:
# [LEGACY]                 color = discord.Color(QATAR_MAROON)
# [LEGACY]                 title = f"Live Flight Tracker · {callsign}"
# [LEGACY]                 tod_min = eta - 40
# [LEGACY]                 tod_ts = now_ts + int(tod_min * 60)
# [LEGACY]                 tod_dt = datetime.fromtimestamp(tod_ts, tz=timezone.utc)
# [LEGACY]                 tod_zulu = tod_dt.strftime("%H:%M") + "Z"
# [LEGACY]                 if tod_dt.date() != now_utc.date():
# [LEGACY]                     tod_zulu = tod_dt.strftime("%d %b %H:%M") + "Z"
# [LEGACY]                 tod_val = f"**{tod_zulu}** (<t:{tod_ts}:R>)\n-# Take controls ~40m prior"
# [LEGACY]             else:
# [LEGACY]                 color = discord.Color.gold()
# [LEGACY]                 title = f"Within Arrival Window · {callsign}"
# [LEGACY]                 tod_val = f"**Take controls now!**\n-# Within arrival window (<t:{eta_ts}:R>)"
# [LEGACY]         else:
# [LEGACY]             color = discord.Color(QATAR_MAROON)
# [LEGACY]             title = f"Live Flight Tracker · {callsign}"
# [LEGACY]             tod_val = "Calculating...\n-# Based on ground speed"
# [LEGACY]             eta_val = "Calculating...\n-# Based on ground speed"
# [LEGACY] 
# [LEGACY]         telemetry_line = f"**{phase}** · **{alt_str}** · **{spd_str}** · **{dist_str}**"
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=title,
# [LEGACY]             description=f"{route_desc}\n{telemetry_line}",
# [LEGACY]             color=color,
# [LEGACY]             timestamp=now_utc,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         # Step climbs row (if any)
# [LEGACY]         if step_climbs:
# [LEGACY]             sc_lines = []
# [LEGACY]             for sc in step_climbs:
# [LEGACY]                 target_fl = sc["target_fl"]
# [LEGACY]                 wpt = sc["waypoint"]
# [LEGACY]                 min_rem = sc["min_remaining"]
# [LEGACY]                 ts = sc["step_ts"]
# [LEGACY]                 zulu = sc["step_zulu"]
# [LEGACY]                 if min_rem <= 10:
# [LEGACY]                     sc_lines.append(f"**FL{target_fl} at {wpt}** · **Immediate / NOW!** ({zulu})")
# [LEGACY]                 else:
# [LEGACY]                     sc_lines.append(f"**FL{target_fl} at {wpt}** · {zulu} (<t:{ts}:R>)")
# [LEGACY]             sc_value = "\n".join(sc_lines) + "\n-# Adjust autopilot altitude at waypoint"
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="STEP CLIMBS",
# [LEGACY]                 value=sc_value,
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         # Focused action row (TOD & ETA)
# [LEGACY]         embed.add_field(name="TOP OF DESCENT (TOD)", value=tod_val, inline=True)
# [LEGACY]         embed.add_field(name="ESTIMATED ARRIVAL", value=eta_val, inline=True)
# [LEGACY] 
# [LEGACY]         if has_map:
# [LEGACY]             embed.set_image(url="attachment://flight_map.png")
# [LEGACY] 
# [LEGACY]         return embed
# [LEGACY] 
# [LEGACY]     async def _update_live_flight_trackers(
# [LEGACY]         self,
# [LEGACY]         client,
# [LEGACY]         model,
# [LEGACY]         fleet,
# [LEGACY]         positions,
# [LEGACY]         schedules_by_aircraft,
# [LEGACY]     ):
# [LEGACY]         if not getattr(self, "_live_flight_trackers", None):
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         completed_ids = []
# [LEGACY]         for aircraft_id, tracker in list(self._live_flight_trackers.items()):
# [LEGACY]             try:
# [LEGACY]                 schedule_id = tracker.get("schedule_id")
# [LEGACY]                 registration = tracker.get("registration", "Aircraft")
# [LEGACY]                 channel_id = tracker.get("channel_id")
# [LEGACY]                 message_id = tracker.get("message_id")
# [LEGACY]                 if not channel_id or not message_id:
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 position = positions.get(aircraft_id)
# [LEGACY]                 aircraft_schedules = schedules_by_aircraft.get(aircraft_id, [])
# [LEGACY]                 current_schedule = next(
# [LEGACY]                     (s for s in aircraft_schedules if str(_get(s, "id") or "") == schedule_id),
# [LEGACY]                     None,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 if current_schedule is None:
# [LEGACY]                     status = "LANDED"
# [LEGACY]                     completed_ids.append(aircraft_id)
# [LEGACY]                 else:
# [LEGACY]                     pos_state = int(_get(position, "state", -1)) if position else -1
# [LEGACY]                     is_ground = bool(_get(position, "is_on_ground", False)) if position else False
# [LEGACY]                     speed = float(_get(position, "speed", 0.0)) if position else 0.0
# [LEGACY] 
# [LEGACY]                     if pos_state == STOPPED_POSITION_STATE or (not is_ground and speed < 30 and pos_state != 1):
# [LEGACY]                         status = "STOPPED"
# [LEGACY]                     elif is_ground and speed < 30:
# [LEGACY]                         status = "LANDED"
# [LEGACY]                         completed_ids.append(aircraft_id)
# [LEGACY]                     else:
# [LEGACY]                         status = "ENROUTE"
# [LEGACY] 
# [LEGACY]                 channel = self.bot.get_channel(int(channel_id))
# [LEGACY]                 if channel is None:
# [LEGACY]                     try:
# [LEGACY]                         channel = await self.bot.fetch_channel(int(channel_id))
# [LEGACY]                     except Exception:
# [LEGACY]                         channel = None
# [LEGACY] 
# [LEGACY]                 if channel:
# [LEGACY]                     try:
# [LEGACY]                         v2_flight_id = str(_get(position, "v2_flight_id") or tracker.get("v2_flight_id") or "").strip()
# [LEGACY]                         if v2_flight_id and not tracker.get("v2_flight_id"):
# [LEGACY]                             tracker["v2_flight_id"] = v2_flight_id
# [LEGACY] 
# [LEGACY]                         fpl_items = []
# [LEGACY]                         step_climbs = None
# [LEGACY]                         if v2_flight_id and status in ("ENROUTE", "STOPPED") and position:
# [LEGACY]                             fpl_items = await self._get_flight_plan_items(v2_flight_id)
# [LEGACY]                             if fpl_items and status == "ENROUTE":
# [LEGACY]                                 step_climbs = _parse_step_climbs_from_flight_plan(
# [LEGACY]                                     fpl_items,
# [LEGACY]                                     float(_get(position, "altitude", 0.0) or 0.0),
# [LEGACY]                                     float(_get(position, "latitude", 0.0) or 0.0),
# [LEGACY]                                     float(_get(position, "longitude", 0.0) or 0.0),
# [LEGACY]                                     float(_get(position, "speed", 0.0) or 0.0),
# [LEGACY]                                 )
# [LEGACY]                             else:
# [LEGACY]                                 step_climbs = []
# [LEGACY] 
# [LEGACY]                         dest_icao = str(_get(current_schedule or tracker, "destination_icao") or "").strip().upper()
# [LEGACY]                         dist_nm, eta_m = _flight_progress(self.bot, position, dest_icao)
# [LEGACY]                         is_approach = (eta_m is not None and eta_m <= 40) or (dist_nm is not None and dist_nm <= 150)
# [LEGACY]                         was_approach = bool(tracker.get("is_approach", False))
# [LEGACY] 
# [LEGACY]                         now_ts = int(_utcnow().timestamp())
# [LEGACY]                         last_map_ts = int(tracker.get("last_map_ts") or 0)
# [LEGACY]                         has_map = bool(tracker.get("has_map", False))
# [LEGACY] 
# [LEGACY]                         if status == "ENROUTE" and tracker.get("is_stopped_map"):
# [LEGACY]                             tracker["is_stopped_map"] = False
# [LEGACY] 
# [LEGACY]                         # Regenerate flight plan map every 15 minutes (900s),
# [LEGACY]                         # or immediately if transitioning to approach mode or paused at TOD
# [LEGACY]                         is_stopped = (status == "STOPPED")
# [LEGACY]                         should_refresh_map = (
# [LEGACY]                             position is not None
# [LEGACY]                             and (
# [LEGACY]                                 (
# [LEGACY]                                     status == "ENROUTE"
# [LEGACY]                                     and (
# [LEGACY]                                         last_map_ts == 0
# [LEGACY]                                         or (is_approach and not was_approach)
# [LEGACY]                                         or (now_ts - last_map_ts >= 900)
# [LEGACY]                                     )
# [LEGACY]                                 )
# [LEGACY]                                 or (
# [LEGACY]                                     is_stopped
# [LEGACY]                                     and not tracker.get("is_stopped_map", False)
# [LEGACY]                                 )
# [LEGACY]                             )
# [LEGACY]                         )
# [LEGACY] 
# [LEGACY]                         map_file = None
# [LEGACY]                         if should_refresh_map:
# [LEGACY]                             focus_map = is_approach or is_stopped
# [LEGACY]                             map_file = await self._generate_flight_map_file(
# [LEGACY]                                 schedule=current_schedule or tracker,
# [LEGACY]                                 position=position,
# [LEGACY]                                 flight_plan_items=fpl_items,
# [LEGACY]                                 registration=registration,
# [LEGACY]                                 focus_approach=focus_map,
# [LEGACY]                             )
# [LEGACY]                             if map_file:
# [LEGACY]                                 tracker["last_map_ts"] = now_ts
# [LEGACY]                                 tracker["has_map"] = True
# [LEGACY]                                 tracker["is_approach"] = focus_map
# [LEGACY]                                 if is_stopped:
# [LEGACY]                                     tracker["is_stopped_map"] = True
# [LEGACY]                                 has_map = True
# [LEGACY]                         elif is_approach != was_approach:
# [LEGACY]                             tracker["is_approach"] = is_approach
# [LEGACY] 
# [LEGACY]                         completed_view = None
# [LEGACY]                         if status == "LANDED":
# [LEGACY]                             has_map = False
# [LEGACY]                             discord_user_id = tracker.get("discord_user_id")
# [LEGACY]                             if discord_user_id:
# [LEGACY]                                 try:
# [LEGACY]                                     completed_view = LiveFlightCompletedView(
# [LEGACY]                                         bot=self.bot,
# [LEGACY]                                         registration=registration,
# [LEGACY]                                         schedule=current_schedule or tracker,
# [LEGACY]                                         pilot_discord_id=int(discord_user_id),
# [LEGACY]                                     )
# [LEGACY]                                 except Exception:
# [LEGACY]                                     log.exception("Could not create LiveFlightCompletedView for %s", registration)
# [LEGACY] 
# [LEGACY]                         msg = await channel.fetch_message(int(message_id))
# [LEGACY]                         embed = self._build_live_flight_embed(
# [LEGACY]                             registration=registration,
# [LEGACY]                             schedule=current_schedule or tracker,
# [LEGACY]                             position=position,
# [LEGACY]                             status=status,
# [LEGACY]                             step_climbs=step_climbs,
# [LEGACY]                             has_map=has_map,
# [LEGACY]                         )
# [LEGACY]                         if status == "LANDED":
# [LEGACY]                             await msg.edit(embed=embed, view=completed_view)
# [LEGACY]                         elif map_file:
# [LEGACY]                             await msg.edit(embed=embed, attachments=[map_file])
# [LEGACY]                         else:
# [LEGACY]                             await msg.edit(embed=embed)
# [LEGACY]                     except discord.NotFound:
# [LEGACY]                         log.debug("Live flight tracker DM message %s not found; stopping tracking.", message_id)
# [LEGACY]                         completed_ids.append(aircraft_id)
# [LEGACY]                     except discord.Forbidden:
# [LEGACY]                         log.warning("Live flight tracker DM forbidden for user %s; stopping tracking.", tracker.get("discord_user_id"))
# [LEGACY]                         completed_ids.append(aircraft_id)
# [LEGACY] 
# [LEGACY]                 if status == "LANDED":
# [LEGACY]                     if hasattr(model, "update_live_flight_tracker_status"):
# [LEGACY]                         await model.update_live_flight_tracker_status(schedule_id, "completed")
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Error updating live flight tracker for aircraft %s", aircraft_id)
# [LEGACY] 
# [LEGACY]         for ac_id in completed_ids:
# [LEGACY]             self._live_flight_trackers.pop(ac_id, None)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def setup(bot):
# [LEGACY]     await bot.add_cog(StoppedFlightMonitor(bot))
