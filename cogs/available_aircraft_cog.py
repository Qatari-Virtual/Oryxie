"""Public command showing Qatari Virtual aircraft with claimable scheduled routes in Live Mode.

Revamped to read shared fleet & schedule caches directly from LiveFleetService
with RequestPriority.HIGH on interactive refreshes (0 position calls triggered).
"""

from difflib import SequenceMatcher
import logging
import os
import re

import discord
from discord import app_commands
from discord.ext import commands

from api.if_live_manager import RequestPriority, if_live_context
from cogs.airline_hubs import RETIRED_REGISTRATIONS, is_cargo_registration

log = logging.getLogger("oryxie.available_aircraft")

ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
TOKEN_OWNER_ID = 1

FLEET_CACHE_SECONDS = 300
SCHEDULE_CACHE_SECONDS = 300
PAGE_SIZE = 10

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
    registration = str(_get(aircraft, "registration", "") or "").strip().upper()
    if is_cargo_registration(registration):
        return "Qatar Cargo"

    model = re.sub(r"[^a-z0-9]", "", _aircraft_model(aircraft).lower())
    if model.startswith("airbus") or (model.startswith("a") and len(model) > 1 and model[1].isdigit()):
        return "Airbus"
    if model.startswith("boeing") or model.startswith(("777", "787", "737", "747", "757", "767", "717", "727")):
        return "Boeing"
    return "Other"


def _available_fleet(fleet, include_retired=False):
    if include_retired:
        return fleet
    return [
        aircraft
        for aircraft in fleet
        if str(_get(aircraft, "registration", "") or "").strip().upper() not in RETIRED_REGISTRATIONS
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
        best_score = max(SequenceMatcher(None, normalized_query, alias).ratio() for alias in aliases)
        if best_score >= 0.72:
            scored.append((best_score, aircraft))

    scored.sort(key=lambda item: (-item[0], str(_get(item[1], "registration", "")).upper()))
    if scored and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.12):
        return scored[0][1], []
    return None, [aircraft for _, aircraft in scored[:5]]


def _state_label(position):
    labels = {0: "Unknown", 1: "On ground", 2: "In flight", 3: "Cancelled", 4: "Stopped", 5: "Maintenance"}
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
        return int(_get(schedule, "status", None))
    except (TypeError, ValueError):
        return None


def _is_unavailable_status(schedule):
    return _route_status_number(schedule) in {9, 11}


def _active_schedules(schedules):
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
            if not (_get(previous, "crew", []) or []) and (_get(route, "crew", []) or []):
                by_id[key] = route

    unique = list(by_id.values()) + no_id
    return [route for route in _sorted_schedules(unique) if not _is_unavailable_status(route)]


def _next_claimable_index(schedules):
    for index, route in enumerate(schedules):
        if not (_get(route, "crew", []) or []):
            return index
    return None


def _queue_color(assigned_before):
    if assigned_before <= GREEN_MAX_FLIGHTS_AHEAD:
        return discord.Color.green()
    if assigned_before <= YELLOW_MAX_FLIGHTS_AHEAD:
        return discord.Color.yellow()
    return discord.Color.red()


def _queue_emoji(assigned_before):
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

    def __init__(self, cog, rows, failed_count=0, page=0):
        super().__init__(timeout=None)
        self.cog = cog
        self.rows = rows
        self.failed_count = failed_count
        self.page = page
        self.pages = self._build_pages()
        self._update_buttons()

    def _build_pages(self):
        grouped = {"green": [], "yellow": [], "red": []}
        for row in sorted(self.rows, key=lambda item: item[0].upper()):
            grouped[_queue_group(row[4])].append(row)
        pages = []
        for group in ("green", "yellow", "red"):
            rows = grouped[group]
            pages.extend((group, rows[start:start + PAGE_SIZE]) for start in range(0, len(rows), PAGE_SIZE))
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

    def make_embed(self):
        total_pages = max(1, len(self.pages))
        page_group, page_rows = self.pages[self.page] if self.pages else ("green", [])
        page_colors = {"green": discord.Color.green(), "yellow": discord.Color.yellow(), "red": discord.Color.red()}
        group_labels = {
            "green": "🟢 Ready now",
            "yellow": "🟡 1–2 assigned flights ahead",
            "red": "🔴 3 or more assigned flights ahead",
        }

        embed = discord.Embed(
            title=f"Qatari Virtual · Aircraft Availability · {group_labels[page_group]}",
            description=(
                "Public live-schedule snapshot. **Available** means the next unassigned active route can be requested.\n"
                "This command only checks schedules; it never assigns a flight.\n\n"
                "Aircraft are grouped by queue status: green first, then yellow, then red. "
                "Queue status counts assigned flights before the next unassigned route; it is not a guaranteed waiting time.\n"
                "Use **Refresh** to check updated availability."
                "\n\nUse **Previous**, **Next**, or **Refresh** to browse the live list."
            ),
            color=page_colors[page_group],
        )

        if not page_rows:
            embed.add_field(
                name="No claimable routes found",
                value="No available routes were found in the latest scan. Try refreshing or run this command again later.",
                inline=False,
            )
        else:
            for registration, model, route, active_count, assigned_count in page_rows:
                embed.add_field(
                    name=f"{_queue_emoji(assigned_count)} {registration} · {model}",
                    value=(
                        f"**Next route:** {route}\n"
                        f"**Active routes:** {active_count}\n"
                        f"**Assigned flights ahead:** {assigned_count}"
                    ),
                    inline=False,
                )

        if self.failed_count:
            embed.add_field(
                name="Some aircraft could not be checked",
                value=(
                    f"{self.failed_count} aircraft could not be verified because of an API error or rate limit. "
                    "Cached results are retained where available; try Refresh again later."
                ),
                inline=False,
            )

        embed.set_footer(
            text=(
                f"{group_labels[page_group]} · Page {self.page + 1}/{total_pages} · "
                "The schedule snapshot includes the full organization fleet; cached results are retained during API limits."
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
            rows, failed_count = await self.cog.collect_availability(force_refresh=force_refresh)
            updated_view = AvailabilityView(self.cog, rows, failed_count=failed_count, page=page)
            updated_view.page = min(max(0, page), max(0, len(updated_view.pages) - 1))
            updated_view._update_buttons()
            await interaction.edit_original_response(embed=updated_view.make_embed(), view=updated_view)
        except Exception:
            log.exception("Failed to update public aircraft availability")
            await interaction.followup.send(
                "I couldn't update the aircraft list right now. Please try again shortly.",
                ephemeral=True,
            )

    async def previous_page(self, interaction):
        await self._edit(interaction, self._message_page(interaction) - 1)

    async def next_page(self, interaction):
        await self._edit(interaction, self._message_page(interaction) + 1)

    async def refresh_list(self, interaction):
        await self._edit(interaction, self._message_page(interaction), force_refresh=True)


class AvailableAircraftCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_view(AvailabilityView(self, []))

    async def _load_shared_fleet_and_schedules(self, *, force_schedules: bool = False, include_retired: bool = False):
        if not ORG_ID:
            raise RuntimeError("IF_ORGANIZATION_ID is not configured")
        manager = getattr(self.bot, "if_live_manager", None)
        if manager is None:
            raise RuntimeError("Infinite Flight Live manager is not initialized")

        fleet_service = manager.fleet_service
        await fleet_service.hydrate_on_startup()

        with if_live_context("AvailableAircraft.lookup", RequestPriority.HIGH):
            async with await manager.get_client(TOKEN_OWNER_ID, caller="AvailableAircraft.lookup", priority=RequestPriority.HIGH) as client:
                raw_fleet = await fleet_service._get_fleet_list(client, ORG_ID, force=False)
                fleet = sorted(list(raw_fleet or []), key=lambda item: str(_get(item, "registration", "")))
                va_fleet_service = getattr(self.bot, "fleet_service", None)
                if va_fleet_service is not None:
                    try:
                        await va_fleet_service.enrich_fleet(fleet)
                    except Exception:
                        log.exception("Could not enrich fleet models for /available-aircraft")
                schedules = await fleet_service._get_organization_schedules(client, ORG_ID, force=force_schedules)

        return _available_fleet(fleet, include_retired=include_retired), list(schedules or [])

    @staticmethod
    def _availability_row(aircraft, schedules):
        schedules = _active_schedules(schedules)
        if not schedules:
            return None
        claim_index = _next_claimable_index(schedules)
        if claim_index is None:
            return None
        registration = str(_get(aircraft, "registration", "Unknown registration") or "Unknown registration")
        route = schedules[claim_index]
        origin = _get(route, "origin_icao") or "???"
        destination = _get(route, "destination_icao") or "???"
        model = _aircraft_model(aircraft) or "Model unknown"
        livery_name = _get(aircraft, "livery_name")
        if livery_name and str(livery_name).casefold() not in model.casefold():
            model = f"{model} · {livery_name}"
        assigned_before = sum(1 for item in schedules[:claim_index] if _get(item, "crew", []) or [])
        return (registration, model, f"{origin} → {destination}", len(schedules), assigned_before)

    async def collect_availability(self, force_refresh=False):
        try:
            fleet, schedules = await self._load_shared_fleet_and_schedules(force_schedules=bool(force_refresh), include_retired=False)
            failed_count = 0
        except Exception:
            manager = getattr(self.bot, "if_live_manager", None)
            snap = getattr(getattr(manager, "fleet_service", None), "_cached_snapshot", None) if manager else None
            if snap is None:
                raise
            log.warning("[AVAILABLE-AIRCRAFT] Falling back to cached snapshot after API error")
            fleet = _available_fleet(list(snap.fleet_list or []), include_retired=False)
            schedules = list(snap.all_schedules or [])
            failed_count = len(fleet)

        by_aircraft = {}
        for schedule in schedules:
            aircraft_id = str(_get(schedule, "aircraft_id") or "")
            if aircraft_id:
                by_aircraft.setdefault(aircraft_id, []).append(schedule)

        rows = []
        for aircraft in fleet:
            aircraft_id = str(_get(aircraft, "id", "") or _get(aircraft, "aircraft_id", ""))
            row = self._availability_row(aircraft, by_aircraft.get(aircraft_id, []))
            if row:
                rows.append(row)

        rows.sort(key=lambda row: row[0].upper())
        return rows, failed_count

    async def search_availability(self, query):
        fleet, schedules = await self._load_shared_fleet_and_schedules(force_schedules=False, include_retired=True)
        fleet = list(fleet)
        known_registrations = {str(_get(ac, "registration", "") or "").strip().upper() for ac in fleet}
        fleet.extend({"id": f"retired:{reg}", "registration": reg} for reg in sorted(RETIRED_REGISTRATIONS - known_registrations))

        aircraft, suggestions = _match_aircraft_registration(fleet, query)
        if aircraft is None:
            return None, suggestions

        aircraft_id = str(_get(aircraft, "id", "") or _get(aircraft, "aircraft_id", ""))
        aircraft_schedules = [s for s in schedules if str(_get(s, "aircraft_id", "") or "") == aircraft_id]
        row = self._availability_row(aircraft, aircraft_schedules)
        return (aircraft, row), []

    @app_commands.command(
        name="available-aircraft",
        description="Show aircraft with an unassigned scheduled route.",
    )
    @app_commands.describe(
        registration="Search by registration, e.g. IF-FXQK or A7BFC; punctuation is optional."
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
                        suggestion_text = ", ".join(str(_get(item, "registration", "Unknown")) for item in suggestions)
                        message = f"I couldn't uniquely match **{registration}**. Did you mean: {suggestion_text}?"
                    else:
                        message = f"No organization aircraft matched **{registration}**. Try a short form, such as `FXQK`, or use the full registration."
                    await interaction.followup.send(message, ephemeral=True)
                    return

                aircraft, row = result
                aircraft_registration = str(_get(aircraft, "registration", "Unknown") or "Unknown")
                if row is None:
                    if aircraft_registration.upper() in RETIRED_REGISTRATIONS:
                        await interaction.followup.send(f"**{aircraft_registration}** is retired and cannot be claimed.", ephemeral=True)
                        return
                    await interaction.followup.send(
                        f"**{aircraft_registration}** is in the organization fleet, but it has no currently claimable scheduled route.",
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

            rows, failed_count = await self.collect_availability()
            view = AvailabilityView(self, rows, failed_count)
            await interaction.followup.send(embed=view.make_embed(), view=view)
        except Exception:
            log.exception("Failed to load available aircraft")
            await interaction.followup.send("I couldn't load aircraft availability right now. Please try again shortly.", ephemeral=True)


async def setup(bot):
    await bot.add_cog(AvailableAircraftCog(bot))

# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] 
# [LEGACY] """Public command showing Qatari Virtual aircraft with claimable scheduled routes in Live Mode."""
# [LEGACY] 
# [LEGACY] import asyncio
# [LEGACY] from difflib import SequenceMatcher
# [LEGACY] import logging
# [LEGACY] import os
# [LEGACY] import re
# [LEGACY] import time
# [LEGACY] 
# [LEGACY] import discord
# [LEGACY] from discord import app_commands
# [LEGACY] from discord.ext import commands
# [LEGACY] 
# [LEGACY] from cogs.airline_hubs import RETIRED_REGISTRATIONS, is_cargo_registration
# [LEGACY] 
# [LEGACY] log = logging.getLogger(__name__)
# [LEGACY] 
# [LEGACY] ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
# [LEGACY] TOKEN_OWNER_ID = 1
# [LEGACY] 
# [LEGACY] FLEET_CACHE_SECONDS = 300
# [LEGACY] SCHEDULE_CACHE_SECONDS = 300
# [LEGACY] PAGE_SIZE = 10
# [LEGACY] 
# [LEGACY] # Queue color thresholds based on assigned flights before the next
# [LEGACY] # unassigned route.
# [LEGACY] GREEN_MAX_FLIGHTS_AHEAD = 0
# [LEGACY] YELLOW_MAX_FLIGHTS_AHEAD = 2
# [LEGACY] 
# [LEGACY] def _get(obj, key, default=None):
# [LEGACY]     if isinstance(obj, dict):
# [LEGACY]         return obj.get(key, default)
# [LEGACY]     return getattr(obj, key, default)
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
# [LEGACY]     return ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _aircraft_category(aircraft):
# [LEGACY]     registration = str(
# [LEGACY]         _get(aircraft, "registration", "") or ""
# [LEGACY]     ).strip().upper()
# [LEGACY]     if is_cargo_registration(registration):
# [LEGACY]         return "Qatar Cargo"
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
# [LEGACY] def _available_fleet(fleet, include_retired=False):
# [LEGACY]     if include_retired:
# [LEGACY]         return fleet
# [LEGACY]     return [
# [LEGACY]         aircraft
# [LEGACY]         for aircraft in fleet
# [LEGACY]         if str(_get(aircraft, "registration", "") or "").strip().upper()
# [LEGACY]         not in RETIRED_REGISTRATIONS
# [LEGACY]     ]
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _normalize_registration(value):
# [LEGACY]     return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _registration_search_aliases(aircraft):
# [LEGACY]     registration = _normalize_registration(_get(aircraft, "registration", ""))
# [LEGACY]     aliases = {registration}
# [LEGACY] 
# [LEGACY]     if registration.startswith("A7"):
# [LEGACY]         aliases.add("A" + registration[2:])
# [LEGACY]     if registration.startswith("IF"):
# [LEGACY]         aliases.add(registration[2:])
# [LEGACY]     if registration.startswith("IFA"):
# [LEGACY]         aliases.add(registration[3:])
# [LEGACY] 
# [LEGACY]     return {alias for alias in aliases if alias}
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _match_aircraft_registration(fleet, query):
# [LEGACY]     normalized_query = _normalize_registration(query)
# [LEGACY]     if len(normalized_query) < 3:
# [LEGACY]         return None, []
# [LEGACY] 
# [LEGACY]     exact_matches = [
# [LEGACY]         aircraft
# [LEGACY]         for aircraft in fleet
# [LEGACY]         if normalized_query in _registration_search_aliases(aircraft)
# [LEGACY]     ]
# [LEGACY]     if len(exact_matches) == 1:
# [LEGACY]         return exact_matches[0], []
# [LEGACY]     if len(exact_matches) > 1:
# [LEGACY]         return None, exact_matches
# [LEGACY] 
# [LEGACY]     scored = []
# [LEGACY]     for aircraft in fleet:
# [LEGACY]         aliases = _registration_search_aliases(aircraft)
# [LEGACY]         if not aliases:
# [LEGACY]             continue
# [LEGACY]         best_score = max(
# [LEGACY]             SequenceMatcher(None, normalized_query, alias).ratio()
# [LEGACY]             for alias in aliases
# [LEGACY]         )
# [LEGACY]         if best_score >= 0.72:
# [LEGACY]             scored.append((best_score, aircraft))
# [LEGACY] 
# [LEGACY]     scored.sort(
# [LEGACY]         key=lambda item: (
# [LEGACY]             -item[0],
# [LEGACY]             str(_get(item[1], "registration", "")).upper(),
# [LEGACY]         )
# [LEGACY]     )
# [LEGACY]     if scored and (
# [LEGACY]         len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.12
# [LEGACY]     ):
# [LEGACY]         return scored[0][1], []
# [LEGACY]     return None, [aircraft for _, aircraft in scored[:5]]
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
# [LEGACY]     raw = _get(position, "state", None)
# [LEGACY] 
# [LEGACY]     try:
# [LEGACY]         return labels.get(int(raw), f"Unknown ({raw})")
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return str(raw if raw is not None else "Unknown")
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _sequence(schedule):
# [LEGACY]     try:
# [LEGACY]         return int(_get(schedule, "sequence", 0))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return 0
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _sorted_schedules(schedules):
# [LEGACY]     return sorted(schedules or [], key=_sequence)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_status_number(schedule):
# [LEGACY]     try:
# [LEGACY]         return int(_get(schedule, "status", None))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _is_unavailable_status(schedule):
# [LEGACY]     # Delayed routes (8) remain active; only cancelled and arrived routes are terminal.
# [LEGACY]     return _route_status_number(schedule) in {9, 11}
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _active_schedules(schedules):
# [LEGACY]     """Remove duplicate IDs and completed or cancelled routes."""
# [LEGACY]     by_id = {}
# [LEGACY]     no_id = []
# [LEGACY] 
# [LEGACY]     for route in _sorted_schedules(schedules):
# [LEGACY]         route_id = _get(route, "id")
# [LEGACY] 
# [LEGACY]         if route_id in (None, ""):
# [LEGACY]             no_id.append(route)
# [LEGACY]             continue
# [LEGACY] 
# [LEGACY]         key = str(route_id)
# [LEGACY]         previous = by_id.get(key)
# [LEGACY] 
# [LEGACY]         if previous is None:
# [LEGACY]             by_id[key] = route
# [LEGACY]             continue
# [LEGACY] 
# [LEGACY]         previous_terminal = _is_unavailable_status(previous)
# [LEGACY]         current_terminal = _is_unavailable_status(route)
# [LEGACY] 
# [LEGACY]         if current_terminal and not previous_terminal:
# [LEGACY]             by_id[key] = route
# [LEGACY]         elif current_terminal == previous_terminal:
# [LEGACY]             if (
# [LEGACY]                 not (_get(previous, "crew", []) or [])
# [LEGACY]                 and (_get(route, "crew", []) or [])
# [LEGACY]             ):
# [LEGACY]                 by_id[key] = route
# [LEGACY] 
# [LEGACY]     unique = list(by_id.values()) + no_id
# [LEGACY] 
# [LEGACY]     return [
# [LEGACY]         route
# [LEGACY]         for route in _sorted_schedules(unique)
# [LEGACY]         if not _is_unavailable_status(route)
# [LEGACY]     ]
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _next_claimable_index(schedules):
# [LEGACY]     """Find the first active route without assigned crew."""
# [LEGACY]     for index, route in enumerate(schedules):
# [LEGACY]         if not (_get(route, "crew", []) or []):
# [LEGACY]             return index
# [LEGACY] 
# [LEGACY]     return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _queue_color(assigned_before):
# [LEGACY]     """Return an embed color based on assigned flights ahead in the queue."""
# [LEGACY]     if assigned_before <= GREEN_MAX_FLIGHTS_AHEAD:
# [LEGACY]         return discord.Color.green()
# [LEGACY] 
# [LEGACY]     if assigned_before <= YELLOW_MAX_FLIGHTS_AHEAD:
# [LEGACY]         return discord.Color.yellow()
# [LEGACY] 
# [LEGACY]     return discord.Color.red()
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _queue_emoji(assigned_before):
# [LEGACY]     """Return the matching queue indicator."""
# [LEGACY]     if assigned_before <= GREEN_MAX_FLIGHTS_AHEAD:
# [LEGACY]         return "🟢"
# [LEGACY] 
# [LEGACY]     if assigned_before <= YELLOW_MAX_FLIGHTS_AHEAD:
# [LEGACY]         return "🟡"
# [LEGACY] 
# [LEGACY]     return "🔴"
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _queue_group(assigned_before):
# [LEGACY]     if assigned_before <= GREEN_MAX_FLIGHTS_AHEAD:
# [LEGACY]         return "green"
# [LEGACY]     if assigned_before <= YELLOW_MAX_FLIGHTS_AHEAD:
# [LEGACY]         return "yellow"
# [LEGACY]     return "red"
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class AvailabilityView(discord.ui.View):
# [LEGACY]     """Public, paginated aircraft availability list."""
# [LEGACY] 
# [LEGACY]     def __init__(self, cog, rows, failed_count=0, page=0):
# [LEGACY]         super().__init__(timeout=None)
# [LEGACY] 
# [LEGACY]         self.cog = cog
# [LEGACY]         self.rows = rows
# [LEGACY]         self.failed_count = failed_count
# [LEGACY]         self.page = page
# [LEGACY]         self.pages = self._build_pages()
# [LEGACY] 
# [LEGACY]         self._update_buttons()
# [LEGACY] 
# [LEGACY]     def _build_pages(self):
# [LEGACY]         grouped = {"green": [], "yellow": [], "red": []}
# [LEGACY]         for row in sorted(self.rows, key=lambda item: item[0].upper()):
# [LEGACY]             grouped[_queue_group(row[4])].append(row)
# [LEGACY] 
# [LEGACY]         pages = []
# [LEGACY]         for group in ("green", "yellow", "red"):
# [LEGACY]             rows = grouped[group]
# [LEGACY]             pages.extend(
# [LEGACY]                 (group, rows[start:start + PAGE_SIZE])
# [LEGACY]                 for start in range(0, len(rows), PAGE_SIZE)
# [LEGACY]             )
# [LEGACY]         return pages
# [LEGACY] 
# [LEGACY]     def _update_buttons(self):
# [LEGACY]         self.clear_items()
# [LEGACY] 
# [LEGACY]         previous = discord.ui.Button(
# [LEGACY]             label="Previous",
# [LEGACY]             style=discord.ButtonStyle.secondary,
# [LEGACY]             disabled=self.page <= 0,
# [LEGACY]             custom_id="available-aircraft:previous",
# [LEGACY]         )
# [LEGACY]         previous.callback = self.previous_page
# [LEGACY]         self.add_item(previous)
# [LEGACY] 
# [LEGACY]         next_button = discord.ui.Button(
# [LEGACY]             label="Next",
# [LEGACY]             style=discord.ButtonStyle.secondary,
# [LEGACY]             disabled=self.page + 1 >= len(self.pages),
# [LEGACY]             custom_id="available-aircraft:next",
# [LEGACY]         )
# [LEGACY]         next_button.callback = self.next_page
# [LEGACY]         self.add_item(next_button)
# [LEGACY] 
# [LEGACY]         refresh = discord.ui.Button(
# [LEGACY]             label="Refresh",
# [LEGACY]             style=discord.ButtonStyle.primary,
# [LEGACY]             emoji="🔄",
# [LEGACY]             custom_id="available-aircraft:refresh",
# [LEGACY]         )
# [LEGACY]         refresh.callback = self.refresh_list
# [LEGACY]         self.add_item(refresh)
# [LEGACY] 
# [LEGACY]     def make_embed(self):
# [LEGACY]         total_pages = max(1, len(self.pages))
# [LEGACY]         page_group, page_rows = (
# [LEGACY]             self.pages[self.page] if self.pages else ("green", [])
# [LEGACY]         )
# [LEGACY]         page_colors = {
# [LEGACY]             "green": discord.Color.green(),
# [LEGACY]             "yellow": discord.Color.yellow(),
# [LEGACY]             "red": discord.Color.red(),
# [LEGACY]         }
# [LEGACY]         group_labels = {
# [LEGACY]             "green": "🟢 Ready now",
# [LEGACY]             "yellow": "🟡 1–2 assigned flights ahead",
# [LEGACY]             "red": "🔴 3 or more assigned flights ahead",
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=f"Qatari Virtual · Aircraft Availability · {group_labels[page_group]}",
# [LEGACY]             description=(
# [LEGACY]                 "Public live-schedule snapshot. **Available** means the next "
# [LEGACY]                 "unassigned active route can be requested.\n"
# [LEGACY]                 "This command only checks schedules; it never assigns a flight.\n\n"
# [LEGACY]                 "Aircraft are grouped by queue status: green first, then yellow, "
# [LEGACY]                 "then red. Queue status counts assigned flights before the next "
# [LEGACY]                 "unassigned route; it is not a guaranteed waiting time.\n"
# [LEGACY]                 "Use **Refresh** to check updated availability."
# [LEGACY]                 "\n\nUse **Previous**, **Next**, or **Refresh** to browse the live list."
# [LEGACY]             ),
# [LEGACY]             color=page_colors[page_group],
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         if not page_rows:
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="No claimable routes found",
# [LEGACY]                 value=(
# [LEGACY]                     "No available routes were found in the latest scan. "
# [LEGACY]                     "Try refreshing or run this command again later."
# [LEGACY]                 ),
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY]         else:
# [LEGACY]             for row in page_rows:
# [LEGACY]                 registration, model, route, active_count, assigned_count = row
# [LEGACY] 
# [LEGACY]                 details = (
# [LEGACY]                     f"**Next route:** {route}\n"
# [LEGACY]                     f"**Active routes:** {active_count}\n"
# [LEGACY]                     f"**Assigned flights ahead:** {assigned_count}"
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 embed.add_field(
# [LEGACY]                     name=(
# [LEGACY]                         f"{_queue_emoji(assigned_count)} "
# [LEGACY]                         f"{registration} · {model}"
# [LEGACY]                     ),
# [LEGACY]                     value=details,
# [LEGACY]                     inline=False,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]         if self.failed_count:
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="Some aircraft could not be checked",
# [LEGACY]                 value=(
# [LEGACY]                     f"{self.failed_count} aircraft could not be verified "
# [LEGACY]                     "because of an API error or rate limit. Cached results "
# [LEGACY]                     "are retained where available; try Refresh again later."
# [LEGACY]                 ),
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         embed.set_footer(
# [LEGACY]             text=(
# [LEGACY]                 f"{group_labels[page_group]} · Page {self.page + 1}/{total_pages} · "
# [LEGACY]                 "The schedule snapshot includes the full organization fleet; "
# [LEGACY]                 "cached results are retained during API limits."
# [LEGACY]             )
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         return embed
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def _message_page(interaction):
# [LEGACY]         if not interaction.message or not interaction.message.embeds:
# [LEGACY]             return 0
# [LEGACY]         footer = interaction.message.embeds[0].footer.text or ""
# [LEGACY]         for section in footer.split("·"):
# [LEGACY]             section = section.strip()
# [LEGACY]             if section.startswith("Page "):
# [LEGACY]                 try:
# [LEGACY]                     return max(0, int(section[5:].split("/", 1)[0]) - 1)
# [LEGACY]                 except (TypeError, ValueError):
# [LEGACY]                     return 0
# [LEGACY]         return 0
# [LEGACY] 
# [LEGACY]     async def _edit(self, interaction, page, force_refresh=False):
# [LEGACY]         await interaction.response.defer()
# [LEGACY]         try:
# [LEGACY]             rows, failed_count = await self.cog.collect_availability(
# [LEGACY]                 force_refresh=force_refresh
# [LEGACY]             )
# [LEGACY]             updated_view = AvailabilityView(
# [LEGACY]                 self.cog,
# [LEGACY]                 rows,
# [LEGACY]                 failed_count=failed_count,
# [LEGACY]                 page=page,
# [LEGACY]             )
# [LEGACY]             updated_view.page = min(
# [LEGACY]                 max(0, page),
# [LEGACY]                 max(0, len(updated_view.pages) - 1),
# [LEGACY]             )
# [LEGACY]             updated_view._update_buttons()
# [LEGACY]             await interaction.edit_original_response(
# [LEGACY]                 embed=updated_view.make_embed(),
# [LEGACY]                 view=updated_view,
# [LEGACY]             )
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Failed to update public aircraft availability")
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "I couldn't update the aircraft list right now. "
# [LEGACY]                 "Please try again shortly.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def previous_page(self, interaction):
# [LEGACY]         await self._edit(interaction, self._message_page(interaction) - 1)
# [LEGACY] 
# [LEGACY]     async def next_page(self, interaction):
# [LEGACY]         await self._edit(interaction, self._message_page(interaction) + 1)
# [LEGACY] 
# [LEGACY]     async def refresh_list(self, interaction):
# [LEGACY]         await self._edit(
# [LEGACY]             interaction,
# [LEGACY]             self._message_page(interaction),
# [LEGACY]             force_refresh=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class AvailableAircraftCog(commands.Cog):
# [LEGACY]     def __init__(self, bot):
# [LEGACY]         self.bot = bot
# [LEGACY]         self._fleet = None
# [LEGACY]         self._fleet_at = 0.0
# [LEGACY]         self._fleet_lock = asyncio.Lock()
# [LEGACY]         self._schedule_cache = {}
# [LEGACY] 
# [LEGACY]     async def cog_load(self):
# [LEGACY]         self.bot.add_view(AvailabilityView(self, []))
# [LEGACY] 
# [LEGACY]     async def _get_fleet(self, client, include_retired=False):
# [LEGACY]         now = time.monotonic()
# [LEGACY] 
# [LEGACY]         if (
# [LEGACY]             self._fleet is not None
# [LEGACY]             and now - self._fleet_at < FLEET_CACHE_SECONDS
# [LEGACY]         ):
# [LEGACY]             return _available_fleet(self._fleet, include_retired)
# [LEGACY] 
# [LEGACY]         async with self._fleet_lock:
# [LEGACY]             now = time.monotonic()
# [LEGACY] 
# [LEGACY]             if (
# [LEGACY]                 self._fleet is not None
# [LEGACY]                 and now - self._fleet_at < FLEET_CACHE_SECONDS
# [LEGACY]             ):
# [LEGACY]                 return _available_fleet(self._fleet, include_retired)
# [LEGACY] 
# [LEGACY]             fleet = await client.list_organization_aircraft(ORG_ID)
# [LEGACY]             self._fleet = sorted(
# [LEGACY]                 list(fleet or []),
# [LEGACY]                 key=lambda item: str(_get(item, "registration", "")),
# [LEGACY]             )
# [LEGACY]             fleet_service = getattr(self.bot, "fleet_service", None)
# [LEGACY]             if fleet_service is not None:
# [LEGACY]                 try:
# [LEGACY]                     await fleet_service.enrich_fleet(self._fleet)
# [LEGACY]                 except Exception:
# [LEGACY]                     log.exception(
# [LEGACY]                         "Could not enrich aircraft availability with VA database models."
# [LEGACY]                     )
# [LEGACY]             self._fleet_at = time.monotonic()
# [LEGACY] 
# [LEGACY]             return _available_fleet(self._fleet, include_retired)
# [LEGACY] 
# [LEGACY]     async def _get_organization_schedules(self, client):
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
# [LEGACY]     @staticmethod
# [LEGACY]     def _availability_row(aircraft, schedules):
# [LEGACY]         schedules = _active_schedules(schedules)
# [LEGACY]         if not schedules:
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         claim_index = _next_claimable_index(schedules)
# [LEGACY]         if claim_index is None:
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         registration = str(
# [LEGACY]             _get(aircraft, "registration", "Unknown registration")
# [LEGACY]             or "Unknown registration"
# [LEGACY]         )
# [LEGACY]         route = schedules[claim_index]
# [LEGACY]         origin = _get(route, "origin_icao") or "???"
# [LEGACY]         destination = _get(route, "destination_icao") or "???"
# [LEGACY]         model = _aircraft_model(aircraft) or "Model unknown"
# [LEGACY]         livery_name = _get(aircraft, "livery_name")
# [LEGACY]         if livery_name and str(livery_name).casefold() not in model.casefold():
# [LEGACY]             model = f"{model} · {livery_name}"
# [LEGACY]         assigned_before = sum(
# [LEGACY]             1
# [LEGACY]             for item in schedules[:claim_index]
# [LEGACY]             if _get(item, "crew", []) or []
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         return (
# [LEGACY]             registration,
# [LEGACY]             model,
# [LEGACY]             f"{origin} → {destination}",
# [LEGACY]             len(schedules),
# [LEGACY]             assigned_before,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def collect_availability(self, force_refresh=False):
# [LEGACY]         if not ORG_ID:
# [LEGACY]             raise RuntimeError("IF_ORGANIZATION_ID is not configured")
# [LEGACY] 
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY] 
# [LEGACY]         if manager is None:
# [LEGACY]             raise RuntimeError(
# [LEGACY]                 "Infinite Flight Live manager is not initialized"
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]             fleet = await self._get_fleet(client)
# [LEGACY]             now = time.monotonic()
# [LEGACY]             cache_fresh = all(
# [LEGACY]                 (
# [LEGACY]                     str(_get(aircraft, "id", "") or _get(aircraft, "aircraft_id", ""))
# [LEGACY]                     in self._schedule_cache
# [LEGACY]                     and now
# [LEGACY]                     - self._schedule_cache[
# [LEGACY]                         str(_get(aircraft, "id", "") or _get(aircraft, "aircraft_id", ""))
# [LEGACY]                     ][0]
# [LEGACY]                     < SCHEDULE_CACHE_SECONDS
# [LEGACY]                 )
# [LEGACY]                 for aircraft in fleet
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             refresh_failed = False
# [LEGACY]             if force_refresh or not cache_fresh:
# [LEGACY]                 try:
# [LEGACY]                     organization_schedules = await self._get_organization_schedules(
# [LEGACY]                         client
# [LEGACY]                     )
# [LEGACY]                     schedules_by_aircraft = {}
# [LEGACY]                     for schedule in organization_schedules:
# [LEGACY]                         aircraft_id = str(_get(schedule, "aircraft_id") or "")
# [LEGACY]                         if aircraft_id:
# [LEGACY]                             schedules_by_aircraft.setdefault(
# [LEGACY]                                 aircraft_id, []
# [LEGACY]                             ).append(schedule)
# [LEGACY] 
# [LEGACY]                     refreshed_at = time.monotonic()
# [LEGACY]                     for aircraft in fleet:
# [LEGACY]                         aircraft_id = str(
# [LEGACY]                             _get(aircraft, "id", "")
# [LEGACY]                             or _get(aircraft, "aircraft_id", "")
# [LEGACY]                         )
# [LEGACY]                         if aircraft_id:
# [LEGACY]                             self._schedule_cache[aircraft_id] = (
# [LEGACY]                                 refreshed_at,
# [LEGACY]                                 schedules_by_aircraft.get(aircraft_id, []),
# [LEGACY]                             )
# [LEGACY]                 except Exception:
# [LEGACY]                     refresh_failed = True
# [LEGACY]                     log.exception(
# [LEGACY]                         "Could not refresh organization schedules for "
# [LEGACY]                         "/available-aircraft; using cached snapshots where available"
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]             rows = []
# [LEGACY]             failed_count = len(fleet) if refresh_failed else 0
# [LEGACY]             for aircraft in fleet:
# [LEGACY]                 aircraft_id = str(
# [LEGACY]                     _get(aircraft, "id", "")
# [LEGACY]                     or _get(aircraft, "aircraft_id", "")
# [LEGACY]                 )
# [LEGACY]                 cached = self._schedule_cache.get(aircraft_id)
# [LEGACY]                 if not cached:
# [LEGACY]                     if not refresh_failed:
# [LEGACY]                         failed_count += 1
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 row = self._availability_row(aircraft, cached[1])
# [LEGACY]                 if row:
# [LEGACY]                     rows.append(row)
# [LEGACY] 
# [LEGACY]             rows.sort(key=lambda row: row[0].upper())
# [LEGACY]             return rows, failed_count
# [LEGACY] 
# [LEGACY]     async def search_availability(self, query):
# [LEGACY]         if not ORG_ID:
# [LEGACY]             raise RuntimeError("IF_ORGANIZATION_ID is not configured")
# [LEGACY] 
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if manager is None:
# [LEGACY]             raise RuntimeError(
# [LEGACY]                 "Infinite Flight Live manager is not initialized"
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]             fleet = list(
# [LEGACY]                 await self._get_fleet(client, include_retired=True)
# [LEGACY]             )
# [LEGACY]             known_registrations = {
# [LEGACY]                 str(_get(aircraft, "registration", "") or "").strip().upper()
# [LEGACY]                 for aircraft in fleet
# [LEGACY]             }
# [LEGACY]             fleet.extend(
# [LEGACY]                 {
# [LEGACY]                     "id": f"retired:{registration}",
# [LEGACY]                     "registration": registration,
# [LEGACY]                 }
# [LEGACY]                 for registration in sorted(RETIRED_REGISTRATIONS - known_registrations)
# [LEGACY]             )
# [LEGACY]             aircraft, suggestions = _match_aircraft_registration(fleet, query)
# [LEGACY]             if aircraft is None:
# [LEGACY]                 return None, suggestions
# [LEGACY] 
# [LEGACY]             schedules = await self._get_organization_schedules(client)
# [LEGACY] 
# [LEGACY]         aircraft_id = str(
# [LEGACY]             _get(aircraft, "id", "") or _get(aircraft, "aircraft_id", "")
# [LEGACY]         )
# [LEGACY]         aircraft_schedules = [
# [LEGACY]             schedule
# [LEGACY]             for schedule in schedules
# [LEGACY]             if str(_get(schedule, "aircraft_id", "") or "") == aircraft_id
# [LEGACY]         ]
# [LEGACY]         row = self._availability_row(aircraft, aircraft_schedules)
# [LEGACY]         return (aircraft, row), []
# [LEGACY] 
# [LEGACY]     @app_commands.command(
# [LEGACY]         name="available-aircraft",
# [LEGACY]         description="Show aircraft with an unassigned scheduled route.",
# [LEGACY]     )
# [LEGACY]     @app_commands.describe(
# [LEGACY]         registration=(
# [LEGACY]             "Search by registration, e.g. IF-FXQK or A7BFC; punctuation is optional."
# [LEGACY]         )
# [LEGACY]     )
# [LEGACY]     async def available_aircraft(
# [LEGACY]         self,
# [LEGACY]         interaction: discord.Interaction,
# [LEGACY]         registration: str = None,
# [LEGACY]     ):
# [LEGACY]         await interaction.response.defer(thinking=True)
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             if registration:
# [LEGACY]                 result, suggestions = await self.search_availability(registration)
# [LEGACY]                 if result is None:
# [LEGACY]                     if suggestions:
# [LEGACY]                         suggestion_text = ", ".join(
# [LEGACY]                             str(_get(item, "registration", "Unknown"))
# [LEGACY]                             for item in suggestions
# [LEGACY]                         )
# [LEGACY]                         message = (
# [LEGACY]                             f"I couldn't uniquely match **{registration}**. "
# [LEGACY]                             f"Did you mean: {suggestion_text}?"
# [LEGACY]                         )
# [LEGACY]                     else:
# [LEGACY]                         message = (
# [LEGACY]                             f"No organization aircraft matched **{registration}**. "
# [LEGACY]                             "Try a short form, such as `FXQK`, or use the "
# [LEGACY]                             "full registration."
# [LEGACY]                         )
# [LEGACY]                     await interaction.followup.send(message, ephemeral=True)
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 aircraft, row = result
# [LEGACY]                 aircraft_registration = str(
# [LEGACY]                     _get(aircraft, "registration", "Unknown") or "Unknown"
# [LEGACY]                 )
# [LEGACY]                 if row is None:
# [LEGACY]                     if aircraft_registration.upper() in RETIRED_REGISTRATIONS:
# [LEGACY]                         await interaction.followup.send(
# [LEGACY]                             f"**{aircraft_registration}** is retired and cannot be "
# [LEGACY]                             "claimed.",
# [LEGACY]                             ephemeral=True,
# [LEGACY]                         )
# [LEGACY]                         return
# [LEGACY]                     await interaction.followup.send(
# [LEGACY]                         f"**{aircraft_registration}** is in the organization fleet, "
# [LEGACY]                         "but it has no currently claimable scheduled route.",
# [LEGACY]                         ephemeral=True,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 view = AvailabilityView(self, [row])
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     content=f"Registration search: **{aircraft_registration}**",
# [LEGACY]                     embed=view.make_embed(),
# [LEGACY]                     view=view,
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             rows, failed_count = await self.collect_availability()
# [LEGACY] 
# [LEGACY]             view = AvailabilityView(
# [LEGACY]                 self,
# [LEGACY]                 rows,
# [LEGACY]                 failed_count,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 embed=view.make_embed(),
# [LEGACY]                 view=view,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Failed to load available aircraft")
# [LEGACY] 
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "I couldn't load aircraft availability right now. "
# [LEGACY]                 "Please try again shortly.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def setup(bot):
# [LEGACY]     await bot.add_cog(AvailableAircraftCog(bot))
# [LEGACY] 
