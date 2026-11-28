import asyncio
import discord
from discord import app_commands
from discord.ext import commands
import json
import os
import time
import logging
from typing import Dict, List, Optional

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


class FleetPirepModal(discord.ui.Modal, title="Fleet Flight Details"):
    """Modal for entering fleet flight details."""

    departure = discord.ui.TextInput(
        label="Departure ICAO",
        placeholder="e.g., OTHH",
        required=True,
        max_length=4,
        min_length=4
    )

    arrival = discord.ui.TextInput(
        label="Arrival ICAO",
        placeholder="e.g., EGLL",
        required=True,
        max_length=4,
        min_length=4
    )

    hours = discord.ui.TextInput(
        label="Flight Duration Hours (HH)",
        placeholder="e.g., 07",
        required=True,
        max_length=2
    )

    minutes = discord.ui.TextInput(
        label="Flight Duration Minutes (MM)",
        placeholder="e.g., 30",
        required=True,
        max_length=2
    )

    def __init__(self, cog, frame_name: str, frame_data: dict, pilot1_id: int, pilot2_id: Optional[int], pilot1_name: str = None, pilot2_name: str = None, multiplier: Optional[str] = None):
        super().__init__()
        self.cog = cog
        self.frame_name = frame_name
        self.frame_data = frame_data
        self.pilot1_id = pilot1_id
        self.pilot2_id = pilot2_id
        self.pilot1_name = pilot1_name  # Discord member display name
        self.pilot2_name = pilot2_name  # Discord member display name
        self.multiplier = multiplier

        # Add frame name to frame_data for the service
        self.frame_data['name'] = frame_name

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        # Validate ICAOs
        dep_icao = self.departure.value.upper()
        arr_icao = self.arrival.value.upper()

        if len(dep_icao) != 4 or len(arr_icao) != 4:
            await interaction.followup.send("❌ Invalid ICAO code. Must be 4 characters.", ephemeral=True)
            return

        # Validate and parse duration
        try:
            hours = int(self.hours.value)
            minutes = int(self.minutes.value)
            if not (0 <= hours <= 99 and 0 <= minutes <= 59):
                raise ValueError()
        except ValueError:
            await interaction.followup.send("❌ Invalid time format. Hours: 0-99, Minutes: 0-59", ephemeral=True)
            return

        logger.info(
            "[FLEET-PIREP] Modal submitted by %s (%s): frame=%s, route=%s->%s, duration=%02d:%02d, pilot_1=%s (%s), pilot_2=%s (%s)",
            interaction.user.display_name,
            interaction.user.id,
            self.frame_name,
            dep_icao,
            arr_icao,
            hours,
            minutes,
            self.pilot1_name,
            self.pilot1_id,
            self.pilot2_name,
            self.pilot2_id,
        )

        # Submit fleet PIREP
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
            )

            if result.get('error'):
                await interaction.followup.send(f"❌ Error: {result['error']}", ephemeral=True)
                return

            # Build result embed
            overall_success = bool(result.get('success'))
            embed = discord.Embed(
                title="✅ Fleet PIREP Filed Successfully!" if overall_success else "⚠️ Fleet PIREP Submission Had Errors",
                color=0x00FF00 if overall_success else 0xFFA500
            )

            total_duration = f"{hours:02d}:{minutes:02d}"
            multiplier_label = _format_fleet_multiplier_summary(result)
            embed.add_field(name="✈️ Flight", value=f"{self.frame_name} ({dep_icao} → {arr_icao})", inline=False)
            embed.add_field(name="⏱️ Total Duration", value=total_duration, inline=True)
            embed.add_field(name="✨ Multiplier", value=multiplier_label, inline=True)

            # Pilot 1 result
            p1_result = result.get('pilot1_result')
            if p1_result:
                embed.add_field(
                    name="👤 Pilot 1",
                    value=_format_pilot_pirep_value(p1_result),
                    inline=False
                )

            # Pilot 2 result (if exists)
            if self.pilot2_id:
                p2_result = result.get('pilot2_result')
                if p2_result:
                    embed.add_field(
                        name="👤 Pilot 2",
                        value=_format_pilot_pirep_value(p2_result),
                        inline=False
                    )

            if result.get('lift_lookup_warning'):
                warning_val = f"Could not verify org lifts (`{result['lift_lookup_warning']}`); defaulted to 1.5x."
                if "live:members.read" in str(result['lift_lookup_warning']) or "403" in str(result['lift_lookup_warning']):
                    warning_val += "\nRe-authorize the bot's IF Live OAuth token (`pilot_id = 1`) with `live:members.read`."
                embed.add_field(
                    name="⚠️ Lift Lookup Notice",
                    value=warning_val,
                    inline=False
                )

            await interaction.followup.send(embed=embed, ephemeral=True)

        except Exception as e:
            logger.error(f"Error submitting fleet PIREP: {e}")
            await interaction.followup.send(f"❌ Error submitting PIREP: {str(e)}", ephemeral=True)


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

    async def _get_live_fleet_frames(self) -> Dict[str, dict]:
        """Fetch active fleet registrations from IF Live and enrich with DB aircraft/livery data."""
        now = time.monotonic()
        if self.fleet_frames and (now - self._fleet_at < FLEET_CACHE_SECONDS):
            return self.fleet_frames

        async with self._fleet_lock:
            now = time.monotonic()
            if self.fleet_frames and (now - self._fleet_at < FLEET_CACHE_SECONDS):
                return self.fleet_frames

            manager = getattr(self.bot, "if_live_manager", None)
            if not ORG_ID or manager is None:
                return self.fleet_frames or load_fleet_frames()

            try:
                cached_fleet_service = getattr(manager, "fleet_service", None)
                cached_list = getattr(cached_fleet_service, "_fleet_list", None) if cached_fleet_service else None
                cached_at = getattr(cached_fleet_service, "_fleet_list_fetched_at", 0.0) if cached_fleet_service else 0.0
                if isinstance(cached_list, list) and cached_list and (time.monotonic() - cached_at < FLEET_CACHE_SECONDS):
                    fleet = cached_list
                else:
                    async with await manager.get_client(TOKEN_OWNER_ID) as client:
                        fleet = await client.list_organization_aircraft(ORG_ID)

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
                    }

                if live_frames:
                    self.fleet_frames = live_frames
                    self._fleet_at = time.monotonic()
            except Exception as e:
                logger.error(f"Error fetching live fleet frames from IF Live: {e}")
                if not self.fleet_frames:
                    self.fleet_frames = load_fleet_frames()

            return self.fleet_frames

    async def _get_live_fleet_frames_fast(self, timeout_seconds: float = 1.5) -> Dict[str, dict]:
        """Return fresh fleet frames without exceeding Discord's 3-second interaction deadline."""
        if self.fleet_frames and (time.monotonic() - self._fleet_at < FLEET_CACHE_SECONDS):
            return self.fleet_frames
        try:
            return await asyncio.wait_for(self._get_live_fleet_frames(), timeout=timeout_seconds)
        except Exception as exc:
            logger.warning("Timed out or failed refreshing fleet frames within %.1fs; using cached/fallback list: %s", timeout_seconds, exc)
            if not self.fleet_frames:
                self.fleet_frames = load_fleet_frames()
            return self.fleet_frames

    async def frame_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        """Autocomplete for fleet frames with full data from IF Live + DB."""
        frames_map = await self._get_live_fleet_frames_fast(timeout_seconds=2.0)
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

    @app_commands.command(name="live_fleet_pirep", description="File a fleet PIREP with automatic org lift multiplier detection")
    @app_commands.checks.has_any_role(*ALLOWED_ROLE_IDS)
    @app_commands.autocomplete(frame=frame_autocomplete)
    @app_commands.describe(
        frame="Select the aircraft registration",
        pilot_1="Primary pilot",
        pilot_2="Second pilot (optional, splits flight time 50/50)",
    )
    async def live_fleet_pirep(
        self,
        interaction: discord.Interaction,
        frame: str,
        pilot_1: discord.Member,
        pilot_2: discord.Member = None
    ):
        """File a fleet PIREP with optional dual pilot split and automatic org lift multipliers."""
        frames_map = await self._get_live_fleet_frames_fast(timeout_seconds=1.5)

        # Match frame case-insensitively
        matched_key = next(
            (k for k in frames_map if k.upper() == frame.strip().upper()),
            None,
        )
        if not matched_key:
            await interaction.response.send_message("❌ Invalid frame selected.", ephemeral=True)
            return

        # Validate pilot 1
        if not pilot_1:
            await interaction.response.send_message("❌ Pilot 1 is required.", ephemeral=True)
            return

        # Validate pilots are different
        if pilot_2 and pilot_1.id == pilot_2.id:
            await interaction.response.send_message("❌ Cannot select the same pilot for both positions.", ephemeral=True)
            return

        # Get frame data (copy so modal mutation doesn't alter cache)
        frame_data = dict(frames_map[matched_key])

        # Get Discord IDs and display names directly from Member objects
        pilot1_id = pilot_1.id
        pilot1_name = pilot_1.display_name
        pilot2_id = pilot_2.id if pilot_2 else None
        pilot2_name = pilot_2.display_name if pilot_2 else None

        # Send modal (lift status and per-pilot multipliers are resolved after modal submit)
        modal = FleetPirepModal(
            self,
            matched_key,
            frame_data,
            pilot1_id,
            pilot2_id,
            pilot1_name,
            pilot2_name,
            multiplier=None,
        )
        await interaction.response.send_modal(modal)

    @live_fleet_pirep.error
    async def live_fleet_pirep_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, (app_commands.MissingRole, app_commands.MissingAnyRole)):
            await interaction.response.send_message(
                "❌ You do not have the required Fleet or Executive role to use this command.",
                ephemeral=True
            )
        else:
            logger.error(f"Error in live_fleet_pirep: {error}")
            if not interaction.response.is_done():
                await interaction.response.send_message(f"❌ Error: {error}", ephemeral=True)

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
