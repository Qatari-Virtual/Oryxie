import asyncio
from datetime import datetime, timezone
import discord
from discord import app_commands
from discord.ext import commands
import json
import os
import re
import time
import logging
from typing import Any, Callable, Dict, List, Optional

from api.if_live_manager import IFLiveRateLimitError, RequestPriority, if_live_context
from services.pirep_filing_service import (
    seconds_to_total_minutes,
    split_fleet_minutes_50_50,
)

logger = logging.getLogger(__name__)

# Fallback JSON file if IF Live API is temporarily unreachable
FLEET_FRAMES_FILE = "assets/fleet_frames.json"

ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
TOKEN_OWNER_ID = 1
FLEET_CACHE_SECONDS = 300

# Allowed Role IDs (Fleet role + Executive role)
FLEET_ROLE_ID = 1484645309983490119
EXECUTIVE_ROLE_ID = 1421074400773668894
ALLOWED_ROLE_IDS = (FLEET_ROLE_ID, EXECUTIVE_ROLE_ID)


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _format_fleet_multiplier_summary(result: dict) -> str:
    """Summarize the awarded fleet multipliers for single or dual-pilot submissions."""
    p1 = result.get("pilot1_result") or {}
    p2 = result.get("pilot2_result")
    p1_label = p1.get("multiplier_label") or ("2x" if p1.get("multiplier") == "200000" else "1.5x")
    if p2 and (p2.get("multiplier") or p2.get("multiplier_label")):
        p2_label = p2.get("multiplier_label") or ("2x" if p2.get("multiplier") == "200000" else "1.5x")
        if p1_label == p2_label:
            return f"{p1_label} (Both Pilots)"
        return f"P1: {p1_label} · P2: {p2_label}"
    return f"{p1_label} (Active Lift)" if p1.get("has_active_lift") else f"{p1_label} (No Active Lift)"


def _format_pilot_pirep_value(pilot_result: dict) -> str:
    """Format a pilot's PIREP result line including awarded multiplier and active lift info."""
    status = "✅" if pilot_result.get("success") else "❌"
    name = pilot_result.get("pilot_name", "Unknown")
    duration = pilot_result.get("duration", "N/A")
    has_mult = bool(pilot_result.get("multiplier") or pilot_result.get("multiplier_label"))
    mult = pilot_result.get("multiplier_label") or (
        "2x" if pilot_result.get("multiplier") == "200000" else "1.5x"
    )
    active_lifts = pilot_result.get("active_lifts")
    lift_note = pilot_result.get("lift_note")

    if active_lifts is not None and pilot_result.get("lift_status") == "matched":
        lift_suffix = f" ({active_lifts} active {'lift' if active_lifts == 1 else 'lifts'})"
    elif lift_note:
        lift_suffix = f" ({lift_note})"
    else:
        lift_suffix = ""

    mult_part = f" · **{mult}**{lift_suffix}" if has_mult else ""
    line = f"{status} {name} - {duration} hours{mult_part}"
    if not pilot_result.get("success") and pilot_result.get("error"):
        line += f"\n└ Error: {pilot_result['error']}"
    return line


def load_fleet_frames():
    """Fallback: Load fleet frames from JSON file if IF Live is unavailable."""
    try:
        if os.path.exists(FLEET_FRAMES_FILE):
            with open(FLEET_FRAMES_FILE, 'r') as f:
                return json.load(f)
    except Exception as e:
        logger.error(f"Error loading fallback fleet frames: {e}")
    return {}


def _build_pirep_result_embed(
    frame_name: str,
    dep_icao: str,
    arr_icao: str,
    hours: int,
    minutes: int,
    result: dict,
    *,
    pilot2_id: Optional[int] = None,
    flight_date: Optional[str] = None,
) -> discord.Embed:
    """Format final CrewCenter fleet PIREP submission embed."""
    overall_success = bool(result.get("success"))
    embed = discord.Embed(
        title="✅ Fleet PIREP Filed Successfully!" if overall_success else "⚠️ Fleet PIREP Submission Had Errors",
        color=0x00FF00 if overall_success else 0xFFA500,
    )

    total_duration = f"{hours:02d}:{minutes:02d}"
    multiplier_label = _format_fleet_multiplier_summary(result)
    flight_summary = f"{frame_name} ({dep_icao} → {arr_icao})"
    if flight_date:
        flight_summary += f" · `{flight_date}`"
    embed.add_field(name="✈️ Flight", value=flight_summary, inline=False)
    embed.add_field(name="⏱️ Total Duration", value=total_duration, inline=True)
    embed.add_field(name="✨ Multiplier", value=multiplier_label, inline=True)

    p1_result = result.get("pilot1_result")
    if p1_result:
        embed.add_field(
            name="👤 Pilot 1",
            value=_format_pilot_pirep_value(p1_result),
            inline=False,
        )

    if pilot2_id:
        p2_result = result.get("pilot2_result")
        if p2_result:
            embed.add_field(
                name="👤 Pilot 2",
                value=_format_pilot_pirep_value(p2_result),
                inline=False,
            )

    if result.get("lift_lookup_warning"):
        warning_val = f"Could not verify org lifts (`{result['lift_lookup_warning']}`); defaulted to 1.5x."
        if "live:members.read" in str(result["lift_lookup_warning"]) or "403" in str(result["lift_lookup_warning"]):
            warning_val += "\nRe-authorize the bot's IF Live OAuth token (`pilot_id = 1`) with `live:members.read`."
        embed.add_field(
            name="⚠️ Lift Lookup Notice",
            value=warning_val,
            inline=False,
        )
    return embed


def _build_manual_confirm_state(
    frame_name: str,
    frame_data: dict,
    updated: Dict[str, Any],
    *,
    preset_pilot1: Optional[discord.Member] = None,
    preset_pilot2: Optional[discord.Member] = None,
    flights: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build FleetPirepConfirmView state from manual modal input."""
    p1_id = preset_pilot1.id if preset_pilot1 else None
    p1_name = preset_pilot1.display_name if preset_pilot1 else None
    p2_id = preset_pilot2.id if (preset_pilot2 and preset_pilot2.id != p1_id) else None
    p2_name = preset_pilot2.display_name if p2_id is not None else None
    return {
        "frame_name": frame_name,
        "frame_data": dict(frame_data),
        "dep_icao": updated["dep_icao"],
        "arr_icao": updated["arr_icao"],
        "hours": updated["hours"],
        "minutes": updated["minutes"],
        "total_seconds": None,
        "flight_date": updated["flight_date"],
        "pilot1_id": p1_id,
        "pilot1_name": p1_name,
        "pilot2_id": p2_id,
        "pilot2_name": p2_name,
        "multiplier": None,
        "detected_crew": [],
        "unmatched_crew": [],
        "flights": list(flights or []),
    }


async def _send_manual_entry_modal(
    cog,
    interaction: discord.Interaction,
    frame_name: str,
    frame_data: dict,
    original_user_id: int,
    *,
    preset_pilot1: Optional[discord.Member] = None,
    preset_pilot2: Optional[discord.Member] = None,
    flights: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Open FleetPirepModal and transition the public message into FleetPirepConfirmView on submit."""
    async def _on_manual_submit(modal_interaction: discord.Interaction, updated: Dict[str, Any]):
        state = _build_manual_confirm_state(
            frame_name,
            frame_data,
            updated,
            preset_pilot1=preset_pilot1,
            preset_pilot2=preset_pilot2,
            flights=flights,
        )
        confirm_view = FleetPirepConfirmView(
            cog,
            state,
            original_user_id,
            preset_pilot1=preset_pilot1,
            preset_pilot2=preset_pilot2,
        )
        await modal_interaction.response.edit_message(
            content=f"<@{original_user_id}>",
            embed=confirm_view.build_embed(),
            view=confirm_view,
        )

    modal = FleetPirepModal(
        cog,
        frame_name,
        frame_data,
        pilot1_id=preset_pilot1.id if preset_pilot1 else None,
        pilot2_id=preset_pilot2.id if preset_pilot2 else None,
        pilot1_name=preset_pilot1.display_name if preset_pilot1 else None,
        pilot2_name=preset_pilot2.display_name if preset_pilot2 else None,
        multiplier=None,
        original_user_id=original_user_id,
        on_state_updated=_on_manual_submit,
    )
    await interaction.response.send_modal(modal)


class FleetPirepModal(discord.ui.Modal, title="Fleet Flight Details"):
    """Modal for entering or editing fleet flight details."""

    def __init__(
        self,
        cog,
        frame_name: str,
        frame_data: dict,
        pilot1_id: Optional[int] = None,
        pilot2_id: Optional[int] = None,
        pilot1_name: Optional[str] = None,
        pilot2_name: Optional[str] = None,
        multiplier: Optional[str] = None,
        *,
        original_user_id: Optional[int] = None,
        default_dep: str = "",
        default_arr: str = "",
        default_hours: str = "",
        default_minutes: str = "",
        default_date: Optional[str] = None,
        on_state_updated: Optional[Callable[[discord.Interaction, Dict[str, Any]], Any]] = None,
    ):
        super().__init__()
        self.cog = cog
        self.frame_name = frame_name
        self.frame_data = dict(frame_data)
        self.pilot1_id = pilot1_id
        self.pilot2_id = pilot2_id
        self.pilot1_name = pilot1_name
        self.pilot2_name = pilot2_name
        self.multiplier = multiplier
        self.original_user_id = original_user_id
        self.on_state_updated = on_state_updated
        self._submitted = False

        # Add frame name to frame_data for the service
        self.frame_data["name"] = frame_name

        effective_default_date = default_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

        self.departure = discord.ui.TextInput(
            label="Departure ICAO",
            placeholder="e.g., OTHH",
            default=default_dep[:4] if default_dep else None,
            required=True,
            max_length=4,
            min_length=4,
        )
        self.add_item(self.departure)

        self.arrival = discord.ui.TextInput(
            label="Arrival ICAO",
            placeholder="e.g., EGLL",
            default=default_arr[:4] if default_arr else None,
            required=True,
            max_length=4,
            min_length=4,
        )
        self.add_item(self.arrival)

        self.hours = discord.ui.TextInput(
            label="Flight Duration Hours (HH)",
            placeholder="e.g., 07",
            default=default_hours[:2] if default_hours else None,
            required=True,
            max_length=2,
        )
        self.add_item(self.hours)

        self.minutes = discord.ui.TextInput(
            label="Flight Duration Minutes (MM)",
            placeholder="e.g., 30",
            default=default_minutes[:2] if default_minutes else None,
            required=True,
            max_length=2,
        )
        self.add_item(self.minutes)

        self.flight_date = discord.ui.TextInput(
            label="Flight Date (YYYY-MM-DD UTC)",
            placeholder="YYYY-MM-DD",
            default=effective_default_date[:10],
            required=True,
            max_length=10,
            min_length=10,
        )
        self.add_item(self.flight_date)

    async def on_submit(self, interaction: discord.Interaction):
        owner_id = self.original_user_id or interaction.user.id
        if self.original_user_id is not None and interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
            return

        if self._submitted:
            await interaction.response.send_message("⏳ This form was already submitted.", ephemeral=True)
            return

        dep_icao = self.departure.value.strip().upper()
        arr_icao = self.arrival.value.strip().upper()

        if len(dep_icao) != 4 or len(arr_icao) != 4:
            await interaction.response.send_message("❌ Invalid ICAO code. Must be 4 characters.", ephemeral=True)
            return

        try:
            hours = int(self.hours.value)
            minutes = int(self.minutes.value)
            if not (0 <= hours <= 99 and 0 <= minutes <= 59) or (hours == 0 and minutes == 0):
                raise ValueError()
        except ValueError:
            await interaction.response.send_message(
                "❌ Invalid time format. Hours: 0-99, Minutes: 0-59, Total > 00:00.",
                ephemeral=True,
            )
            return

        date_str = str(self.flight_date.value or "").strip()[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
            await interaction.response.send_message(
                "❌ Invalid flight date. Use `YYYY-MM-DD` (e.g., `2026-11-30`).",
                ephemeral=True,
            )
            return
        try:
            datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            await interaction.response.send_message(
                "❌ Invalid flight date calendar value. Use `YYYY-MM-DD`.",
                ephemeral=True,
            )
            return

        self._submitted = True

        if self.on_state_updated is not None:
            await self.on_state_updated(
                interaction,
                {
                    "dep_icao": dep_icao,
                    "arr_icao": arr_icao,
                    "hours": hours,
                    "minutes": minutes,
                    "flight_date": date_str,
                },
            )
            return

        if self.pilot1_id is None:
            state = _build_manual_confirm_state(
                self.frame_name,
                self.frame_data,
                {
                    "dep_icao": dep_icao,
                    "arr_icao": arr_icao,
                    "hours": hours,
                    "minutes": minutes,
                    "flight_date": date_str,
                },
            )
            confirm_view = FleetPirepConfirmView(self.cog, state, owner_id)
            await interaction.response.send_message(
                content=f"<@{owner_id}>",
                embed=confirm_view.build_embed(),
                view=confirm_view,
                ephemeral=False,
            )
            return

        await interaction.response.defer(ephemeral=False)

        logger.info(
            "[FLEET-PIREP] Modal submitted by %s (%s): frame=%s, route=%s->%s, date=%s, duration=%02d:%02d, pilot_1=%s (%s), pilot_2=%s (%s)",
            interaction.user.display_name,
            interaction.user.id,
            self.frame_name,
            dep_icao,
            arr_icao,
            date_str,
            hours,
            minutes,
            self.pilot1_name,
            self.pilot1_id,
            self.pilot2_name,
            self.pilot2_id,
        )

        try:
            pirep_service = self.cog._get_pirep_service()
            result = await pirep_service.submit_fleet_pirep(
                pilot1_discord_id=self.pilot1_id,
                pilot2_discord_id=self.pilot2_id,
                frame_data=self.frame_data,
                dep_icao=dep_icao,
                arr_icao=arr_icao,
                total_duration_hours=hours,
                total_duration_minutes=minutes,
                pilot1_name=self.pilot1_name,
                pilot2_name=self.pilot2_name,
                multiplier=self.multiplier,
                flight_date=date_str,
            )

            if result.get("error"):
                await interaction.followup.send(
                    content=f"<@{owner_id}> ❌ Error: {result['error']}",
                    ephemeral=False,
                )
                return

            embed = _build_pirep_result_embed(
                self.frame_name,
                dep_icao,
                arr_icao,
                hours,
                minutes,
                result,
                pilot2_id=self.pilot2_id,
                flight_date=date_str,
            )
            await interaction.followup.send(content=f"<@{owner_id}>", embed=embed, ephemeral=False)

        except Exception as e:
            logger.error(f"Error submitting fleet PIREP: {e}")
            await interaction.followup.send(
                content=f"<@{owner_id}> ❌ Error submitting PIREP: {str(e)}",
                ephemeral=False,
            )


class FleetManualFallbackView(discord.ui.View):
    """Fallback view when IF Live aircraft flight history is unavailable or empty."""

    def __init__(
        self,
        cog,
        frame_name: str,
        frame_data: dict,
        original_user_id: int,
        preset_pilot1: Optional[discord.Member] = None,
        preset_pilot2: Optional[discord.Member] = None,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.frame_name = frame_name
        self.frame_data = dict(frame_data)
        self.original_user_id = original_user_id
        self.preset_pilot1 = preset_pilot1
        self.preset_pilot2 = preset_pilot2

    @discord.ui.button(label="📝 Open Manual Entry", style=discord.ButtonStyle.primary, row=0)
    async def open_manual_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
            return

        await _send_manual_entry_modal(
            self.cog,
            interaction,
            self.frame_name,
            self.frame_data,
            self.original_user_id,
            preset_pilot1=self.preset_pilot1,
            preset_pilot2=self.preset_pilot2,
        )


class FleetFlightSelectionView(discord.ui.View):
    """Step 1: ACARS-style selection view for the latest completed IF aircraft flights."""

    def __init__(
        self,
        cog,
        frame_name: str,
        frame_data: dict,
        flights: List[Dict[str, Any]],
        original_user_id: int,
        preset_pilot1: Optional[discord.Member] = None,
        preset_pilot2: Optional[discord.Member] = None,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.frame_name = frame_name
        self.frame_data = dict(frame_data)
        self.flights = list(flights[:4])
        self.original_user_id = original_user_id
        self.preset_pilot1 = preset_pilot1
        self.preset_pilot2 = preset_pilot2
        self._in_flight = False

        for idx, _ in enumerate(self.flights, start=1):
            btn = discord.ui.Button(
                label=f"Flight {idx}",
                style=discord.ButtonStyle.primary,
                row=0,
            )
            btn.callback = self._make_flight_callback(idx - 1)
            self.add_item(btn)

        manual_btn = discord.ui.Button(
            label="📝 Manual Entry",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        manual_btn.callback = self._manual_entry_callback
        self.add_item(manual_btn)

    def build_embed(self) -> discord.Embed:
        icao = self.frame_data.get("icao", "Unknown")
        livery = self.frame_data.get("livery", "VA Fleet")
        embed = discord.Embed(
            title=f"✈️ Live Fleet PIREP · {self.frame_name}",
            description=(
                f"**Aircraft:** `{icao}` · {livery}\n"
                f"Showing the latest **{len(self.flights)}** completed flight(s) from Infinite Flight.\n"
                "Select a flight below or use **📝 Manual Entry**:"
            ),
            color=0x1F6FEB,
        )
        for idx, fl in enumerate(self.flights, start=1):
            dep = fl.get("departure") or "????"
            arr = fl.get("arrival") or "????"
            route_str = f"{dep} → {arr}"
            if not fl.get("departure") or not fl.get("arrival"):
                route_str += " ⚠️"
            crew_names = ", ".join(
                c.get("username") or str(c.get("user_id") or "")[:8]
                for c in (fl.get("crew") or [])
            ) or "Not recorded"
            embed.add_field(
                name=f"Flight {idx} · {route_str}",
                value=(
                    f"📅 Date: `{fl.get('flight_date', 'N/A')}`\n"
                    f"⏱️ Total: `{fl.get('duration', '00:00')}` ({fl.get('total_minutes', 0)} mins · 50/50 on dual)\n"
                    f"👨‍✈️ Crew: {crew_names}"
                ),
                inline=True,
            )
        embed.set_footer(text="Duration splits 50/50 when 2 pilots are selected")
        return embed

    def _make_flight_callback(self, flight_index: int):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.original_user_id:
                await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
                return

            if self._in_flight:
                await interaction.response.send_message("⏳ Already loading your selection...", ephemeral=True)
                return

            self._in_flight = True
            try:
                await interaction.response.defer()
                fl = self.flights[flight_index]
                pirep_service = self.cog._get_pirep_service()
                crew_res = await pirep_service.resolve_pilots_from_if_crew(fl.get("crew") or [])

                guild = getattr(interaction, "guild", None)

                def _member_display(discord_id: int, fallback: str) -> str:
                    if guild is not None:
                        member = guild.get_member(discord_id)
                        if member is not None:
                            return member.display_name
                    return fallback

                if self.preset_pilot1 is not None:
                    p1_id = self.preset_pilot1.id
                    p1_name = self.preset_pilot1.display_name
                elif crew_res.get("pilot1"):
                    p1 = crew_res["pilot1"]
                    p1_id = p1["discord_id"]
                    p1_name = _member_display(p1_id, p1["display_name"])
                else:
                    p1_id = None
                    p1_name = None

                if self.preset_pilot2 is not None and self.preset_pilot2.id != p1_id:
                    p2_id = self.preset_pilot2.id
                    p2_name = self.preset_pilot2.display_name
                elif self.preset_pilot1 is None and crew_res.get("pilot2") and crew_res["pilot2"]["discord_id"] != p1_id:
                    p2 = crew_res["pilot2"]
                    p2_id = p2["discord_id"]
                    p2_name = _member_display(p2_id, p2["display_name"])
                else:
                    p2_id = None
                    p2_name = None

                total_seconds = fl.get("total_seconds")
                total_minutes = (
                    seconds_to_total_minutes(total_seconds)
                    if total_seconds is not None
                    else int(fl.get("total_minutes") or 0)
                )
                hours, minutes = divmod(total_minutes, 60)

                state = {
                    "frame_name": self.frame_name,
                    "frame_data": dict(self.frame_data),
                    "dep_icao": fl.get("departure") or "",
                    "arr_icao": fl.get("arrival") or "",
                    "hours": hours,
                    "minutes": minutes,
                    "total_seconds": total_seconds,
                    "flight_date": fl.get("flight_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    "pilot1_id": p1_id,
                    "pilot1_name": p1_name,
                    "pilot2_id": p2_id,
                    "pilot2_name": p2_name,
                    "multiplier": None,
                    "detected_crew": [
                        c.get("username") or str(c.get("user_id") or "")[:8]
                        for c in (fl.get("crew") or [])
                    ],
                    "unmatched_crew": [u.get("username") for u in (crew_res.get("unmatched_crew") or [])],
                    "flights": self.flights,
                }
                confirm_view = FleetPirepConfirmView(
                    self.cog,
                    state,
                    self.original_user_id,
                    preset_pilot1=self.preset_pilot1,
                    preset_pilot2=self.preset_pilot2,
                )
                await interaction.edit_original_response(
                    content=f"<@{self.original_user_id}>",
                    embed=confirm_view.build_embed(),
                    view=confirm_view,
                )
            finally:
                self._in_flight = False

        return callback

    async def _manual_entry_callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
            return

        if self._in_flight:
            await interaction.response.send_message("⏳ Already loading your selection...", ephemeral=True)
            return

        await _send_manual_entry_modal(
            self.cog,
            interaction,
            self.frame_name,
            self.frame_data,
            self.original_user_id,
            preset_pilot1=self.preset_pilot1,
            preset_pilot2=self.preset_pilot2,
            flights=self.flights,
        )


class FleetPirepConfirmView(discord.ui.View):
    """Step 2: Review flight details and select/override Pilot 1 & Pilot 2 before submitting."""

    def __init__(
        self,
        cog,
        state: Dict[str, Any],
        original_user_id: int,
        preset_pilot1: Optional[discord.Member] = None,
        preset_pilot2: Optional[discord.Member] = None,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.state = state
        self.original_user_id = original_user_id
        self.preset_pilot1 = preset_pilot1
        self.preset_pilot2 = preset_pilot2
        self._submit_lock = asyncio.Lock()
        self._submitted = False

        if not self.state.get("flights"):
            self.remove_item(self.back_btn)

        self._sync_button_states()

    def _sync_button_states(self) -> None:
        self.clear_p2_btn.disabled = self.state.get("pilot2_id") is None

    def _effective_total_minutes(self) -> int:
        if self.state.get("total_seconds") is not None:
            return seconds_to_total_minutes(self.state["total_seconds"])
        return (int(self.state.get("hours") or 0) * 60) + int(self.state.get("minutes") or 0)

    def build_embed(self) -> discord.Embed:
        total_minutes = self._effective_total_minutes()
        hours, minutes = divmod(total_minutes, 60)
        dual = self.state.get("pilot2_id") is not None
        (p1_h, p1_m), (p2_h, p2_m) = split_fleet_minutes_50_50(total_minutes, dual)

        dep = self.state.get("dep_icao") or ""
        arr = self.state.get("arr_icao") or ""
        route_missing = len(dep) != 4 or len(arr) != 4
        route_val = (
            f"**{dep or '????'} → {arr or '????'}**"
            + (" ⚠️ Missing ICAO (click **✏️ Edit Flight Info**)" if route_missing else "")
        )

        p1_id = self.state.get("pilot1_id")
        p1_name = self.state.get("pilot1_name")
        p1_val = (
            f"<@{p1_id}> (`{p1_name}`)"
            if p1_id
            else "⚠️ **Not selected** — choose Pilot 1 below"
        )

        p2_id = self.state.get("pilot2_id")
        p2_name = self.state.get("pilot2_name")
        p2_val = f"<@{p2_id}> (`{p2_name}`)" if p2_id else "None (Solo · 100% hours)"

        split_val = (
            f"P1: `{p1_h:02d}:{p1_m:02d}` · P2: `{p2_h:02d}:{p2_m:02d}` (50/50 split)"
            if dual
            else f"Solo: `{p1_h:02d}:{p1_m:02d}` (100%)"
        )

        embed = discord.Embed(
            title=f"📝 Review & Select Pilots · {self.state['frame_name']}",
            description="Verify flight details and assign/change pilots using the dropdowns below before submitting:",
            color=0xFFA500 if (not p1_id or route_missing or total_minutes <= 0) else 0x1F6FEB,
        )
        embed.add_field(name="🛫 Route", value=route_val, inline=False)
        embed.add_field(name="📅 Date (UTC)", value=f"`{self.state.get('flight_date', 'N/A')}`", inline=True)
        embed.add_field(
            name="⏱️ Total Duration",
            value=f"`{hours:02d}:{minutes:02d}` ({total_minutes} mins)",
            inline=True,
        )
        embed.add_field(name="⚖️ Hour Split", value=split_val, inline=True)
        embed.add_field(name="👤 Pilot 1", value=p1_val, inline=True)
        embed.add_field(name="👤 Pilot 2 (Co-Pilot)", value=p2_val, inline=True)

        detected = self.state.get("detected_crew") or []
        if detected:
            crew_line = ", ".join(detected)
            unmatched = self.state.get("unmatched_crew") or []
            if unmatched:
                crew_line += f"\n⚠️ Unlinked in VA DB: {', '.join(unmatched)}"
            embed.add_field(name="👨‍✈️ Detected IF Crew", value=crew_line, inline=False)

        embed.set_footer(text="Multipliers (1.5x / 2x active lifts) are resolved automatically on submit.")
        return embed

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Select / Change Pilot 1...", min_values=1, max_values=1, row=0)
    async def pilot1_select(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        if interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
            return
        if self._submitted:
            await interaction.response.send_message("ℹ️ This PIREP has already been submitted.", ephemeral=True)
            return

        selected = select.values[0]
        if getattr(selected, "bot", False):
            await interaction.response.send_message("❌ Cannot select a bot account as a pilot.", ephemeral=True)
            return
        if self.state.get("pilot2_id") == selected.id:
            await interaction.response.send_message(
                "❌ Cannot select the same pilot for both Pilot 1 and Pilot 2.",
                ephemeral=True,
            )
            return

        self.state["pilot1_id"] = selected.id
        self.state["pilot1_name"] = selected.display_name
        self._sync_button_states()
        await interaction.response.edit_message(content=f"<@{self.original_user_id}>", embed=self.build_embed(), view=self)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Select / Change Pilot 2 (Co-Pilot)...", min_values=1, max_values=1, row=1)
    async def pilot2_select(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        if interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
            return
        if self._submitted:
            await interaction.response.send_message("ℹ️ This PIREP has already been submitted.", ephemeral=True)
            return

        selected = select.values[0]
        if getattr(selected, "bot", False):
            await interaction.response.send_message("❌ Cannot select a bot account as a pilot.", ephemeral=True)
            return
        if self.state.get("pilot1_id") == selected.id:
            await interaction.response.send_message(
                "❌ Cannot select the same pilot for both Pilot 1 and Pilot 2.",
                ephemeral=True,
            )
            return

        self.state["pilot2_id"] = selected.id
        self.state["pilot2_name"] = selected.display_name
        self._sync_button_states()
        await interaction.response.edit_message(content=f"<@{self.original_user_id}>", embed=self.build_embed(), view=self)

    @discord.ui.button(label="✅ Submit PIREP", style=discord.ButtonStyle.success, row=2)
    async def submit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
            return

        if self._submitted or self._submit_lock.locked():
            await interaction.response.send_message("⏳ Submission is already in progress or completed.", ephemeral=True)
            return

        async with self._submit_lock:
            if self._submitted:
                await interaction.response.send_message("⏳ Submission is already completed.", ephemeral=True)
                return

            pilot1_id = self.state.get("pilot1_id")
            pilot2_id = self.state.get("pilot2_id")
            dep_icao = str(self.state.get("dep_icao") or "").strip().upper()
            arr_icao = str(self.state.get("arr_icao") or "").strip().upper()
            total_minutes = self._effective_total_minutes()
            hours, minutes = divmod(total_minutes, 60)
            flight_date = str(self.state.get("flight_date") or "").strip()

            if not pilot1_id:
                await interaction.response.send_message("❌ Please select **Pilot 1** first.", ephemeral=True)
                return
            if pilot2_id and pilot1_id == pilot2_id:
                await interaction.response.send_message("❌ Cannot select the same pilot for both positions.", ephemeral=True)
                return
            if len(dep_icao) != 4 or len(arr_icao) != 4:
                await interaction.response.send_message(
                    "❌ Departure and Arrival ICAOs must be 4 characters. Click **✏️ Edit Flight Info**.",
                    ephemeral=True,
                )
                return
            if total_minutes <= 0:
                await interaction.response.send_message(
                    "❌ Duration must be greater than `00:00`. Click **✏️ Edit Flight Info**.",
                    ephemeral=True,
                )
                return

            self._submitted = True
            await interaction.response.defer()
            for child in self.children:
                child.disabled = True
            await interaction.edit_original_response(content=f"<@{self.original_user_id}>", view=self)

            try:
                pirep_service = self.cog._get_pirep_service()
                result = await pirep_service.submit_fleet_pirep(
                    pilot1_discord_id=pilot1_id,
                    pilot2_discord_id=pilot2_id,
                    frame_data=dict(self.state["frame_data"]),
                    dep_icao=dep_icao,
                    arr_icao=arr_icao,
                    total_duration_hours=hours,
                    total_duration_minutes=minutes,
                    pilot1_name=self.state.get("pilot1_name"),
                    pilot2_name=self.state.get("pilot2_name"),
                    multiplier=self.state.get("multiplier"),
                    flight_date=flight_date,
                    total_seconds=self.state.get("total_seconds"),
                )

                if result.get("error"):
                    await interaction.followup.send(
                        content=f"<@{self.original_user_id}> ❌ Error: {result['error']}",
                        ephemeral=False,
                    )
                    return

                result_embed = _build_pirep_result_embed(
                    self.state["frame_name"],
                    dep_icao,
                    arr_icao,
                    hours,
                    minutes,
                    result,
                    pilot2_id=pilot2_id,
                    flight_date=flight_date,
                )
                await interaction.followup.send(
                    content=f"<@{self.original_user_id}>",
                    embed=result_embed,
                    ephemeral=False,
                )
            except Exception as e:
                logger.error(f"Error submitting fleet PIREP: {e}")
                await interaction.followup.send(
                    content=f"<@{self.original_user_id}> ❌ Error submitting PIREP: {str(e)}",
                    ephemeral=False,
                )

    @discord.ui.button(label="🧹 Clear Pilot 2", style=discord.ButtonStyle.secondary, row=2)
    async def clear_p2_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
            return
        if self._submitted:
            await interaction.response.send_message("ℹ️ This PIREP has already been submitted.", ephemeral=True)
            return

        self.state["pilot2_id"] = None
        self.state["pilot2_name"] = None
        self._sync_button_states()
        await interaction.response.edit_message(content=f"<@{self.original_user_id}>", embed=self.build_embed(), view=self)

    @discord.ui.button(label="✏️ Edit Flight Info", style=discord.ButtonStyle.secondary, row=2)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
            return
        if self._submitted:
            await interaction.response.send_message("ℹ️ This PIREP has already been submitted.", ephemeral=True)
            return

        total_minutes = self._effective_total_minutes()
        hours, minutes = divmod(total_minutes, 60)

        async def _apply_edits(modal_interaction: discord.Interaction, updated: Dict[str, Any]):
            self.state["dep_icao"] = updated["dep_icao"]
            self.state["arr_icao"] = updated["arr_icao"]
            self.state["hours"] = updated["hours"]
            self.state["minutes"] = updated["minutes"]
            self.state["total_seconds"] = None
            self.state["flight_date"] = updated["flight_date"]
            self._sync_button_states()
            await modal_interaction.response.edit_message(
                content=f"<@{self.original_user_id}>",
                embed=self.build_embed(),
                view=self,
            )

        modal = FleetPirepModal(
            self.cog,
            self.state["frame_name"],
            self.state["frame_data"],
            pilot1_id=self.state.get("pilot1_id"),
            pilot2_id=self.state.get("pilot2_id"),
            pilot1_name=self.state.get("pilot1_name"),
            pilot2_name=self.state.get("pilot2_name"),
            multiplier=self.state.get("multiplier"),
            original_user_id=self.original_user_id,
            default_dep=self.state.get("dep_icao") or "",
            default_arr=self.state.get("arr_icao") or "",
            default_hours=f"{hours:02d}" if total_minutes > 0 else "",
            default_minutes=f"{minutes:02d}" if total_minutes > 0 else "",
            default_date=self.state.get("flight_date"),
            on_state_updated=_apply_edits,
        )
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="⬅️ Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_user_id:
            await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
            return
        if self._submitted:
            await interaction.response.send_message("ℹ️ This PIREP has already been submitted.", ephemeral=True)
            return

        sel_view = FleetFlightSelectionView(
            self.cog,
            self.state["frame_name"],
            self.state["frame_data"],
            self.state.get("flights") or [],
            self.original_user_id,
            preset_pilot1=self.preset_pilot1,
            preset_pilot2=self.preset_pilot2,
        )
        await interaction.response.edit_message(
            content=f"<@{self.original_user_id}>, please select a flight:",
            embed=sel_view.build_embed(),
            view=sel_view,
        )


class FleetPirepCog(commands.Cog):
    """Cog for handling fleet PIREP filing commands."""

    def __init__(self, bot):
        self.bot = bot
        self.fleet_frames: Dict[str, dict] = load_fleet_frames()
        self._fleet_at = 0.0
        self._fleet_lock = asyncio.Lock()
        self._pirep_service = None

    def _get_pirep_service(self):
        """Get or create PirepFilingService instance."""
        if self._pirep_service is None:
            from services.pirep_filing_service import PirepFilingService
            self._pirep_service = PirepFilingService(self.bot)
        return self._pirep_service

    async def _get_live_fleet_frames(self, *, allow_fetch: bool = True) -> Dict[str, dict]:
        """Fetch active fleet registrations from shared LiveFleetService and enrich with DB data."""
        now = time.monotonic()
        if self.fleet_frames and (now - self._fleet_at < FLEET_CACHE_SECONDS):
            return self.fleet_frames

        async with self._fleet_lock:
            now = time.monotonic()
            if self.fleet_frames and (now - self._fleet_at < FLEET_CACHE_SECONDS):
                return self.fleet_frames

            org_id = os.getenv("IF_ORGANIZATION_ID", "").strip() or ORG_ID
            manager = getattr(self.bot, "if_live_manager", None)
            if not org_id or manager is None:
                return self.fleet_frames or load_fleet_frames()

            try:
                live_fleet_svc = getattr(manager, "fleet_service", None)
                cached_list = getattr(live_fleet_svc, "_fleet_list", None) if live_fleet_svc else None
                cached_at = float(getattr(live_fleet_svc, "_fleet_list_fetched_at", 0.0) or 0.0) if live_fleet_svc else 0.0
                cached_snap = getattr(live_fleet_svc, "_cached_snapshot", None) if live_fleet_svc else None

                fleet = None
                if isinstance(cached_list, list) and cached_list and (time.monotonic() - cached_at < FLEET_CACHE_SECONDS):
                    fleet = cached_list
                elif not allow_fetch:
                    # For autocomplete: prefer warm disk/coordinator fleet without hitting IF v3 on keystrokes.
                    if isinstance(cached_list, list) and cached_list:
                        fleet = cached_list
                    elif cached_snap is not None and getattr(cached_snap, "fleet_list", None):
                        fleet = list(cached_snap.fleet_list)
                elif live_fleet_svc is not None and hasattr(live_fleet_svc, "_get_fleet_list"):
                    async with await manager.get_client(
                        TOKEN_OWNER_ID,
                        caller="FleetPirep.fleet_frames",
                        priority=RequestPriority.HIGH,
                    ) as client:
                        fleet = await live_fleet_svc._get_fleet_list(client, org_id)
                else:
                    async with await manager.get_client(
                        TOKEN_OWNER_ID,
                        caller="FleetPirep.fleet_frames",
                        priority=RequestPriority.HIGH,
                    ) as client:
                        fleet = await client.list_organization_aircraft(org_id)

                if not fleet:
                    if not self.fleet_frames:
                        self.fleet_frames = load_fleet_frames()
                    return self.fleet_frames

                fleet_service = getattr(self.bot, "fleet_service", None)
                fleet_db_map = (
                    await fleet_service.get_fleet_db_map(fleet)
                    if fleet_service
                    else {}
                )

                live_frames: Dict[str, dict] = {}
                for ac in sorted(
                    list(fleet or []),
                    key=lambda item: str(_get(item, "registration", "")).upper(),
                ):
                    reg = str(_get(ac, "registration", "") or "").strip()
                    if not reg:
                        continue
                    if_id = str(_get(ac, "content_aircraft_id", "") or _get(ac, "aircraft_id", "") or "").strip()
                    db_row = fleet_db_map.get(if_id) or {}

                    icao = (
                        db_row.get("icao")
                        or db_row.get("name")
                        or "Unknown"
                    )
                    livery = (
                        db_row.get("liveryname")
                        or db_row.get("livery")
                        or "VA Fleet"
                    )
                    live_frames[reg] = {
                        "icao": str(icao).strip(),
                        "livery": str(livery).strip(),
                        "aircraft_id": db_row.get("id"),
                        "if_org_aircraft_id": str(_get(ac, "id", "") or "").strip(),
                    }

                if live_frames:
                    self.fleet_frames = live_frames
                    self._fleet_at = time.monotonic()
            except IFLiveRateLimitError as exc:
                logger.warning("Rate limited refreshing fleet frames (%s); using cached/fallback list", exc)
                if not self.fleet_frames:
                    self.fleet_frames = load_fleet_frames()
            except Exception as e:
                logger.error(f"Error fetching live fleet frames from IF Live: {e}")
                if not self.fleet_frames:
                    self.fleet_frames = load_fleet_frames()

            return self.fleet_frames

    async def _get_live_fleet_frames_fast(self, timeout_seconds: float = 1.5, *, allow_fetch: bool = True) -> Dict[str, dict]:
        """Return fresh fleet frames without exceeding Discord's 3-second interaction deadline."""
        if self.fleet_frames and (time.monotonic() - self._fleet_at < FLEET_CACHE_SECONDS):
            return self.fleet_frames
        try:
            return await asyncio.wait_for(self._get_live_fleet_frames(allow_fetch=allow_fetch), timeout=timeout_seconds)
        except Exception as exc:
            logger.warning("Timed out or failed refreshing fleet frames within %.1fs; using cached/fallback list: %s", timeout_seconds, exc)
            if not self.fleet_frames:
                self.fleet_frames = load_fleet_frames()
            return self.fleet_frames

    async def _resolve_org_aircraft_id(self, frame_key: str, frame_data: dict) -> Optional[str]:
        """Resolve the persistent IF organization aircraft UUID from cached fleet state."""
        existing = str(frame_data.get("if_org_aircraft_id") or "").strip()
        if existing:
            return existing

        norm_reg = frame_key.strip().upper()
        manager = getattr(self.bot, "if_live_manager", None)
        fleet_svc = getattr(manager, "fleet_service", None) if manager else None
        cached_snap = getattr(fleet_svc, "_cached_snapshot", None) if fleet_svc else None
        if cached_snap is not None:
            by_reg = getattr(cached_snap, "aircraft_by_reg", None) or {}
            ac_state = by_reg.get(norm_reg)
            if ac_state is not None and _get(ac_state, "aircraft_id"):
                uid = str(_get(ac_state, "aircraft_id") or "").strip()
                if uid:
                    frame_data["if_org_aircraft_id"] = uid
                    return uid

        cached_list = getattr(fleet_svc, "_fleet_list", None) if fleet_svc else None
        if isinstance(cached_list, list):
            for ac in cached_list:
                if str(_get(ac, "registration", "") or "").strip().upper() == norm_reg:
                    uid = str(_get(ac, "id", "") or "").strip()
                    if uid:
                        frame_data["if_org_aircraft_id"] = uid
                        return uid

        org_id = os.getenv("IF_ORGANIZATION_ID", "").strip() or ORG_ID
        if manager is not None and org_id:
            refreshed = await self._get_live_fleet_frames()
            matched = next(
                (v for k, v in refreshed.items() if k.strip().upper() == norm_reg),
                None,
            )
            uid = str((matched or {}).get("if_org_aircraft_id") or "").strip()
            if uid:
                frame_data["if_org_aircraft_id"] = uid
                return uid

        return None

    async def frame_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        """Autocomplete for fleet frames with full data from IF Live + DB (0-burst on keystrokes)."""
        frames_map = await self._get_live_fleet_frames_fast(timeout_seconds=1.5, allow_fetch=False)
        if not frames_map:
            frames_map = await self._get_live_fleet_frames_fast(timeout_seconds=1.8, allow_fetch=True)
        frames = list(frames_map.keys())

        # Filter by frame name, ICAO, or livery
        if current:
            query = current.upper()
            frames = [
                f for f in frames
                if query in f.upper()
                or query in frames_map[f].get('icao', '').upper()
                or query in frames_map[f].get('livery', '').upper()
            ]

        # Build choices with full data: "FRAME (ICAO - Livery)"
        choices = []
        for frame in frames[:25]:
            frame_data = frames_map[frame]
            icao = frame_data.get('icao', 'N/A')
            livery = frame_data.get('livery', 'N/A')
            display_name = f"{frame} ({icao} - {livery})"
            choices.append(app_commands.Choice(name=display_name[:100], value=frame))

        return choices

    @app_commands.command(name="live_fleet_pirep", description="File a fleet PIREP from recent IF Live flights or manual entry")
    @app_commands.checks.has_any_role(*ALLOWED_ROLE_IDS)
    @app_commands.autocomplete(frame=frame_autocomplete)
    @app_commands.describe(
        frame="Select the aircraft registration",
        pilot_1="Primary pilot (optional — auto-detected or selectable in UI)",
        pilot_2="Second pilot (optional, splits flight time 50/50)",
    )
    async def live_fleet_pirep(
        self,
        interaction: discord.Interaction,
        frame: str,
        pilot_1: Optional[discord.Member] = None,
        pilot_2: Optional[discord.Member] = None,
    ):
        """File a fleet PIREP from the frame's latest 4 completed IF flights or manual entry."""
        if pilot_1 and pilot_2 and pilot_1.id == pilot_2.id:
            await interaction.response.send_message(
                f"{interaction.user.mention} ❌ Cannot select the same pilot for both positions.",
                ephemeral=False,
            )
            return

        await interaction.response.send_message(
            f"{interaction.user.mention} 🔄 Fetching recent flights for `{frame}` from Infinite Flight...",
            ephemeral=False,
        )
        with if_live_context("FleetPirep.live_fleet_pirep", RequestPriority.HIGH):
            frames_map = await self._get_live_fleet_frames_fast(timeout_seconds=8.0)

            # Match frame case-insensitively
            matched_key = next(
                (k for k in frames_map if k.upper() == frame.strip().upper()),
                None,
            )
            if not matched_key:
                await interaction.edit_original_response(
                    content=f"{interaction.user.mention} ❌ Invalid frame selected.",
                    embed=None,
                    view=None,
                )
                return

            # Copy so UI mutations don't alter cache
            frame_data = dict(frames_map[matched_key])
            org_ac_id = await self._resolve_org_aircraft_id(matched_key, frame_data)

            fallback_reason = "IF Live aircraft UUID is currently unavailable for this frame."
            if org_ac_id:
                pirep_service = self._get_pirep_service()
                flight_res = await pirep_service.fetch_aircraft_completed_flights(
                    org_ac_id,
                    limit=4,
                    page_size=10,
                )
            if flight_res.get("success") and flight_res.get("flights"):
                sel_view = FleetFlightSelectionView(
                    self,
                    matched_key,
                    frame_data,
                    flight_res["flights"],
                    interaction.user.id,
                    preset_pilot1=pilot_1,
                    preset_pilot2=pilot_2,
                )
                await interaction.edit_original_response(
                    content=f"{interaction.user.mention}, please select a flight:",
                    embed=sel_view.build_embed(),
                    view=sel_view,
                )
                return
            if flight_res.get("error"):
                fallback_reason = f"Could not load IF Live flight log (`{flight_res['error']}`)."
            else:
                fallback_reason = "No completed (`status = 1`) flights were found in recent IF Live history for this frame."

        fallback_embed = discord.Embed(
            title=f"📝 Manual Fleet PIREP · {matched_key}",
            description=(
                f"{fallback_reason}\n\n"
                "Click **📝 Open Manual Entry** below to enter route, flight time, and date manually."
            ),
            color=0xFFA500,
        )
        fallback_view = FleetManualFallbackView(
            self,
            matched_key,
            frame_data,
            interaction.user.id,
            preset_pilot1=pilot_1,
            preset_pilot2=pilot_2,
        )
        await interaction.edit_original_response(
            content=f"{interaction.user.mention}",
            embed=fallback_embed,
            view=fallback_view,
        )

    @live_fleet_pirep.error
    async def live_fleet_pirep_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, (app_commands.MissingRole, app_commands.MissingAnyRole)):
            await interaction.response.send_message(
                f"{interaction.user.mention} ❌ You do not have the required Fleet or Executive role to use this command.",
                ephemeral=True,
            )
        else:
            logger.error(f"Error in live_fleet_pirep: {error}")
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    f"{interaction.user.mention} ❌ Error: {error}",
                    ephemeral=False,
                )
            else:
                await interaction.followup.send(
                    content=f"{interaction.user.mention} ❌ Error: {error}",
                    ephemeral=False,
                )

    # Deactivated temporarily per request (kept commented out for future reference):
    # @app_commands.command(name="acars_live", description="Automatically file a fleet PIREP from your latest Infinite Flight flight")
    # @app_commands.checks.has_any_role(*ALLOWED_ROLE_IDS)
    # @app_commands.autocomplete(frame=frame_autocomplete)
    # async def acars_live(
    #     self,
    #     interaction: discord.Interaction,
    #     frame: Optional[str] = None,
    #     copilot: Optional[discord.Member] = None,
    # ):
    #     """Automatically file a fleet PIREP using your latest Infinite Flight logbook flight."""
    #     await interaction.response.defer(ephemeral=True)
    #
    #     if copilot and copilot.id == interaction.user.id:
    #         await interaction.followup.send("Cannot select yourself as the co-pilot.", ephemeral=True)
    #         return
    #
    #     pirep_service = self._get_pirep_service()
    #     result = await pirep_service.fetch_if_flights(interaction.user.id)
    #     if not result or not result.get("success"):
    #         err = (result or {}).get("error") or "Could not fetch recent flights from Infinite Flight."
    #         await interaction.followup.send(f"Error: {err}", ephemeral=True)
    #         return
    #
    #     flights = result.get("flights") or []
    #     if not flights:
    #         await interaction.followup.send(
    #             "No recent flights found in your Infinite Flight logbook. Please allow 1-2 minutes for Infinite Flight to sync and try again.",
    #             ephemeral=True,
    #         )
    #         return
    #
    #     latest = flights[0]
    #     dep_icao = str(latest.get("departure") or "").upper()
    #     arr_icao = str(latest.get("arrival") or "").upper()
    #     duration_str = latest.get("duration") or "00:00"
    #
    #     try:
    #         parts = duration_str.split(":")
    #         hours = int(parts[0])
    #         minutes = int(parts[1])
    #     except (ValueError, IndexError):
    #         hours = 0
    #         minutes = 0
    #
    #     frames_map = await self._get_live_fleet_frames()
    #     matched_key = None
    #     if frame:
    #         matched_key = next(
    #             (k for k in frames_map if k.upper() == frame.strip().upper()),
    #             None,
    #         )
    #         if not matched_key:
    #             await interaction.followup.send(f"Invalid frame selected: {frame}", ephemeral=True)
    #             return
    #     else:
    #         monitor = self.bot.get_cog("StoppedFlightMonitor")
    #         if monitor and hasattr(monitor, "_live_flight_trackers"):
    #             for aid, trk in monitor._live_flight_trackers.items():
    #                 if str(trk.get("discord_user_id")) == str(interaction.user.id):
    #                     matched_key = trk.get("registration")
    #                     break
    #
    #     if not matched_key:
    #         await interaction.followup.send(
    #             f"Detected latest flight: **{dep_icao}** -> **{arr_icao}** ({duration_str}).\n"
    #             "Please specify which fleet frame you flew using `/acars_live frame:<REG>` (e.g. `frame:A7-BAE`).",
    #             ephemeral=True,
    #         )
    #         return
    #
    #     frame_data = dict(frames_map.get(matched_key, {"name": matched_key}))
    #     frame_data["name"] = matched_key
    #
    #     pilot2_id = copilot.id if copilot else None
    #     pilot2_name = copilot.display_name if copilot else None
    #
    #     submit_res = await pirep_service.submit_fleet_pirep(
    #         pilot1_discord_id=interaction.user.id,
    #         pilot2_discord_id=pilot2_id,
    #         frame_data=frame_data,
    #         dep_icao=dep_icao,
    #         arr_icao=arr_icao,
    #         total_duration_hours=hours,
    #         total_duration_minutes=minutes,
    #         pilot1_name=interaction.user.display_name,
    #         pilot2_name=pilot2_name,
    #     )
    #
    #     p1_res = (submit_res or {}).get("pilot1_result") or {}
    #     if not p1_res.get("success"):
    #         err = submit_res.get("error") or p1_res.get("error") or "Failed to submit to CrewCenter."
    #         await interaction.followup.send(f"Error submitting PIREP: {err}", ephemeral=True)
    #         return
    #
    #     embed = discord.Embed(
    #         title="Fleet PIREP Filed Successfully (ACARS)",
    #         color=discord.Color.green(),
    #     )
    #     embed.add_field(name="Flight", value=f"{matched_key} ({dep_icao} -> {arr_icao})", inline=False)
    #     embed.add_field(name="Total Duration", value=duration_str, inline=False)
    #     embed.add_field(
    #         name="Pilot 1",
    #         value=f"{interaction.user.mention} - {p1_res.get('duration', duration_str)} hours",
    #         inline=False,
    #     )
    #     if copilot:
    #         p2_res = (submit_res or {}).get("pilot2_result") or {}
    #         embed.add_field(
    #             name="Pilot 2 (Co-Pilot)",
    #             value=f"{copilot.mention} - {p2_res.get('duration', 'N/A')} hours",
    #             inline=False,
    #         )
    #
    #     await interaction.followup.send(embed=embed, ephemeral=True)
    #
    # @acars_live.error
    # async def acars_live_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
    #     if isinstance(error, (app_commands.MissingRole, app_commands.MissingAnyRole)):
    #         await interaction.response.send_message(
    #             "You do not have the required Fleet or Executive role to use this command.",
    #             ephemeral=True,
    #         )
    #     else:
    #         logger.error(f"Error in acars_live: {error}")
    #         if not interaction.response.is_done():
    #             await interaction.response.send_message(f"Error: {error}", ephemeral=True)


async def setup(bot):
    """Setup function for loading the cog."""
    await bot.add_cog(FleetPirepCog(bot))

# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] import asyncio
# [LEGACY] from datetime import datetime, timezone
# [LEGACY] import discord
# [LEGACY] from discord import app_commands
# [LEGACY] from discord.ext import commands
# [LEGACY] import json
# [LEGACY] import os
# [LEGACY] import re
# [LEGACY] import time
# [LEGACY] import logging
# [LEGACY] from typing import Any, Callable, Dict, List, Optional
# [LEGACY] 
# [LEGACY] from services.pirep_filing_service import (
# [LEGACY]     seconds_to_total_minutes,
# [LEGACY]     split_fleet_minutes_50_50,
# [LEGACY] )
# [LEGACY] 
# [LEGACY] logger = logging.getLogger(__name__)
# [LEGACY] 
# [LEGACY] # Fallback JSON file if IF Live API is temporarily unreachable
# [LEGACY] FLEET_FRAMES_FILE = "assets/fleet_frames.json"
# [LEGACY] 
# [LEGACY] ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
# [LEGACY] TOKEN_OWNER_ID = 1
# [LEGACY] FLEET_CACHE_SECONDS = 300
# [LEGACY] 
# [LEGACY] # Allowed Role IDs (Fleet role + Executive role)
# [LEGACY] FLEET_ROLE_ID = 1484645309983490119
# [LEGACY] EXECUTIVE_ROLE_ID = 1421074400773668894
# [LEGACY] ALLOWED_ROLE_IDS = (FLEET_ROLE_ID, EXECUTIVE_ROLE_ID)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _get(obj, key, default=None):
# [LEGACY]     if isinstance(obj, dict):
# [LEGACY]         return obj.get(key, default)
# [LEGACY]     return getattr(obj, key, default)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _format_fleet_multiplier_summary(result: dict) -> str:
# [LEGACY]     """Summarize the awarded fleet multipliers for single or dual-pilot submissions."""
# [LEGACY]     p1 = result.get("pilot1_result") or {}
# [LEGACY]     p2 = result.get("pilot2_result")
# [LEGACY]     p1_label = p1.get("multiplier_label") or ("2x" if p1.get("multiplier") == "200000" else "1.5x")
# [LEGACY]     if p2 and (p2.get("multiplier") or p2.get("multiplier_label")):
# [LEGACY]         p2_label = p2.get("multiplier_label") or ("2x" if p2.get("multiplier") == "200000" else "1.5x")
# [LEGACY]         if p1_label == p2_label:
# [LEGACY]             return f"{p1_label} (Both Pilots)"
# [LEGACY]         return f"P1: {p1_label} · P2: {p2_label}"
# [LEGACY]     return f"{p1_label} (Active Lift)" if p1.get("has_active_lift") else f"{p1_label} (No Active Lift)"
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _format_pilot_pirep_value(pilot_result: dict) -> str:
# [LEGACY]     """Format a pilot's PIREP result line including awarded multiplier and active lift info."""
# [LEGACY]     status = "✅" if pilot_result.get("success") else "❌"
# [LEGACY]     name = pilot_result.get("pilot_name", "Unknown")
# [LEGACY]     duration = pilot_result.get("duration", "N/A")
# [LEGACY]     has_mult = bool(pilot_result.get("multiplier") or pilot_result.get("multiplier_label"))
# [LEGACY]     mult = pilot_result.get("multiplier_label") or (
# [LEGACY]         "2x" if pilot_result.get("multiplier") == "200000" else "1.5x"
# [LEGACY]     )
# [LEGACY]     active_lifts = pilot_result.get("active_lifts")
# [LEGACY]     lift_note = pilot_result.get("lift_note")
# [LEGACY] 
# [LEGACY]     if active_lifts is not None and pilot_result.get("lift_status") == "matched":
# [LEGACY]         lift_suffix = f" ({active_lifts} active {'lift' if active_lifts == 1 else 'lifts'})"
# [LEGACY]     elif lift_note:
# [LEGACY]         lift_suffix = f" ({lift_note})"
# [LEGACY]     else:
# [LEGACY]         lift_suffix = ""
# [LEGACY] 
# [LEGACY]     mult_part = f" · **{mult}**{lift_suffix}" if has_mult else ""
# [LEGACY]     line = f"{status} {name} - {duration} hours{mult_part}"
# [LEGACY]     if not pilot_result.get("success") and pilot_result.get("error"):
# [LEGACY]         line += f"\n└ Error: {pilot_result['error']}"
# [LEGACY]     return line
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def load_fleet_frames():
# [LEGACY]     """Fallback: Load fleet frames from JSON file if IF Live is unavailable."""
# [LEGACY]     try:
# [LEGACY]         if os.path.exists(FLEET_FRAMES_FILE):
# [LEGACY]             with open(FLEET_FRAMES_FILE, 'r') as f:
# [LEGACY]                 return json.load(f)
# [LEGACY]     except Exception as e:
# [LEGACY]         logger.error(f"Error loading fallback fleet frames: {e}")
# [LEGACY]     return {}
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_pirep_result_embed(
# [LEGACY]     frame_name: str,
# [LEGACY]     dep_icao: str,
# [LEGACY]     arr_icao: str,
# [LEGACY]     hours: int,
# [LEGACY]     minutes: int,
# [LEGACY]     result: dict,
# [LEGACY]     *,
# [LEGACY]     pilot2_id: Optional[int] = None,
# [LEGACY]     flight_date: Optional[str] = None,
# [LEGACY] ) -> discord.Embed:
# [LEGACY]     """Format final CrewCenter fleet PIREP submission embed."""
# [LEGACY]     overall_success = bool(result.get("success"))
# [LEGACY]     embed = discord.Embed(
# [LEGACY]         title="✅ Fleet PIREP Filed Successfully!" if overall_success else "⚠️ Fleet PIREP Submission Had Errors",
# [LEGACY]         color=0x00FF00 if overall_success else 0xFFA500,
# [LEGACY]     )
# [LEGACY] 
# [LEGACY]     total_duration = f"{hours:02d}:{minutes:02d}"
# [LEGACY]     multiplier_label = _format_fleet_multiplier_summary(result)
# [LEGACY]     flight_summary = f"{frame_name} ({dep_icao} → {arr_icao})"
# [LEGACY]     if flight_date:
# [LEGACY]         flight_summary += f" · `{flight_date}`"
# [LEGACY]     embed.add_field(name="✈️ Flight", value=flight_summary, inline=False)
# [LEGACY]     embed.add_field(name="⏱️ Total Duration", value=total_duration, inline=True)
# [LEGACY]     embed.add_field(name="✨ Multiplier", value=multiplier_label, inline=True)
# [LEGACY] 
# [LEGACY]     p1_result = result.get("pilot1_result")
# [LEGACY]     if p1_result:
# [LEGACY]         embed.add_field(
# [LEGACY]             name="👤 Pilot 1",
# [LEGACY]             value=_format_pilot_pirep_value(p1_result),
# [LEGACY]             inline=False,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     if pilot2_id:
# [LEGACY]         p2_result = result.get("pilot2_result")
# [LEGACY]         if p2_result:
# [LEGACY]             embed.add_field(
# [LEGACY]                 name="👤 Pilot 2",
# [LEGACY]                 value=_format_pilot_pirep_value(p2_result),
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     if result.get("lift_lookup_warning"):
# [LEGACY]         warning_val = f"Could not verify org lifts (`{result['lift_lookup_warning']}`); defaulted to 1.5x."
# [LEGACY]         if "live:members.read" in str(result["lift_lookup_warning"]) or "403" in str(result["lift_lookup_warning"]):
# [LEGACY]             warning_val += "\nRe-authorize the bot's IF Live OAuth token (`pilot_id = 1`) with `live:members.read`."
# [LEGACY]         embed.add_field(
# [LEGACY]             name="⚠️ Lift Lookup Notice",
# [LEGACY]             value=warning_val,
# [LEGACY]             inline=False,
# [LEGACY]         )
# [LEGACY]     return embed
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_manual_confirm_state(
# [LEGACY]     frame_name: str,
# [LEGACY]     frame_data: dict,
# [LEGACY]     updated: Dict[str, Any],
# [LEGACY]     *,
# [LEGACY]     preset_pilot1: Optional[discord.Member] = None,
# [LEGACY]     preset_pilot2: Optional[discord.Member] = None,
# [LEGACY]     flights: Optional[List[Dict[str, Any]]] = None,
# [LEGACY] ) -> Dict[str, Any]:
# [LEGACY]     """Build FleetPirepConfirmView state from manual modal input."""
# [LEGACY]     p1_id = preset_pilot1.id if preset_pilot1 else None
# [LEGACY]     p1_name = preset_pilot1.display_name if preset_pilot1 else None
# [LEGACY]     p2_id = preset_pilot2.id if (preset_pilot2 and preset_pilot2.id != p1_id) else None
# [LEGACY]     p2_name = preset_pilot2.display_name if p2_id is not None else None
# [LEGACY]     return {
# [LEGACY]         "frame_name": frame_name,
# [LEGACY]         "frame_data": dict(frame_data),
# [LEGACY]         "dep_icao": updated["dep_icao"],
# [LEGACY]         "arr_icao": updated["arr_icao"],
# [LEGACY]         "hours": updated["hours"],
# [LEGACY]         "minutes": updated["minutes"],
# [LEGACY]         "total_seconds": None,
# [LEGACY]         "flight_date": updated["flight_date"],
# [LEGACY]         "pilot1_id": p1_id,
# [LEGACY]         "pilot1_name": p1_name,
# [LEGACY]         "pilot2_id": p2_id,
# [LEGACY]         "pilot2_name": p2_name,
# [LEGACY]         "multiplier": None,
# [LEGACY]         "detected_crew": [],
# [LEGACY]         "unmatched_crew": [],
# [LEGACY]         "flights": list(flights or []),
# [LEGACY]     }
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def _send_manual_entry_modal(
# [LEGACY]     cog,
# [LEGACY]     interaction: discord.Interaction,
# [LEGACY]     frame_name: str,
# [LEGACY]     frame_data: dict,
# [LEGACY]     original_user_id: int,
# [LEGACY]     *,
# [LEGACY]     preset_pilot1: Optional[discord.Member] = None,
# [LEGACY]     preset_pilot2: Optional[discord.Member] = None,
# [LEGACY]     flights: Optional[List[Dict[str, Any]]] = None,
# [LEGACY] ) -> None:
# [LEGACY]     """Open FleetPirepModal and transition the public message into FleetPirepConfirmView on submit."""
# [LEGACY]     async def _on_manual_submit(modal_interaction: discord.Interaction, updated: Dict[str, Any]):
# [LEGACY]         state = _build_manual_confirm_state(
# [LEGACY]             frame_name,
# [LEGACY]             frame_data,
# [LEGACY]             updated,
# [LEGACY]             preset_pilot1=preset_pilot1,
# [LEGACY]             preset_pilot2=preset_pilot2,
# [LEGACY]             flights=flights,
# [LEGACY]         )
# [LEGACY]         confirm_view = FleetPirepConfirmView(
# [LEGACY]             cog,
# [LEGACY]             state,
# [LEGACY]             original_user_id,
# [LEGACY]             preset_pilot1=preset_pilot1,
# [LEGACY]             preset_pilot2=preset_pilot2,
# [LEGACY]         )
# [LEGACY]         await modal_interaction.response.edit_message(
# [LEGACY]             content=f"<@{original_user_id}>",
# [LEGACY]             embed=confirm_view.build_embed(),
# [LEGACY]             view=confirm_view,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     modal = FleetPirepModal(
# [LEGACY]         cog,
# [LEGACY]         frame_name,
# [LEGACY]         frame_data,
# [LEGACY]         pilot1_id=preset_pilot1.id if preset_pilot1 else None,
# [LEGACY]         pilot2_id=preset_pilot2.id if preset_pilot2 else None,
# [LEGACY]         pilot1_name=preset_pilot1.display_name if preset_pilot1 else None,
# [LEGACY]         pilot2_name=preset_pilot2.display_name if preset_pilot2 else None,
# [LEGACY]         multiplier=None,
# [LEGACY]         original_user_id=original_user_id,
# [LEGACY]         on_state_updated=_on_manual_submit,
# [LEGACY]     )
# [LEGACY]     await interaction.response.send_modal(modal)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class FleetPirepModal(discord.ui.Modal, title="Fleet Flight Details"):
# [LEGACY]     """Modal for entering or editing fleet flight details."""
# [LEGACY] 
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog,
# [LEGACY]         frame_name: str,
# [LEGACY]         frame_data: dict,
# [LEGACY]         pilot1_id: Optional[int] = None,
# [LEGACY]         pilot2_id: Optional[int] = None,
# [LEGACY]         pilot1_name: Optional[str] = None,
# [LEGACY]         pilot2_name: Optional[str] = None,
# [LEGACY]         multiplier: Optional[str] = None,
# [LEGACY]         *,
# [LEGACY]         original_user_id: Optional[int] = None,
# [LEGACY]         default_dep: str = "",
# [LEGACY]         default_arr: str = "",
# [LEGACY]         default_hours: str = "",
# [LEGACY]         default_minutes: str = "",
# [LEGACY]         default_date: Optional[str] = None,
# [LEGACY]         on_state_updated: Optional[Callable[[discord.Interaction, Dict[str, Any]], Any]] = None,
# [LEGACY]     ):
# [LEGACY]         super().__init__()
# [LEGACY]         self.cog = cog
# [LEGACY]         self.frame_name = frame_name
# [LEGACY]         self.frame_data = dict(frame_data)
# [LEGACY]         self.pilot1_id = pilot1_id
# [LEGACY]         self.pilot2_id = pilot2_id
# [LEGACY]         self.pilot1_name = pilot1_name
# [LEGACY]         self.pilot2_name = pilot2_name
# [LEGACY]         self.multiplier = multiplier
# [LEGACY]         self.original_user_id = original_user_id
# [LEGACY]         self.on_state_updated = on_state_updated
# [LEGACY]         self._submitted = False
# [LEGACY] 
# [LEGACY]         # Add frame name to frame_data for the service
# [LEGACY]         self.frame_data["name"] = frame_name
# [LEGACY] 
# [LEGACY]         effective_default_date = default_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
# [LEGACY] 
# [LEGACY]         self.departure = discord.ui.TextInput(
# [LEGACY]             label="Departure ICAO",
# [LEGACY]             placeholder="e.g., OTHH",
# [LEGACY]             default=default_dep[:4] if default_dep else None,
# [LEGACY]             required=True,
# [LEGACY]             max_length=4,
# [LEGACY]             min_length=4,
# [LEGACY]         )
# [LEGACY]         self.add_item(self.departure)
# [LEGACY] 
# [LEGACY]         self.arrival = discord.ui.TextInput(
# [LEGACY]             label="Arrival ICAO",
# [LEGACY]             placeholder="e.g., EGLL",
# [LEGACY]             default=default_arr[:4] if default_arr else None,
# [LEGACY]             required=True,
# [LEGACY]             max_length=4,
# [LEGACY]             min_length=4,
# [LEGACY]         )
# [LEGACY]         self.add_item(self.arrival)
# [LEGACY] 
# [LEGACY]         self.hours = discord.ui.TextInput(
# [LEGACY]             label="Flight Duration Hours (HH)",
# [LEGACY]             placeholder="e.g., 07",
# [LEGACY]             default=default_hours[:2] if default_hours else None,
# [LEGACY]             required=True,
# [LEGACY]             max_length=2,
# [LEGACY]         )
# [LEGACY]         self.add_item(self.hours)
# [LEGACY] 
# [LEGACY]         self.minutes = discord.ui.TextInput(
# [LEGACY]             label="Flight Duration Minutes (MM)",
# [LEGACY]             placeholder="e.g., 30",
# [LEGACY]             default=default_minutes[:2] if default_minutes else None,
# [LEGACY]             required=True,
# [LEGACY]             max_length=2,
# [LEGACY]         )
# [LEGACY]         self.add_item(self.minutes)
# [LEGACY] 
# [LEGACY]         self.flight_date = discord.ui.TextInput(
# [LEGACY]             label="Flight Date (YYYY-MM-DD UTC)",
# [LEGACY]             placeholder="YYYY-MM-DD",
# [LEGACY]             default=effective_default_date[:10],
# [LEGACY]             required=True,
# [LEGACY]             max_length=10,
# [LEGACY]             min_length=10,
# [LEGACY]         )
# [LEGACY]         self.add_item(self.flight_date)
# [LEGACY] 
# [LEGACY]     async def on_submit(self, interaction: discord.Interaction):
# [LEGACY]         owner_id = self.original_user_id or interaction.user.id
# [LEGACY]         if self.original_user_id is not None and interaction.user.id != self.original_user_id:
# [LEGACY]             await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if self._submitted:
# [LEGACY]             await interaction.response.send_message("⏳ This form was already submitted.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         dep_icao = self.departure.value.strip().upper()
# [LEGACY]         arr_icao = self.arrival.value.strip().upper()
# [LEGACY] 
# [LEGACY]         if len(dep_icao) != 4 or len(arr_icao) != 4:
# [LEGACY]             await interaction.response.send_message("❌ Invalid ICAO code. Must be 4 characters.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             hours = int(self.hours.value)
# [LEGACY]             minutes = int(self.minutes.value)
# [LEGACY]             if not (0 <= hours <= 99 and 0 <= minutes <= 59) or (hours == 0 and minutes == 0):
# [LEGACY]                 raise ValueError()
# [LEGACY]         except ValueError:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "❌ Invalid time format. Hours: 0-99, Minutes: 0-59, Total > 00:00.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         date_str = str(self.flight_date.value or "").strip()[:10]
# [LEGACY]         if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "❌ Invalid flight date. Use `YYYY-MM-DD` (e.g., `2026-11-30`).",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY]         try:
# [LEGACY]             datetime.strptime(date_str, "%Y-%m-%d")
# [LEGACY]         except ValueError:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "❌ Invalid flight date calendar value. Use `YYYY-MM-DD`.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         self._submitted = True
# [LEGACY] 
# [LEGACY]         if self.on_state_updated is not None:
# [LEGACY]             await self.on_state_updated(
# [LEGACY]                 interaction,
# [LEGACY]                 {
# [LEGACY]                     "dep_icao": dep_icao,
# [LEGACY]                     "arr_icao": arr_icao,
# [LEGACY]                     "hours": hours,
# [LEGACY]                     "minutes": minutes,
# [LEGACY]                     "flight_date": date_str,
# [LEGACY]                 },
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if self.pilot1_id is None:
# [LEGACY]             state = _build_manual_confirm_state(
# [LEGACY]                 self.frame_name,
# [LEGACY]                 self.frame_data,
# [LEGACY]                 {
# [LEGACY]                     "dep_icao": dep_icao,
# [LEGACY]                     "arr_icao": arr_icao,
# [LEGACY]                     "hours": hours,
# [LEGACY]                     "minutes": minutes,
# [LEGACY]                     "flight_date": date_str,
# [LEGACY]                 },
# [LEGACY]             )
# [LEGACY]             confirm_view = FleetPirepConfirmView(self.cog, state, owner_id)
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 content=f"<@{owner_id}>",
# [LEGACY]                 embed=confirm_view.build_embed(),
# [LEGACY]                 view=confirm_view,
# [LEGACY]                 ephemeral=False,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await interaction.response.defer(ephemeral=False)
# [LEGACY] 
# [LEGACY]         logger.info(
# [LEGACY]             "[FLEET-PIREP] Modal submitted by %s (%s): frame=%s, route=%s->%s, date=%s, duration=%02d:%02d, pilot_1=%s (%s), pilot_2=%s (%s)",
# [LEGACY]             interaction.user.display_name,
# [LEGACY]             interaction.user.id,
# [LEGACY]             self.frame_name,
# [LEGACY]             dep_icao,
# [LEGACY]             arr_icao,
# [LEGACY]             date_str,
# [LEGACY]             hours,
# [LEGACY]             minutes,
# [LEGACY]             self.pilot1_name,
# [LEGACY]             self.pilot1_id,
# [LEGACY]             self.pilot2_name,
# [LEGACY]             self.pilot2_id,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             pirep_service = self.cog._get_pirep_service()
# [LEGACY]             result = await pirep_service.submit_fleet_pirep(
# [LEGACY]                 pilot1_discord_id=self.pilot1_id,
# [LEGACY]                 pilot2_discord_id=self.pilot2_id,
# [LEGACY]                 frame_data=self.frame_data,
# [LEGACY]                 dep_icao=dep_icao,
# [LEGACY]                 arr_icao=arr_icao,
# [LEGACY]                 total_duration_hours=hours,
# [LEGACY]                 total_duration_minutes=minutes,
# [LEGACY]                 pilot1_name=self.pilot1_name,
# [LEGACY]                 pilot2_name=self.pilot2_name,
# [LEGACY]                 multiplier=self.multiplier,
# [LEGACY]                 flight_date=date_str,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             if result.get("error"):
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     content=f"<@{owner_id}> ❌ Error: {result['error']}",
# [LEGACY]                     ephemeral=False,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             embed = _build_pirep_result_embed(
# [LEGACY]                 self.frame_name,
# [LEGACY]                 dep_icao,
# [LEGACY]                 arr_icao,
# [LEGACY]                 hours,
# [LEGACY]                 minutes,
# [LEGACY]                 result,
# [LEGACY]                 pilot2_id=self.pilot2_id,
# [LEGACY]                 flight_date=date_str,
# [LEGACY]             )
# [LEGACY]             await interaction.followup.send(content=f"<@{owner_id}>", embed=embed, ephemeral=False)
# [LEGACY] 
# [LEGACY]         except Exception as e:
# [LEGACY]             logger.error(f"Error submitting fleet PIREP: {e}")
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 content=f"<@{owner_id}> ❌ Error submitting PIREP: {str(e)}",
# [LEGACY]                 ephemeral=False,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class FleetManualFallbackView(discord.ui.View):
# [LEGACY]     """Fallback view when IF Live aircraft flight history is unavailable or empty."""
# [LEGACY] 
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog,
# [LEGACY]         frame_name: str,
# [LEGACY]         frame_data: dict,
# [LEGACY]         original_user_id: int,
# [LEGACY]         preset_pilot1: Optional[discord.Member] = None,
# [LEGACY]         preset_pilot2: Optional[discord.Member] = None,
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=300)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.frame_name = frame_name
# [LEGACY]         self.frame_data = dict(frame_data)
# [LEGACY]         self.original_user_id = original_user_id
# [LEGACY]         self.preset_pilot1 = preset_pilot1
# [LEGACY]         self.preset_pilot2 = preset_pilot2
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="📝 Open Manual Entry", style=discord.ButtonStyle.primary, row=0)
# [LEGACY]     async def open_manual_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.original_user_id:
# [LEGACY]             await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await _send_manual_entry_modal(
# [LEGACY]             self.cog,
# [LEGACY]             interaction,
# [LEGACY]             self.frame_name,
# [LEGACY]             self.frame_data,
# [LEGACY]             self.original_user_id,
# [LEGACY]             preset_pilot1=self.preset_pilot1,
# [LEGACY]             preset_pilot2=self.preset_pilot2,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class FleetFlightSelectionView(discord.ui.View):
# [LEGACY]     """Step 1: ACARS-style selection view for the latest completed IF aircraft flights."""
# [LEGACY] 
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog,
# [LEGACY]         frame_name: str,
# [LEGACY]         frame_data: dict,
# [LEGACY]         flights: List[Dict[str, Any]],
# [LEGACY]         original_user_id: int,
# [LEGACY]         preset_pilot1: Optional[discord.Member] = None,
# [LEGACY]         preset_pilot2: Optional[discord.Member] = None,
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=300)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.frame_name = frame_name
# [LEGACY]         self.frame_data = dict(frame_data)
# [LEGACY]         self.flights = list(flights[:4])
# [LEGACY]         self.original_user_id = original_user_id
# [LEGACY]         self.preset_pilot1 = preset_pilot1
# [LEGACY]         self.preset_pilot2 = preset_pilot2
# [LEGACY]         self._in_flight = False
# [LEGACY] 
# [LEGACY]         for idx, _ in enumerate(self.flights, start=1):
# [LEGACY]             btn = discord.ui.Button(
# [LEGACY]                 label=f"Flight {idx}",
# [LEGACY]                 style=discord.ButtonStyle.primary,
# [LEGACY]                 row=0,
# [LEGACY]             )
# [LEGACY]             btn.callback = self._make_flight_callback(idx - 1)
# [LEGACY]             self.add_item(btn)
# [LEGACY] 
# [LEGACY]         manual_btn = discord.ui.Button(
# [LEGACY]             label="📝 Manual Entry",
# [LEGACY]             style=discord.ButtonStyle.secondary,
# [LEGACY]             row=1,
# [LEGACY]         )
# [LEGACY]         manual_btn.callback = self._manual_entry_callback
# [LEGACY]         self.add_item(manual_btn)
# [LEGACY] 
# [LEGACY]     def build_embed(self) -> discord.Embed:
# [LEGACY]         icao = self.frame_data.get("icao", "Unknown")
# [LEGACY]         livery = self.frame_data.get("livery", "VA Fleet")
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=f"✈️ Live Fleet PIREP · {self.frame_name}",
# [LEGACY]             description=(
# [LEGACY]                 f"**Aircraft:** `{icao}` · {livery}\n"
# [LEGACY]                 f"Showing the latest **{len(self.flights)}** completed flight(s) from Infinite Flight.\n"
# [LEGACY]                 "Select a flight below or use **📝 Manual Entry**:"
# [LEGACY]             ),
# [LEGACY]             color=0x1F6FEB,
# [LEGACY]         )
# [LEGACY]         for idx, fl in enumerate(self.flights, start=1):
# [LEGACY]             dep = fl.get("departure") or "????"
# [LEGACY]             arr = fl.get("arrival") or "????"
# [LEGACY]             route_str = f"{dep} → {arr}"
# [LEGACY]             if not fl.get("departure") or not fl.get("arrival"):
# [LEGACY]                 route_str += " ⚠️"
# [LEGACY]             crew_names = ", ".join(
# [LEGACY]                 c.get("username") or str(c.get("user_id") or "")[:8]
# [LEGACY]                 for c in (fl.get("crew") or [])
# [LEGACY]             ) or "Not recorded"
# [LEGACY]             embed.add_field(
# [LEGACY]                 name=f"Flight {idx} · {route_str}",
# [LEGACY]                 value=(
# [LEGACY]                     f"📅 Date: `{fl.get('flight_date', 'N/A')}`\n"
# [LEGACY]                     f"⏱️ Total: `{fl.get('duration', '00:00')}` ({fl.get('total_minutes', 0)} mins · 50/50 on dual)\n"
# [LEGACY]                     f"👨‍✈️ Crew: {crew_names}"
# [LEGACY]                 ),
# [LEGACY]                 inline=True,
# [LEGACY]             )
# [LEGACY]         embed.set_footer(text="Duration splits 50/50 when 2 pilots are selected")
# [LEGACY]         return embed
# [LEGACY] 
# [LEGACY]     def _make_flight_callback(self, flight_index: int):
# [LEGACY]         async def callback(interaction: discord.Interaction):
# [LEGACY]             if interaction.user.id != self.original_user_id:
# [LEGACY]                 await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             if self._in_flight:
# [LEGACY]                 await interaction.response.send_message("⏳ Already loading your selection...", ephemeral=True)
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             self._in_flight = True
# [LEGACY]             try:
# [LEGACY]                 await interaction.response.defer()
# [LEGACY]                 fl = self.flights[flight_index]
# [LEGACY]                 pirep_service = self.cog._get_pirep_service()
# [LEGACY]                 crew_res = await pirep_service.resolve_pilots_from_if_crew(fl.get("crew") or [])
# [LEGACY] 
# [LEGACY]                 guild = getattr(interaction, "guild", None)
# [LEGACY] 
# [LEGACY]                 def _member_display(discord_id: int, fallback: str) -> str:
# [LEGACY]                     if guild is not None:
# [LEGACY]                         member = guild.get_member(discord_id)
# [LEGACY]                         if member is not None:
# [LEGACY]                             return member.display_name
# [LEGACY]                     return fallback
# [LEGACY] 
# [LEGACY]                 if self.preset_pilot1 is not None:
# [LEGACY]                     p1_id = self.preset_pilot1.id
# [LEGACY]                     p1_name = self.preset_pilot1.display_name
# [LEGACY]                 elif crew_res.get("pilot1"):
# [LEGACY]                     p1 = crew_res["pilot1"]
# [LEGACY]                     p1_id = p1["discord_id"]
# [LEGACY]                     p1_name = _member_display(p1_id, p1["display_name"])
# [LEGACY]                 else:
# [LEGACY]                     p1_id = None
# [LEGACY]                     p1_name = None
# [LEGACY] 
# [LEGACY]                 if self.preset_pilot2 is not None and self.preset_pilot2.id != p1_id:
# [LEGACY]                     p2_id = self.preset_pilot2.id
# [LEGACY]                     p2_name = self.preset_pilot2.display_name
# [LEGACY]                 elif self.preset_pilot1 is None and crew_res.get("pilot2") and crew_res["pilot2"]["discord_id"] != p1_id:
# [LEGACY]                     p2 = crew_res["pilot2"]
# [LEGACY]                     p2_id = p2["discord_id"]
# [LEGACY]                     p2_name = _member_display(p2_id, p2["display_name"])
# [LEGACY]                 else:
# [LEGACY]                     p2_id = None
# [LEGACY]                     p2_name = None
# [LEGACY] 
# [LEGACY]                 total_seconds = fl.get("total_seconds")
# [LEGACY]                 total_minutes = (
# [LEGACY]                     seconds_to_total_minutes(total_seconds)
# [LEGACY]                     if total_seconds is not None
# [LEGACY]                     else int(fl.get("total_minutes") or 0)
# [LEGACY]                 )
# [LEGACY]                 hours, minutes = divmod(total_minutes, 60)
# [LEGACY] 
# [LEGACY]                 state = {
# [LEGACY]                     "frame_name": self.frame_name,
# [LEGACY]                     "frame_data": dict(self.frame_data),
# [LEGACY]                     "dep_icao": fl.get("departure") or "",
# [LEGACY]                     "arr_icao": fl.get("arrival") or "",
# [LEGACY]                     "hours": hours,
# [LEGACY]                     "minutes": minutes,
# [LEGACY]                     "total_seconds": total_seconds,
# [LEGACY]                     "flight_date": fl.get("flight_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
# [LEGACY]                     "pilot1_id": p1_id,
# [LEGACY]                     "pilot1_name": p1_name,
# [LEGACY]                     "pilot2_id": p2_id,
# [LEGACY]                     "pilot2_name": p2_name,
# [LEGACY]                     "multiplier": None,
# [LEGACY]                     "detected_crew": [
# [LEGACY]                         c.get("username") or str(c.get("user_id") or "")[:8]
# [LEGACY]                         for c in (fl.get("crew") or [])
# [LEGACY]                     ],
# [LEGACY]                     "unmatched_crew": [u.get("username") for u in (crew_res.get("unmatched_crew") or [])],
# [LEGACY]                     "flights": self.flights,
# [LEGACY]                 }
# [LEGACY]                 confirm_view = FleetPirepConfirmView(
# [LEGACY]                     self.cog,
# [LEGACY]                     state,
# [LEGACY]                     self.original_user_id,
# [LEGACY]                     preset_pilot1=self.preset_pilot1,
# [LEGACY]                     preset_pilot2=self.preset_pilot2,
# [LEGACY]                 )
# [LEGACY]                 await interaction.edit_original_response(
# [LEGACY]                     content=f"<@{self.original_user_id}>",
# [LEGACY]                     embed=confirm_view.build_embed(),
# [LEGACY]                     view=confirm_view,
# [LEGACY]                 )
# [LEGACY]             finally:
# [LEGACY]                 self._in_flight = False
# [LEGACY] 
# [LEGACY]         return callback
# [LEGACY] 
# [LEGACY]     async def _manual_entry_callback(self, interaction: discord.Interaction):
# [LEGACY]         if interaction.user.id != self.original_user_id:
# [LEGACY]             await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if self._in_flight:
# [LEGACY]             await interaction.response.send_message("⏳ Already loading your selection...", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await _send_manual_entry_modal(
# [LEGACY]             self.cog,
# [LEGACY]             interaction,
# [LEGACY]             self.frame_name,
# [LEGACY]             self.frame_data,
# [LEGACY]             self.original_user_id,
# [LEGACY]             preset_pilot1=self.preset_pilot1,
# [LEGACY]             preset_pilot2=self.preset_pilot2,
# [LEGACY]             flights=self.flights,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class FleetPirepConfirmView(discord.ui.View):
# [LEGACY]     """Step 2: Review flight details and select/override Pilot 1 & Pilot 2 before submitting."""
# [LEGACY] 
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog,
# [LEGACY]         state: Dict[str, Any],
# [LEGACY]         original_user_id: int,
# [LEGACY]         preset_pilot1: Optional[discord.Member] = None,
# [LEGACY]         preset_pilot2: Optional[discord.Member] = None,
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=300)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.state = state
# [LEGACY]         self.original_user_id = original_user_id
# [LEGACY]         self.preset_pilot1 = preset_pilot1
# [LEGACY]         self.preset_pilot2 = preset_pilot2
# [LEGACY]         self._submit_lock = asyncio.Lock()
# [LEGACY]         self._submitted = False
# [LEGACY] 
# [LEGACY]         if not self.state.get("flights"):
# [LEGACY]             self.remove_item(self.back_btn)
# [LEGACY] 
# [LEGACY]         self._sync_button_states()
# [LEGACY] 
# [LEGACY]     def _sync_button_states(self) -> None:
# [LEGACY]         self.clear_p2_btn.disabled = self.state.get("pilot2_id") is None
# [LEGACY] 
# [LEGACY]     def _effective_total_minutes(self) -> int:
# [LEGACY]         if self.state.get("total_seconds") is not None:
# [LEGACY]             return seconds_to_total_minutes(self.state["total_seconds"])
# [LEGACY]         return (int(self.state.get("hours") or 0) * 60) + int(self.state.get("minutes") or 0)
# [LEGACY] 
# [LEGACY]     def build_embed(self) -> discord.Embed:
# [LEGACY]         total_minutes = self._effective_total_minutes()
# [LEGACY]         hours, minutes = divmod(total_minutes, 60)
# [LEGACY]         dual = self.state.get("pilot2_id") is not None
# [LEGACY]         (p1_h, p1_m), (p2_h, p2_m) = split_fleet_minutes_50_50(total_minutes, dual)
# [LEGACY] 
# [LEGACY]         dep = self.state.get("dep_icao") or ""
# [LEGACY]         arr = self.state.get("arr_icao") or ""
# [LEGACY]         route_missing = len(dep) != 4 or len(arr) != 4
# [LEGACY]         route_val = (
# [LEGACY]             f"**{dep or '????'} → {arr or '????'}**"
# [LEGACY]             + (" ⚠️ Missing ICAO (click **✏️ Edit Flight Info**)" if route_missing else "")
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         p1_id = self.state.get("pilot1_id")
# [LEGACY]         p1_name = self.state.get("pilot1_name")
# [LEGACY]         p1_val = (
# [LEGACY]             f"<@{p1_id}> (`{p1_name}`)"
# [LEGACY]             if p1_id
# [LEGACY]             else "⚠️ **Not selected** — choose Pilot 1 below"
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         p2_id = self.state.get("pilot2_id")
# [LEGACY]         p2_name = self.state.get("pilot2_name")
# [LEGACY]         p2_val = f"<@{p2_id}> (`{p2_name}`)" if p2_id else "None (Solo · 100% hours)"
# [LEGACY] 
# [LEGACY]         split_val = (
# [LEGACY]             f"P1: `{p1_h:02d}:{p1_m:02d}` · P2: `{p2_h:02d}:{p2_m:02d}` (50/50 split)"
# [LEGACY]             if dual
# [LEGACY]             else f"Solo: `{p1_h:02d}:{p1_m:02d}` (100%)"
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=f"📝 Review & Select Pilots · {self.state['frame_name']}",
# [LEGACY]             description="Verify flight details and assign/change pilots using the dropdowns below before submitting:",
# [LEGACY]             color=0xFFA500 if (not p1_id or route_missing or total_minutes <= 0) else 0x1F6FEB,
# [LEGACY]         )
# [LEGACY]         embed.add_field(name="🛫 Route", value=route_val, inline=False)
# [LEGACY]         embed.add_field(name="📅 Date (UTC)", value=f"`{self.state.get('flight_date', 'N/A')}`", inline=True)
# [LEGACY]         embed.add_field(
# [LEGACY]             name="⏱️ Total Duration",
# [LEGACY]             value=f"`{hours:02d}:{minutes:02d}` ({total_minutes} mins)",
# [LEGACY]             inline=True,
# [LEGACY]         )
# [LEGACY]         embed.add_field(name="⚖️ Hour Split", value=split_val, inline=True)
# [LEGACY]         embed.add_field(name="👤 Pilot 1", value=p1_val, inline=True)
# [LEGACY]         embed.add_field(name="👤 Pilot 2 (Co-Pilot)", value=p2_val, inline=True)
# [LEGACY] 
# [LEGACY]         detected = self.state.get("detected_crew") or []
# [LEGACY]         if detected:
# [LEGACY]             crew_line = ", ".join(detected)
# [LEGACY]             unmatched = self.state.get("unmatched_crew") or []
# [LEGACY]             if unmatched:
# [LEGACY]                 crew_line += f"\n⚠️ Unlinked in VA DB: {', '.join(unmatched)}"
# [LEGACY]             embed.add_field(name="👨‍✈️ Detected IF Crew", value=crew_line, inline=False)
# [LEGACY] 
# [LEGACY]         embed.set_footer(text="Multipliers (1.5x / 2x active lifts) are resolved automatically on submit.")
# [LEGACY]         return embed
# [LEGACY] 
# [LEGACY]     @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Select / Change Pilot 1...", min_values=1, max_values=1, row=0)
# [LEGACY]     async def pilot1_select(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
# [LEGACY]         if interaction.user.id != self.original_user_id:
# [LEGACY]             await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if self._submitted:
# [LEGACY]             await interaction.response.send_message("ℹ️ This PIREP has already been submitted.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         selected = select.values[0]
# [LEGACY]         if getattr(selected, "bot", False):
# [LEGACY]             await interaction.response.send_message("❌ Cannot select a bot account as a pilot.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if self.state.get("pilot2_id") == selected.id:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "❌ Cannot select the same pilot for both Pilot 1 and Pilot 2.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         self.state["pilot1_id"] = selected.id
# [LEGACY]         self.state["pilot1_name"] = selected.display_name
# [LEGACY]         self._sync_button_states()
# [LEGACY]         await interaction.response.edit_message(content=f"<@{self.original_user_id}>", embed=self.build_embed(), view=self)
# [LEGACY] 
# [LEGACY]     @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Select / Change Pilot 2 (Co-Pilot)...", min_values=1, max_values=1, row=1)
# [LEGACY]     async def pilot2_select(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
# [LEGACY]         if interaction.user.id != self.original_user_id:
# [LEGACY]             await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if self._submitted:
# [LEGACY]             await interaction.response.send_message("ℹ️ This PIREP has already been submitted.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         selected = select.values[0]
# [LEGACY]         if getattr(selected, "bot", False):
# [LEGACY]             await interaction.response.send_message("❌ Cannot select a bot account as a pilot.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if self.state.get("pilot1_id") == selected.id:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 "❌ Cannot select the same pilot for both Pilot 1 and Pilot 2.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         self.state["pilot2_id"] = selected.id
# [LEGACY]         self.state["pilot2_name"] = selected.display_name
# [LEGACY]         self._sync_button_states()
# [LEGACY]         await interaction.response.edit_message(content=f"<@{self.original_user_id}>", embed=self.build_embed(), view=self)
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="✅ Submit PIREP", style=discord.ButtonStyle.success, row=2)
# [LEGACY]     async def submit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.original_user_id:
# [LEGACY]             await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if self._submitted or self._submit_lock.locked():
# [LEGACY]             await interaction.response.send_message("⏳ Submission is already in progress or completed.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         async with self._submit_lock:
# [LEGACY]             if self._submitted:
# [LEGACY]                 await interaction.response.send_message("⏳ Submission is already completed.", ephemeral=True)
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             pilot1_id = self.state.get("pilot1_id")
# [LEGACY]             pilot2_id = self.state.get("pilot2_id")
# [LEGACY]             dep_icao = str(self.state.get("dep_icao") or "").strip().upper()
# [LEGACY]             arr_icao = str(self.state.get("arr_icao") or "").strip().upper()
# [LEGACY]             total_minutes = self._effective_total_minutes()
# [LEGACY]             hours, minutes = divmod(total_minutes, 60)
# [LEGACY]             flight_date = str(self.state.get("flight_date") or "").strip()
# [LEGACY] 
# [LEGACY]             if not pilot1_id:
# [LEGACY]                 await interaction.response.send_message("❌ Please select **Pilot 1** first.", ephemeral=True)
# [LEGACY]                 return
# [LEGACY]             if pilot2_id and pilot1_id == pilot2_id:
# [LEGACY]                 await interaction.response.send_message("❌ Cannot select the same pilot for both positions.", ephemeral=True)
# [LEGACY]                 return
# [LEGACY]             if len(dep_icao) != 4 or len(arr_icao) != 4:
# [LEGACY]                 await interaction.response.send_message(
# [LEGACY]                     "❌ Departure and Arrival ICAOs must be 4 characters. Click **✏️ Edit Flight Info**.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY]             if total_minutes <= 0:
# [LEGACY]                 await interaction.response.send_message(
# [LEGACY]                     "❌ Duration must be greater than `00:00`. Click **✏️ Edit Flight Info**.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             self._submitted = True
# [LEGACY]             await interaction.response.defer()
# [LEGACY]             for child in self.children:
# [LEGACY]                 child.disabled = True
# [LEGACY]             await interaction.edit_original_response(content=f"<@{self.original_user_id}>", view=self)
# [LEGACY] 
# [LEGACY]             try:
# [LEGACY]                 pirep_service = self.cog._get_pirep_service()
# [LEGACY]                 result = await pirep_service.submit_fleet_pirep(
# [LEGACY]                     pilot1_discord_id=pilot1_id,
# [LEGACY]                     pilot2_discord_id=pilot2_id,
# [LEGACY]                     frame_data=dict(self.state["frame_data"]),
# [LEGACY]                     dep_icao=dep_icao,
# [LEGACY]                     arr_icao=arr_icao,
# [LEGACY]                     total_duration_hours=hours,
# [LEGACY]                     total_duration_minutes=minutes,
# [LEGACY]                     pilot1_name=self.state.get("pilot1_name"),
# [LEGACY]                     pilot2_name=self.state.get("pilot2_name"),
# [LEGACY]                     multiplier=self.state.get("multiplier"),
# [LEGACY]                     flight_date=flight_date,
# [LEGACY]                     total_seconds=self.state.get("total_seconds"),
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 if result.get("error"):
# [LEGACY]                     await interaction.followup.send(
# [LEGACY]                         content=f"<@{self.original_user_id}> ❌ Error: {result['error']}",
# [LEGACY]                         ephemeral=False,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 result_embed = _build_pirep_result_embed(
# [LEGACY]                     self.state["frame_name"],
# [LEGACY]                     dep_icao,
# [LEGACY]                     arr_icao,
# [LEGACY]                     hours,
# [LEGACY]                     minutes,
# [LEGACY]                     result,
# [LEGACY]                     pilot2_id=pilot2_id,
# [LEGACY]                     flight_date=flight_date,
# [LEGACY]                 )
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     content=f"<@{self.original_user_id}>",
# [LEGACY]                     embed=result_embed,
# [LEGACY]                     ephemeral=False,
# [LEGACY]                 )
# [LEGACY]             except Exception as e:
# [LEGACY]                 logger.error(f"Error submitting fleet PIREP: {e}")
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     content=f"<@{self.original_user_id}> ❌ Error submitting PIREP: {str(e)}",
# [LEGACY]                     ephemeral=False,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="🧹 Clear Pilot 2", style=discord.ButtonStyle.secondary, row=2)
# [LEGACY]     async def clear_p2_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.original_user_id:
# [LEGACY]             await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if self._submitted:
# [LEGACY]             await interaction.response.send_message("ℹ️ This PIREP has already been submitted.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         self.state["pilot2_id"] = None
# [LEGACY]         self.state["pilot2_name"] = None
# [LEGACY]         self._sync_button_states()
# [LEGACY]         await interaction.response.edit_message(content=f"<@{self.original_user_id}>", embed=self.build_embed(), view=self)
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="✏️ Edit Flight Info", style=discord.ButtonStyle.secondary, row=2)
# [LEGACY]     async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.original_user_id:
# [LEGACY]             await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if self._submitted:
# [LEGACY]             await interaction.response.send_message("ℹ️ This PIREP has already been submitted.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         total_minutes = self._effective_total_minutes()
# [LEGACY]         hours, minutes = divmod(total_minutes, 60)
# [LEGACY] 
# [LEGACY]         async def _apply_edits(modal_interaction: discord.Interaction, updated: Dict[str, Any]):
# [LEGACY]             self.state["dep_icao"] = updated["dep_icao"]
# [LEGACY]             self.state["arr_icao"] = updated["arr_icao"]
# [LEGACY]             self.state["hours"] = updated["hours"]
# [LEGACY]             self.state["minutes"] = updated["minutes"]
# [LEGACY]             self.state["total_seconds"] = None
# [LEGACY]             self.state["flight_date"] = updated["flight_date"]
# [LEGACY]             self._sync_button_states()
# [LEGACY]             await modal_interaction.response.edit_message(
# [LEGACY]                 content=f"<@{self.original_user_id}>",
# [LEGACY]                 embed=self.build_embed(),
# [LEGACY]                 view=self,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         modal = FleetPirepModal(
# [LEGACY]             self.cog,
# [LEGACY]             self.state["frame_name"],
# [LEGACY]             self.state["frame_data"],
# [LEGACY]             pilot1_id=self.state.get("pilot1_id"),
# [LEGACY]             pilot2_id=self.state.get("pilot2_id"),
# [LEGACY]             pilot1_name=self.state.get("pilot1_name"),
# [LEGACY]             pilot2_name=self.state.get("pilot2_name"),
# [LEGACY]             multiplier=self.state.get("multiplier"),
# [LEGACY]             original_user_id=self.original_user_id,
# [LEGACY]             default_dep=self.state.get("dep_icao") or "",
# [LEGACY]             default_arr=self.state.get("arr_icao") or "",
# [LEGACY]             default_hours=f"{hours:02d}" if total_minutes > 0 else "",
# [LEGACY]             default_minutes=f"{minutes:02d}" if total_minutes > 0 else "",
# [LEGACY]             default_date=self.state.get("flight_date"),
# [LEGACY]             on_state_updated=_apply_edits,
# [LEGACY]         )
# [LEGACY]         await interaction.response.send_modal(modal)
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="⬅️ Back", style=discord.ButtonStyle.secondary, row=2)
# [LEGACY]     async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.original_user_id:
# [LEGACY]             await interaction.response.send_message("❌ This interaction was not initiated by you.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if self._submitted:
# [LEGACY]             await interaction.response.send_message("ℹ️ This PIREP has already been submitted.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         sel_view = FleetFlightSelectionView(
# [LEGACY]             self.cog,
# [LEGACY]             self.state["frame_name"],
# [LEGACY]             self.state["frame_data"],
# [LEGACY]             self.state.get("flights") or [],
# [LEGACY]             self.original_user_id,
# [LEGACY]             preset_pilot1=self.preset_pilot1,
# [LEGACY]             preset_pilot2=self.preset_pilot2,
# [LEGACY]         )
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             content=f"<@{self.original_user_id}>, please select a flight:",
# [LEGACY]             embed=sel_view.build_embed(),
# [LEGACY]             view=sel_view,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class FleetPirepCog(commands.Cog):
# [LEGACY]     """Cog for handling fleet PIREP filing commands."""
# [LEGACY] 
# [LEGACY]     def __init__(self, bot):
# [LEGACY]         self.bot = bot
# [LEGACY]         self.fleet_frames: Dict[str, dict] = load_fleet_frames()
# [LEGACY]         self._fleet_at = 0.0
# [LEGACY]         self._fleet_lock = asyncio.Lock()
# [LEGACY]         self._pirep_service = None
# [LEGACY] 
# [LEGACY]     def _get_pirep_service(self):
# [LEGACY]         """Get or create PirepFilingService instance."""
# [LEGACY]         if self._pirep_service is None:
# [LEGACY]             from services.pirep_filing_service import PirepFilingService
# [LEGACY]             self._pirep_service = PirepFilingService(self.bot)
# [LEGACY]         return self._pirep_service
# [LEGACY] 
# [LEGACY]     async def _get_live_fleet_frames(self) -> Dict[str, dict]:
# [LEGACY]         """Fetch active fleet registrations from IF Live and enrich with DB aircraft/livery data."""
# [LEGACY]         now = time.monotonic()
# [LEGACY]         if self.fleet_frames and (now - self._fleet_at < FLEET_CACHE_SECONDS):
# [LEGACY]             return self.fleet_frames
# [LEGACY] 
# [LEGACY]         async with self._fleet_lock:
# [LEGACY]             now = time.monotonic()
# [LEGACY]             if self.fleet_frames and (now - self._fleet_at < FLEET_CACHE_SECONDS):
# [LEGACY]                 return self.fleet_frames
# [LEGACY] 
# [LEGACY]             org_id = os.getenv("IF_ORGANIZATION_ID", "").strip() or ORG_ID
# [LEGACY]             manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]             if not org_id or manager is None:
# [LEGACY]                 return self.fleet_frames or load_fleet_frames()
# [LEGACY] 
# [LEGACY]             try:
# [LEGACY]                 cached_fleet_service = getattr(manager, "fleet_service", None)
# [LEGACY]                 cached_list = getattr(cached_fleet_service, "_fleet_list", None) if cached_fleet_service else None
# [LEGACY]                 cached_at = getattr(cached_fleet_service, "_fleet_list_fetched_at", 0.0) if cached_fleet_service else 0.0
# [LEGACY]                 if isinstance(cached_list, list) and cached_list and (time.monotonic() - cached_at < FLEET_CACHE_SECONDS):
# [LEGACY]                     fleet = cached_list
# [LEGACY]                 else:
# [LEGACY]                     async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]                         fleet = await client.list_organization_aircraft(org_id)
# [LEGACY] 
# [LEGACY]                 fleet_service = getattr(self.bot, "fleet_service", None)
# [LEGACY]                 fleet_db_map = (
# [LEGACY]                     await fleet_service.get_fleet_db_map(fleet)
# [LEGACY]                     if fleet_service
# [LEGACY]                     else {}
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 live_frames: Dict[str, dict] = {}
# [LEGACY]                 for ac in sorted(
# [LEGACY]                     list(fleet or []),
# [LEGACY]                     key=lambda item: str(_get(item, "registration", "")).upper(),
# [LEGACY]                 ):
# [LEGACY]                     reg = str(_get(ac, "registration", "") or "").strip()
# [LEGACY]                     if not reg:
# [LEGACY]                         continue
# [LEGACY]                     if_id = str(_get(ac, "content_aircraft_id", "") or _get(ac, "aircraft_id", "") or "").strip()
# [LEGACY]                     db_row = fleet_db_map.get(if_id) or {}
# [LEGACY] 
# [LEGACY]                     icao = (
# [LEGACY]                         db_row.get("icao")
# [LEGACY]                         or db_row.get("name")
# [LEGACY]                         or "Unknown"
# [LEGACY]                     )
# [LEGACY]                     livery = (
# [LEGACY]                         db_row.get("liveryname")
# [LEGACY]                         or db_row.get("livery")
# [LEGACY]                         or "VA Fleet"
# [LEGACY]                     )
# [LEGACY]                     live_frames[reg] = {
# [LEGACY]                         "icao": str(icao).strip(),
# [LEGACY]                         "livery": str(livery).strip(),
# [LEGACY]                         "aircraft_id": db_row.get("id"),
# [LEGACY]                         "if_org_aircraft_id": str(_get(ac, "id", "") or "").strip(),
# [LEGACY]                     }
# [LEGACY] 
# [LEGACY]                 if live_frames:
# [LEGACY]                     self.fleet_frames = live_frames
# [LEGACY]                     self._fleet_at = time.monotonic()
# [LEGACY]             except Exception as e:
# [LEGACY]                 logger.error(f"Error fetching live fleet frames from IF Live: {e}")
# [LEGACY]                 if not self.fleet_frames:
# [LEGACY]                     self.fleet_frames = load_fleet_frames()
# [LEGACY] 
# [LEGACY]             return self.fleet_frames
# [LEGACY] 
# [LEGACY]     async def _get_live_fleet_frames_fast(self, timeout_seconds: float = 1.5) -> Dict[str, dict]:
# [LEGACY]         """Return fresh fleet frames without exceeding Discord's 3-second interaction deadline."""
# [LEGACY]         if self.fleet_frames and (time.monotonic() - self._fleet_at < FLEET_CACHE_SECONDS):
# [LEGACY]             return self.fleet_frames
# [LEGACY]         try:
# [LEGACY]             return await asyncio.wait_for(self._get_live_fleet_frames(), timeout=timeout_seconds)
# [LEGACY]         except Exception as exc:
# [LEGACY]             logger.warning("Timed out or failed refreshing fleet frames within %.1fs; using cached/fallback list: %s", timeout_seconds, exc)
# [LEGACY]             if not self.fleet_frames:
# [LEGACY]                 self.fleet_frames = load_fleet_frames()
# [LEGACY]             return self.fleet_frames
# [LEGACY] 
# [LEGACY]     async def _resolve_org_aircraft_id(self, frame_key: str, frame_data: dict) -> Optional[str]:
# [LEGACY]         """Resolve the persistent IF organization aircraft UUID from cached fleet state."""
# [LEGACY]         existing = str(frame_data.get("if_org_aircraft_id") or "").strip()
# [LEGACY]         if existing:
# [LEGACY]             return existing
# [LEGACY] 
# [LEGACY]         norm_reg = frame_key.strip().upper()
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         fleet_svc = getattr(manager, "fleet_service", None) if manager else None
# [LEGACY]         cached_list = getattr(fleet_svc, "_fleet_list", None) if fleet_svc else None
# [LEGACY]         if isinstance(cached_list, list):
# [LEGACY]             for ac in cached_list:
# [LEGACY]                 if str(_get(ac, "registration", "") or "").strip().upper() == norm_reg:
# [LEGACY]                     uid = str(_get(ac, "id", "") or "").strip()
# [LEGACY]                     if uid:
# [LEGACY]                         frame_data["if_org_aircraft_id"] = uid
# [LEGACY]                         return uid
# [LEGACY] 
# [LEGACY]         org_id = os.getenv("IF_ORGANIZATION_ID", "").strip() or ORG_ID
# [LEGACY]         if manager is not None and org_id:
# [LEGACY]             refreshed = await self._get_live_fleet_frames()
# [LEGACY]             matched = next(
# [LEGACY]                 (v for k, v in refreshed.items() if k.strip().upper() == norm_reg),
# [LEGACY]                 None,
# [LEGACY]             )
# [LEGACY]             uid = str((matched or {}).get("if_org_aircraft_id") or "").strip()
# [LEGACY]             if uid:
# [LEGACY]                 frame_data["if_org_aircraft_id"] = uid
# [LEGACY]                 return uid
# [LEGACY] 
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     async def frame_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
# [LEGACY]         """Autocomplete for fleet frames with full data from IF Live + DB."""
# [LEGACY]         frames_map = await self._get_live_fleet_frames_fast(timeout_seconds=2.0)
# [LEGACY]         frames = list(frames_map.keys())
# [LEGACY] 
# [LEGACY]         # Filter by frame name, ICAO, or livery
# [LEGACY]         if current:
# [LEGACY]             query = current.upper()
# [LEGACY]             frames = [
# [LEGACY]                 f for f in frames
# [LEGACY]                 if query in f.upper()
# [LEGACY]                 or query in frames_map[f].get('icao', '').upper()
# [LEGACY]                 or query in frames_map[f].get('livery', '').upper()
# [LEGACY]             ]
# [LEGACY] 
# [LEGACY]         # Build choices with full data: "FRAME (ICAO - Livery)"
# [LEGACY]         choices = []
# [LEGACY]         for frame in frames[:25]:
# [LEGACY]             frame_data = frames_map[frame]
# [LEGACY]             icao = frame_data.get('icao', 'N/A')
# [LEGACY]             livery = frame_data.get('livery', 'N/A')
# [LEGACY]             display_name = f"{frame} ({icao} - {livery})"
# [LEGACY]             choices.append(app_commands.Choice(name=display_name[:100], value=frame))
# [LEGACY] 
# [LEGACY]         return choices
# [LEGACY] 
# [LEGACY]     @app_commands.command(name="live_fleet_pirep", description="File a fleet PIREP from recent IF Live flights or manual entry")
# [LEGACY]     @app_commands.checks.has_any_role(*ALLOWED_ROLE_IDS)
# [LEGACY]     @app_commands.autocomplete(frame=frame_autocomplete)
# [LEGACY]     @app_commands.describe(
# [LEGACY]         frame="Select the aircraft registration",
# [LEGACY]         pilot_1="Primary pilot (optional — auto-detected or selectable in UI)",
# [LEGACY]         pilot_2="Second pilot (optional, splits flight time 50/50)",
# [LEGACY]     )
# [LEGACY]     async def live_fleet_pirep(
# [LEGACY]         self,
# [LEGACY]         interaction: discord.Interaction,
# [LEGACY]         frame: str,
# [LEGACY]         pilot_1: Optional[discord.Member] = None,
# [LEGACY]         pilot_2: Optional[discord.Member] = None,
# [LEGACY]     ):
# [LEGACY]         """File a fleet PIREP from the frame's latest 4 completed IF flights or manual entry."""
# [LEGACY]         if pilot_1 and pilot_2 and pilot_1.id == pilot_2.id:
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 f"{interaction.user.mention} ❌ Cannot select the same pilot for both positions.",
# [LEGACY]                 ephemeral=False,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await interaction.response.send_message(
# [LEGACY]             f"{interaction.user.mention} 🔄 Fetching recent flights for `{frame}` from Infinite Flight...",
# [LEGACY]             ephemeral=False,
# [LEGACY]         )
# [LEGACY]         frames_map = await self._get_live_fleet_frames_fast(timeout_seconds=8.0)
# [LEGACY] 
# [LEGACY]         # Match frame case-insensitively
# [LEGACY]         matched_key = next(
# [LEGACY]             (k for k in frames_map if k.upper() == frame.strip().upper()),
# [LEGACY]             None,
# [LEGACY]         )
# [LEGACY]         if not matched_key:
# [LEGACY]             await interaction.edit_original_response(
# [LEGACY]                 content=f"{interaction.user.mention} ❌ Invalid frame selected.",
# [LEGACY]                 embed=None,
# [LEGACY]                 view=None,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         # Copy so UI mutations don't alter cache
# [LEGACY]         frame_data = dict(frames_map[matched_key])
# [LEGACY]         org_ac_id = await self._resolve_org_aircraft_id(matched_key, frame_data)
# [LEGACY] 
# [LEGACY]         fallback_reason = "IF Live aircraft UUID is currently unavailable for this frame."
# [LEGACY]         if org_ac_id:
# [LEGACY]             pirep_service = self._get_pirep_service()
# [LEGACY]             flight_res = await pirep_service.fetch_aircraft_completed_flights(
# [LEGACY]                 org_ac_id,
# [LEGACY]                 limit=4,
# [LEGACY]                 page_size=10,
# [LEGACY]             )
# [LEGACY]             if flight_res.get("success") and flight_res.get("flights"):
# [LEGACY]                 sel_view = FleetFlightSelectionView(
# [LEGACY]                     self,
# [LEGACY]                     matched_key,
# [LEGACY]                     frame_data,
# [LEGACY]                     flight_res["flights"],
# [LEGACY]                     interaction.user.id,
# [LEGACY]                     preset_pilot1=pilot_1,
# [LEGACY]                     preset_pilot2=pilot_2,
# [LEGACY]                 )
# [LEGACY]                 await interaction.edit_original_response(
# [LEGACY]                     content=f"{interaction.user.mention}, please select a flight:",
# [LEGACY]                     embed=sel_view.build_embed(),
# [LEGACY]                     view=sel_view,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY]             if flight_res.get("error"):
# [LEGACY]                 fallback_reason = f"Could not load IF Live flight log (`{flight_res['error']}`)."
# [LEGACY]             else:
# [LEGACY]                 fallback_reason = "No completed (`status = 1`) flights were found in recent IF Live history for this frame."
# [LEGACY] 
# [LEGACY]         fallback_embed = discord.Embed(
# [LEGACY]             title=f"📝 Manual Fleet PIREP · {matched_key}",
# [LEGACY]             description=(
# [LEGACY]                 f"{fallback_reason}\n\n"
# [LEGACY]                 "Click **📝 Open Manual Entry** below to enter route, flight time, and date manually."
# [LEGACY]             ),
# [LEGACY]             color=0xFFA500,
# [LEGACY]         )
# [LEGACY]         fallback_view = FleetManualFallbackView(
# [LEGACY]             self,
# [LEGACY]             matched_key,
# [LEGACY]             frame_data,
# [LEGACY]             interaction.user.id,
# [LEGACY]             preset_pilot1=pilot_1,
# [LEGACY]             preset_pilot2=pilot_2,
# [LEGACY]         )
# [LEGACY]         await interaction.edit_original_response(
# [LEGACY]             content=f"{interaction.user.mention}",
# [LEGACY]             embed=fallback_embed,
# [LEGACY]             view=fallback_view,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     @live_fleet_pirep.error
# [LEGACY]     async def live_fleet_pirep_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
# [LEGACY]         if isinstance(error, (app_commands.MissingRole, app_commands.MissingAnyRole)):
# [LEGACY]             await interaction.response.send_message(
# [LEGACY]                 f"{interaction.user.mention} ❌ You do not have the required Fleet or Executive role to use this command.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]         else:
# [LEGACY]             logger.error(f"Error in live_fleet_pirep: {error}")
# [LEGACY]             if not interaction.response.is_done():
# [LEGACY]                 await interaction.response.send_message(
# [LEGACY]                     f"{interaction.user.mention} ❌ Error: {error}",
# [LEGACY]                     ephemeral=False,
# [LEGACY]                 )
# [LEGACY]             else:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     content=f"{interaction.user.mention} ❌ Error: {error}",
# [LEGACY]                     ephemeral=False,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]     # Deactivated temporarily per request (kept commented out for future reference):
# [LEGACY]     # @app_commands.command(name="acars_live", description="Automatically file a fleet PIREP from your latest Infinite Flight flight")
# [LEGACY]     # @app_commands.checks.has_any_role(*ALLOWED_ROLE_IDS)
# [LEGACY]     # @app_commands.autocomplete(frame=frame_autocomplete)
# [LEGACY]     # async def acars_live(
# [LEGACY]     #     self,
# [LEGACY]     #     interaction: discord.Interaction,
# [LEGACY]     #     frame: Optional[str] = None,
# [LEGACY]     #     copilot: Optional[discord.Member] = None,
# [LEGACY]     # ):
# [LEGACY]     #     """Automatically file a fleet PIREP using your latest Infinite Flight logbook flight."""
# [LEGACY]     #     await interaction.response.defer(ephemeral=True)
# [LEGACY]     #
# [LEGACY]     #     if copilot and copilot.id == interaction.user.id:
# [LEGACY]     #         await interaction.followup.send("Cannot select yourself as the co-pilot.", ephemeral=True)
# [LEGACY]     #         return
# [LEGACY]     #
# [LEGACY]     #     pirep_service = self._get_pirep_service()
# [LEGACY]     #     result = await pirep_service.fetch_if_flights(interaction.user.id)
# [LEGACY]     #     if not result or not result.get("success"):
# [LEGACY]     #         err = (result or {}).get("error") or "Could not fetch recent flights from Infinite Flight."
# [LEGACY]     #         await interaction.followup.send(f"Error: {err}", ephemeral=True)
# [LEGACY]     #         return
# [LEGACY]     #
# [LEGACY]     #     flights = result.get("flights") or []
# [LEGACY]     #     if not flights:
# [LEGACY]     #         await interaction.followup.send(
# [LEGACY]     #             "No recent flights found in your Infinite Flight logbook. Please allow 1-2 minutes for Infinite Flight to sync and try again.",
# [LEGACY]     #             ephemeral=True,
# [LEGACY]     #         )
# [LEGACY]     #         return
# [LEGACY]     #
# [LEGACY]     #     latest = flights[0]
# [LEGACY]     #     dep_icao = str(latest.get("departure") or "").upper()
# [LEGACY]     #     arr_icao = str(latest.get("arrival") or "").upper()
# [LEGACY]     #     duration_str = latest.get("duration") or "00:00"
# [LEGACY]     #
# [LEGACY]     #     try:
# [LEGACY]     #         parts = duration_str.split(":")
# [LEGACY]     #         hours = int(parts[0])
# [LEGACY]     #         minutes = int(parts[1])
# [LEGACY]     #     except (ValueError, IndexError):
# [LEGACY]     #         hours = 0
# [LEGACY]     #         minutes = 0
# [LEGACY]     #
# [LEGACY]     #     frames_map = await self._get_live_fleet_frames()
# [LEGACY]     #     matched_key = None
# [LEGACY]     #     if frame:
# [LEGACY]     #         matched_key = next(
# [LEGACY]     #             (k for k in frames_map if k.upper() == frame.strip().upper()),
# [LEGACY]     #             None,
# [LEGACY]     #         )
# [LEGACY]     #         if not matched_key:
# [LEGACY]     #             await interaction.followup.send(f"Invalid frame selected: {frame}", ephemeral=True)
# [LEGACY]     #             return
# [LEGACY]     #     else:
# [LEGACY]     #         monitor = self.bot.get_cog("StoppedFlightMonitor")
# [LEGACY]     #         if monitor and hasattr(monitor, "_live_flight_trackers"):
# [LEGACY]     #             for aid, trk in monitor._live_flight_trackers.items():
# [LEGACY]     #                 if str(trk.get("discord_user_id")) == str(interaction.user.id):
# [LEGACY]     #                     matched_key = trk.get("registration")
# [LEGACY]     #                     break
# [LEGACY]     #
# [LEGACY]     #     if not matched_key:
# [LEGACY]     #         await interaction.followup.send(
# [LEGACY]     #             f"Detected latest flight: **{dep_icao}** -> **{arr_icao}** ({duration_str}).\n"
# [LEGACY]     #             "Please specify which fleet frame you flew using `/acars_live frame:<REG>` (e.g. `frame:A7-BAE`).",
# [LEGACY]     #             ephemeral=True,
# [LEGACY]     #         )
# [LEGACY]     #         return
# [LEGACY]     #
# [LEGACY]     #     frame_data = dict(frames_map.get(matched_key, {"name": matched_key}))
# [LEGACY]     #     frame_data["name"] = matched_key
# [LEGACY]     #
# [LEGACY]     #     pilot2_id = copilot.id if copilot else None
# [LEGACY]     #     pilot2_name = copilot.display_name if copilot else None
# [LEGACY]     #
# [LEGACY]     #     submit_res = await pirep_service.submit_fleet_pirep(
# [LEGACY]     #         pilot1_discord_id=interaction.user.id,
# [LEGACY]     #         pilot2_discord_id=pilot2_id,
# [LEGACY]     #         frame_data=frame_data,
# [LEGACY]     #         dep_icao=dep_icao,
# [LEGACY]     #         arr_icao=arr_icao,
# [LEGACY]     #         total_duration_hours=hours,
# [LEGACY]     #         total_duration_minutes=minutes,
# [LEGACY]     #         pilot1_name=interaction.user.display_name,
# [LEGACY]     #         pilot2_name=pilot2_name,
# [LEGACY]     #     )
# [LEGACY]     #
# [LEGACY]     #     p1_res = (submit_res or {}).get("pilot1_result") or {}
# [LEGACY]     #     if not p1_res.get("success"):
# [LEGACY]     #         err = submit_res.get("error") or p1_res.get("error") or "Failed to submit to CrewCenter."
# [LEGACY]     #         await interaction.followup.send(f"Error submitting PIREP: {err}", ephemeral=True)
# [LEGACY]     #         return
# [LEGACY]     #
# [LEGACY]     #     embed = discord.Embed(
# [LEGACY]     #         title="Fleet PIREP Filed Successfully (ACARS)",
# [LEGACY]     #         color=discord.Color.green(),
# [LEGACY]     #     )
# [LEGACY]     #     embed.add_field(name="Flight", value=f"{matched_key} ({dep_icao} -> {arr_icao})", inline=False)
# [LEGACY]     #     embed.add_field(name="Total Duration", value=duration_str, inline=False)
# [LEGACY]     #     embed.add_field(
# [LEGACY]     #         name="Pilot 1",
# [LEGACY]     #         value=f"{interaction.user.mention} - {p1_res.get('duration', duration_str)} hours",
# [LEGACY]     #         inline=False,
# [LEGACY]     #     )
# [LEGACY]     #     if copilot:
# [LEGACY]     #         p2_res = (submit_res or {}).get("pilot2_result") or {}
# [LEGACY]     #         embed.add_field(
# [LEGACY]     #             name="Pilot 2 (Co-Pilot)",
# [LEGACY]     #             value=f"{copilot.mention} - {p2_res.get('duration', 'N/A')} hours",
# [LEGACY]     #             inline=False,
# [LEGACY]     #         )
# [LEGACY]     #
# [LEGACY]     #     await interaction.followup.send(embed=embed, ephemeral=True)
# [LEGACY]     #
# [LEGACY]     # @acars_live.error
# [LEGACY]     # async def acars_live_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
# [LEGACY]     #     if isinstance(error, (app_commands.MissingRole, app_commands.MissingAnyRole)):
# [LEGACY]     #         await interaction.response.send_message(
# [LEGACY]     #             "You do not have the required Fleet or Executive role to use this command.",
# [LEGACY]     #             ephemeral=True,
# [LEGACY]     #         )
# [LEGACY]     #     else:
# [LEGACY]     #         logger.error(f"Error in acars_live: {error}")
# [LEGACY]     #         if not interaction.response.is_done():
# [LEGACY]     #             await interaction.response.send_message(f"Error: {error}", ephemeral=True)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def setup(bot):
# [LEGACY]     """Setup function for loading the cog."""
# [LEGACY]     await bot.add_cog(FleetPirepCog(bot))
# [LEGACY] 
