
"""Public command showing Qatari Virtual aircraft with claimable scheduled routes in Live Mode."""

import asyncio
from difflib import SequenceMatcher
import logging
import os
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from cogs.airline_hubs import RETIRED_REGISTRATIONS, is_cargo_registration

log = logging.getLogger(__name__)

ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
TOKEN_OWNER_ID = 1

FLEET_CACHE_SECONDS = 300
SCHEDULE_CACHE_SECONDS = 300
PAGE_SIZE = 10

# Queue color thresholds based on assigned flights before the next
# unassigned route.
GREEN_MAX_FLIGHTS_AHEAD = 0
YELLOW_MAX_FLIGHTS_AHEAD = 2

def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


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


def _aircraft_category(aircraft):
    registration = str(
        _get(aircraft, "registration", "") or ""
    ).strip().upper()
    if is_cargo_registration(registration):
        return "Qatar Cargo"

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


def _available_fleet(fleet, include_retired=False):
    if include_retired:
        return fleet
    return [
        aircraft
        for aircraft in fleet
        if str(_get(aircraft, "registration", "") or "").strip().upper()
        not in RETIRED_REGISTRATIONS
    ]


def _normalize_registration(value):
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _registration_search_aliases(aircraft):
    registration = _normalize_registration(_get(aircraft, "registration", ""))
    aliases = {registration}

    if registration.startswith("A7"):
        aliases.add("A" + registration[2:])
    if registration.startswith("IF"):
        aliases.add(registration[2:])
    if registration.startswith("IFA"):
        aliases.add(registration[3:])

    return {alias for alias in aliases if alias}


def _match_aircraft_registration(fleet, query):
    normalized_query = _normalize_registration(query)
    if len(normalized_query) < 3:
        return None, []

    exact_matches = [
        aircraft
        for aircraft in fleet
        if normalized_query in _registration_search_aliases(aircraft)
    ]
    if len(exact_matches) == 1:
        return exact_matches[0], []
    if len(exact_matches) > 1:
        return None, exact_matches

    scored = []
    for aircraft in fleet:
        aliases = _registration_search_aliases(aircraft)
        if not aliases:
            continue
        best_score = max(
            SequenceMatcher(None, normalized_query, alias).ratio()
            for alias in aliases
        )
        if best_score >= 0.72:
            scored.append((best_score, aircraft))

    scored.sort(
        key=lambda item: (
            -item[0],
            str(_get(item[1], "registration", "")).upper(),
        )
    )
    if scored and (
        len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.12
    ):
        return scored[0][1], []
    return None, [aircraft for _, aircraft in scored[:5]]


def _state_label(position):
    labels = {
        0: "Unknown",
        1: "On ground",
        2: "In flight",
        3: "Cancelled",
        4: "Stopped",
        5: "Maintenance",
    }

    raw = _get(position, "state", None)

    try:
        return labels.get(int(raw), f"Unknown ({raw})")
    except (TypeError, ValueError):
        return str(raw if raw is not None else "Unknown")


def _sequence(schedule):
    try:
        return int(_get(schedule, "sequence", 0))
    except (TypeError, ValueError):
        return 0


def _sorted_schedules(schedules):
    return sorted(schedules or [], key=_sequence)


def _route_status_number(schedule):
    try:
        raw = _get(schedule, "status", None)
        if isinstance(raw, str):
            mapping = {
                "UNKNOWN": 0,
                "SCHEDULED": 1,
                "BOARDING": 2,
                "BOARDED": 3,
                "TAXIING_TO_RUNWAY": 4,
                "TAXIINGTORUNWAY": 4,
                "IN_FLIGHT": 6,
                "INFLIGHT": 6,
                "DIVERTED": 7,
                "DELAYED": 8,
                "CANCELLED": 9,
                "TAXIING_TO_PARKING": 10,
                "TAXIINGTOPARKING": 10,
                "ARRIVED": 11,
                "COMPLETED": 11,
            }
            norm = raw.strip().upper().replace(" ", "_")
            if norm in mapping:
                return mapping[norm]
        return int(raw)
    except (TypeError, ValueError):
        return None


def _is_unavailable_status(schedule):
    # Delayed routes (8) remain active; only cancelled and arrived routes are terminal.
    return _route_status_number(schedule) in {9, 11}


def _active_schedules(schedules):
    """Remove duplicate IDs and completed or cancelled routes."""
    by_id = {}
    no_id = []

    for route in _sorted_schedules(schedules):
        route_id = _get(route, "id")

        if route_id in (None, ""):
            no_id.append(route)
            continue

        key = str(route_id)
        previous = by_id.get(key)

        if previous is None:
            by_id[key] = route
            continue

        previous_terminal = _is_unavailable_status(previous)
        current_terminal = _is_unavailable_status(route)

        if current_terminal and not previous_terminal:
            by_id[key] = route
        elif current_terminal == previous_terminal:
            if (
                not (_get(previous, "crew", []) or [])
                and (_get(route, "crew", []) or [])
            ):
                by_id[key] = route

    unique = list(by_id.values()) + no_id

    return [
        route
        for route in _sorted_schedules(unique)
        if not _is_unavailable_status(route)
    ]


def _next_claimable_index(schedules):
    """Find the first active route without assigned crew."""
    for index, route in enumerate(schedules):
        if not (_get(route, "crew", []) or []):
            return index

    return None


def _queue_color(assigned_before):
    """Return an embed color based on assigned flights ahead in the queue."""
    if assigned_before <= GREEN_MAX_FLIGHTS_AHEAD:
        return discord.Color.green()

    if assigned_before <= YELLOW_MAX_FLIGHTS_AHEAD:
        return discord.Color.yellow()

    return discord.Color.red()


def _queue_emoji(assigned_before):
    """Return the matching queue indicator."""
    if assigned_before <= GREEN_MAX_FLIGHTS_AHEAD:
        return "🟢"

    if assigned_before <= YELLOW_MAX_FLIGHTS_AHEAD:
        return "🟡"

    return "🔴"


def _queue_group(assigned_before):
    if assigned_before <= GREEN_MAX_FLIGHTS_AHEAD:
        return "green"
    if assigned_before <= YELLOW_MAX_FLIGHTS_AHEAD:
        return "yellow"
    return "red"


class AvailabilityView(discord.ui.View):
    """Public, paginated aircraft availability list."""

    def __init__(self, cog, rows, failed_count=0, page=0, stopped_rows=None, include_book_button=False):
        super().__init__(timeout=None)

        self.cog = cog
        self.rows = rows
        self.stopped_rows = list(stopped_rows or [])
        self.failed_count = failed_count
        self.page = page
        self.include_book_button = include_book_button
        self.pages = self._build_pages()

        self._update_buttons()

    def _build_pages(self):
        pages = []
        if self.stopped_rows:
            stopped_sorted = sorted(
                self.stopped_rows,
                key=lambda item: str(item.get("registration", "")).upper(),
            )
            pages.extend(
                ("stopped", stopped_sorted[start:start + PAGE_SIZE])
                for start in range(0, len(stopped_sorted), PAGE_SIZE)
            )

        grouped = {"green": [], "yellow": [], "red": []}
        for row in sorted(self.rows, key=lambda item: item[0].upper()):
            grouped[_queue_group(row[4])].append(row)

        for group in ("green", "yellow", "red"):
            rows = grouped[group]
            pages.extend(
                (group, rows[start:start + PAGE_SIZE])
                for start in range(0, len(rows), PAGE_SIZE)
            )
        return pages

    def _update_buttons(self):
        self.clear_items()

        previous = discord.ui.Button(
            label="Previous",
            style=discord.ButtonStyle.secondary,
            disabled=self.page <= 0,
            custom_id="available-aircraft:previous",
        )
        previous.callback = self.previous_page
        self.add_item(previous)

        next_button = discord.ui.Button(
            label="Next",
            style=discord.ButtonStyle.secondary,
            disabled=self.page + 1 >= len(self.pages),
            custom_id="available-aircraft:next",
        )
        next_button.callback = self.next_page
        self.add_item(next_button)

        refresh = discord.ui.Button(
            label="Refresh",
            style=discord.ButtonStyle.primary,
            emoji="🔄",
            custom_id="available-aircraft:refresh",
        )
        refresh.callback = self.refresh_list
        self.add_item(refresh)

        if self.include_book_button:
            book = discord.ui.Button(
                label="Book Flight",
                style=discord.ButtonStyle.success,
                emoji="🛫",
                custom_id="available-aircraft:book-flight",
            )
            book.callback = self.book_flight
            self.add_item(book)

    def make_embed(self):
        total_pages = max(1, len(self.pages))
        page_group, page_rows = (
            self.pages[self.page] if self.pages else ("green", [])
        )
        page_colors = {
            "stopped": discord.Color.orange(),
            "green": discord.Color.green(),
            "yellow": discord.Color.yellow(),
            "red": discord.Color.red(),
        }
        group_labels = {
            "stopped": "🛑 Stopped Flights (Needs Pilot)",
            "green": "🟢 Ready now",
            "yellow": "🟡 1–2 assigned flights ahead",
            "red": "🔴 3 or more assigned flights ahead",
        }

        embed = discord.Embed(
            title=f"Qatari Virtual · Aircraft Availability · {group_labels[page_group]}",
            description=(
                "Stopped flights (airborne / TOD holds) are shown first, followed by "
                "**on-ground** aircraft with claimable routes. In-flight aircraft are excluded.\n\n"
                "Ground aircraft are grouped by queue status: green first, then yellow, "
                "then red. Use **Previous**, **Next**, or **Refresh** to browse."
            ),
            color=page_colors[page_group],
        )

        if not page_rows:
            embed.add_field(
                name="No claimable routes found",
                value=(
                    "No available routes were found in the latest scan. "
                    "Try refreshing or run this command again later."
                ),
                inline=False,
            )
        elif page_group == "stopped":
            for item in page_rows:
                reg = item.get("registration", "Unknown")
                model = item.get("model") or "Model unknown"
                tod_label = "TOD Hold" if item.get("stopped_at_tod") else "Airborne"
                disp = item.get("stopped_display_time") or "N/A"
                callsign = item.get("callsign") or "No callsign"
                route = item.get("route") or "No route"
                pilot = item.get("pilot") or "Unknown"
                embed.add_field(
                    name=f"🛑 {reg} · {model}",
                    value=(
                        f"**Status:** Stopped in air ({tod_label}) · **{disp}**\n"
                        f"**Flight:** `{callsign}` ({route})\n"
                        f"**Last pilot:** {pilot}"
                    ),
                    inline=False,
                )
        else:
            for row in page_rows:
                registration, model, route, active_count, assigned_count = row

                details = (
                    f"**Next route:** {route}\n"
                    f"**Active routes:** {active_count}\n"
                    f"**Assigned flights ahead:** {assigned_count}"
                )

                embed.add_field(
                    name=(
                        f"{_queue_emoji(assigned_count)} "
                        f"{registration} · {model}"
                    ),
                    value=details,
                    inline=False,
                )

        if self.failed_count:
            embed.add_field(
                name="Some aircraft could not be checked",
                value=(
                    f"{self.failed_count} aircraft could not be verified "
                    "because of an API error or rate limit. Cached results "
                    "are retained where available; try Refresh again later."
                ),
                inline=False,
            )

        embed.set_footer(
            text=(
                f"{group_labels[page_group]} · Page {self.page + 1}/{total_pages} · "
                "The schedule snapshot includes the full organization fleet; "
                "cached results are retained during API limits."
            )
        )

        return embed

    @staticmethod
    def _message_page(interaction):
        if not interaction.message or not interaction.message.embeds:
            return 0
        footer = interaction.message.embeds[0].footer.text or ""
        for section in footer.split("·"):
            section = section.strip()
            if section.startswith("Page "):
                try:
                    return max(0, int(section[5:].split("/", 1)[0]) - 1)
                except (TypeError, ValueError):
                    return 0
        return 0

    async def _edit(self, interaction, page, force_refresh=False):
        await interaction.response.defer()
        try:
            rows, failed_count, stopped_rows = await self.cog.collect_availability(
                force_refresh=force_refresh
            )
            updated_view = AvailabilityView(
                self.cog,
                rows,
                failed_count=failed_count,
                page=page,
                stopped_rows=stopped_rows,
                include_book_button=self.include_book_button,
            )
            updated_view.page = min(
                max(0, page),
                max(0, len(updated_view.pages) - 1),
            )
            updated_view._update_buttons()
            await interaction.edit_original_response(
                embed=updated_view.make_embed(),
                view=updated_view,
            )
        except Exception:
            log.exception("Failed to update public aircraft availability")
            await interaction.followup.send(
                "I couldn't update the aircraft list right now. "
                "Please try again shortly.",
                ephemeral=True,
            )

    async def previous_page(self, interaction):
        await self._edit(interaction, self._message_page(interaction) - 1)

    async def next_page(self, interaction):
        await self._edit(interaction, self._message_page(interaction) + 1)

    async def refresh_list(self, interaction):
        await self._edit(
            interaction,
            self._message_page(interaction),
            force_refresh=True,
        )

    async def book_flight(self, interaction):
        request_cog = self.cog.bot.get_cog("RequestFlightCog")
        if request_cog is None or not hasattr(request_cog, "start_request_flight_flow"):
            await interaction.response.send_message(
                "Flight booking is currently unavailable. Please try `/request-flight` shortly.",
                ephemeral=True,
            )
            return
        await request_cog.start_request_flight_flow(interaction)


class AvailableAircraftCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._fleet = None
        self._fleet_at = 0.0
        self._fleet_lock = asyncio.Lock()
        self._schedule_cache = {}

    async def cog_load(self):
        self.bot.add_view(AvailabilityView(self, []))

    async def _get_fleet(self, client, include_retired=False):
        now = time.monotonic()

        if (
            self._fleet is not None
            and now - self._fleet_at < FLEET_CACHE_SECONDS
        ):
            return _available_fleet(self._fleet, include_retired)

        async with self._fleet_lock:
            now = time.monotonic()

            if (
                self._fleet is not None
                and now - self._fleet_at < FLEET_CACHE_SECONDS
            ):
                return _available_fleet(self._fleet, include_retired)

            fleet = await client.list_organization_aircraft(ORG_ID)
            self._fleet = sorted(
                list(fleet or []),
                key=lambda item: str(_get(item, "registration", "")),
            )
            fleet_service = getattr(self.bot, "fleet_service", None)
            if fleet_service is not None:
                try:
                    await fleet_service.enrich_fleet(self._fleet)
                except Exception:
                    log.exception(
                        "Could not enrich aircraft availability with VA database models."
                    )
            self._fleet_at = time.monotonic()

            return _available_fleet(self._fleet, include_retired)

    async def _get_organization_schedules(self, client):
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

    @staticmethod
    def _availability_row(aircraft, schedules):
        schedules = _active_schedules(schedules)
        if not schedules:
            return None

        claim_index = _next_claimable_index(schedules)
        if claim_index is None:
            return None

        registration = str(
            _get(aircraft, "registration", "Unknown registration")
            or "Unknown registration"
        )
        route = schedules[claim_index]
        origin = _get(route, "origin_icao") or "???"
        destination = _get(route, "destination_icao") or "???"
        model = _aircraft_model(aircraft) or "Model unknown"
        livery_name = _get(aircraft, "livery_name")
        if livery_name and str(livery_name).casefold() not in model.casefold():
            model = f"{model} · {livery_name}"
        assigned_before = sum(
            1
            for item in schedules[:claim_index]
            if _get(item, "crew", []) or []
        )

        return (
            registration,
            model,
            f"{origin} → {destination}",
            len(schedules),
            assigned_before,
        )

    async def collect_availability(self, force_refresh=False):
        if not ORG_ID:
            raise RuntimeError("IF_ORGANIZATION_ID is not configured")
        manager = getattr(self.bot, "if_live_manager", None)
        if manager is None:
            raise RuntimeError("Infinite Flight Live manager is not initialized")
        oryxgate = getattr(self.bot, "oryxgate_manager", None)
        if oryxgate is not None and getattr(oryxgate, "is_configured", False):
            return await self._collect_availability_oryxgate(
                manager,
                oryxgate,
                force_refresh=force_refresh,
            )
        if not ORG_ID:
            raise RuntimeError("IF_ORGANIZATION_ID is not configured")

        manager = getattr(self.bot, "if_live_manager", None)

        if manager is None:
            raise RuntimeError(
                "Infinite Flight Live manager is not initialized"
            )


        async with await manager.get_client(TOKEN_OWNER_ID) as client:
            fleet = await self._get_fleet(client)
            now = time.monotonic()
            cache_fresh = all(
                (
                    str(_get(aircraft, "id", "") or _get(aircraft, "aircraft_id", ""))
                    in self._schedule_cache
                    and now
                    - self._schedule_cache[
                        str(_get(aircraft, "id", "") or _get(aircraft, "aircraft_id", ""))
                    ][0]
                    < SCHEDULE_CACHE_SECONDS
                )
                for aircraft in fleet
            )

            refresh_failed = False
            if force_refresh or not cache_fresh:
                try:
                    organization_schedules = await self._get_organization_schedules(
                        client
                    )
                    schedules_by_aircraft = {}
                    for schedule in organization_schedules:
                        aircraft_id = str(_get(schedule, "aircraft_id") or "")
                        if aircraft_id:
                            schedules_by_aircraft.setdefault(
                                aircraft_id, []
                            ).append(schedule)

                    refreshed_at = time.monotonic()
                    for aircraft in fleet:
                        aircraft_id = str(
                            _get(aircraft, "id", "")
                            or _get(aircraft, "aircraft_id", "")
                        )
                        if aircraft_id:
                            self._schedule_cache[aircraft_id] = (
                                refreshed_at,
                                schedules_by_aircraft.get(aircraft_id, []),
                            )
                except Exception:
                    refresh_failed = True
                    log.exception(
                        "Could not refresh organization schedules for "
                        "/available-aircraft; using cached snapshots where available"
                    )

            live_snapshot = None
            try:
                live_snapshot = await manager.get_live_fleet(
                    ORG_ID,
                    pilot_id=TOKEN_OWNER_ID,
                )
            except Exception:
                log.warning(
                    "Could not fetch live fleet snapshot for /available-aircraft; "
                    "falling back to unfiltered ground list",
                    exc_info=True,
                )

            fleet_by_id = {
                str(_get(ac, "id", "") or _get(ac, "aircraft_id", "")): ac
                for ac in fleet
            }

            stopped_rows = []
            parked_ids = None
            if live_snapshot is not None:
                parked_ids = {
                    str(ac.aircraft_id)
                    for ac in live_snapshot.get_parked_aircraft()
                }
                for ac in live_snapshot.get_stopped_aircraft():
                    reg = str(getattr(ac, "registration", "") or "").strip().upper()
                    if not reg or reg in RETIRED_REGISTRATIONS:
                        continue
                    fleet_ac = fleet_by_id.get(str(ac.aircraft_id))
                    model = _aircraft_model(fleet_ac) if fleet_ac else ""
                    sched = ac.active_schedule or {}
                    callsign = sched.get("callsign") or ac.multiplayer_callsign or "No callsign"
                    route = (
                        f"{sched.get('origin_icao')} → {sched.get('destination_icao')}"
                        if sched.get("origin_icao") and sched.get("destination_icao")
                        else "No route"
                    )
                    pilot = ac.last_pilot_username or ac.last_pilot_id or "Unknown"
                    stopped_rows.append(
                        {
                            "registration": reg,
                            "model": model,
                            "callsign": callsign,
                            "route": route,
                            "stopped_display_time": ac.stopped_display_time,
                            "stopped_at_tod": bool(ac.stopped_at_tod),
                            "pilot": pilot,
                        }
                    )

            rows = []
            failed_count = len(fleet) if refresh_failed else 0
            for aircraft in fleet:
                aircraft_id = str(
                    _get(aircraft, "id", "")
                    or _get(aircraft, "aircraft_id", "")
                )
                if parked_ids is not None and aircraft_id not in parked_ids:
                    continue
                cached = self._schedule_cache.get(aircraft_id)
                if not cached:
                    if not refresh_failed:
                        failed_count += 1
                    continue

                row = self._availability_row(aircraft, cached[1])
                if row:
                    rows.append(row)

            rows.sort(key=lambda row: row[0].upper())
            return rows, failed_count, stopped_rows

    def _partition_availability(self, fleet, live_snapshot, refresh_failed=False):
        fleet_by_id = {
            str(_get(ac, "id", "") or _get(ac, "aircraft_id", "")): ac
            for ac in fleet
        }

        stopped_rows = []
        parked_ids = None
        if live_snapshot is not None:
            parked_ids = {
                str(ac.aircraft_id)
                for ac in live_snapshot.get_parked_aircraft()
            }
            for ac in live_snapshot.get_stopped_aircraft():
                reg = str(getattr(ac, "registration", "") or "").strip().upper()
                if not reg or reg in RETIRED_REGISTRATIONS:
                    continue
                fleet_ac = fleet_by_id.get(str(ac.aircraft_id))
                model = _aircraft_model(fleet_ac) if fleet_ac else ""
                sched = ac.active_schedule or {}
                callsign = sched.get("callsign") or ac.multiplayer_callsign or "No callsign"
                route = (
                    f"{sched.get('origin_icao')} → {sched.get('destination_icao')}"
                    if sched.get("origin_icao") and sched.get("destination_icao")
                    else "No route"
                )
                pilot = ac.last_pilot_username or ac.last_pilot_id or "Unknown"
                stopped_rows.append(
                    {
                        "registration": reg,
                        "model": model,
                        "callsign": callsign,
                        "route": route,
                        "stopped_display_time": ac.stopped_display_time,
                        "stopped_at_tod": bool(ac.stopped_at_tod),
                        "pilot": pilot,
                    }
                )

        rows = []
        failed_count = len(fleet) if refresh_failed else 0
        for aircraft in fleet:
            aircraft_id = str(
                _get(aircraft, "id", "")
                or _get(aircraft, "aircraft_id", "")
            )
            if parked_ids is not None and aircraft_id not in parked_ids:
                continue
            cached = self._schedule_cache.get(aircraft_id)
            if not cached:
                if not refresh_failed:
                    failed_count += 1
                continue

            row = self._availability_row(aircraft, cached[1])
            if row:
                rows.append(row)

        rows.sort(key=lambda row: row[0].upper())
        return rows, failed_count, stopped_rows

    async def _collect_availability_oryxgate(self, manager, oryxgate, force_refresh=False):
        live_snapshot = await manager.get_live_fleet(
            ORG_ID,
            pilot_id=TOKEN_OWNER_ID,
        )
        fleet = _available_fleet(list(live_snapshot))
        fleet_service = getattr(self.bot, "fleet_service", None)
        if fleet_service is not None and fleet:
            try:
                await fleet_service.enrich_fleet(fleet)
            except Exception:
                log.exception(
                    "Could not enrich aircraft availability with VA database models."
                )

        now = time.monotonic()
        cache_fresh = all(
            (
                str(_get(aircraft, "id", "") or _get(aircraft, "aircraft_id", ""))
                in self._schedule_cache
                and now
                - self._schedule_cache[
                    str(_get(aircraft, "id", "") or _get(aircraft, "aircraft_id", ""))
                ][0]
                < SCHEDULE_CACHE_SECONDS
            )
            for aircraft in fleet
        )

        refresh_failed = False
        if force_refresh or not cache_fresh:
            try:
                sched_resp = await oryxgate.get_fleet_schedules()
                organization_schedules = (sched_resp.get("data") or {}).get("schedules") or []
                schedules_by_aircraft = {}
                for schedule in organization_schedules:
                    aircraft_id = str(_get(schedule, "aircraft_id") or "")
                    if aircraft_id:
                        schedules_by_aircraft.setdefault(
                            aircraft_id, []
                        ).append(schedule)

                refreshed_at = time.monotonic()
                for aircraft in fleet:
                    aircraft_id = str(
                        _get(aircraft, "id", "")
                        or _get(aircraft, "aircraft_id", "")
                    )
                    if aircraft_id:
                        self._schedule_cache[aircraft_id] = (
                            refreshed_at,
                            schedules_by_aircraft.get(aircraft_id, []),
                        )
            except Exception:
                refresh_failed = True
                log.exception(
                    "Could not refresh OryxGate schedules for "
                    "/available-aircraft; using cached snapshots where available"
                )

        return self._partition_availability(fleet, live_snapshot, refresh_failed=refresh_failed)

    async def _search_availability_oryxgate(self, manager, oryxgate, query):
        live_snapshot = await manager.get_live_fleet(
            ORG_ID,
            pilot_id=TOKEN_OWNER_ID,
        )
        fleet = list(live_snapshot)
        fleet_service = getattr(self.bot, "fleet_service", None)
        if fleet_service is not None and fleet:
            try:
                await fleet_service.enrich_fleet(fleet)
            except Exception:
                log.exception(
                    "Could not enrich search availability with VA database models."
                )
        known_registrations = {
            str(_get(aircraft, "registration", "") or "").strip().upper()
            for aircraft in fleet
        }
        fleet.extend(
            {
                "id": f"retired:{registration}",
                "registration": registration,
            }
            for registration in sorted(RETIRED_REGISTRATIONS - known_registrations)
        )
        aircraft, suggestions = _match_aircraft_registration(fleet, query)
        if aircraft is None:
            return None, suggestions

        aircraft_id = str(
            _get(aircraft, "id", "") or _get(aircraft, "aircraft_id", "")
        )
        aircraft_reg = str(_get(aircraft, "registration", "") or "").strip().upper()
        if aircraft_reg in RETIRED_REGISTRATIONS:
            aircraft_schedules = []
        else:
            sched_resp = await oryxgate.get_aircraft_schedules(aircraft_id or aircraft_reg)
            aircraft_schedules = (sched_resp.get("data") or {}).get("schedules") or []

        row = self._availability_row(aircraft, aircraft_schedules)
        return (aircraft, row), []

    async def search_availability(self, query):
        if not ORG_ID:
            raise RuntimeError("IF_ORGANIZATION_ID is not configured")
        manager = getattr(self.bot, "if_live_manager", None)
        if manager is None:
            raise RuntimeError("Infinite Flight Live manager is not initialized")
        oryxgate = getattr(self.bot, "oryxgate_manager", None)
        if oryxgate is not None and getattr(oryxgate, "is_configured", False):
            return await self._search_availability_oryxgate(manager, oryxgate, query)
        if not ORG_ID:
            raise RuntimeError("IF_ORGANIZATION_ID is not configured")

        manager = getattr(self.bot, "if_live_manager", None)
        if manager is None:
            raise RuntimeError(
                "Infinite Flight Live manager is not initialized"
            )


        async with await manager.get_client(TOKEN_OWNER_ID) as client:
            fleet = list(
                await self._get_fleet(client, include_retired=True)
            )
            known_registrations = {
                str(_get(aircraft, "registration", "") or "").strip().upper()
                for aircraft in fleet
            }
            fleet.extend(
                {
                    "id": f"retired:{registration}",
                    "registration": registration,
                }
                for registration in sorted(RETIRED_REGISTRATIONS - known_registrations)
            )
            aircraft, suggestions = _match_aircraft_registration(fleet, query)
            if aircraft is None:
                return None, suggestions

            schedules = await self._get_organization_schedules(client)

        aircraft_id = str(
            _get(aircraft, "id", "") or _get(aircraft, "aircraft_id", "")
        )
        aircraft_schedules = [
            schedule
            for schedule in schedules
            if str(_get(schedule, "aircraft_id", "") or "") == aircraft_id
        ]
        row = self._availability_row(aircraft, aircraft_schedules)
        return (aircraft, row), []

    async def open_ephemeral_availability(self, interaction: discord.Interaction):
        """Show available aircraft ephemerally with a Book Flight button (used by Dispatch Center)."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            rows, failed_count, stopped_rows = await self.collect_availability()
            view = AvailabilityView(
                self,
                rows,
                failed_count,
                stopped_rows=stopped_rows,
                include_book_button=True,
            )
            await interaction.followup.send(
                embed=view.make_embed(),
                view=view,
                ephemeral=True,
            )
        except Exception:
            log.exception("Failed to load ephemeral available aircraft")
            await interaction.followup.send(
                "I couldn't load aircraft availability right now. "
                "Please try again shortly.",
                ephemeral=True,
            )

    @app_commands.command(
        name="available-aircraft",
        description="Show aircraft with an unassigned scheduled route.",
    )
    @app_commands.describe(
        registration=(
            "Search by registration, e.g. IF-FXQK or A7BFC; punctuation is optional."
        )
    )
    async def available_aircraft(
        self,
        interaction: discord.Interaction,
        registration: str = None,
    ):
        await interaction.response.defer(thinking=True)

        try:
            if registration:
                result, suggestions = await self.search_availability(registration)
                if result is None:
                    if suggestions:
                        suggestion_text = ", ".join(
                            str(_get(item, "registration", "Unknown"))
                            for item in suggestions
                        )
                        message = (
                            f"I couldn't uniquely match **{registration}**. "
                            f"Did you mean: {suggestion_text}?"
                        )
                    else:
                        message = (
                            f"No organization aircraft matched **{registration}**. "
                            "Try a short form, such as `FXQK`, or use the "
                            "full registration."
                        )
                    await interaction.followup.send(message, ephemeral=True)
                    return

                aircraft, row = result
                aircraft_registration = str(
                    _get(aircraft, "registration", "Unknown") or "Unknown"
                )
                live_manager = getattr(self.bot, "if_live_manager", None)
                if live_manager is not None and aircraft_registration.upper() not in RETIRED_REGISTRATIONS:
                    try:
                        live_snapshot = await live_manager.get_live_fleet(
                            ORG_ID,
                            pilot_id=TOKEN_OWNER_ID,
                        )
                        live_ac = live_snapshot.get(aircraft_registration)
                        if live_ac is not None and live_ac.is_actively_flying:
                            sched = live_ac.active_schedule or {}
                            cs = sched.get("callsign") or live_ac.multiplayer_callsign or "Active flight"
                            route_txt = (
                                f" (`{sched.get('origin_icao')} → {sched.get('destination_icao')}`)"
                                if sched.get("origin_icao") and sched.get("destination_icao")
                                else ""
                            )
                            pilot_txt = live_ac.last_pilot_username or live_ac.last_pilot_id or "Unknown pilot"
                            await interaction.followup.send(
                                f"✈️ **{aircraft_registration}** is currently **in flight** "
                                f"(`{cs}`{route_txt} · {pilot_txt}) and is not parked on the ground.",
                                ephemeral=True,
                            )
                            return
                        if live_ac is not None and live_ac.is_stopped:
                            sched = live_ac.active_schedule or {}
                            cs = sched.get("callsign") or live_ac.multiplayer_callsign or "No callsign"
                            route_txt = (
                                f" (`{sched.get('origin_icao')} → {sched.get('destination_icao')}`)"
                                if sched.get("origin_icao") and sched.get("destination_icao")
                                else ""
                            )
                            pilot_txt = live_ac.last_pilot_username or live_ac.last_pilot_id or "Unknown pilot"
                            tod_label = "TOD Hold" if live_ac.stopped_at_tod else "Airborne"
                            await interaction.followup.send(
                                f"🛑 **{aircraft_registration}** is currently **stopped in the air** "
                                f"({tod_label} · **{live_ac.stopped_display_time}**)\n"
                                f"**Flight:** `{cs}`{route_txt} · **Last pilot:** {pilot_txt}",
                                ephemeral=True,
                            )
                            return
                    except Exception:
                        log.debug(
                            "Could not check live state for registration search %s",
                            aircraft_registration,
                            exc_info=True,
                        )
                aircraft_registration = str(
                    _get(aircraft, "registration", "Unknown") or "Unknown"
                )
                if row is None:
                    if aircraft_registration.upper() in RETIRED_REGISTRATIONS:
                        await interaction.followup.send(
                            f"**{aircraft_registration}** is retired and cannot be "
                            "claimed.",
                            ephemeral=True,
                        )
                        return
                    await interaction.followup.send(
                        f"**{aircraft_registration}** is in the organization fleet, "
                        "but it has no currently claimable scheduled route.",
                        ephemeral=True,
                    )
                    return

                view = AvailabilityView(self, [row])
                await interaction.followup.send(
                    content=f"Registration search: **{aircraft_registration}**",
                    embed=view.make_embed(),
                    view=view,
                    ephemeral=True,
                )
                return

            rows, failed_count, stopped_rows = await self.collect_availability()

            view = AvailabilityView(
                self,
                rows,
                failed_count,
                stopped_rows=stopped_rows,
                include_book_button=self.include_book_button,
            )



            await interaction.followup.send(
                embed=view.make_embed(),
                view=view,
            )

        except Exception:
            log.exception("Failed to load available aircraft")

            await interaction.followup.send(
                "I couldn't load aircraft availability right now. "
                "Please try again shortly.",
                ephemeral=True,
            )


async def setup(bot):
    await bot.add_cog(AvailableAircraftCog(bot))
