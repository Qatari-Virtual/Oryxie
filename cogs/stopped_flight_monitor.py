"""Stopped-flight recovery notifier & aircraft alert cog backed by OryxGate.

OryxGate owns all IF Live detection, timer state, claim locking, and crew swaps
(`if_schedule_monitor_state`, `if_aircraft_alerts`). This cog is presentation-only:
  - Auto-posts `Stopped Flight Recovery` embeds with a persistent `Claim & Recover`
    button when OryxGate reports an unannounced stopped flight.
  - Auto-closes those embeds once OryxGate reports the flight claimed or resolved.
  - Claims stopped flights exclusively through `POST /api/v1/monitors/{schedule_id}/claim`.
  - Posts fleet status changes and route-exhaustion alerts from `GET /api/v1/alerts`
    and acknowledges route alerts via `POST /api/v1/alerts/{aircraft_id}/ack`.
  - Keeps `/announce-stopped-flight` as a manual staff fallback (0 API calls).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from api.oryxgate_manager import (
    OryxGateConflictError,
    OryxGateError,
    OryxGateNotFoundError,
)

log = logging.getLogger("oryxie.stopped_flight_monitor")

POLL_INTERVAL_SECONDS = 60
# Temporary client-side guard (Option 2) until OryxGate enforces monitor_stopped_hours
# centrally (Qatari-Virtual/OryxGate#117). Remove once deployed (Qatari-Virtual/Oryxie#335).
STOPPED_FLIGHT_MIN_HOURS = 6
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
DEMAND_HISTORY_DAYS = 7
MAX_DEMAND_COUNT_BEFORE_CAPPING = 11

_OPEN_STOPPED_LIFECYCLES = frozenset({"monitoring", "warned", "unassigned"})
_CLOSED_STOPPED_LIFECYCLES = frozenset({"claimed", "resolved", "unassigned"})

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


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _norm_reg(reg: str) -> str:
    return str(reg or "").strip().upper()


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


def _format_fleet_log_line(registration: str, status_text: str) -> str:
    """Format a concise fleet status log line without Discord mentions."""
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
    return f"**{registration}** — {description}"


def _build_stopped_embed(
    registration: str,
    *,
    callsign: Optional[str] = None,
    origin: Optional[str] = None,
    destination: Optional[str] = None,
    notes: Optional[str] = None,
    timestamp: Optional[datetime] = None,
) -> discord.Embed:
    route_str = (
        f"`{origin.strip().upper()} → {destination.strip().upper()}`"
        if origin and destination
        else "See active IF Live schedule"
    )
    embed = discord.Embed(
        title=f"🛑 Stopped Flight Recovery · {registration}",
        description=(
            "An aircraft has been detected **stopped in air** and is available for recovery.\n"
            "Click **✈️ Claim & Recover** below to take over the flight."
        ),
        color=discord.Color.red(),
        timestamp=timestamp or datetime.now(timezone.utc),
    )
    embed.add_field(name="Aircraft", value=f"**{registration}**", inline=True)
    embed.add_field(
        name="Callsign",
        value=f"`{callsign.strip().upper()}`" if callsign else "Active leg",
        inline=True,
    )
    embed.add_field(name="Route", value=route_str, inline=True)
    if notes:
        embed.add_field(name="Notes", value=notes[:500], inline=False)
    embed.set_footer(text="Qatari Virtual · Flight Operations")
    return embed


class StoppedFlightClaimView(discord.ui.View):
    """Per-message view attached when posting a stopped-flight alert."""

    def __init__(
        self,
        registration: str,
        *,
        schedule_id: Optional[str] = None,
        disabled: bool = False,
        label: str = "✈️ Claim & Recover",
    ):
        super().__init__(timeout=None)
        reg = _norm_reg(registration)
        custom_id = f"stopped_claim:{reg}:{schedule_id}" if schedule_id else f"stopped_claim:{reg}"
        btn = discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.danger if not disabled else discord.ButtonStyle.secondary,
            custom_id=custom_id[:100],
            disabled=disabled,
        )
        self.add_item(btn)


def _message_already_closed(message: discord.Message) -> bool:
    for row in getattr(message, "components", None) or []:
        for child in getattr(row, "children", None) or []:
            cid = str(getattr(child, "custom_id", "") or "")
            if cid.startswith("stopped_claim:") and bool(getattr(child, "disabled", False)):
                return True
    return False


class StoppedFlightMonitor(commands.Cog):
    """Thin Discord notifier for OryxGate stopped-flight monitors and aircraft alerts."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._announced_schedules: set[str] = set()
        self._closed_alerts: set[tuple[str, str]] = set()
        self._status_seeded = False
        self._last_status_by_id: dict[str, str] = {}
        self.monitor_loop.start()

    def cog_unload(self):
        self.monitor_loop.cancel()

    def _get_oryxgate(self) -> Any:
        og = getattr(self.bot, "oryxgate_manager", None)
        if og is None or not getattr(og, "is_configured", False):
            return None
        return og

    async def _resolve_channel(self, channel_id: int) -> Optional[Any]:
        if not channel_id:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await self.bot.fetch_channel(channel_id)
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not resolve Discord channel %s", channel_id)
            return None

    async def _pilot_label_for_if_user(self, if_user_id: Optional[str]) -> str:
        if not if_user_id:
            return "another pilot"
        pilots_model = getattr(self.bot, "pilots_model", None)
        if pilots_model is None:
            return "another pilot"
        try:
            row = await pilots_model.get_pilot_by_ifuserid(str(if_user_id))
            callsign = str((row or {}).get("callsign") or "").strip()
            if callsign:
                return callsign
        except Exception:
            log.debug("Could not resolve pilot label for IF user %s", if_user_id, exc_info=True)
        return "another pilot"

    @tasks.loop(seconds=POLL_INTERVAL_SECONDS)
    async def monitor_loop(self):
        """Poll OryxGate monitors and alerts and reflect them in Discord."""
        oryxgate = self._get_oryxgate()
        if oryxgate is None:
            return

        try:
            if RECOVERY_CHANNEL_ID:
                await self._sync_stopped_monitors(oryxgate)
            if STATUS_LOG_CHANNEL_ID or ROUTE_EXHAUSTION_CHANNEL_ID:
                await self._sync_aircraft_alerts(oryxgate)
        except Exception:
            log.exception("Unexpected error in StoppedFlightMonitor.monitor_loop")

    @monitor_loop.before_loop
    async def before_monitor_loop(self):
        await self.bot.wait_until_ready()

    async def _sync_stopped_monitors(self, oryxgate: Any) -> None:
        channel = await self._resolve_channel(RECOVERY_CHANNEL_ID)
        if channel is None:
            return

        # 1. Post alerts for newly detected unannounced stopped flights
        try:
            due_resp = await oryxgate.get_monitors(
                monitor_type="stopped",
                needs_notification=True,
                limit=50,
            )
            due_monitors = (due_resp.get("data") or {}).get("monitors") or []
        except OryxGateError as exc:
            log.warning("Could not fetch due stopped monitors from OryxGate: %s", exc)
            due_monitors = []

        for monitor in due_monitors:
            schedule_id = str(monitor.get("schedule_id") or "").strip()
            reg = _norm_reg(monitor.get("registration") or "")
            if not schedule_id or not reg:
                continue
            if monitor.get("alert_message_id") or schedule_id in self._announced_schedules:
                continue

            # Temporary Option 2 gate: wait 6h from timer_started_at until OryxGate#117 ships.
            started_at = _parse_utc_dt(monitor.get("timer_started_at"))
            if (
                started_at is None
                or (datetime.now(timezone.utc) - started_at) < timedelta(hours=STOPPED_FLIGHT_MIN_HOURS)
            ):
                continue

            snapshot = monitor.get("snapshot") or {}
            embed = _build_stopped_embed(
                reg,
                callsign=snapshot.get("callsign"),
                origin=snapshot.get("origin_icao"),
                destination=snapshot.get("destination_icao"),
                timestamp=_parse_utc_dt(monitor.get("timer_started_at")),
            )
            view = StoppedFlightClaimView(reg, schedule_id=schedule_id)
            try:
                msg = await channel.send(embed=embed, view=view)
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Could not post stopped-flight alert for %s (%s)", reg, schedule_id)
                continue

            self._announced_schedules.add(schedule_id)
            try:
                await oryxgate.ack_monitor(
                    schedule_id,
                    alert_channel_id=str(channel.id),
                    alert_message_id=str(msg.id),
                )
            except OryxGateError as exc:
                log.warning(
                    "Posted stopped alert for %s (%s) but ack_monitor failed: %s",
                    reg,
                    schedule_id,
                    exc,
                )

        # 2. Close embeds for stopped flights that have been claimed or resolved
        try:
            all_resp = await oryxgate.get_monitors(monitor_type="stopped", limit=100)
            all_monitors = (all_resp.get("data") or {}).get("monitors") or []
        except OryxGateError as exc:
            log.warning("Could not fetch stopped monitors for close sync: %s", exc)
            return

        for monitor in all_monitors:
            schedule_id = str(monitor.get("schedule_id") or "").strip()
            reg = _norm_reg(monitor.get("registration") or "")
            lifecycle = str(monitor.get("lifecycle") or "").strip().lower()
            alert_channel_id = str(monitor.get("alert_channel_id") or "").strip()
            alert_message_id = str(monitor.get("alert_message_id") or "").strip()
            if not schedule_id or not reg or lifecycle not in _CLOSED_STOPPED_LIFECYCLES:
                continue
            if not alert_channel_id.isdigit() or not alert_message_id.isdigit():
                continue

            close_key = (schedule_id, lifecycle)
            if close_key in self._closed_alerts:
                continue

            alert_channel = await self._resolve_channel(int(alert_channel_id))
            if alert_channel is None:
                continue

            try:
                message = await alert_channel.fetch_message(int(alert_message_id))
            except discord.NotFound:
                self._closed_alerts.add(close_key)
                continue
            except (discord.Forbidden, discord.HTTPException):
                log.debug("Could not fetch stopped alert message %s", alert_message_id, exc_info=True)
                continue

            if _message_already_closed(message):
                self._closed_alerts.add(close_key)
                continue

            if lifecycle == "claimed":
                pilot_label = await self._pilot_label_for_if_user(monitor.get("claim_user_id"))
                await self._mark_message_closed(
                    message,
                    reg,
                    schedule_id=schedule_id,
                    title_suffix=f"Claimed by {pilot_label}",
                    note=f"Claimed for recovery by **{pilot_label}**.",
                    button_label=f"Claimed by {pilot_label}"[:80],
                )
            else:
                await self._mark_message_closed(
                    message,
                    reg,
                    schedule_id=schedule_id,
                    title_suffix="Resolved / No Longer Stopped",
                    note="Original crew resumed/landed or no active stopped flight remains.",
                    button_label="Resolved / Landed",
                )
            self._closed_alerts.add(close_key)

    async def _sync_aircraft_alerts(self, oryxgate: Any) -> None:
        try:
            alerts_resp = await oryxgate.get_alerts()
            alerts = (alerts_resp.get("data") or {}).get("alerts") or []
        except OryxGateError as exc:
            log.warning("Could not fetch aircraft alerts from OryxGate: %s", exc)
            return

        if not alerts:
            return

        # 1. Status change feed (seeded silently on first poll)
        if STATUS_LOG_CHANNEL_ID:
            changed_lines: list[str] = []
            for alert in alerts:
                aid = str(alert.get("aircraft_id") or "").strip()
                reg = _norm_reg(alert.get("registration") or "")
                status_text = str(alert.get("status_text") or "").strip()
                if not aid or not reg or not status_text:
                    continue
                prev = self._last_status_by_id.get(aid)
                self._last_status_by_id[aid] = status_text
                if self._status_seeded and prev is not None and prev != status_text:
                    changed_lines.append(_format_fleet_log_line(reg, status_text))
            self._status_seeded = True

            if changed_lines:
                status_channel = await self._resolve_channel(STATUS_LOG_CHANNEL_ID)
                if status_channel is not None:
                    chunk = ""
                    for line in changed_lines:
                        candidate = f"{chunk}\n{line}" if chunk else line
                        if len(candidate) > 1900:
                            await status_channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
                            chunk = line
                        else:
                            chunk = candidate
                    if chunk:
                        await status_channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())

        # 2. Route exhaustion alerts
        if not ROUTE_EXHAUSTION_CHANNEL_ID:
            return

        pending = [
            alert for alert in alerts
            if not alert.get("has_active_routes") and not alert.get("route_alert_sent")
        ]
        if not pending:
            return

        channel = await self._resolve_channel(ROUTE_EXHAUSTION_CHANNEL_ID)
        if channel is None:
            return

        cutoff = datetime.now(timezone.utc) - timedelta(days=DEMAND_HISTORY_DAYS)
        role_prefix = f"<@&{ROUTE_EXHAUSTION_ROLE_ID}> " if ROUTE_EXHAUSTION_ROLE_ID else ""

        for alert in pending:
            aid = str(alert.get("aircraft_id") or "").strip()
            reg = _norm_reg(alert.get("registration") or "")
            if not aid or not reg:
                continue

            demand_label = await self._compute_demand_label(oryxgate, aid, cutoff)
            msg = (
                f"{role_prefix}**Scheduled routes finished "
                f"for {reg} · ({demand_label}).** "
                "Please add more routes."
            )
            try:
                await channel.send(
                    msg,
                    allowed_mentions=discord.AllowedMentions(
                        roles=bool(ROUTE_EXHAUSTION_ROLE_ID)
                    ),
                )
                await oryxgate.ack_alert(aid)
            except (discord.Forbidden, discord.HTTPException, OryxGateError):
                log.exception("Could not post/ack route exhaustion alert for aircraft %s", aid)

    async def _compute_demand_label(
        self,
        oryxgate: Any,
        aircraft_id: str,
        cutoff: datetime,
    ) -> str:
        try:
            sched_resp = await oryxgate.get_aircraft_schedules(aircraft_id, include_inactive=True)
            ac_schedules = (sched_resp.get("data") or {}).get("schedules") or []
        except OryxGateError:
            return "Demand unknown"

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
            return "Demand unknown"
        demand_level = _demand_level(recent_count)
        flight_word = "flight" if recent_count == 1 else "flights"
        count_label = (
            f"{MAX_DEMAND_COUNT_BEFORE_CAPPING}+"
            if recent_count >= MAX_DEMAND_COUNT_BEFORE_CAPPING
            else str(recent_count)
        )
        return f"{demand_level} Demand · {count_label} {flight_word} in {DEMAND_HISTORY_DAYS} days"

    @app_commands.command(
        name="announce-stopped-flight",
        description="Manual fallback: post a stopped-flight recovery alert (0 API calls).",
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

        target_channel = channel or await self._resolve_channel(RECOVERY_CHANNEL_ID) or interaction.channel
        if target_channel is None:
            await interaction.followup.send("❌ Could not resolve a target channel.", ephemeral=True)
            return

        embed = _build_stopped_embed(
            reg,
            callsign=callsign,
            origin=origin,
            destination=destination,
            notes=notes,
        )
        await target_channel.send(embed=embed, view=StoppedFlightClaimView(reg))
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

        parts = custom_id.split(":", 2)
        reg = _norm_reg(parts[1] if len(parts) > 1 else "")
        schedule_id = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
        await interaction.response.defer(ephemeral=True, thinking=True)

        pilots_model = getattr(self.bot, "pilots_model", None)
        oryxgate = self._get_oryxgate()
        if pilots_model is None or oryxgate is None:
            await interaction.followup.send(
                "❌ OryxGate or pilot database is unavailable right now.",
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

        if not schedule_id:
            try:
                monitors_resp = await oryxgate.get_monitors(
                    monitor_type="stopped",
                    registration_or_id=reg,
                    limit=10,
                )
                candidates = (monitors_resp.get("data") or {}).get("monitors") or []
                open_monitor = next(
                    (
                        m for m in candidates
                        if str(m.get("lifecycle") or "").lower() in _OPEN_STOPPED_LIFECYCLES
                    ),
                    None,
                )
                schedule_id = str(open_monitor.get("schedule_id") or "").strip() if open_monitor else None
            except OryxGateError as exc:
                log.warning("Could not look up stopped monitor for %s: %s", reg, exc)
                await interaction.followup.send(
                    f"❌ Could not reach OryxGate to check **{reg}**: {exc}",
                    ephemeral=True,
                )
                return

        if not schedule_id:
            await self._mark_message_closed(
                interaction.message,
                reg,
                title_suffix="Resolved / No Longer Stopped",
                note="No open stopped-flight monitor remains for this aircraft.",
                button_label="Resolved / Landed",
            )
            await interaction.followup.send(
                f"ℹ️ **{reg}** is no longer stopped in air (already landed, flying, or schedule closed).",
                ephemeral=True,
            )
            return

        try:
            await oryxgate.claim_monitor(schedule_id, pilot_if_id)
        except OryxGateConflictError:
            await self._mark_message_closed(
                interaction.message,
                reg,
                schedule_id=schedule_id,
                title_suffix="Resolved / Already Claimed",
                note="This stopped flight is already claimed or no longer stopped.",
                button_label="Closed / Claimed",
            )
            await interaction.followup.send(
                f"ℹ️ **{reg}** is already claimed or no longer stopped in air.",
                ephemeral=True,
            )
            return
        except OryxGateNotFoundError:
            await interaction.followup.send(
                f"❌ No stopped-flight monitor found for **{reg}** (`{schedule_id}`).",
                ephemeral=True,
            )
            return
        except OryxGateError as exc:
            log.warning("Failed claiming stopped monitor %s (%s): %s", reg, schedule_id, exc)
            await interaction.followup.send(
                f"❌ Could not claim **{reg}** right now: {exc}",
                ephemeral=True,
            )
            return

        pilot_label = pilot.get("callsign") or interaction.user.display_name
        self._closed_alerts.add((schedule_id, "claimed"))
        await self._mark_message_closed(
            interaction.message,
            reg,
            schedule_id=schedule_id,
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
        schedule_id: Optional[str] = None,
        title_suffix: str,
        note: str,
        button_label: str,
    ) -> None:
        if message is None:
            return
        try:
            embed = (
                message.embeds[0].copy()
                if message.embeds
                else discord.Embed(title=f"🛑 Stopped Flight · {reg}")
            )
            embed.title = f"🛑 {reg} · {title_suffix}"[:256]
            embed.color = discord.Color.green() if "Claimed" in title_suffix else discord.Color.light_grey()
            embed.add_field(name="Status", value=note[:1024], inline=False)
            await message.edit(
                embed=embed,
                view=StoppedFlightClaimView(
                    reg,
                    schedule_id=schedule_id,
                    disabled=True,
                    label=button_label,
                ),
            )
        except Exception:
            log.debug("Could not update stopped-flight message %s", getattr(message, "id", "?"), exc_info=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(StoppedFlightMonitor(bot))
