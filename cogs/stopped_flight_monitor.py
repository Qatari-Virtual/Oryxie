"""Manual stopped-flight announcement & crash-safe Claim-on-Click recovery cog.

Replaces the 2-minute background IF Live v3 polling loop with:
  - `/announce-stopped-flight`: staff-triggered, 0 IF Live v3 API calls, posts an
    anonymous system-style alert with a persistent `Claim & Recover` button.
  - Persistent `stopped_claim:<REG>` interaction handler: survives restarts via
    `custom_id`, verifies the aircraft is still stopped in air (Stale /
    Already-Landed Guard), and removes/assigns crew only on claim.
"""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

log = logging.getLogger("oryxie.stopped_flight_monitor")

ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
TOKEN_OWNER_ID = 1
RECOVERY_CHANNEL_ID = int(
    os.getenv("STOPPED_FLIGHT_RECOVERY_CHANNEL_ID")
    or os.getenv("STOPPED_FLIGHT_STAFF_CHANNEL_ID")
    or "0"
)
ROUTE_EXHAUSTION_CHANNEL_ID = int(
    os.getenv("ROUTE_EXHAUSTION_CHANNEL_ID")
    or os.getenv("STOPPED_FLIGHT_DM_LOG_CHANNEL_ID")
    or "0"
)
ROUTE_EXHAUSTION_ROLE_ID = int(os.getenv("ROUTE_EXHAUSTION_ROLE_ID", "0") or 0)
STATUS_LOG_CHANNEL_ID = int(
    os.getenv("AIRCRAFT_STATUS_LOG_CHANNEL_ID")
    or os.getenv("FLIGHT_TRACKER_CHANNEL_ID")
    or "0"
)
IN_FLIGHT_SCHEDULE_STATUS = 6
DEMAND_HISTORY_DAYS = 7
MAX_DEMAND_COUNT_BEFORE_CAPPING = 11
OTHH_LAT = 25.2731
OTHH_LON = 51.6081
OTHH_RADIUS_NM = 10.0


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _norm_reg(reg: str) -> str:
    return str(reg or "").strip().upper()


def _crew_user_id(member: Any) -> str:
    for key in ("userId", "user_id", "ifuserid", "id"):
        val = _get(member, key)
        if val not in (None, ""):
            return str(val).strip()
    return ""


def _demand_level(flight_count: int) -> str:
    if flight_count <= 3:
        return "Low"
    if flight_count <= 5:
        return "Medium"
    if flight_count <= 8:
        return "High"
    return "Very High"


def _parse_utc_dt(raw: Any) -> Optional[datetime]:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class StoppedFlightClaimView(discord.ui.View):
    """Per-message view attached when posting a stopped-flight alert."""

    def __init__(self, registration: str, *, disabled: bool = False, label: str = "✈️ Claim & Recover"):
        super().__init__(timeout=None)
        btn = discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.danger if not disabled else discord.ButtonStyle.secondary,
            custom_id=f"stopped_claim:{_norm_reg(registration)}",
            disabled=disabled,
        )
        self.add_item(btn)


_STATUS_NAME_MAP = {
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
}


def _schedule_status_int(schedule: Any) -> Optional[int]:
    raw = _get(schedule, "status")
    if isinstance(raw, str):
        cleaned = raw.strip().upper().replace(" ", "_")
        if cleaned in _STATUS_NAME_MAP:
            return _STATUS_NAME_MAP[cleaned]
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius_nm = 3440.065
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return 2.0 * radius_nm * math.asin(math.sqrt(max(0.0, min(1.0, a))))


def _is_aircraft_at_othh(ac_info: Any, schedules: list[Any]) -> bool:
    if ac_info is not None:
        for key in ("airport", "current_airport", "airport_icao", "nearest_airport", "icao"):
            val = str(_get(ac_info, key) or "").strip().upper()
            if val == "OTHH":
                return True
        telemetry = _get(ac_info, "telemetry")
        lat = _get(ac_info, "latitude")
        lon = _get(ac_info, "longitude")
        if (lat is None or lon is None) and isinstance(telemetry, dict):
            lat = telemetry.get("latitude")
            lon = telemetry.get("longitude")
        if lat is not None and lon is not None:
            try:
                lat_f, lon_f = float(lat), float(lon)
                if (abs(lat_f) >= 0.001 or abs(lon_f) >= 0.001) and (
                    _haversine_nm(lat_f, lon_f, OTHH_LAT, OTHH_LON) <= OTHH_RADIUS_NM
                ):
                    return True
            except (TypeError, ValueError):
                pass

    arrived = [
        s for s in (schedules or [])
        if _schedule_status_int(s) == 11
    ]
    if arrived:
        def _arr_sort_key(s: Any) -> str:
            return str(
                _get(s, "actual_arrival_utc")
                or _get(s, "actualArrivalUtc")
                or _get(s, "arrival_utc")
                or _get(s, "scheduled_arrival_utc")
                or ""
            )

        latest = max(arrived, key=_arr_sort_key)
        dest = str(
            _get(latest, "destination_icao")
            or _get(latest, "destinationIcao")
            or _get(latest, "arrival")
            or ""
        ).strip().upper()
        if dest == "OTHH":
            return True
    return False


def _derive_fleet_status_text(ac: Any, schedules: list[Any]) -> str:
    """Derive a concise status string for fleet status logging from OryxGate data."""
    state_str = str(_get(ac, "status") or _get(ac, "state") or "").strip().upper()
    active_sched = _get(ac, "active_schedule")
    if not isinstance(active_sched, dict):
        active_sched = next(
            (s for s in schedules if _schedule_status_int(s) not in (9, 11, None)),
            None,
        )

    if state_str == "STOPPED":
        return "STOPPED IN AIR"
    if state_str == "IN_FLIGHT" or bool(_get(ac, "is_actively_flying")):
        return "ENROUTE"

    # Grounded / parked / arrived
    arrived = [s for s in schedules if _schedule_status_int(s) == 11]
    if arrived:
        latest_arr = max(
            arrived,
            key=lambda s: (
                str(_get(s, "actual_arrival_utc") or _get(s, "created_at") or ""),
                int(_get(s, "sequence", 0) or 0) if str(_get(s, "sequence", "")).isdigit() else 0,
            ),
        )
        dest = str(_get(latest_arr, "destination_icao") or "").strip().upper()
        if dest:
            return f"PARKED AT {dest}"

    if isinstance(active_sched, dict):
        orig = str(_get(active_sched, "origin_icao") or "").strip().upper()
        if orig:
            return f"PARKED AT {orig}"

    airport = str(_get(ac, "airport_icao") or _get(ac, "nearest_airport") or "").strip().upper()
    return f"PARKED AT {airport}" if airport else "PARKED"


def _format_fleet_log_line(
    registration: str,
    status_text: str,
    schedule: Any,
    callsign: Optional[str],
) -> str:
    """Format a fleet log line using only the pilot callsign (no Discord mentions)."""
    status_word, _, location = status_text.partition(" ")
    if status_word == "ENROUTE":
        description = "Enroute"
    elif status_word == "PARKED":
        airport = location[3:].strip() if location.upper().startswith("AT ") else location.strip()
        description = f"Parked at {airport}" if airport else "Parked"
    elif status_text.startswith("STOPPED IN AIR"):
        description = "Stopped in air"
    else:
        description = status_text.title()

    origin = str(_get(schedule, "origin_icao") or "").strip().upper() if schedule else ""
    destination = str(_get(schedule, "destination_icao") or "").strip().upper() if schedule else ""
    if origin and destination:
        description += f", Route: {origin} -> {destination}"

    if callsign:
        description += f" by {callsign}"

    return f"**{registration}** — {description}"


class StoppedFlightMonitor(commands.Cog):
    """Manual stopped-flight announcement & crash-safe Claim-on-Click recovery."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._route_table_ensured = False
        self.route_exhaustion_loop.start()

    def cog_unload(self):
        self.route_exhaustion_loop.cancel()

    @tasks.loop(minutes=5)
    async def route_exhaustion_loop(self):
        if not ROUTE_EXHAUSTION_CHANNEL_ID and not STATUS_LOG_CHANNEL_ID:
            return

        oryxgate = getattr(self.bot, "oryxgate_manager", None)
        model = getattr(self.bot, "stopped_flight_model", None)
        if oryxgate is None or not getattr(oryxgate, "is_configured", False) or model is None:
            return

        try:
            if not self._route_table_ensured and hasattr(model, "ensure_tables"):
                await model.ensure_tables()
                self._route_table_ensured = True

            fleet_resp = await oryxgate.get_live_fleet()
            fleet_aircraft = (fleet_resp.get("data") or {}).get("aircraft") or []
            sched_resp = await oryxgate.get_fleet_schedules(include_inactive=True)
            schedules = (sched_resp.get("data") or {}).get("schedules") or []

            fleet_by_id: dict[str, Any] = {}
            aircraft_rows: list[tuple[str, str]] = []
            for ac in fleet_aircraft:
                aid = str(_get(ac, "aircraft_id") or _get(ac, "id") or "").strip()
                reg = _norm_reg(_get(ac, "registration") or "")
                if not aid or not reg:
                    continue
                fleet_by_id[aid] = ac
                aircraft_rows.append((aid, reg))

            if not aircraft_rows:
                return

            active_aircraft_ids: set[str] = set()
            schedules_by_aircraft: dict[str, list[Any]] = {}
            for s in schedules:
                aid = str(_get(s, "aircraft_id") or _get(s, "aircraftId") or "").strip()
                if not aid:
                    continue
                schedules_by_aircraft.setdefault(aid, []).append(s)
                status_int = _schedule_status_int(s)
                if status_int not in (9, 11):
                    active_aircraft_ids.add(aid)

            if STATUS_LOG_CHANNEL_ID:
                await self._sync_fleet_status_logs(model, fleet_by_id, schedules_by_aircraft)

            if not ROUTE_EXHAUSTION_CHANNEL_ID:
                return

            await model.sync_aircraft_route_availability(aircraft_rows, active_aircraft_ids)
            pending = await model.list_pending_route_exhaustion_alerts()
            if not pending:
                return

            channel = self.bot.get_channel(ROUTE_EXHAUSTION_CHANNEL_ID)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(ROUTE_EXHAUSTION_CHANNEL_ID)
                except Exception:
                    log.warning("Could not resolve ROUTE_EXHAUSTION_CHANNEL_ID %s", ROUTE_EXHAUSTION_CHANNEL_ID)
                    return

            cutoff = datetime.now(timezone.utc) - timedelta(days=DEMAND_HISTORY_DAYS)
            role_prefix = f"<@&{ROUTE_EXHAUSTION_ROLE_ID}> " if ROUTE_EXHAUSTION_ROLE_ID else ""

            for aircraft in pending:
                aid = str(aircraft["aircraft_id"])
                reg = _norm_reg(aircraft["registration"])
                ac_schedules = schedules_by_aircraft.get(aid, [])
                recent_count = 0
                has_timestamps = False
                for s in ac_schedules:
                    if _schedule_status_int(s) != 11:
                        continue
                    dt = _parse_utc_dt(
                        _get(s, "actual_arrival_utc")
                        or _get(s, "actualArrivalUtc")
                        or _get(s, "arrival_utc")
                        or _get(s, "scheduled_arrival_utc")
                    )
                    if dt is not None:
                        has_timestamps = True
                        if dt >= cutoff:
                            recent_count += 1

                if not has_timestamps:
                    demand_label = "Demand unknown"
                else:
                    demand_level = _demand_level(recent_count)
                    flight_word = "flight" if recent_count == 1 else "flights"
                    count_label = (
                        f"{MAX_DEMAND_COUNT_BEFORE_CAPPING}+"
                        if recent_count >= MAX_DEMAND_COUNT_BEFORE_CAPPING
                        else str(recent_count)
                    )
                    demand_label = f"{demand_level} Demand · {count_label} {flight_word} in {DEMAND_HISTORY_DAYS} days"

                msg = (
                    f"{role_prefix}**Scheduled routes finished "
                    f"for {reg} · ({demand_label}).** "
                    "Please add more routes."
                )
                if _is_aircraft_at_othh(fleet_by_id.get(aid), ac_schedules):
                    msg += (
                        " Please let it stay unscheduled and prepare it for "
                        "Xmas Dispatch as it is in OTHH! Merry Christmas 🎄"
                    )

                try:
                    await channel.send(
                        msg,
                        allowed_mentions=discord.AllowedMentions(
                            roles=bool(ROUTE_EXHAUSTION_ROLE_ID)
                        ),
                    )
                    await model.mark_route_exhaustion_alert_sent(aid)
                except (discord.Forbidden, discord.HTTPException):
                    log.exception("Could not post route exhaustion alert for aircraft %s", aid)
        except Exception:
            log.exception("Route exhaustion check failed.")

    async def _sync_fleet_status_logs(
        self,
        model: Any,
        fleet_by_id: dict[str, Any],
        schedules_by_aircraft: dict[str, list[Any]],
    ) -> None:
        """Post changed fleet aircraft statuses to STATUS_LOG_CHANNEL_ID (callsign only, no mentions)."""
        if not await model.has_aircraft_status_table():
            return

        channel = self.bot.get_channel(STATUS_LOG_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(STATUS_LOG_CHANNEL_ID)
            except (discord.Forbidden, discord.HTTPException):
                log.warning("Could not access fleet status log channel %s", STATUS_LOG_CHANNEL_ID)
                return

        prev_by_id = await model.get_aircraft_statuses()
        prev_by_reg = await model.get_aircraft_statuses_by_reg()
        pilots_model = getattr(self.bot, "pilots_model", None)
        pilot_cache: dict[str, Optional[str]] = {}
        changed_lines: list[str] = []

        for aid, ac in fleet_by_id.items():
            reg = _norm_reg(_get(ac, "registration") or "")
            if not reg:
                continue
            ac_scheds = schedules_by_aircraft.get(aid, [])
            status_text = _derive_fleet_status_text(ac, ac_scheds)
            norm_key = reg.replace("-", "")
            old_status = prev_by_id.get(aid) or prev_by_reg.get(norm_key)

            if old_status == status_text:
                continue

            await model.set_aircraft_status(aid, reg, status_text)
            if old_status is None:
                # Seed initial baseline without spamming the channel on first run
                continue

            active_sched = _get(ac, "active_schedule")
            if not isinstance(active_sched, dict):
                active_sched = next(
                    (s for s in ac_scheds if _schedule_status_int(s) not in (9, 11, None)),
                    None,
                )

            callsign: Optional[str] = None
            crew = (_get(active_sched, "crew") or []) if active_sched else []
            if crew and pilots_model is not None:
                uid = _crew_user_id(crew[0])
                if uid:
                    if uid not in pilot_cache:
                        try:
                            pilot_row = await pilots_model.get_pilot_by_ifuserid(uid)
                            pilot_cache[uid] = (
                                str(pilot_row.get("callsign") or "").strip()
                                if pilot_row
                                else None
                            )
                        except Exception:
                            pilot_cache[uid] = None
                    callsign = pilot_cache.get(uid)

            changed_lines.append(_format_fleet_log_line(reg, status_text, active_sched, callsign))

        if not changed_lines:
            return

        chunk = ""
        for line in changed_lines:
            candidate = f"{chunk}\n{line}" if chunk else line
            if len(candidate) > 1900:
                await channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
                chunk = line
            else:
                chunk = candidate
        if chunk:
            await channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())

    @route_exhaustion_loop.before_loop
    async def before_route_exhaustion_loop(self):
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="announce-stopped-flight",
        description="Post an anonymous system-style stopped-flight recovery alert (0 API calls).",
    )
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.describe(
        registration="Aircraft registration (e.g. A7-BAE)",
        callsign="Optional flight callsign (e.g. QRV102)",
        origin="Optional departure ICAO (e.g. OTHH)",
        destination="Optional arrival ICAO (e.g. EGLL)",
        notes="Optional notes for the recovering pilot",
        channel="Target channel (defaults to configured recovery channel or current channel)",
    )
    async def announce_stopped_flight(
        self,
        interaction: discord.Interaction,
        registration: str,
        callsign: Optional[str] = None,
        origin: Optional[str] = None,
        destination: Optional[str] = None,
        notes: Optional[str] = None,
        channel: Optional[discord.TextChannel] = None,
    ):
        await interaction.response.defer(ephemeral=True)

        reg = _norm_reg(registration)
        if not reg:
            await interaction.followup.send("❌ Please provide a valid aircraft registration.", ephemeral=True)
            return

        target_channel = channel
        if target_channel is None and RECOVERY_CHANNEL_ID:
            target_channel = self.bot.get_channel(RECOVERY_CHANNEL_ID)
            if target_channel is None:
                try:
                    target_channel = await self.bot.fetch_channel(RECOVERY_CHANNEL_ID)
                except Exception:
                    target_channel = None
        if target_channel is None:
            target_channel = interaction.channel

        if target_channel is None:
            await interaction.followup.send("❌ Could not resolve a target channel.", ephemeral=True)
            return

        route_str = (
            f"`{origin.strip().upper()} → {destination.strip().upper()}`"
            if origin and destination
            else "See active IF Live schedule"
        )
        embed = discord.Embed(
            title=f"🛑 Stopped Flight Recovery · {reg}",
            description=(
                "An aircraft has been detected **stopped in air** and is available for recovery.\n"
                "Click **✈️ Claim & Recover** below to take over the flight."
            ),
            color=discord.Color.red(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Aircraft", value=f"**{reg}**", inline=True)
        embed.add_field(name="Callsign", value=f"`{callsign.strip().upper()}`" if callsign else "Active leg", inline=True)
        embed.add_field(name="Route", value=route_str, inline=True)
        if notes:
            embed.add_field(name="Notes", value=notes[:500], inline=False)
        embed.set_footer(text="Qatari Virtual · Flight Operations")

        view = StoppedFlightClaimView(reg)
        await target_channel.send(embed=embed, view=view)

        await interaction.followup.send(
            f"✅ Posted stopped-flight alert for **{reg}** in {target_channel.mention}.",
            ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data or {}
        custom_id = str(data.get("custom_id") or "")
        if not custom_id.startswith("stopped_claim:"):
            return

        reg = _norm_reg(custom_id.split(":", 1)[1])
        await interaction.response.defer(ephemeral=True, thinking=True)

        pilots_model = getattr(self.bot, "pilots_model", None)
        manager = getattr(self.bot, "if_live_manager", None)
        if pilots_model is None or manager is None or not ORG_ID:
            await interaction.followup.send(
                "❌ Live API or pilot database is unavailable right now.",
                ephemeral=True,
            )
            return

        pilot = await pilots_model.get_pilot_by_discord_id(str(interaction.user.id))
        pilot_if_id = str((pilot or {}).get("ifuserid") or "").strip()
        if not pilot or not pilot_if_id:
            await interaction.followup.send(
                "❌ Your Discord account is not linked to an active Infinite Flight pilot ID.",
                ephemeral=True,
            )
            return

        try:
            async with await manager.get_client(TOKEN_OWNER_ID) as client:
                fleet = await client.list_organization_aircraft(ORG_ID)
                aircraft = next(
                    (ac for ac in (fleet or []) if _norm_reg(_get(ac, "registration", "")) == reg),
                    None,
                )
                if aircraft is None:
                    await interaction.followup.send(
                        f"❌ Aircraft **{reg}** was not found in the organization fleet.",
                        ephemeral=True,
                    )
                    return

                aircraft_id = str(_get(aircraft, "id") or "")
                position = await client.get_aircraft_position(aircraft_id)
                schedules = await client.list_aircraft_schedules(aircraft_id)

                pos_state = int(_get(position, "state", 0) or 0)
                is_on_ground = bool(_get(position, "is_on_ground", False))
                in_flight_sched = next(
                    (
                        s for s in (schedules or [])
                        if int(_get(s, "status", 0) or 0) == IN_FLIGHT_SCHEDULE_STATUS
                    ),
                    None,
                )

                # Stale / Already-Landed Guard
                if is_on_ground or pos_state in (1, 2) or in_flight_sched is None:
                    await self._mark_message_closed(
                        interaction.message,
                        reg,
                        title_suffix="Resolved / No Longer Stopped",
                        note="Original crew resumed/landed or no active in-flight schedule remains.",
                        button_label="Resolved / Landed",
                    )
                    await interaction.followup.send(
                        f"ℹ️ **{reg}** is no longer stopped in air (already landed, flying, or schedule closed).",
                        ephemeral=True,
                    )
                    return

                schedule_id = str(_get(in_flight_sched, "id") or "")
                existing_crew = list(_get(in_flight_sched, "crew", []) or [])
                for member in existing_crew:
                    uid = _crew_user_id(member)
                    if uid and uid != pilot_if_id:
                        try:
                            await client.remove_crew(schedule_id, uid)
                        except Exception:
                            log.warning("Could not remove crew %s from schedule %s", uid, schedule_id)

                if not any(_crew_user_id(m) == pilot_if_id for m in existing_crew):
                    await client.assign_crew(schedule_id, pilot_if_id, 0)

        except Exception as exc:
            log.exception("Failed claiming stopped flight %s", reg)
            await interaction.followup.send(
                f"❌ Could not claim **{reg}** right now: {exc}",
                ephemeral=True,
            )
            return

        pilot_label = (pilot.get("callsign") or interaction.user.display_name)
        await self._mark_message_closed(
            interaction.message,
            reg,
            title_suffix=f"Claimed by {pilot_label}",
            note=f"Claimed for recovery by {interaction.user.mention} (**{pilot_label}**).",
            button_label=f"Claimed by {pilot_label}"[:80],
        )
        await interaction.followup.send(
            f"✅ You have claimed **{reg}** for recovery! You are now assigned on Infinite Flight Live.",
            ephemeral=True,
        )

    @staticmethod
    async def _mark_message_closed(
        message: Optional[discord.Message],
        reg: str,
        *,
        title_suffix: str,
        note: str,
        button_label: str,
    ) -> None:
        if message is None:
            return
        try:
            embed = message.embeds[0].copy() if message.embeds else discord.Embed(title=f"🛑 Stopped Flight · {reg}")
            embed.title = f"🛑 {reg} · {title_suffix}"[:256]
            embed.color = discord.Color.green() if "Claimed" in title_suffix else discord.Color.light_grey()
            embed.add_field(name="Status", value=note[:1024], inline=False)
            await message.edit(embed=embed, view=StoppedFlightClaimView(reg, disabled=True, label=button_label))
        except Exception:
            log.debug("Could not update stopped-flight message %s", getattr(message, "id", "?"), exc_info=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(StoppedFlightMonitor(bot))
