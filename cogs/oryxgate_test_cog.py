"""Admin-only test cog for inspecting raw and interpreted OryxGate API responses."""

from __future__ import annotations

import io
import json
import logging
import time
from collections import Counter
from typing import Any, Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands

from api.live_fleet_state import LiveFleetSnapshot
from api.oryxgate_manager import OryxGateError, OryxGateManager

log = logging.getLogger(__name__)

ITEMS_PER_PAGE = 12
RAW_CHUNK_LIMIT = 1800


def _chunk_text(text: str, limit: int = RAW_CHUNK_LIMIT) -> List[str]:
    """Split text into Discord-safe chunks without breaking lines unnecessarily."""
    if len(text) <= limit:
        return [text]

    chunks: List[str] = []
    current_lines: List[str] = []
    current_len = 0

    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current_lines:
                chunks.append("".join(current_lines))
                current_lines = []
                current_len = 0
            for i in range(0, len(line), limit):
                chunks.append(line[i : i + limit])
            continue

        if current_len + len(line) > limit and current_lines:
            chunks.append("".join(current_lines))
            current_lines = [line]
            current_len = len(line)
        else:
            current_lines.append(line)
            current_len += len(line)

    if current_lines:
        chunks.append("".join(current_lines))

    return chunks or [text[:limit]]


class OryxGateEmbedPaginatorView(discord.ui.View):
    """Pagination view for multi-page interpreter embeds."""

    def __init__(self, embeds: List[discord.Embed], author_id: int) -> None:
        super().__init__(timeout=300)
        self.embeds = embeds
        self.author_id = author_id
        self.index = 0
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.index <= 0
        self.next_button.disabled = self.index >= len(self.embeds) - 1
        self.page_indicator.label = f"Page {self.index + 1}/{len(self.embeds)}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Only the invoking admin can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀️ Prev", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = max(0, self.index - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.embeds[self.index], view=self)

    @discord.ui.button(label="Page 1/1", style=discord.ButtonStyle.primary, disabled=True)
    async def page_indicator(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()

    @discord.ui.button(label="Next ▶️", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = min(len(self.embeds) - 1, self.index + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.embeds[self.index], view=self)


class OryxGateRawPaginatorView(discord.ui.View):
    """Pagination view for multi-chunk raw JSON responses."""

    def __init__(self, header: str, chunks: List[str], author_id: int) -> None:
        super().__init__(timeout=300)
        self.header = header
        self.chunks = chunks
        self.author_id = author_id
        self.index = 0
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.index <= 0
        self.next_button.disabled = self.index >= len(self.chunks) - 1
        self.page_indicator.label = f"Chunk {self.index + 1}/{len(self.chunks)}"

    def current_content(self) -> str:
        return f"{self.header} · Chunk **{self.index + 1}/{len(self.chunks)}**\n```json\n{self.chunks[self.index]}\n```"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Only the invoking admin can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀️ Prev", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = max(0, self.index - 1)
        self._sync_buttons()
        await interaction.response.edit_message(content=self.current_content(), view=self)

    @discord.ui.button(label="Chunk 1/1", style=discord.ButtonStyle.primary, disabled=True)
    async def page_indicator(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()

    @discord.ui.button(label="Next ▶️", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = min(len(self.chunks) - 1, self.index + 1)
        self._sync_buttons()
        await interaction.response.edit_message(content=self.current_content(), view=self)


class OryxGateTestCog(commands.Cog):
    """Admin test harness for calling OryxGate endpoints (raw JSON or interpreted)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _get_manager(self) -> OryxGateManager | None:
        return getattr(self.bot, "oryxgate_manager", None)

    def _log_runtime_wiring(self, context: str) -> None:
        """Log OryxGate and LiveFleetService wiring details at INFO level for PM2 visibility."""
        manager = self._get_manager()
        if manager is None:
            log.warning("[ORYXGATE-DEBUG] (%s) bot.oryxgate_manager is None", context)
        else:
            session = getattr(manager, "_session", None)
            session_state = "none" if session is None else ("closed" if session.closed else "open")
            log.info(
                "[ORYXGATE-DEBUG] (%s) manager=%s base_url=%s is_configured=%s token_len=%s session=%s",
                context,
                type(manager).__name__,
                getattr(manager, "base_url", None),
                getattr(manager, "is_configured", None),
                len(getattr(manager, "api_token", "") or ""),
                session_state,
            )

        if_live = getattr(self.bot, "if_live_manager", None)
        if if_live is None:
            log.warning("[ORYXGATE-DEBUG] (%s) bot.if_live_manager is None", context)
            return

        fleet_svc = getattr(if_live, "_fleet_service", None)
        if fleet_svc is None:
            log.info(
                "[ORYXGATE-DEBUG] (%s) if_live_manager present; _fleet_service not instantiated yet",
                context,
            )
            return

        svc_og = getattr(fleet_svc, "oryxgate_manager", None)
        log.info(
            "[ORYXGATE-DEBUG] (%s) fleet_service.oryxgate_manager=%s is_configured=%s cached_snapshot=%s",
            context,
            type(svc_og).__name__ if svc_og is not None else None,
            getattr(svc_og, "is_configured", None) if svc_og is not None else None,
            getattr(fleet_svc, "_cached_snapshot", None) is not None,
        )

    def _log_payload_summary(self, endpoint: str, payload: Dict[str, Any], elapsed_ms: float) -> None:
        """Log a detailed summary of the OryxGate response payload for PM2 debugging."""
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        log.info(
            "[ORYXGATE-DEBUG] Response endpoint=%s elapsed_ms=%.1f success=%s top_keys=%s data_keys=%s meta={cached=%s, age=%s, req_id=%s, ts=%s}",
            endpoint,
            elapsed_ms,
            payload.get("success"),
            list(payload.keys()),
            list(data.keys()),
            meta.get("cached"),
            meta.get("cache_age_seconds"),
            meta.get("request_id"),
            meta.get("timestamp"),
        )

        if endpoint == "health":
            log.info(
                "[ORYXGATE-DEBUG] Health detail: status=%s uptime=%s upstream=%s",
                data.get("status") or payload.get("status"),
                data.get("uptime_seconds") or data.get("uptime"),
                data.get("upstream_status"),
            )
        elif endpoint.startswith("fleet_live"):
            raw_aircraft = data.get("aircraft") or []
            raw_states = Counter(
                str(item.get("state") or "MISSING").strip().upper()
                for item in raw_aircraft
                if isinstance(item, dict)
            )
            snap = LiveFleetSnapshot.from_oryxgate_payload(payload)
            in_flight = snap.get_active_flights()
            parked = snap.get_parked_aircraft()
            stopped = snap.get_stopped_aircraft()
            log.info(
                "[ORYXGATE-DEBUG] LiveFleet summary: raw_count=%d raw_states=%s snapshot_total=%d in_flight=%d parked=%d stopped=%d",
                len(raw_aircraft),
                dict(raw_states),
                len(snap),
                len(in_flight),
                len(parked),
                len(stopped),
            )
            if stopped:
                log.info(
                    "[ORYXGATE-DEBUG] Stopped regs: %s",
                    [f"{ac.registration}(tod={ac.stopped_at_tod},since={ac.stopped_since})" for ac in stopped],
                )
            if in_flight:
                log.info(
                    "[ORYXGATE-DEBUG] In-flight regs: %s",
                    [ac.registration for ac in in_flight],
                )
        elif endpoint == "fleet_stopped":
            stopped_list = data.get("stopped_aircraft") or []
            log.info(
                "[ORYXGATE-DEBUG] StoppedFleet summary: count=%s len=%d regs=%s",
                data.get("count"),
                len(stopped_list),
                [item.get("registration") for item in stopped_list if isinstance(item, dict)],
            )
        elif endpoint in ("fleet_schedules", "fleet_aircraft_schedules"):
            scheds = data.get("schedules") or []
            assigned_cnt = sum(1 for s in scheds if isinstance(s, dict) and s.get("is_assigned"))
            log.info(
                "[ORYXGATE-DEBUG] Schedules summary: count=%s len=%d assigned=%d unassigned=%d",
                data.get("count"),
                len(scheds),
                assigned_cnt,
                len(scheds) - assigned_cnt,
            )
        elif endpoint == "fleet_aircraft":
            log.info(
                "[ORYXGATE-DEBUG] Aircraft summary: reg=%s state=%s is_on_ground=%s is_stopped=%s active_schedule=%s",
                data.get("registration"),
                data.get("state"),
                data.get("is_on_ground"),
                data.get("is_stopped"),
                (data.get("active_schedule") or {}).get("callsign"),
            )
        elif endpoint == "flight_route":
            pts = data.get("points") or []
            log.info(
                "[ORYXGATE-DEBUG] FlightRoute summary: flight_id=%s session_id=%s points=%d",
                data.get("flight_id"),
                data.get("session_id"),
                len(pts),
            )
        elif endpoint == "flight_plan":
            wps = data.get("waypoints") or []
            log.info(
                "[ORYXGATE-DEBUG] FlightPlan summary: flight_id=%s waypoints=%d sample=%s",
                data.get("flight_id"),
                len(wps),
                wps[:8],
            )
        elif endpoint == "pilot_lookup":
            log.info(
                "[ORYXGATE-DEBUG] Pilot summary: pilot_id=%s callsign=%s is_flying=%s current_flight=%s",
                data.get("pilot_id"),
                data.get("callsign"),
                data.get("is_flying"),
                (data.get("current_flight") or {}).get("registration"),
            )
        elif endpoint == "pilot_flights":
            flights = data.get("flights") or []
            log.info(
                "[ORYXGATE-DEBUG] PilotFlights summary: if_user_id=%s count=%s len=%d",
                data.get("if_user_id"),
                data.get("count"),
                len(flights),
            )
        elif endpoint == "aircraft_catalog":
            log.info(
                "[ORYXGATE-DEBUG] AircraftCatalog summary: entries=%d",
                len(data),
            )

    @staticmethod
    def _is_uuid(value: str) -> bool:
        parts = value.strip().split("-")
        return len(parts) == 5 and all(len(p) == n for p, n in zip(parts, (8, 4, 4, 4, 12)))

    async def _resolve_target(
        self,
        manager: OryxGateManager,
        endpoint: str,
        target: Optional[str],
    ) -> Optional[str]:
        """Resolve or auto-discover a valid target value for endpoints that require one."""
        clean = (target or "").strip() or None

        if endpoint in ("health", "fleet_live", "fleet_live_in_flight", "fleet_live_on_ground", "fleet_live_stopped", "fleet_stopped", "fleet_schedules", "aircraft_catalog"):
            return clean

        if endpoint in ("fleet_aircraft", "fleet_aircraft_schedules"):
            if clean:
                return clean
            live = await manager.get_live_fleet()
            aircraft = ((live.get("data") or {}).get("aircraft") or [])
            for ac in aircraft:
                if isinstance(ac, dict) and ac.get("registration"):
                    return str(ac["registration"])
            raise ValueError("No aircraft found in /fleet/live to auto-select.")

        if endpoint in ("flight_route", "flight_plan"):
            if clean and self._is_uuid(clean):
                return clean
            if clean:
                ac_resp = await manager.get_aircraft(clean)
                mp = ((ac_resp.get("data") or {}).get("multiplayer") or {})
                fid = mp.get("flight_id")
                if fid:
                    return str(fid)
                raise ValueError(f"Aircraft `{clean}` has no active multiplayer `flight_id`.")
            live = await manager.get_live_fleet(status="IN_FLIGHT")
            for ac in ((live.get("data") or {}).get("aircraft") or []):
                fid = ((ac.get("multiplayer") or {}).get("flight_id")) if isinstance(ac, dict) else None
                if fid:
                    return str(fid)
            raise ValueError("No active IN_FLIGHT aircraft with a `flight_id` found right now.")

        if endpoint == "pilot_lookup":
            if clean:
                return clean
            live = await manager.get_live_fleet()
            for ac in ((live.get("data") or {}).get("aircraft") or []):
                uid = ((ac.get("pilot") or {}).get("user_id")) if isinstance(ac, dict) else None
                if uid:
                    return str(uid)
            raise ValueError("No pilot `user_id` found in /fleet/live to auto-select.")

        if endpoint == "pilot_flights":
            if clean and self._is_uuid(clean):
                return clean
            if clean:
                pilot_resp = await manager.get_pilot(clean)
                uid = (pilot_resp.get("data") or {}).get("if_user_id")
                if uid:
                    return str(uid)
                raise ValueError(f"Could not resolve `if_user_id` for pilot `{clean}`.")
            live = await manager.get_live_fleet()
            for ac in ((live.get("data") or {}).get("aircraft") or []):
                uid = ((ac.get("pilot") or {}).get("user_id")) if isinstance(ac, dict) else None
                if uid:
                    return str(uid)
            raise ValueError("No pilot `user_id` found in /fleet/live to auto-select.")

        return clean

    async def _fetch_endpoint(
        self,
        manager: OryxGateManager,
        endpoint: str,
        target: Optional[str] = None,
    ) -> tuple[Dict[str, Any], Optional[str]]:
        resolved = await self._resolve_target(manager, endpoint, target)
        if endpoint == "health":
            return await manager.get_health(), resolved
        if endpoint == "fleet_live":
            return await manager.get_live_fleet(), resolved
        if endpoint == "fleet_live_in_flight":
            return await manager.get_live_fleet(status="IN_FLIGHT"), resolved
        if endpoint == "fleet_live_on_ground":
            return await manager.get_live_fleet(status="ON_GROUND"), resolved
        if endpoint == "fleet_live_stopped":
            return await manager.get_live_fleet(status="STOPPED"), resolved
        if endpoint == "fleet_stopped":
            return await manager.get_stopped_fleet(), resolved
        if endpoint == "fleet_schedules":
            return await manager.get_fleet_schedules(registration_or_id=resolved), resolved
        if endpoint == "aircraft_catalog":
            return await manager.get_aircraft_catalog(), resolved
        if endpoint == "fleet_aircraft":
            return await manager.get_aircraft(resolved), resolved
        if endpoint == "fleet_aircraft_schedules":
            return await manager.get_aircraft_schedules(resolved), resolved
        if endpoint == "flight_route":
            return await manager.get_flight_route(resolved), resolved
        if endpoint == "flight_plan":
            return await manager.get_flight_plan(resolved), resolved
        if endpoint == "pilot_lookup":
            return await manager.get_pilot(resolved), resolved
        if endpoint == "pilot_flights":
            return await manager.get_pilot_flights(resolved, limit=20), resolved
        raise ValueError(f"Unsupported endpoint selection: {endpoint}")

    @staticmethod
    def _build_footer(meta: Dict[str, Any], page: int | None = None, total_pages: int | None = None) -> str:
        parts: List[str] = []
        if page is not None and total_pages is not None:
            parts.append(f"page={page}/{total_pages}")
        if "cached" in meta:
            parts.append(f"cached={meta['cached']}")
        if "cache_age_seconds" in meta:
            parts.append(f"age={meta['cache_age_seconds']}s")
        if meta.get("request_id"):
            parts.append(f"req={meta['request_id']}")
        return " · ".join(parts)

    def _interpret_response(self, endpoint: str, payload: Dict[str, Any]) -> List[discord.Embed]:
        """Extensible interpreter converting raw OryxGate JSON into paginated Discord embeds."""
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

        if endpoint == "health":
            status = data.get("status") or payload.get("status") or "unknown"
            uptime = data.get("uptime_seconds") or data.get("uptime") or "N/A"
            upstream = data.get("upstream_status") if isinstance(data.get("upstream_status"), dict) else {}
            embed = discord.Embed(
                title=f"OryxGate Interpreter · {endpoint}",
                color=discord.Color.green() if str(status).lower() == "healthy" else discord.Color.orange(),
            )
            embed.add_field(name="Gateway Status", value=f"`{status}`", inline=True)
            embed.add_field(name="Uptime (s)", value=f"`{uptime}`", inline=True)
            if upstream:
                up_lines = [f"• **{k}**: `{v}`" for k, v in upstream.items()]
                embed.add_field(name="Upstream Status", value="\n".join(up_lines)[:1024], inline=False)
            footer = self._build_footer(meta)
            if footer:
                embed.set_footer(text=footer)
            return [embed]

        if endpoint.startswith("fleet_live"):
            snap = LiveFleetSnapshot.from_oryxgate_payload(payload)
            in_flight = snap.get_active_flights()
            parked = snap.get_parked_aircraft()
            stopped = snap.get_stopped_aircraft()
            all_ac = list(snap)

            lines: List[str] = []
            for ac in all_ac:
                sched = ac.active_schedule or {}
                callsign = sched.get("callsign") or ac.multiplayer_callsign or "No callsign"
                route = (
                    f"{sched.get('origin_icao')}→{sched.get('destination_icao')}"
                    if sched.get("origin_icao") and sched.get("destination_icao")
                    else "No route"
                )
                pilot = ac.last_pilot_username or ac.last_pilot_id or "Unknown"
                lines.append(f"`{ac.registration}` · **{ac.formatted_status}** · `{callsign}` ({route}) · {pilot}")

            pages = [lines[i : i + ITEMS_PER_PAGE] for i in range(0, len(lines), ITEMS_PER_PAGE)] or [[]]
            embeds: List[discord.Embed] = []
            for idx, page_lines in enumerate(pages, start=1):
                embed = discord.Embed(
                    title=f"OryxGate Interpreter · {endpoint}",
                    color=discord.Color.blue(),
                )
                embed.add_field(
                    name="Counts",
                    value=(
                        f"Total: **{len(snap)}** | "
                        f"In Flight: **{len(in_flight)}** | "
                        f"On Ground: **{len(parked)}** | "
                        f"Stopped: **{len(stopped)}**"
                    ),
                    inline=False,
                )
                body = "\n".join(page_lines) if page_lines else "No aircraft returned for this filter."
                embed.add_field(name="Aircraft", value=body[:1024], inline=False)
                footer = self._build_footer(meta, idx, len(pages))
                if footer:
                    embed.set_footer(text=footer)
                embeds.append(embed)
            return embeds

        if endpoint == "fleet_stopped":
            stopped_list = data.get("stopped_aircraft") or []
            count = data.get("count", len(stopped_list))

            lines = []
            for item in stopped_list:
                if not isinstance(item, dict):
                    continue
                reg = item.get("registration", "?")
                disp = item.get("stopped_display_time") or "N/A"
                tod = "TOD" if item.get("stopped_at_tod") else "Air"
                pilot = (item.get("last_pilot") or {}).get("username") or (item.get("last_pilot") or {}).get("user_id") or "Unknown"
                sched = item.get("active_schedule") or {}
                cs = sched.get("callsign") or "No callsign"
                lines.append(f"`{reg}` · {tod} · **{disp}** · `{cs}` · {pilot}")

            pages = [lines[i : i + ITEMS_PER_PAGE] for i in range(0, len(lines), ITEMS_PER_PAGE)] or [[]]
            embeds = []
            for idx, page_lines in enumerate(pages, start=1):
                embed = discord.Embed(
                    title=f"OryxGate Interpreter · {endpoint}",
                    color=discord.Color.red() if count else discord.Color.green(),
                )
                embed.add_field(name="Stopped Count", value=f"**{count}**", inline=True)
                body = "\n".join(page_lines) if page_lines else "No stopped aircraft currently detected."
                embed.add_field(name="Stopped Aircraft", value=body[:1024], inline=False)
                footer = self._build_footer(meta, idx, len(pages))
                if footer:
                    embed.set_footer(text=footer)
                embeds.append(embed)
            return embeds

        if endpoint in ("fleet_schedules", "fleet_aircraft_schedules"):
            scheds = data.get("schedules") or []
            count = data.get("count", len(scheds))
            lines = []
            for item in scheds:
                if not isinstance(item, dict):
                    continue
                reg = item.get("registration") or (str(item.get("aircraft_id") or "")[:8] or "?")
                cs = item.get("callsign") or "No callsign"
                orig = item.get("origin_icao") or "???"
                dest = item.get("destination_icao") or "???"
                status = item.get("status") or "Unknown"
                seq = item.get("sequence")
                crew_names = [
                    str(c.get("username") or c.get("user_id") or "?")
                    for c in (item.get("crew") or [])
                    if isinstance(c, dict)
                ]
                crew_txt = ", ".join(crew_names) if crew_names else "Open"
                seq_txt = f"#{seq} · " if seq is not None else ""
                lines.append(f"`{reg}` · {seq_txt}`{cs}` ({orig}→{dest}) · `{status}` · **{crew_txt}**")

            pages = [lines[i : i + ITEMS_PER_PAGE] for i in range(0, len(lines), ITEMS_PER_PAGE)] or [[]]
            embeds = []
            for idx, page_lines in enumerate(pages, start=1):
                embed = discord.Embed(title=f"OryxGate Interpreter · {endpoint}", color=discord.Color.blue())
                embed.add_field(name="Schedule Count", value=f"**{count}**", inline=True)
                body = "\n".join(page_lines) if page_lines else "No schedules returned."
                embed.add_field(name="Schedules", value=body[:1024], inline=False)
                footer = self._build_footer(meta, idx, len(pages))
                if footer:
                    embed.set_footer(text=footer)
                embeds.append(embed)
            return embeds

        if endpoint == "fleet_aircraft":
            reg = data.get("registration", "Unknown")
            state = data.get("state", "UNKNOWN")
            telem = data.get("telemetry") or {}
            mp = data.get("multiplayer") or {}
            sched = data.get("active_schedule") or {}
            pilot = data.get("pilot") or {}
            color = (
                discord.Color.red()
                if data.get("is_stopped")
                else (discord.Color.green() if data.get("is_actively_flying") else discord.Color.blue())
            )
            embed = discord.Embed(title=f"OryxGate Interpreter · {reg}", color=color)
            embed.add_field(name="State", value=f"`{state}`", inline=True)
            embed.add_field(name="Pilot", value=f"{pilot.get('username') or pilot.get('user_id') or 'None'}", inline=True)
            embed.add_field(
                name="Telemetry",
                value=(
                    f"Alt `{round(float(telem.get('altitude') or 0)):,} ft` · "
                    f"GS `{round(float(telem.get('ground_speed') or 0))} kts` · "
                    f"HDG `{round(float(telem.get('heading') or 0))}°`"
                ),
                inline=False,
            )
            if data.get("is_stopped"):
                tod_txt = "TOD Hold" if data.get("stopped_at_tod") else "Airborne"
                embed.add_field(
                    name="Stopped Details",
                    value=f"{tod_txt} · **{data.get('stopped_display_time') or 'N/A'}**",
                    inline=False,
                )
            if mp.get("is_in_multiplayer"):
                embed.add_field(
                    name="Multiplayer",
                    value=f"{mp.get('session_name') or 'Server'} · `{mp.get('callsign')}` · `{mp.get('flight_id')}`",
                    inline=False,
                )
            if sched:
                crew_names = [
                    str(c.get("username") or c.get("user_id") or "?")
                    for c in (sched.get("crew") or [])
                    if isinstance(c, dict)
                ]
                embed.add_field(
                    name="Active Schedule",
                    value=(
                        f"`{sched.get('callsign')}` ({sched.get('origin_icao')}→{sched.get('destination_icao')}) "
                        f"· `{sched.get('status')}` · assigned=`{sched.get('is_assigned')}`"
                        + (f" · crew: {', '.join(crew_names)}" if crew_names else "")
                    ),
                    inline=False,
                )
            footer = self._build_footer(meta)
            if footer:
                embed.set_footer(text=footer)
            return [embed]

        if endpoint in ("flight_route", "flight_plan"):
            embed = discord.Embed(title=f"OryxGate Interpreter · {endpoint}", color=discord.Color.blue())
            embed.add_field(name="Flight ID", value=f"`{data.get('flight_id')}`", inline=True)
            embed.add_field(name="Session ID", value=f"`{data.get('session_id')}`", inline=True)
            if endpoint == "flight_route":
                pts = data.get("points") or []
                embed.add_field(name="Breadcrumb Points", value=f"**{data.get('count', len(pts))}**", inline=True)
                if pts:
                    first, last = pts[0], pts[-1]
                    embed.add_field(
                        name="First → Latest Point",
                        value=(
                            f"Start: `{str(first.get('date') or '')[:19]}` · Alt `{round(float(first.get('altitude') or 0)):,} ft`\n"
                            f"Latest: `{str(last.get('date') or '')[:19]}` · Lat `{round(float(last.get('latitude') or 0), 4)}`, "
                            f"Lon `{round(float(last.get('longitude') or 0), 4)}` · Alt `{round(float(last.get('altitude') or 0)):,} ft` · "
                            f"GS `{round(float(last.get('ground_speed') or 0))} kts`"
                        ),
                        inline=False,
                    )
            else:
                wps = data.get("waypoints") or []
                embed.add_field(name="Waypoints", value=f"**{len(wps)}**", inline=True)
                if data.get("last_update"):
                    embed.add_field(name="Last Update", value=f"`{data.get('last_update')}`", inline=True)
                if wps:
                    embed.add_field(name="Route", value=" ".join(str(w) for w in wps)[:1024], inline=False)
            footer = self._build_footer(meta)
            if footer:
                embed.set_footer(text=footer)
            return [embed]

        if endpoint == "pilot_lookup":
            embed = discord.Embed(
                title=f"OryxGate Interpreter · Pilot {data.get('callsign', '')}",
                color=discord.Color.green() if data.get("is_flying") else discord.Color.blue(),
            )
            embed.add_field(name="Pilot ID", value=f"`{data.get('pilot_id')}`", inline=True)
            embed.add_field(name="Name", value=f"{data.get('name') or 'Unknown'}", inline=True)
            embed.add_field(name="Flying", value=f"`{data.get('is_flying')}`", inline=True)
            if data.get("discord_id"):
                embed.add_field(name="Discord", value=f"<@{data.get('discord_id')}>", inline=True)
            if data.get("if_user_id"):
                embed.add_field(name="IF User ID", value=f"`{data.get('if_user_id')}`", inline=True)
            cf = data.get("current_flight") or {}
            if cf:
                telem = cf.get("telemetry") or {}
                embed.add_field(
                    name="Current Flight",
                    value=(
                        f"`{cf.get('registration')}` · `{cf.get('callsign')}` · TOD=`{cf.get('stopped_at_tod')}`\n"
                        f"Alt `{round(float(telem.get('altitude') or 0)):,} ft` · "
                        f"GS `{round(float(telem.get('ground_speed') or 0))} kts`"
                    ),
                    inline=False,
                )
            footer = self._build_footer(meta)
            if footer:
                embed.set_footer(text=footer)
            return [embed]

        if endpoint == "pilot_flights":
            flights = data.get("flights") or []
            lines = [
                f"`{f.get('callsign')}` ({f.get('origin_icao')}→{f.get('destination_icao')}) · "
                f"`{str(f.get('created_at') or '')[:10]}` · active=`{f.get('is_active')}` · takeoff=`{f.get('has_taken_off')}`"
                for f in flights[:ITEMS_PER_PAGE]
                if isinstance(f, dict)
            ]
            embed = discord.Embed(title="OryxGate Interpreter · Pilot Flights", color=discord.Color.blue())
            embed.add_field(name="IF User ID", value=f"`{data.get('if_user_id')}`", inline=True)
            embed.add_field(name="Count", value=f"**{data.get('count', len(flights))}**", inline=True)
            embed.add_field(name="Flights", value="\n".join(lines)[:1024] if lines else "No flights returned.", inline=False)
            footer = self._build_footer(meta)
            if footer:
                embed.set_footer(text=footer)
            return [embed]

        if endpoint == "aircraft_catalog":
            sample = [f"`{k}` → `{v}`" for k, v in list(data.items())[:25]]
            embed = discord.Embed(title="OryxGate Interpreter · Aircraft Catalog", color=discord.Color.blue())
            embed.add_field(name="Total Types", value=f"**{len(data)}**", inline=True)
            embed.add_field(name="Sample (up to 25)", value=", ".join(sample)[:1024] if sample else "Empty", inline=False)
            footer = self._build_footer(meta)
            if footer:
                embed.set_footer(text=footer)
            return [embed]

        embed = discord.Embed(title=f"OryxGate Interpreter · {endpoint}", color=discord.Color.blue())
        embed.description = "No interpreter defined for this endpoint yet."
        return [embed]

    @app_commands.command(
        name="oryxgate-test",
        description="Admin-only test command to call OryxGate and inspect raw or interpreted output.",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(
        endpoint="Which OryxGate endpoint to call",
        mode="Return raw JSON or run the interpreter",
        target="Optional/required target: registration/UUID, flight_id, or pilot identifier",
    )
    @app_commands.choices(
        endpoint=[
            app_commands.Choice(name="Health (GET /health)", value="health"),
            app_commands.Choice(name="Live Fleet - All (GET /fleet/live)", value="fleet_live"),
            app_commands.Choice(name="Live Fleet - In Flight", value="fleet_live_in_flight"),
            app_commands.Choice(name="Live Fleet - On Ground", value="fleet_live_on_ground"),
            app_commands.Choice(name="Live Fleet - Stopped", value="fleet_live_stopped"),
            app_commands.Choice(name="Stopped Fleet (GET /fleet/stopped)", value="fleet_stopped"),
            app_commands.Choice(name="Fleet Schedules (GET /fleet/schedules)", value="fleet_schedules"),
            app_commands.Choice(name="Aircraft Detail (GET /fleet/aircraft/{id})", value="fleet_aircraft"),
            app_commands.Choice(name="Aircraft Schedules (GET /fleet/aircraft/{id}/schedules)", value="fleet_aircraft_schedules"),
            app_commands.Choice(name="Flight Route (GET /flights/{id}/route)", value="flight_route"),
            app_commands.Choice(name="Flight Plan (GET /flights/{id}/flightplan)", value="flight_plan"),
            app_commands.Choice(name="Pilot Lookup (GET /pilots/{id})", value="pilot_lookup"),
            app_commands.Choice(name="Pilot Flights (GET /pilots/{if_uid}/flights)", value="pilot_flights"),
            app_commands.Choice(name="Aircraft Catalog (GET /aircraft/catalog)", value="aircraft_catalog"),
        ],
        mode=[
            app_commands.Choice(name="Raw JSON", value="raw"),
            app_commands.Choice(name="Interpreter", value="interpreter"),
        ],
    )
    async def oryxgate_test(
        self,
        interaction: discord.Interaction,
        endpoint: app_commands.Choice[str],
        mode: app_commands.Choice[str],
        target: Optional[str] = None,
    ) -> None:
        log.info(
            "[ORYXGATE-DEBUG] /oryxgate-test invoked by user=%s (%s) guild=%s channel=%s endpoint=%s mode=%s target=%s",
            interaction.user,
            interaction.user.id,
            interaction.guild_id,
            interaction.channel_id,
            endpoint.value,
            mode.value,
            target,
        )
        await interaction.response.defer(ephemeral=False, thinking=True)
        self._log_runtime_wiring(f"cmd:{endpoint.value}")

        manager = self._get_manager()
        if manager is None:
            log.warning("[ORYXGATE-DEBUG] Aborting /oryxgate-test: bot.oryxgate_manager is None")
            await interaction.followup.send("❌ `oryxgate_manager` is not initialized on this bot.", ephemeral=False)
            return

        if endpoint.value != "health" and not manager.is_configured:
            log.warning(
                "[ORYXGATE-DEBUG] Aborting /oryxgate-test: ORYXGATE_API_TOKEN missing (base_url=%s)",
                manager.base_url,
            )
            await interaction.followup.send(
                "❌ `ORYXGATE_API_TOKEN` is not set in `.env`. Add it and restart the bot.",
                ephemeral=False,
            )
            return

        started = time.monotonic()
        try:
            log.info("[ORYXGATE-DEBUG] Calling manager for endpoint=%s target=%s ...", endpoint.value, target)
            payload, resolved_target = await self._fetch_endpoint(manager, endpoint.value, target=target)
            elapsed_ms = (time.monotonic() - started) * 1000.0
            log.info("[ORYXGATE-DEBUG] Resolved target=%s for endpoint=%s", resolved_target, endpoint.value)
            self._log_payload_summary(endpoint.value, payload, elapsed_ms)
        except OryxGateError as exc:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            log.warning(
                "[ORYXGATE-DEBUG] OryxGateError on endpoint=%s elapsed_ms=%.1f status=%s code=%s request_id=%s err=%s",
                endpoint.value,
                elapsed_ms,
                exc.status_code,
                exc.code,
                exc.request_id,
                exc,
            )
            await interaction.followup.send(
                f"❌ **OryxGate Error** (`{exc.code or 'ERROR'}`, status `{exc.status_code}`"
                f"{f', req `{exc.request_id}`' if exc.request_id else ''}):\n{exc}",
                ephemeral=False,
            )
            return
        except Exception as exc:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            log.exception(
                "[ORYXGATE-DEBUG] Unexpected error on endpoint=%s elapsed_ms=%.1f",
                endpoint.value,
                elapsed_ms,
            )
            await interaction.followup.send(f"❌ Unexpected error: `{exc}`", ephemeral=False)
            return

        if mode.value == "raw":
            formatted = json.dumps(payload, indent=2, default=str)
            meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
            header = (
                f"**Raw OryxGate Response** (`{endpoint.value}`)\n"
                f"cached=`{meta.get('cached')}` · age=`{meta.get('cache_age_seconds')}s` · req=`{meta.get('request_id')}`"
            )
            chunks = _chunk_text(formatted, RAW_CHUNK_LIMIT)
            log.info(
                "[ORYXGATE-DEBUG] Sending raw response: bytes=%d chunks=%d",
                len(formatted),
                len(chunks),
            )
            if len(chunks) == 1:
                await interaction.followup.send(f"{header}\n```json\n{chunks[0]}\n```", ephemeral=False)
            else:
                view = OryxGateRawPaginatorView(header, chunks, interaction.user.id)
                buf = io.BytesIO(formatted.encode("utf-8"))
                file = discord.File(buf, filename=f"oryxgate_{endpoint.value}.json")
                await interaction.followup.send(
                    content=view.current_content(),
                    view=view,
                    file=file,
                    ephemeral=False,
                )
            return

        try:
            embeds = self._interpret_response(endpoint.value, payload)
        except Exception as exc:
            log.exception("[ORYXGATE-DEBUG] Interpreter failed for endpoint=%s", endpoint.value)
            await interaction.followup.send(f"❌ Interpreter error: `{exc}`", ephemeral=False)
            return

        log.info("[ORYXGATE-DEBUG] Sending interpreted response: embed_pages=%d", len(embeds))
        if len(embeds) == 1:
            await interaction.followup.send(embed=embeds[0], ephemeral=False)
        else:
            view = OryxGateEmbedPaginatorView(embeds, interaction.user.id)
            await interaction.followup.send(embed=embeds[0], view=view, ephemeral=False)


async def setup(bot: commands.Bot) -> None:
    cog = OryxGateTestCog(bot)
    cog._log_runtime_wiring("cog_load")
    await bot.add_cog(cog)
