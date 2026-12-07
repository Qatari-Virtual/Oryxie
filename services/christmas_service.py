"""Domain service for QRV Christmas Operations 2026."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from api.if_live_manager import (
    IFLiveError,
    IFLiveNotFoundError,
    IFLiveRateLimitError,
    IFScheduleRequest,
    PersistentAircraftVisibility,
    PersistentFlightCrewMemberRole,
    PersistentFlightType,
    RequestPriority,
    ScheduledFlightStatus,
    if_live_context,
)
from cogs.airline_hubs import (
    CARGO_REGISTRATIONS,
    RETIRED_REGISTRATIONS,
    airline_name_for_registration,
    is_cargo_registration,
)

log = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = os.path.join("assets", "christmas_2026_config.json")
FLEET_FRAMES_PATH = os.path.join("assets", "fleet_frames.json")
HANGAR_LOCATION_TTL_SECONDS = 21600.0
MAX_ON_DEMAND_POS_PROBES = 4
MAX_ON_DEMAND_HANGAR_PROBES = 2
DEFAULT_CHRISTMAS_MULTIPLIER = "300000"
DEFAULT_CHRISTMAS_MULTIPLIER_LABEL = "3x"
MULTIPLIER_LABELS = {
    "100000": "1x",
    "150000": "1.5x",
    "200000": "2x",
    "300000": "3x",
}
CHMS_FLIGHTNUM_RE = re.compile(
    r"^([A-Z0-9-]+)\s+CHMS\s+(XMAS-\d+)\s+L([12])$",
    re.IGNORECASE,
)
TERMINAL_SCHEDULE_STATUSES = {
    int(ScheduledFlightStatus.CANCELLED),
    int(ScheduledFlightStatus.ARRIVED),
}
AIRCRAFT_DISPLAY_NAMES = {
    "A388": "Airbus A380-800",
    "B77W": "Boeing 777-300ER",
    "B77L": "Boeing 777-200LR",
    "A35K": "Airbus A350-1000",
    "A359": "Airbus A350-900",
    "A333": "Airbus A330-300",
    "B788": "Boeing 787-8",
    "B787": "Boeing 787-8",
    "B789": "Boeing 787-9",
}


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _strip_reg(registration: str) -> str:
    return str(registration or "").strip().upper().replace("-", "")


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


def _schedule_status(schedule: Any) -> Optional[int]:
    try:
        raw = _get(schedule, "status")
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _crew_user_id(member: Any) -> str:
    for key in ("userId", "user_id", "ifuserid", "id"):
        val = _get(member, key)
        if val not in (None, ""):
            return str(val).strip()
    return ""


def _crew_role(member: Any) -> Optional[int]:
    try:
        raw = _get(member, "role")
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


class ChristmasService:
    """Handles dispatch eligibility, IF Live scheduling, `/cpsc` PIREPs, and Ticket rewards."""

    DEFAULT_EVENT_NAME = "christmas_2026"
    DEFAULT_TICKET_CURRENCY = "ChristmasTickets"
    DEFAULT_COOKIE_CURRENCY = "Cookies"
    TOKEN_OWNER_ID = 1

    def __init__(self, bot: Any, config_path: str = DEFAULT_CONFIG_PATH):
        self.bot = bot
        self.config_path = config_path
        self._config_cache: Optional[Dict[str, Any]] = None
        self._fleet_frames_cache: Optional[Dict[str, Dict[str, Any]]] = None
        self._dispatch_lock = asyncio.Lock()
        self._hangar_location_cache: Dict[str, Tuple[float, str]] = {}

    def load_config(self, force_reload: bool = False) -> Dict[str, Any]:
        """Load Christmas 2026 operational config from JSON."""
        if self._config_cache is not None and not force_reload:
            return self._config_cache
        try:
            with open(self.config_path, "r", encoding="utf-8") as handle:
                self._config_cache = json.load(handle)
        except Exception as exc:
            log.error("Failed to load %s: %s", self.config_path, exc)
            self._config_cache = {}
        return self._config_cache

    def _load_fleet_frames(self) -> Dict[str, Dict[str, Any]]:
        if self._fleet_frames_cache is not None:
            return self._fleet_frames_cache
        try:
            if os.path.exists(FLEET_FRAMES_PATH):
                with open(FLEET_FRAMES_PATH, "r", encoding="utf-8") as handle:
                    raw = json.load(handle)
                self._fleet_frames_cache = {
                    _strip_reg(reg): {**meta, "registration": str(reg).strip().upper()}
                    for reg, meta in (raw or {}).items()
                }
                return self._fleet_frames_cache
        except Exception as exc:
            log.warning("Could not load %s: %s", FLEET_FRAMES_PATH, exc)
        self._fleet_frames_cache = {}
        return self._fleet_frames_cache

    @staticmethod
    def format_flight_num(registration: str, dispatch_code: str, leg_number: int) -> str:
        """Build the CrewCenter flightnum string: `{reg} CHMS {dispatch_code} L{leg}`."""
        reg = str(registration or "").strip().upper()
        code = str(dispatch_code or "").strip().upper()
        return f"{reg} CHMS {code} L{int(leg_number)}"

    @staticmethod
    def parse_christmas_flightnum(flight_num: str) -> Optional[Tuple[str, str, int]]:
        """Parse `{reg} CHMS {dispatch_code} L{1|2}` into (registration, code, leg_number)."""
        match = CHMS_FLIGHTNUM_RE.match(str(flight_num or "").strip())
        if not match:
            return None
        reg, code, leg = match.groups()
        return reg.upper(), code.upper(), int(leg)

    @staticmethod
    def split_duration_minutes(total_minutes: int, dual_pilot: bool) -> Tuple[int, int]:
        """Split total minutes 50/50 for dual-pilot flights; odd minute goes to Pilot 1."""
        mins = max(0, int(total_minutes))
        if not dual_pilot:
            return mins, 0
        half = mins // 2
        p1 = half + (mins % 2)
        p2 = half
        return p1, p2

    @staticmethod
    def split_tickets(total_tickets: int, dual_pilot: bool) -> Tuple[int, int]:
        """Split ChristmasTickets 50/50; odd remainder goes to Pilot 1 (`ceil` / `floor`)."""
        total = max(0, int(total_tickets))
        if not dual_pilot:
            return total, 0
        p1 = (total + 1) // 2
        p2 = total // 2
        return p1, p2

    @staticmethod
    def format_hhmm(minutes: int) -> str:
        hrs, mins = divmod(max(0, int(minutes)), 60)
        return f"{hrs:02d}:{mins:02d}"

    @staticmethod
    def parse_hhmm_to_minutes(duration_str: str) -> Optional[int]:
        raw = str(duration_str or "").strip()
        if ":" not in raw:
            return None
        try:
            h_str, m_str = raw.split(":", 1)
            hours = int(h_str)
            minutes = int(m_str)
            if hours < 0 or minutes < 0 or minutes >= 60:
                return None
            return hours * 60 + minutes
        except ValueError:
            return None

    def _event_name(self) -> str:
        return str(self.load_config().get("event_name") or self.DEFAULT_EVENT_NAME)

    def _ticket_currency(self) -> str:
        return str(self.load_config().get("ticket_currency_name") or self.DEFAULT_TICKET_CURRENCY)

    def _cookie_currency(self) -> str:
        return str(self.load_config().get("cookie_currency_name") or self.DEFAULT_COOKIE_CURRENCY)

    def _hub_icao(self) -> str:
        return str(self.load_config().get("hub_icao") or "OTHH").strip().upper()

    def _org_id(self) -> str:
        return os.getenv("IF_ORGANIZATION_ID", "").strip()

    def _hub_coordinates(self) -> Tuple[float, float]:
        hub = self._hub_icao()
        flightdata = getattr(self.bot, "flightdata", None)
        if flightdata is not None:
            airport = flightdata.get_airport_data(hub)
            if airport:
                try:
                    return float(airport["latitude_deg"]), float(airport["longitude_deg"])
                except (KeyError, TypeError, ValueError):
                    pass
        coords = self.load_config().get("hub_coords") or {}
        return float(coords.get("latitude", 25.2731)), float(coords.get("longitude", 51.6081))

    def _canonical_icao(self, icao: str) -> str:
        cfg = self.load_config()
        caps = cfg.get("aircraft_capacities") or {}
        norm = str(icao or "").strip().upper()
        if norm in caps:
            return norm
        alias = str((cfg.get("icao_aliases") or {}).get(norm) or "").strip().upper()
        if alias in caps:
            return alias
        return norm

    def is_eligible_qr_passenger_frame(
        self,
        registration: str,
        icao: str = "",
        livery_name: str = "",
        model_name: str = "",
    ) -> Tuple[bool, Optional[str], int]:
        """Validate whether a frame is an eligible Qatar Airways passenger aircraft."""
        cfg = self.load_config()
        reg_upper = str(registration or "").strip().upper()
        reg_key = _strip_reg(reg_upper)
        if not reg_key:
            return False, None, 0

        excluded_keys = {_strip_reg(r) for r in (cfg.get("excluded_registrations") or ())}
        excluded_keys.update(_strip_reg(r) for r in CARGO_REGISTRATIONS)
        excluded_keys.update(_strip_reg(r) for r in RETIRED_REGISTRATIONS)
        if reg_key in excluded_keys or is_cargo_registration(reg_upper) or is_cargo_registration(reg_key):
            return False, None, 0

        if (
            airline_name_for_registration(reg_upper) != "Qatar Airways"
            or airline_name_for_registration(reg_key) != "Qatar Airways"
        ):
            return False, None, 0

        frames_meta = self._load_fleet_frames()
        frame_entry = frames_meta.get(reg_key)
        if frame_entry:
            frame_livery = str(frame_entry.get("livery") or "").strip().lower()
            if frame_livery and ("cargo" in frame_livery or "qatar" not in frame_livery):
                return False, None, 0

        livery_lower = str(livery_name or "").strip().lower()
        if livery_lower and livery_lower not in ("standard", "va fleet", "unknown"):
            if "cargo" in livery_lower or "qatar" not in livery_lower:
                return False, None, 0
        elif not frame_entry and not reg_key.startswith("A7"):
            return False, None, 0

        caps = cfg.get("aircraft_capacities") or {}
        candidate_icao = str(icao or (frame_entry or {}).get("icao") or "").strip().upper()
        if not candidate_icao or candidate_icao == "XXXX":
            candidate_icao = self._infer_icao_from_model_name(model_name)

        canonical = self._canonical_icao(candidate_icao)
        capacity = int(caps.get(canonical) or 0)
        if capacity <= 0:
            return False, None, 0

        return True, canonical, capacity

    @staticmethod
    def _infer_icao_from_model_name(model_name: str) -> str:
        text = str(model_name or "").upper()
        if "380" in text:
            return "A388"
        if "777-300" in text or "77W" in text:
            return "B77W"
        if "350-1000" in text or "A35K" in text:
            return "A35K"
        if "350-900" in text or "A359" in text:
            return "A359"
        if "330-300" in text or "A333" in text:
            return "A333"
        if "777-200LR" in text or "B77L" in text:
            return "B77L"
        if "787-8" in text or "B788" in text or "B787" in text:
            return "B788"
        if "321NEO" in text or "A21N" in text:
            return "A21N"
        if "321" in text:
            return "A321"
        if "320" in text:
            return "A320"
        return ""

    async def resolve_pilot_by_discord_id(
        self,
        discord_id: int,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Look up active pilot by Discord ID and resolve missing ifuserid from IFC if needed."""
        pilots_model = getattr(self.bot, "pilots_model", None)
        if pilots_model is None:
            return None, "Pilot database is unavailable."

        pilot = await pilots_model.get_pilot_by_discord_id(str(discord_id))
        if not pilot:
            return None, "No active CrewCenter pilot profile is linked to your Discord account."

        if_user_id = str(pilot.get("ifuserid") or "").strip()
        if not if_user_id:
            ifc_url = str(pilot.get("ifc") or "").strip()
            match = re.search(r"/u/([^/?#]+)", ifc_url, re.IGNORECASE)
            if_api = getattr(self.bot, "if_api_manager", None)
            if match and if_api is not None and hasattr(if_api, "get_user_by_ifc_username"):
                username = match.group(1).strip()
                try:
                    profile = await if_api.get_user_by_ifc_username(username)
                    result = (profile or {}).get("result") or {}
                    resolved = str(result.get("userId") or "").strip()
                    if resolved:
                        await pilots_model.update_ifuserid_by_id(pilot["id"], resolved)
                        pilot["ifuserid"] = resolved
                        if_user_id = resolved
                except Exception as exc:
                    log.warning("Failed resolving ifuserid for %s: %s", username, exc)

        if not if_user_id:
            return None, "Your pilot profile has no Infinite Flight User ID linked. Contact staff."

        return pilot, None

    async def resolve_copilot_by_callsign(
        self,
        callsign_input: str,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Resolve an optional co-pilot by callsign or numeric digits (e.g. 133 -> QRV133)."""
        pilots_model = getattr(self.bot, "pilots_model", None)
        if pilots_model is None:
            return None, "Pilot database is unavailable."

        raw = str(callsign_input or "").strip().upper()
        if not raw:
            return None, "Please provide a valid co-pilot callsign."

        callsign = f"QRV{raw.zfill(3)}" if raw.isdigit() else raw
        pilot = await pilots_model.get_pilot_by_callsign(callsign)
        if not pilot:
            return None, f"No active pilot found with callsign `{callsign}`."
        if not str(pilot.get("ifuserid") or "").strip():
            return None, f"Co-pilot `{callsign}` does not have an Infinite Flight User ID linked."
        return pilot, None

    async def get_pool_summary(self) -> Dict[str, Any]:
        """Return pool counters, board stats, and top Ticket holders."""
        cfg = self.load_config()
        target_pax = int(cfg.get("target_pax") or 5000)
        pool = await self.bot.christmas_model.get_pool_summary(target_pax)
        stats = await self.bot.christmas_model.get_board_stats()
        recent_dispatches = await self.bot.christmas_model.get_recent_dispatches(limit=3)
        top_holders = await self.bot.event_transaction_model.get_strict_top_holders(
            limit=5,
            event_name=self._event_name(),
            currency_name=self._ticket_currency(),
        )
        return {
            **pool,
            **stats,
            "recent_dispatches": recent_dispatches,
            "top_holders": top_holders,
            "west_min_ratio": float(cfg.get("west_min_pool_ratio") or 0.90),
        }

    @staticmethod
    def _is_hangared_aircraft(ac: Any) -> bool:
        vis = _get(ac, "visibility", None)
        active_slot = _get(ac, "is_fleet_active_slot", True)
        try:
            is_hangar_vis = vis is not None and int(vis) == int(PersistentAircraftVisibility.HANGARED)
        except (TypeError, ValueError):
            is_hangar_vis = False
        return is_hangar_vis or (active_slot is False)

    @staticmethod
    def _infer_hub_from_schedules(schedules: List[Any], hub_icao: str) -> Optional[bool]:
        """Infer whether an aircraft is at hub_icao using existing org schedules (0 extra API calls)."""
        hub = str(hub_icao or "OTHH").strip().upper()
        arrived = [
            s for s in (schedules or [])
            if _schedule_status(s) == int(ScheduledFlightStatus.ARRIVED)
        ]
        if arrived:
            def _arr_sort_key(s: Any) -> Tuple[str, int]:
                ts = str(_get(s, "actual_arrival_utc") or _get(s, "created_at") or "")
                try:
                    seq = int(_get(s, "sequence", 0) or 0)
                except (TypeError, ValueError):
                    seq = 0
                return (ts, seq)

            latest = max(arrived, key=_arr_sort_key)
            dest = str(_get(latest, "destination_icao") or "").strip().upper()
            if dest:
                return dest == hub

        non_terminal = [
            s for s in (schedules or [])
            if _schedule_status(s) not in TERMINAL_SCHEDULE_STATUSES
        ]
        if non_terminal:
            first_orig = str(_get(non_terminal[0], "origin_icao") or "").strip().upper()
            if first_orig:
                return first_orig == hub

        return None

    async def get_dispatchable_frames_at_hub(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """List eligible QR passenger frames parked OR hangared at OTHH without crewed schedules ahead.

        Reads the warm LiveFleetService snapshot / disk baseline first (0 IF v3 calls) and bounds
        any cold-start / missing-position probes tightly to prevent 429 rate-limit bursts.
        """
        manager = getattr(self.bot, "if_live_manager", None)
        org_id = self._org_id()
        if manager is None or not org_id:
            return [], "Infinite Flight Live is not configured or unavailable."

        active_legs = await self.bot.christmas_model.get_active_legs()
        locked_regs = {_strip_reg(leg.get("registration")) for leg in active_legs}
        hub_icao = self._hub_icao()
        hub_lat, hub_lon = self._hub_coordinates()
        radius_nm = float(self.load_config().get("hub_parked_radius_nm") or 10.0)
        db_fleet_svc = getattr(self.bot, "fleet_service", None)
        live_fleet_svc = getattr(manager, "fleet_service", None)

        # Path A: Use warm LiveFleetSnapshot (<5m) with 0 IF v3 calls
        cached_snap = getattr(live_fleet_svc, "_cached_snapshot", None) if live_fleet_svc is not None else None
        cached_at = float(getattr(live_fleet_svc, "_snapshot_created_at", 0.0) or 0.0) if live_fleet_svc is not None else 0.0
        if cached_snap is not None and cached_at > 0.0 and (time.monotonic() - cached_at) < 300.0:
            snapshot = cached_snap
            if isinstance(snapshot, (list, tuple, set)):
                fleet_list = list(snapshot)
            elif isinstance(getattr(snapshot, "aircraft_by_id", None), dict) and snapshot.aircraft_by_id:
                fleet_list = list(snapshot.aircraft_by_id.values())
            else:
                fleet_list = list(getattr(snapshot, "fleet_list", None) or [])
            if db_fleet_svc is not None and fleet_list:
                await db_fleet_svc.enrich_fleet(fleet_list)
            frames = self._filter_snapshot_frames_at_hub(
                fleet_list, locked_regs, hub_lat, hub_lon, radius_nm, hub_icao=hub_icao
            )
            if frames:
                return frames, None

        # Path B: Shared org_aircraft + org_schedules with strictly bounded sequential position/hangar probes
        can_targeted = (
            live_fleet_svc is not None
            and hasattr(live_fleet_svc, "_get_fleet_list")
            and hasattr(live_fleet_svc, "_get_organization_schedules")
        )
        if can_targeted:
            try:
                with if_live_context("Christmas.dispatch_frames", RequestPriority.HIGH):
                    async with await manager.get_client(
                        self.TOKEN_OWNER_ID,
                        caller="Christmas.dispatch_frames",
                        priority=RequestPriority.HIGH,
                    ) as client:
                        fleet_list = list(await live_fleet_svc._get_fleet_list(client, org_id) or [])
                        schedules_list = list(await live_fleet_svc._get_organization_schedules(client, org_id) or [])
                        if db_fleet_svc is not None and fleet_list:
                            await db_fleet_svc.enrich_fleet(fleet_list)

                        schedules_by_ac: Dict[str, List[Any]] = {}
                        for sch in schedules_list:
                            aid = str(_get(sch, "aircraft_id") or "")
                            if aid:
                                schedules_by_ac.setdefault(aid, []).append(sch)

                        visible_candidates: List[Tuple[Any, str, str, str, str, int, str, str, int, Optional[bool]]] = []
                        hangar_unknown: List[Tuple[Any, str, str, str, str, int, str, str, int]] = []
                        eligible_frames: List[Dict[str, Any]] = []

                        v3_positions = getattr(live_fleet_svc, "_v3_positions", {}) or {}
                        v3_ts = getattr(live_fleet_svc, "_v3_position_timestamps", {}) or {}
                        snap_by_id = getattr(cached_snap, "aircraft_by_id", None) or {} if cached_snap is not None else {}
                        now_m = time.monotonic()

                        for ac in fleet_list:
                            reg = str(_get(ac, "registration", "") or "").strip().upper()
                            if not reg or _strip_reg(reg) in locked_regs:
                                continue
                            if int(_get(ac, "status", 0) or 0) != 0:
                                continue

                            org_ac_id = str(_get(ac, "id") or _get(ac, "aircraft_id") or "")
                            if not org_ac_id:
                                continue

                            ac_schedules = schedules_by_ac.get(org_ac_id, [])
                            non_terminal = [
                                s for s in ac_schedules if _schedule_status(s) not in TERMINAL_SCHEDULE_STATUSES
                            ]
                            if any(_get(s, "crew", []) for s in non_terminal):
                                continue

                            db_ac = _get(ac, "db_aircraft") or {}
                            db_icao = str(db_ac.get("icao") or "")
                            livery_name = str(_get(ac, "livery_name") or db_ac.get("liveryname") or "")
                            model_name = str(_get(ac, "model") or db_ac.get("name") or "")
                            ok, canonical_icao, capacity = self.is_eligible_qr_passenger_frame(
                                registration=reg,
                                icao=db_icao,
                                livery_name=livery_name,
                                model_name=model_name,
                            )
                            if not ok or not canonical_icao:
                                continue

                            content_ac_id = str(_get(ac, "content_aircraft_id") or "")
                            if not content_ac_id:
                                raw_ac_id = str(_get(ac, "aircraft_id") or "")
                                if raw_ac_id and raw_ac_id != org_ac_id:
                                    content_ac_id = raw_ac_id

                            if self._is_hangared_aircraft(ac):
                                inferred = self._infer_hub_from_schedules(ac_schedules, hub_icao)
                                cached_hangar = self._hangar_location_cache.get(org_ac_id)
                                cached_airport = (
                                    cached_hangar[1]
                                    if cached_hangar and (now_m - cached_hangar[0]) < HANGAR_LOCATION_TTL_SECONDS
                                    else ""
                                )
                                if inferred is True or cached_airport == hub_icao:
                                    eligible_frames.append({
                                        "if_org_aircraft_id": org_ac_id,
                                        "content_aircraft_id": content_ac_id,
                                        "registration": reg,
                                        "icao": canonical_icao,
                                        "model": model_name or canonical_icao,
                                        "livery_name": livery_name or "Qatar Airways",
                                        "capacity": capacity,
                                        "distance_nm": 0.0,
                                        "uncrewed_schedules_count": len(non_terminal),
                                    })
                                elif inferred is None and not cached_airport:
                                    hangar_unknown.append((
                                        ac, org_ac_id, content_ac_id, reg, canonical_icao,
                                        capacity, model_name, livery_name, len(non_terminal),
                                    ))
                                continue

                            snap_ac = snap_by_id.get(org_ac_id)
                            if snap_ac is not None and (_get(snap_ac, "is_stopped", False) or _get(snap_ac, "is_actively_flying", False)):
                                continue

                            inferred_hub = self._infer_hub_from_schedules(ac_schedules, hub_icao)
                            visible_candidates.append((
                                ac, org_ac_id, content_ac_id, reg, canonical_icao,
                                capacity, model_name, livery_name, len(non_terminal), inferred_hub,
                            ))

                        # Prioritize visible frames likely at OTHH first so missing-position probes hit OTHH frames first
                        visible_candidates.sort(key=lambda item: (0 if item[9] is True else (2 if item[9] is False else 1), item[3]))

                        cooldown_active = bool(hasattr(manager, "cooldown_remaining_seconds") and manager.cooldown_remaining_seconds() > 0)
                        pos_probes_used = 0
                        hangar_probes_used = 0
                        pos_by_id: Dict[str, Any] = {}

                        for item in visible_candidates:
                            aid = item[1]
                            cached_p = v3_positions.get(aid)
                            if cached_p is not None and (now_m - float(v3_ts.get(aid, 0.0))) < 300.0:
                                pos_by_id[aid] = cached_p
                                continue
                            snap_ac = snap_by_id.get(aid)
                            if snap_ac is not None and not _get(snap_ac, "position_stale", False):
                                try:
                                    s_lat = float(_get(snap_ac, "latitude"))
                                    s_lon = float(_get(snap_ac, "longitude"))
                                    if abs(s_lat) > 0.001 or abs(s_lon) > 0.001:
                                        pos_by_id[aid] = {
                                            "state": int(_get(snap_ac, "persistence_state", 1) or 1),
                                            "is_on_ground": bool(_get(snap_ac, "is_on_ground", False)),
                                            "latitude": s_lat,
                                            "longitude": s_lon,
                                        }
                                        continue
                                except (TypeError, ValueError):
                                    pass

                            if cooldown_active or pos_probes_used >= MAX_ON_DEMAND_POS_PROBES:
                                if cached_p is not None:
                                    pos_by_id[aid] = cached_p
                                elif item[9] is True and snap_ac is None:
                                    # Only infer when neither v3 cache nor snapshot has stale contradictions
                                    eligible_frames.append({
                                        "if_org_aircraft_id": aid,
                                        "content_aircraft_id": item[2],
                                        "registration": item[3],
                                        "icao": item[4],
                                        "model": item[6] or item[4],
                                        "livery_name": item[7] or "Qatar Airways",
                                        "capacity": item[5],
                                        "distance_nm": 0.0,
                                        "uncrewed_schedules_count": item[8],
                                    })
                                continue

                            try:
                                pos = await client.get_aircraft_position(aid)
                                pos_probes_used += 1
                                v3_positions[aid] = pos
                                v3_ts[aid] = time.monotonic()
                                pos_by_id[aid] = pos
                            except IFLiveRateLimitError:
                                cooldown_active = True
                                if cached_p is not None:
                                    pos_by_id[aid] = cached_p
                            except Exception:
                                if cached_p is not None:
                                    pos_by_id[aid] = cached_p

                        hangar_by_id: Dict[str, str] = {}
                        for h_item in hangar_unknown:
                            aid = h_item[1]
                            if cooldown_active or hangar_probes_used >= MAX_ON_DEMAND_HANGAR_PROBES or not hasattr(client, "list_aircraft_flights"):
                                break
                            try:
                                page = await client.list_aircraft_flights(aid, page=1, page_size=1)
                                hangar_probes_used += 1
                                items = getattr(page, "items", None) or []
                                dest = str(_get(items[0], "destinationIcao") or _get(items[0], "destination_icao") or "").strip().upper() if items else ""
                                if dest:
                                    self._hangar_location_cache[aid] = (time.monotonic(), dest)
                                hangar_by_id[aid] = dest
                            except IFLiveRateLimitError:
                                cooldown_active = True
                                break
                            except Exception:
                                break

                        for (
                            _ac, org_ac_id, content_ac_id, reg, canonical_icao,
                            capacity, model_name, livery_name, uncrewed_cnt, _inferred,
                        ) in visible_candidates:
                            pos = pos_by_id.get(org_ac_id)
                            if pos is None:
                                continue
                            state = int(_get(pos, "state", 0) or 0)
                            if state in (2, 4):  # 2=In flight, 4=Stopped
                                continue
                            if not (_get(pos, "is_on_ground", False) or state in (0, 1, 5)):
                                continue
                            try:
                                lat = float(_get(pos, "latitude"))
                                lon = float(_get(pos, "longitude"))
                            except (TypeError, ValueError):
                                continue
                            if abs(lat) <= 0.001 and abs(lon) <= 0.001:
                                continue
                            dist_nm = _haversine_nm(lat, lon, hub_lat, hub_lon)
                            if dist_nm > radius_nm:
                                continue
                            eligible_frames.append({
                                "if_org_aircraft_id": org_ac_id,
                                "content_aircraft_id": content_ac_id,
                                "registration": reg,
                                "icao": canonical_icao,
                                "model": model_name or canonical_icao,
                                "livery_name": livery_name or "Qatar Airways",
                                "capacity": capacity,
                                "distance_nm": round(dist_nm, 1),
                                "uncrewed_schedules_count": uncrewed_cnt,
                            })

                        for (
                            _ac, org_ac_id, content_ac_id, reg, canonical_icao,
                            capacity, model_name, livery_name, uncrewed_cnt,
                        ) in hangar_unknown:
                            if hangar_by_id.get(org_ac_id) == hub_icao:
                                eligible_frames.append({
                                    "if_org_aircraft_id": org_ac_id,
                                    "content_aircraft_id": content_ac_id,
                                    "registration": reg,
                                    "icao": canonical_icao,
                                    "model": model_name or canonical_icao,
                                    "livery_name": livery_name or "Qatar Airways",
                                    "capacity": capacity,
                                    "distance_nm": 0.0,
                                    "uncrewed_schedules_count": uncrewed_cnt,
                                })

                        if live_fleet_svc is not None and hasattr(live_fleet_svc, "_dirty"):
                            live_fleet_svc._dirty = True
                        eligible_frames.sort(key=lambda item: item["registration"])
                        return eligible_frames, None
            except IFLiveRateLimitError as exc:
                log.warning("IF Live rate limited loading dispatchable frames: %s", exc)
                if cached_snap is not None:
                    fallback_list = list(getattr(cached_snap, "aircraft_by_id", {}).values() or getattr(cached_snap, "fleet_list", None) or [])
                    if db_fleet_svc is not None and fallback_list:
                        await db_fleet_svc.enrich_fleet(fallback_list)
                    frames = self._filter_snapshot_frames_at_hub(
                        fallback_list, locked_regs, hub_lat, hub_lon, radius_nm, hub_icao=hub_icao
                    )
                    if frames:
                        return frames, None
                return [], f"Infinite Flight Live is temporarily rate-limited ({exc}). Please wait a moment and try again."
            except IFLiveError as exc:
                log.warning("IF Live error loading dispatchable frames: %s", exc)
                return [], f"Infinite Flight Live API error: {exc}"
            except Exception as exc:
                log.exception("Unexpected error in targeted dispatchable frames lookup")
                return [], f"Could not load Infinite Flight Live fleet: {exc}"

        # Fallback: standard get_live_fleet (e.g. mocked manager in unit tests)
        try:
            snapshot = await manager.get_live_fleet(org_id)
        except IFLiveError as exc:
            log.warning("IF Live error loading dispatchable frames: %s", exc)
            return [], f"Infinite Flight Live API error: {exc}"
        except Exception as exc:
            log.exception("Unexpected error loading dispatchable frames")
            return [], f"Could not load Infinite Flight Live fleet: {exc}"

        if isinstance(snapshot, (list, tuple, set)):
            fleet_list = list(snapshot)
        elif isinstance(getattr(snapshot, "aircraft_by_id", None), dict) and snapshot.aircraft_by_id:
            fleet_list = list(snapshot.aircraft_by_id.values())
        else:
            fleet_list = list(getattr(snapshot, "fleet_list", None) or [])

        if db_fleet_svc is not None and fleet_list:
            await db_fleet_svc.enrich_fleet(fleet_list)

        return self._filter_snapshot_frames_at_hub(
            fleet_list, locked_regs, hub_lat, hub_lon, radius_nm, hub_icao=hub_icao
        ), None

    def _filter_snapshot_frames_at_hub(
        self,
        fleet_list: List[Any],
        locked_regs: Set[str],
        hub_lat: float,
        hub_lon: float,
        radius_nm: float,
        hub_icao: str = "OTHH",
    ) -> List[Dict[str, Any]]:
        eligible_frames: List[Dict[str, Any]] = []
        now_m = time.monotonic()
        for ac in fleet_list:
            reg = str(_get(ac, "registration", "") or "").strip().upper()
            if not reg or _strip_reg(reg) in locked_regs:
                continue

            if int(_get(ac, "status", 0) or 0) != 0:
                continue
            if _get(ac, "is_stopped", False) or _get(ac, "is_actively_flying", False):
                continue

            schedules = list(_get(ac, "schedules", []) or [])
            non_terminal = [
                s for s in schedules if _schedule_status(s) not in TERMINAL_SCHEDULE_STATUSES
            ]
            if any(_get(s, "crew", []) for s in non_terminal):
                continue

            org_ac_id = str(_get(ac, "id") or _get(ac, "aircraft_id") or "")
            dist_nm: Optional[float] = None
            if _get(ac, "is_on_ground", False) or _get(ac, "is_parked", False):
                try:
                    lat = float(_get(ac, "latitude"))
                    lon = float(_get(ac, "longitude"))
                    if abs(lat) > 0.001 or abs(lon) > 0.001:
                        d = _haversine_nm(lat, lon, hub_lat, hub_lon)
                        if d <= radius_nm:
                            dist_nm = round(d, 1)
                except (TypeError, ValueError):
                    dist_nm = None

            if dist_nm is None and self._is_hangared_aircraft(ac):
                inferred = self._infer_hub_from_schedules(schedules, hub_icao)
                if inferred is True:
                    dist_nm = 0.0
                elif inferred is None and org_ac_id:
                    cached_entry = self._hangar_location_cache.get(org_ac_id)
                    if cached_entry and (now_m - cached_entry[0]) < HANGAR_LOCATION_TTL_SECONDS and cached_entry[1] == hub_icao:
                        dist_nm = 0.0

            if dist_nm is None:
                continue

            db_ac = _get(ac, "db_aircraft") or {}
            db_icao = str(db_ac.get("icao") or "")
            livery_name = str(_get(ac, "livery_name") or db_ac.get("liveryname") or "")
            model_name = str(_get(ac, "model") or db_ac.get("name") or "")

            ok, canonical_icao, capacity = self.is_eligible_qr_passenger_frame(
                registration=reg,
                icao=db_icao,
                livery_name=livery_name,
                model_name=model_name,
            )
            if not ok or not canonical_icao:
                continue

            content_ac_id = str(_get(ac, "content_aircraft_id") or "")
            if not content_ac_id:
                raw_ac_id = str(_get(ac, "aircraft_id") or "")
                if raw_ac_id and raw_ac_id != org_ac_id:
                    content_ac_id = raw_ac_id

            eligible_frames.append(
                {
                    "if_org_aircraft_id": org_ac_id,
                    "content_aircraft_id": content_ac_id,
                    "registration": reg,
                    "icao": canonical_icao,
                    "model": model_name or canonical_icao,
                    "livery_name": livery_name or "Qatar Airways",
                    "capacity": capacity,
                    "distance_nm": dist_nm,
                    "uncrewed_schedules_count": len(non_terminal),
                }
            )

        eligible_frames.sort(key=lambda item: item["registration"])
        return eligible_frames

    async def _resolve_matching_db_aircraft_ids(
        self,
        content_aircraft_id: str,
        canonical_icao: str,
        model_name: str = "",
    ) -> List[int]:
        """Resolve all CrewCenter aircraft.id values corresponding to a fleet frame."""
        matched_ids: Set[int] = set()
        fleet_service = getattr(self.bot, "fleet_service", None)
        if fleet_service is not None and content_aircraft_id:
            direct = await fleet_service.match_aircraft_by_if_id(content_aircraft_id)
            if direct and direct.get("id") is not None:
                matched_ids.add(int(direct["id"]))

        alias_icao = str((self.load_config().get("icao_aliases") or {}).get(canonical_icao) or "").upper()
        accepted_icaos = {canonical_icao.upper()}
        if alias_icao:
            accepted_icaos.add(alias_icao)

        aircraft_model = getattr(self.bot, "aircraft_model", None)
        if aircraft_model is not None:
            all_rows = await aircraft_model.get_all_aircraft()
            for row in all_rows or []:
                if row.get("id") is None:
                    continue
                livery = str(row.get("liveryname") or "").strip().lower()
                if "cargo" in livery:
                    continue
                if livery and "qatar" not in livery:
                    continue
                row_icao = str(row.get("icao") or "").strip().upper()
                row_name = str(row.get("name") or "").strip().lower()
                if row_icao in accepted_icaos:
                    matched_ids.add(int(row["id"]))
                elif canonical_icao == "A35K" and "350-1000" in row_name:
                    matched_ids.add(int(row["id"]))
                elif model_name and model_name.strip().lower() == row_name and "qatar" in livery:
                    matched_ids.add(int(row["id"]))

        return sorted(matched_ids)

    async def check_operation_and_routes(
        self,
        operation: str,
        frame: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Validate EAST/WEST pool eligibility (including 90% gate) and find matching routes."""
        op = str(operation or "").strip().upper()
        if op not in ("EAST", "WEST"):
            return {"ok": False, "error": f"Unsupported operation `{operation}`."}

        cfg = self.load_config()
        target_pax = int(cfg.get("target_pax") or 5000)
        ratio = float(cfg.get("west_min_pool_ratio") or 0.90)
        capacity = int(frame.get("capacity") or 0)
        pool = await self.bot.christmas_model.get_pool_summary(target_pax)

        if op == "WEST":
            min_required = math.ceil(ratio * capacity)
            othh_available = int(pool.get("othh_available") or 0)
            if othh_available < min_required:
                return {
                    "ok": False,
                    "error": (
                        f"⛔ **West Distribution Unavailable for {frame['registration']} ({frame['icao']})**\n"
                        f"West dispatches require at least **90%** of aircraft capacity available at `{self._hub_icao()}`.\n"
                        f"• Available at `{self._hub_icao()}`: **{othh_available:,} PAX**\n"
                        f"• Required for `{frame['icao']}` ({capacity} seats): **{min_required:,} PAX**\n\n"
                        f"Please select **🟢 East Collection** to bring more passengers into Doha first!"
                    ),
                    "pool": pool,
                }
            allocated_pax = min(capacity, othh_available)
            airports_map = cfg.get("west_airports") or {}
        else:
            east_available = int(pool.get("east_available") or 0)
            if east_available <= 0:
                return {
                    "ok": False,
                    "error": (
                        "🎯 **East Collection Target Reached**\n"
                        f"All **{target_pax:,} passengers** are already collected or currently dispatched inbound. "
                        "Switch to **🔵 West Distribution** to fly passengers onward from Doha!"
                    ),
                    "pool": pool,
                }
            allocated_pax = min(capacity, east_available)
            airports_map = cfg.get("east_airports") or {}

        aircraft_db_ids = await self._resolve_matching_db_aircraft_ids(
            content_aircraft_id=str(frame.get("content_aircraft_id") or ""),
            canonical_icao=str(frame.get("icao") or ""),
            model_name=str(frame.get("model") or ""),
        )
        route_rows = await self.bot.routes_model.find_routes_from_origin_to_destinations_for_aircraft(
            origin_icao=self._hub_icao(),
            destination_icaos=list(airports_map.keys()),
            aircraft_ids=aircraft_db_ids,
        )

        by_dest: Dict[str, Dict[str, Any]] = {}
        for row in route_rows:
            arr = str(row.get("arr") or "").strip().upper()
            if not arr or arr in by_dest:
                continue
            fltnums = [f.strip() for f in str(row.get("fltnum") or "").split(",") if f.strip()]
            outbound_flt = fltnums[0] if fltnums else ""
            return_flts = await self.bot.routes_model.find_flight_numbers_by_icao(arr, self._hub_icao())
            by_dest[arr] = {
                "icao": arr,
                "city": airports_map.get(arr, arr),
                "outbound_fltnum": outbound_flt,
                "return_fltnum": return_flts[0] if return_flts else outbound_flt,
                "duration_seconds": int(row.get("duration") or 0),
            }

        if not by_dest:
            region_word = "Eastern" if op == "EAST" else "Western"
            return {
                "ok": False,
                "error": (
                    f"❌ `{frame['registration']}` (`{frame['icao']}`) does not operate to any "
                    f"designated {region_word} airports for Christmas in our route database."
                ),
                "pool": pool,
            }

        destinations = sorted(by_dest.values(), key=lambda d: d["icao"])
        return {
            "ok": True,
            "operation": op,
            "allocated_pax": allocated_pax,
            "pool": pool,
            "destinations": destinations,
        }

    async def create_dispatch(
        self,
        pilot: Dict[str, Any],
        frame: Dict[str, Any],
        operation: str,
        destination: Dict[str, Any],
        copilot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Atomically reserve PAX, create 2 IF Live legs, and record the dispatch pair."""
        manager = getattr(self.bot, "if_live_manager", None)
        if manager is None:
            return {"ok": False, "error": "Infinite Flight Live is unavailable."}

        pilot_id = int(pilot["id"])
        pilot_if_id = str(pilot.get("ifuserid") or "").strip()
        pilot_callsign = str(pilot.get("callsign") or "PILOT")
        copilot_id = int(copilot["id"]) if copilot else None
        copilot_if_id = str(copilot.get("ifuserid") or "").strip() if copilot else None
        copilot_callsign = str(copilot.get("callsign") or "") if copilot else ""

        if copilot_id is not None and copilot_id == pilot_id:
            return {"ok": False, "error": "You cannot select yourself as your co-pilot."}
        if copilot_id is not None and not copilot_if_id:
            return {"ok": False, "error": "Selected co-pilot has no linked Infinite Flight User ID."}

        max_dispatches = int(self.load_config().get("max_active_dispatches_per_pilot") or 2)
        hub = self._hub_icao()
        dest_icao = str(destination["icao"]).strip().upper()
        reg = str(frame["registration"]).strip().upper()
        if_org_aircraft_id = str(frame["if_org_aircraft_id"])

        async with self._dispatch_lock:
            if await self.bot.christmas_model.count_active_dispatches_for_pilot(pilot_id) >= max_dispatches:
                return {
                    "ok": False,
                    "error": f"You already have the maximum of **{max_dispatches}** active Christmas dispatches.",
                }
            if (
                copilot_id is not None
                and await self.bot.christmas_model.count_active_dispatches_for_pilot(copilot_id) >= max_dispatches
            ):
                return {
                    "ok": False,
                    "error": f"Co-pilot `{copilot_callsign}` already has **{max_dispatches}** active Christmas dispatches.",
                }
            if await self.bot.christmas_model.get_active_legs_for_registration(reg):
                return {
                    "ok": False,
                    "error": f"`{reg}` was just claimed by another pilot. Please choose a different aircraft.",
                }

            recheck = await self.check_operation_and_routes(operation, frame)
            if not recheck.get("ok"):
                return {"ok": False, "error": recheck.get("error")}
            allocated_pax = int(recheck["allocated_pax"])

            dispatch_code = await self.bot.christmas_model.generate_next_dispatch_code()
            leg1_callsign = str(destination.get("outbound_fltnum") or dispatch_code).strip()
            leg2_callsign = str(destination.get("return_fltnum") or leg1_callsign).strip()

            created_ids: List[str] = []
            live_fleet_svc = getattr(manager, "fleet_service", None)
            with if_live_context("Christmas.create_dispatch", RequestPriority.HIGH):
                try:
                    async with await manager.get_client(
                        self.TOKEN_OWNER_ID,
                        caller="Christmas.create_dispatch",
                        priority=RequestPriority.HIGH,
                    ) as client:
                        live_schedules = None
                        if live_fleet_svc is not None:
                            shared_schedules = getattr(live_fleet_svc, "_schedules", None)
                            shared_at = float(getattr(live_fleet_svc, "_schedules_fetched_at", 0.0) or 0.0)
                            if shared_schedules is not None and shared_at > 0.0 and (time.monotonic() - shared_at) < 15.0:
                                live_schedules = [
                                    s for s in shared_schedules
                                    if str(_get(s, "aircraft_id") or "") == if_org_aircraft_id
                                ]
                        if live_schedules is None:
                            live_schedules = await client.list_aircraft_schedules(if_org_aircraft_id)

                        active_live = [
                            s for s in (live_schedules or [])
                            if _schedule_status(s) not in TERMINAL_SCHEDULE_STATUSES
                        ]
                        if any(_get(s, "crew", []) for s in active_live):
                            return {
                                "ok": False,
                                "error": f"`{reg}` now has an assigned crewed schedule on Infinite Flight Live.",
                            }

                        try:
                            leg1_req = IFScheduleRequest(
                                callsign=leg1_callsign,
                                flight_type=PersistentFlightType.COMMERCIAL,
                                origin_icao=hub,
                                destination_icao=dest_icao,
                                is_timeless=True,
                                briefing=f"QRV Christmas Ops 2026 | {dispatch_code} | Leg 1 ({operation})",
                            )
                            leg1_sched = await client.create_schedule(if_org_aircraft_id, leg1_req)
                            created_ids.append(str(leg1_sched.id))

                            leg2_req = IFScheduleRequest(
                                callsign=leg2_callsign,
                                flight_type=PersistentFlightType.COMMERCIAL,
                                origin_icao=dest_icao,
                                destination_icao=hub,
                                is_timeless=True,
                                briefing=f"QRV Christmas Ops 2026 | {dispatch_code} | Leg 2 ({operation})",
                            )
                            leg2_sched = await client.create_schedule(if_org_aircraft_id, leg2_req)
                            created_ids.append(str(leg2_sched.id))

                            await client.reorder_schedules(if_org_aircraft_id, str(leg1_sched.id), after_id=None)
                            await client.reorder_schedules(
                                if_org_aircraft_id,
                                str(leg2_sched.id),
                                after_id=str(leg1_sched.id),
                            )

                            await client.assign_crew(
                                str(leg1_sched.id),
                                pilot_if_id,
                                int(PersistentFlightCrewMemberRole.CAPTAIN),
                            )
                            await client.assign_crew(
                                str(leg2_sched.id),
                                pilot_if_id,
                                int(PersistentFlightCrewMemberRole.CAPTAIN),
                            )
                            if copilot_if_id:
                                await client.assign_crew(
                                    str(leg1_sched.id),
                                    copilot_if_id,
                                    int(PersistentFlightCrewMemberRole.FIRST_OFFICER),
                                )
                                await client.assign_crew(
                                    str(leg2_sched.id),
                                    copilot_if_id,
                                    int(PersistentFlightCrewMemberRole.FIRST_OFFICER),
                                )

                            pair = await self.bot.christmas_model.create_dispatch_pair(
                                operation_type=operation,
                                registration=reg,
                                destination_icao=dest_icao,
                                allocated_pax=allocated_pax,
                                leg1_schedule_id=str(leg1_sched.id),
                                leg2_schedule_id=str(leg2_sched.id),
                                pilot_id=pilot_id,
                                copilot_id=copilot_id,
                                dispatch_code=dispatch_code,
                            )
                        except Exception as exc:
                            log.exception("Failed creating Christmas dispatch %s on %s", dispatch_code, reg)
                            for sched_id in reversed(created_ids):
                                try:
                                    await client.delete_schedule(sched_id)
                                except Exception:
                                    log.warning("Cleanup delete_schedule failed for %s", sched_id)
                            return {"ok": False, "error": f"Could not create dispatch: {exc}"}
                except IFLiveRateLimitError as exc:
                    return {"ok": False, "error": f"Infinite Flight Live is rate-limited right now: {exc}"}

        ticket_per_pax = int(self.load_config().get("ticket_per_pax") or 1)
        ticket_reward = allocated_pax * ticket_per_pax

        simbrief_leg1 = self._build_simbrief_link(hub, dest_icao, frame["icao"], pilot_callsign, leg1_callsign)
        simbrief_leg2 = self._build_simbrief_link(dest_icao, hub, frame["icao"], pilot_callsign, leg2_callsign)
        flightaware_leg1 = self._build_flightaware_link(hub, dest_icao)
        flightaware_leg2 = self._build_flightaware_link(dest_icao, hub)

        return {
            "ok": True,
            "dispatch_code": pair["dispatch_code"],
            "operation": operation,
            "registration": reg,
            "aircraft_icao": frame["icao"],
            "aircraft_model": frame.get("model") or frame["icao"],
            "hub_icao": hub,
            "destination_icao": dest_icao,
            "destination_city": destination.get("city") or dest_icao,
            "allocated_pax": allocated_pax,
            "ticket_reward": ticket_reward,
            "leg1_schedule_id": str(leg1_sched.id),
            "leg2_schedule_id": str(leg2_sched.id),
            "leg1_callsign": leg1_callsign,
            "leg2_callsign": leg2_callsign,
            "simbrief_leg1": simbrief_leg1,
            "simbrief_leg2": simbrief_leg2,
            "flightaware_leg1": flightaware_leg1,
            "flightaware_leg2": flightaware_leg2,
        }

    def _build_simbrief_link(
        self,
        origin: str,
        destination: str,
        aircraft_icao: str,
        callsign: str,
        flight_number: Optional[str] = None,
    ) -> Optional[str]:
        simbrief = getattr(self.bot, "simbrief_service", None)
        if simbrief is None:
            return None
        sb_type = "B788" if aircraft_icao == "B787" else aircraft_icao
        return simbrief.generate_dispatch_link(
            origin=origin,
            destination=destination,
            aircraft_type=sb_type,
            callsign=callsign,
            flight_number=flight_number,
        )

    def _build_flightaware_link(self, origin: str, destination: str) -> Optional[str]:
        simbrief = getattr(self.bot, "simbrief_service", None)
        if simbrief is None or not hasattr(simbrief, "generate_flightaware_link"):
            return None
        return simbrief.generate_flightaware_link(origin=origin, destination=destination)

    async def _render_boarding_pass(self, **kwargs: Any) -> Optional[bytes]:
        bp_service = getattr(self.bot, "boarding_pass_service", None)
        if bp_service is None:
            return None
        try:
            return await bp_service.render_boarding_pass(kwargs)
        except Exception as exc:
            log.warning("Boarding pass rendering failed: %s", exc)
            return None

    async def claim_open_return_leg(
        self,
        pilot: Dict[str, Any],
        schedule_id: str,
    ) -> Dict[str, Any]:
        """Claim an OPEN Leg 2 return flight for the given pilot."""
        manager = getattr(self.bot, "if_live_manager", None)
        if manager is None:
            return {"ok": False, "error": "Infinite Flight Live is unavailable."}

        pilot_id = int(pilot["id"])
        pilot_if_id = str(pilot.get("ifuserid") or "").strip()
        pilot_callsign = str(pilot.get("callsign") or "PILOT")
        max_dispatches = int(self.load_config().get("max_active_dispatches_per_pilot") or 2)

        async with self._dispatch_lock:
            if await self.bot.christmas_model.count_active_dispatches_for_pilot(pilot_id) >= max_dispatches:
                return {
                    "ok": False,
                    "error": f"You already have the maximum of **{max_dispatches}** active Christmas dispatches.",
                }

            leg = await self.bot.christmas_model.get_leg_by_schedule_id(schedule_id)
            if not leg or leg.get("status") != "OPEN":
                return {"ok": False, "error": "That open return leg is no longer available."}

            with if_live_context("Christmas.claim_open_return", RequestPriority.HIGH):
                try:
                    async with await manager.get_client(
                        self.TOKEN_OWNER_ID,
                        caller="Christmas.claim_open_return",
                        priority=RequestPriority.HIGH,
                    ) as client:
                        await client.assign_crew(
                            str(schedule_id),
                            pilot_if_id,
                            int(PersistentFlightCrewMemberRole.CAPTAIN),
                        )
                        claimed = await self.bot.christmas_model.claim_open_leg(schedule_id, pilot_id)
                        if not claimed:
                            try:
                                await client.remove_crew(str(schedule_id), pilot_if_id)
                            except Exception:
                                log.warning("Rollback remove_crew failed for open leg %s", schedule_id)
                            return {"ok": False, "error": "That open return leg was claimed by someone else."}
                except IFLiveRateLimitError as exc:
                    return {"ok": False, "error": f"Infinite Flight Live is rate-limited right now: {exc}"}

        cfg = self.load_config()
        origin = str(leg["origin_icao"]).upper()
        dest = str(leg["destination_icao"]).upper()
        frames_meta = self._load_fleet_frames()
        frame_entry = frames_meta.get(_strip_reg(leg["registration"])) or {}
        icao = self._canonical_icao(frame_entry.get("icao") or "A35K")
        allocated_pax = int(leg.get("allocated_pax") or 0)
        ticket_reward = allocated_pax * int(cfg.get("ticket_per_pax") or 1)
        return_flts = await self.bot.routes_model.find_flight_numbers_by_icao(origin, dest)
        flt = return_flts[0] if return_flts else leg["dispatch_code"]
        simbrief = self._build_simbrief_link(origin, dest, icao, pilot_callsign, flt)
        flightaware = self._build_flightaware_link(origin, dest)
        return {
            "ok": True,
            "leg": leg,
            "aircraft_icao": icao,
            "flight_number": flt,
            "simbrief_link": simbrief,
            "flightaware_link": flightaware,
            "ticket_reward": ticket_reward,
        }

    async def fetch_leg_v3_completed_flights(
        self,
        if_org_aircraft_id: Optional[str],
        *,
        limit: int = 4,
        page_size: int = 10,
    ) -> Dict[str, Any]:
        """Fetch latest completed IF PublicApi v3 flights for a dispatched aircraft."""
        org_ac_id = str(if_org_aircraft_id or "").strip()
        if not org_ac_id:
            return {"success": False, "flights": [], "error": "Aircraft UUID unavailable."}
        filing = getattr(self.bot, "pirep_filing_service", None)
        if filing is None or not hasattr(filing, "fetch_aircraft_completed_flights"):
            return {"success": False, "flights": [], "error": "PIREP filing service unavailable."}
        with if_live_context("Christmas.leg_pirep_flights", RequestPriority.HIGH):
            return await filing.fetch_aircraft_completed_flights(
                org_ac_id,
                limit=limit,
                page_size=page_size,
            )

    async def resolve_copilot_from_v3_crew(
        self,
        crew: List[Dict[str, Any]],
        caller_pilot_id: int,
    ) -> Optional[Dict[str, Any]]:
        """Resolve a co-pilot from IF v3 flight crew excluding the filing Captain."""
        filing = getattr(self.bot, "pirep_filing_service", None)
        if filing is None or not hasattr(filing, "resolve_pilots_from_if_crew") or not crew:
            return None
        resolved = await filing.resolve_pilots_from_if_crew(crew)
        for key in ("pilot_1", "pilot_2"):
            candidate = resolved.get(key)
            if candidate and int(candidate["id"]) != int(caller_pilot_id):
                return candidate
        return None

    async def detect_leg_duration(
        self,
        pilot_discord_id: int,
        copilot_discord_id: Optional[int],
        origin_icao: str,
        destination_icao: str,
    ) -> Optional[Dict[str, Any]]:
        """Auto-detect flight duration from IF API v2 recent flights."""
        filing = getattr(self.bot, "pirep_filing_service", None)
        if filing is None:
            return None

        origin = str(origin_icao).upper()
        dest = str(destination_icao).upper()
        for uid in (pilot_discord_id, copilot_discord_id):
            if not uid:
                continue
            res = await filing.fetch_if_flights(int(uid), limit=6)
            if not res or not res.get("success"):
                continue
            for flight in res.get("flights") or []:
                f_dep = str(flight.get("departure") or "").upper()
                f_arr = str(flight.get("arrival") or "").upper()
                if f_dep == origin and f_arr == dest:
                    mins = self.parse_hhmm_to_minutes(str(flight.get("duration") or ""))
                    if mins is None and flight.get("duration_seconds"):
                        mins = int(flight["duration_seconds"]) // 60
                    if mins and mins > 0:
                        return {
                            "total_minutes": mins,
                            "duration_str": self.format_hhmm(mins),
                            "date": flight.get("date"),
                        }
        return None

    def get_christmas_multiplier(self) -> Dict[str, str]:
        """Return fixed CrewCenter multiplier for Christmas flights (3x / 300000)."""
        cfg = self.load_config()
        raw_override = cfg.get("multiplier_override")
        raw_configured = cfg.get("pirep_multiplier")
        if raw_override is not None and str(raw_override).strip():
            code = str(raw_override).strip()
            label = MULTIPLIER_LABELS.get(code, code)
            return {"multiplier": code, "multiplier_label": label}
        if raw_configured is not None and str(raw_configured).strip():
            code = str(raw_configured).strip()
            configured_label = str(cfg.get("pirep_multiplier_label") or "").strip()
            label = configured_label or MULTIPLIER_LABELS.get(code, code)
            return {"multiplier": code, "multiplier_label": label}
        return {
            "multiplier": DEFAULT_CHRISTMAS_MULTIPLIER,
            "multiplier_label": DEFAULT_CHRISTMAS_MULTIPLIER_LABEL,
        }

    async def submit_cpsc_pirep(
        self,
        caller_pilot: Dict[str, Any],
        caller_discord_id: int,
        leg: Dict[str, Any],
        total_minutes: int,
        copilot_override: Optional[Dict[str, Any]] = None,
        flight_date: Optional[str] = None,
        clear_copilot: bool = False,
    ) -> Dict[str, Any]:
        """Submit Christmas PIREP(s) via CrewCenter and link Pilot 1's pirep_id."""
        cc_api = getattr(self.bot, "cc_api_manager", None)
        if cc_api is None:
            return {"ok": False, "error": "CrewCenter API is unavailable."}
        if total_minutes <= 0:
            return {"ok": False, "error": "Flight duration must be greater than 0 minutes."}

        schedule_id = str(leg["schedule_id"])
        fresh_leg = await self.bot.christmas_model.get_leg_by_schedule_id(schedule_id)
        if not fresh_leg or fresh_leg.get("status") == "CANCELLED":
            return {"ok": False, "error": "This dispatch leg is no longer valid."}
        if fresh_leg.get("pirep_id") is not None:
            return {
                "ok": False,
                "error": f"A PIREP (`#{fresh_leg['pirep_id']}`) is already linked to this leg.",
            }

        caller_id = int(caller_pilot["id"])
        leg_pilot_id = fresh_leg.get("pilot_id")
        if leg_pilot_id is not None and int(leg_pilot_id) != caller_id:
            captain = fresh_leg.get("pilot_callsign") or f"Pilot #{leg_pilot_id}"
            return {
                "ok": False,
                "error": (
                    f"Only the Captain (`{captain}`) on `{fresh_leg['dispatch_code']}` "
                    "submits the PIREP for this leg (which files for both crew members)."
                ),
            }
        if leg_pilot_id is None:
            await self.bot.christmas_model.set_leg_pilot_if_missing(schedule_id, caller_id)
            fresh_leg["pilot_id"] = caller_id

        if clear_copilot:
            await self.bot.christmas_model.update_leg_copilot(schedule_id, None)
            copilot_id: Optional[int] = None
            copilot_discord_id: Optional[int] = None
            copilot_callsign = ""
        elif copilot_override is not None:
            if int(copilot_override["id"]) == caller_id:
                return {"ok": False, "error": "You cannot set yourself as co-pilot."}
            await self.bot.christmas_model.update_leg_copilot(schedule_id, int(copilot_override["id"]))
            copilot_id = int(copilot_override["id"])
            copilot_discord_id = (
                int(copilot_override["discordid"])
                if str(copilot_override.get("discordid") or "").isdigit()
                else None
            )
            copilot_callsign = str(copilot_override.get("callsign") or f"Pilot #{copilot_id}")
        elif fresh_leg.get("copilot_id") is not None and int(fresh_leg["copilot_id"]) != caller_id:
            copilot_id = int(fresh_leg["copilot_id"])
            copilot_discord_id = (
                int(fresh_leg["copilot_discordid"])
                if str(fresh_leg.get("copilot_discordid") or "").isdigit()
                else None
            )
            copilot_callsign = str(fresh_leg.get("copilot_callsign") or f"Pilot #{copilot_id}")
        else:
            copilot_id = None
            copilot_discord_id = None
            copilot_callsign = ""

        dual_pilot = copilot_id is not None
        p1_mins, p2_mins = self.split_duration_minutes(total_minutes, dual_pilot=dual_pilot)
        p1_duration = self.format_hhmm(p1_mins)
        p2_duration = self.format_hhmm(p2_mins)

        cfg = self.load_config()
        aircraft_id = int(cfg.get("pirep_aircraft_id") or 11)
        flight_num = self.format_flight_num(
            fresh_leg["registration"],
            fresh_leg["dispatch_code"],
            int(fresh_leg["leg_number"]),
        )
        origin = str(fresh_leg["origin_icao"]).upper()
        dest = str(fresh_leg["destination_icao"]).upper()
        raw_date = str(flight_date or "").strip()
        if raw_date:
            try:
                datetime.strptime(raw_date, "%Y-%m-%d")
                date_str = raw_date
            except ValueError:
                date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        else:
            date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        mult_info = self.get_christmas_multiplier()
        mult_code = mult_info["multiplier"]
        mult_label = mult_info["multiplier_label"]

        p1_resp = await cc_api.submit_pirep(
            pilot_id=caller_id,
            flight_num=flight_num,
            departure=origin,
            arrival=dest,
            flight_time=p1_duration,
            date=date_str,
            aircraft_id=aircraft_id,
            fuel_used=0,
            multiplier=mult_code,
        )
        if not p1_resp or p1_resp.get("status") != 0:
            return {
                "ok": False,
                "error": f"CrewCenter rejected Pilot 1 PIREP submission: `{p1_resp}`",
            }

        linked_pirep_id = await self.bot.pireps_model.find_latest_pirep_id(
            pilot_id=caller_id,
            flight_num=flight_num,
            departure=origin,
            arrival=dest,
        )
        if linked_pirep_id is None:
            await asyncio.sleep(0.5)
            linked_pirep_id = await self.bot.pireps_model.find_latest_pirep_id(
                pilot_id=caller_id,
                flight_num=flight_num,
                departure=origin,
                arrival=dest,
            )
        if linked_pirep_id is None:
            return {
                "ok": False,
                "error": (
                    "Pilot 1 PIREP was posted to CrewCenter, but its `pirep_id` could not yet be found in MySQL. "
                    "Wait a moment and check CrewCenter before retrying."
                ),
            }

        await self.bot.christmas_model.link_pirep(schedule_id, linked_pirep_id)

        p2_result: Optional[Dict[str, Any]] = None
        if dual_pilot and copilot_id is not None:
            p2_resp = await cc_api.submit_pirep(
                pilot_id=copilot_id,
                flight_num=flight_num,
                departure=origin,
                arrival=dest,
                flight_time=p2_duration,
                date=date_str,
                aircraft_id=aircraft_id,
                fuel_used=0,
                multiplier=mult_code,
            )
            p2_ok = bool(p2_resp and p2_resp.get("status") == 0)
            p2_result = {
                "ok": p2_ok,
                "callsign": copilot_callsign,
                "duration": p2_duration,
                "multiplier_label": mult_label,
                "error": None if p2_ok else f"CrewCenter returned {p2_resp}",
            }

        return {
            "ok": True,
            "flight_num": flight_num,
            "dispatch_code": fresh_leg["dispatch_code"],
            "leg_number": int(fresh_leg["leg_number"]),
            "origin_icao": origin,
            "destination_icao": dest,
            "pirep_id": linked_pirep_id,
            "allocated_pax": int(fresh_leg.get("allocated_pax") or 0),
            "pilot1": {
                "callsign": caller_pilot.get("callsign") or f"Pilot #{caller_id}",
                "duration": p1_duration,
                "multiplier_label": mult_label,
            },
            "pilot2": p2_result,
        }

    async def run_sync_cycle(
        self,
        snapshot: Optional[Any] = None,
        *,
        priority: RequestPriority = RequestPriority.LOW,
    ) -> Dict[str, Any]:
        """Run one sync cycle for IF Live status, recovery detection, and PIREP polling."""
        summary: Dict[str, Any] = {
            "arrived_updated": 0,
            "cancelled_dispatches": 0,
            "reopened_legs": 0,
            "approved_legs": 0,
            "rejected_legs": 0,
            "board_needs_refresh": False,
            "log_events": [],
            "dm_notifications": [],
        }

        await self._sync_if_live_legs(summary, snapshot=snapshot, priority=priority)
        await self._poll_pending_pireps(summary)
        return summary

    async def _sync_if_live_legs(
        self,
        summary: Dict[str, Any],
        snapshot: Optional[Any] = None,
        *,
        priority: RequestPriority = RequestPriority.LOW,
    ) -> None:
        manager = getattr(self.bot, "if_live_manager", None)
        org_id = self._org_id()
        if manager is None or not org_id:
            return

        active_legs = await self.bot.christmas_model.get_active_legs()
        if not active_legs:
            return

        all_schedules: Optional[List[Any]] = None
        if snapshot is not None and getattr(snapshot, "all_schedules", None) is not None:
            all_schedules = list(snapshot.all_schedules)
        else:
            live_fleet_svc = getattr(manager, "fleet_service", None)
            if live_fleet_svc is not None:
                cached_snap = getattr(live_fleet_svc, "_cached_snapshot", None)
                snap_at = float(getattr(live_fleet_svc, "_snapshot_created_at", 0.0) or 0.0)
                if (
                    cached_snap is not None
                    and getattr(cached_snap, "all_schedules", None) is not None
                    and snap_at > 0.0
                    and (time.monotonic() - snap_at) < 120.0
                ):
                    all_schedules = list(cached_snap.all_schedules)
                elif hasattr(live_fleet_svc, "_get_organization_schedules"):
                    try:
                        with if_live_context("Christmas.sync_schedules", priority):
                            async with await manager.get_client(
                                self.TOKEN_OWNER_ID,
                                caller="Christmas.sync_schedules",
                                priority=priority,
                            ) as client:
                                all_schedules = list(
                                    await live_fleet_svc._get_organization_schedules(client, org_id) or []
                                )
                    except Exception as exc:
                        if cached_snap is not None and getattr(cached_snap, "all_schedules", None) is not None:
                            all_schedules = list(cached_snap.all_schedules)
                        else:
                            log.warning("Christmas sync could not fetch organization schedules: %s", exc)
                            return

        if all_schedules is None:
            return

        schedules_by_id = {
            str(_get(s, "id")): s
            for s in all_schedules
            if _get(s, "id")
        }
        cancelled_codes: Set[str] = set()

        for leg in active_legs:
            sched_id = str(leg["schedule_id"])
            dispatch_code = str(leg["dispatch_code"])
            if dispatch_code in cancelled_codes:
                continue

            sched = schedules_by_id.get(sched_id)
            if sched is None:
                continue

            status = _schedule_status(sched)
            if status == int(ScheduledFlightStatus.ARRIVED):
                pilot_id_override, copilot_id_override = await self._resolve_arrived_crew(leg, sched)
                if await self.bot.christmas_model.mark_leg_arrived(
                    sched_id,
                    pilot_id=pilot_id_override,
                    copilot_id=copilot_id_override,
                ):
                    summary["arrived_updated"] += 1
                    summary["board_needs_refresh"] = True
                continue

            crew = list(_get(sched, "crew", []) or [])
            actual_dep = _get(sched, "actual_departure_utc")
            lost_crew_before_takeoff = (not crew and not actual_dep) or (
                status == int(ScheduledFlightStatus.CANCELLED) and not actual_dep
            )
            if not lost_crew_before_takeoff:
                continue

            if int(leg["leg_number"]) == 1:
                await self._cancel_dispatch_with_if_live(dispatch_code, priority=priority)
                cancelled_codes.add(dispatch_code)
                summary["cancelled_dispatches"] += 1
                summary["board_needs_refresh"] = True
                summary["log_events"].append(
                    f"🚫 **Dispatch Cancelled (Unassigned before takeoff):** `{dispatch_code}` "
                    f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']})"
                )
            elif int(leg["leg_number"]) == 2 and leg.get("status") == "DISPATCHED":
                if await self.bot.christmas_model.reopen_leg(sched_id):
                    summary["reopened_legs"] += 1
                    summary["board_needs_refresh"] = True
                    summary["log_events"].append(
                        f"🔄 **Return Leg Reopened:** `{dispatch_code}` Leg 2 "
                        f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']}) "
                        "is now **OPEN** for any pilot to claim!"
                    )

    async def _resolve_arrived_crew(
        self,
        leg: Dict[str, Any],
        schedule: Any,
    ) -> Tuple[Optional[int], Optional[int]]:
        """Detect Captain/Co-pilot or StoppedFlightMonitor mid-flight recovery on arrived leg."""
        pilots_model = getattr(self.bot, "pilots_model", None)
        if pilots_model is None:
            return None, None

        crew = list(_get(schedule, "crew", []) or [])
        captain_if_id = ""
        fo_if_id = ""
        for member in crew:
            uid = _crew_user_id(member)
            role = _crew_role(member)
            if not uid:
                continue
            if role == int(PersistentFlightCrewMemberRole.CAPTAIN) and not captain_if_id:
                captain_if_id = uid
            elif role == int(PersistentFlightCrewMemberRole.FIRST_OFFICER) and not fo_if_id:
                fo_if_id = uid
            elif not captain_if_id:
                captain_if_id = uid

        recovery_if_id = ""
        stopped_model = getattr(self.bot, "stopped_flight_model", None)
        if stopped_model is not None and hasattr(stopped_model, "get_incident"):
            try:
                incident = await stopped_model.get_incident(str(leg["schedule_id"]))
                if incident and incident.get("claim_user_id"):
                    recovery_if_id = str(incident["claim_user_id"]).strip()
            except Exception as exc:
                log.debug("Could not check stopped flight incident for %s: %s", leg["schedule_id"], exc)

        existing_pilot_id = leg.get("pilot_id")
        existing_pilot_if = str(leg.get("pilot_ifuserid") or "").strip()

        async def _pilot_db_id(if_uid: str) -> Optional[int]:
            if not if_uid:
                return None
            row = await pilots_model.get_active_pilot_by_ifuserid(if_uid)
            return int(row["id"]) if row and row.get("id") is not None else None

        pilot_override: Optional[int] = None
        copilot_override: Optional[int] = None

        if recovery_if_id and recovery_if_id != existing_pilot_if:
            rec_id = await _pilot_db_id(recovery_if_id)
            if rec_id is not None and rec_id != existing_pilot_id:
                copilot_override = rec_id

        if copilot_override is None and fo_if_id:
            fo_id = await _pilot_db_id(fo_if_id)
            if fo_id is not None and fo_id != existing_pilot_id:
                copilot_override = fo_id

        if copilot_override is None and captain_if_id and captain_if_id != existing_pilot_if:
            cap_id = await _pilot_db_id(captain_if_id)
            if cap_id is not None:
                if existing_pilot_id is None:
                    pilot_override = cap_id
                elif cap_id != existing_pilot_id:
                    copilot_override = cap_id

        return pilot_override, copilot_override

    async def _cancel_dispatch_with_if_live(
        self,
        dispatch_code: str,
        *,
        priority: RequestPriority = RequestPriority.LOW,
    ) -> int:
        legs = await self.bot.christmas_model.get_dispatch_legs(dispatch_code)
        manager = getattr(self.bot, "if_live_manager", None)
        if manager is not None and legs:
            try:
                with if_live_context("Christmas.cancel_dispatch", priority):
                    async with await manager.get_client(
                        self.TOKEN_OWNER_ID,
                        caller="Christmas.cancel_dispatch",
                        priority=priority,
                    ) as client:
                        for leg in legs:
                            if leg.get("status") in ("DISPATCHED", "OPEN"):
                                try:
                                    await client.delete_schedule(str(leg["schedule_id"]))
                                except IFLiveNotFoundError:
                                    pass
                                except Exception as exc:
                                    log.warning(
                                        "Could not delete IF Live schedule %s: %s",
                                        leg["schedule_id"],
                                        exc,
                                    )
            except Exception as exc:
                log.warning("Could not open IF Live client while cancelling %s: %s", dispatch_code, exc)
        return await self.bot.christmas_model.mark_dispatch_cancelled(dispatch_code)

    async def admin_cancel_dispatch(self, dispatch_code: str) -> Dict[str, Any]:
        """Cancel a dispatch cleanly on IF Live and release its reserved PAX."""
        code = str(dispatch_code or "").strip().upper()
        legs = await self.bot.christmas_model.get_dispatch_legs(code)
        if not legs:
            return {"ok": False, "error": f"No dispatch found with code `{code}`."}
        if any(int(leg.get("pax_credited") or 0) == 1 for leg in legs):
            return {
                "ok": False,
                "error": f"Dispatch `{code}` already has credited PAX and cannot be cancelled.",
            }
        affected = await self._cancel_dispatch_with_if_live(code, priority=RequestPriority.HIGH)
        return {"ok": True, "dispatch_code": code, "cancelled_rows": affected}

    def _resolve_city_name(self, icao: str, cities_map: Dict[str, Any]) -> str:
        code = str(icao or "").strip().upper()
        if code in cities_map and cities_map[code]:
            return str(cities_map[code])
        if code == "OTHH":
            return "Doha"
        flightdata = getattr(self.bot, "flightdata", None)
        if flightdata is not None and hasattr(flightdata, "get_airport_data"):
            airport = flightdata.get_airport_data(code) or {}
            if airport.get("municipality"):
                return str(airport["municipality"])
        return code

    def _resolve_aircraft_display_name(self, registration: str) -> str:
        frames_meta = self._load_fleet_frames()
        entry = frames_meta.get(_strip_reg(registration)) or {}
        if entry.get("model"):
            return str(entry["model"])
        raw_icao = str(entry.get("icao") or "").strip().upper()
        canonical = self._canonical_icao(raw_icao) if raw_icao else ""
        return (
            AIRCRAFT_DISPLAY_NAMES.get(raw_icao)
            or AIRCRAFT_DISPLAY_NAMES.get(canonical)
            or canonical
            or raw_icao
            or "Qatar Passenger"
        )

    @staticmethod
    def _format_ticket_date(raw_date: Any) -> Optional[str]:
        if raw_date is None or raw_date == "":
            return None
        if hasattr(raw_date, "strftime"):
            return raw_date.strftime("%d %b %Y").upper()
        raw_str = str(raw_date).strip()
        if not raw_str:
            return None
        try:
            return datetime.fromisoformat(raw_str[:10]).strftime("%d %b %Y").upper()
        except ValueError:
            return raw_str.upper()

    async def _build_reward_ticket_dms(
        self,
        leg: Dict[str, Any],
        pirep_id: int,
        pirep_row: Dict[str, Any],
        dual_pilot: bool,
        p1_tickets: int,
        p2_tickets: int,
        cfg: Dict[str, Any],
        event_name: str,
        ticket_currency: str,
    ) -> List[Dict[str, Any]]:
        """Render per-pilot Option B v7 Reward Ticket PNGs and prepare DM payloads."""
        dispatch_code = str(leg["dispatch_code"]).strip().upper()
        leg_num = int(leg["leg_number"])
        origin_icao = str(leg["origin_icao"]).strip().upper()
        dest_icao = str(leg["destination_icao"]).strip().upper()
        cities_map = {**(cfg.get("east_airports") or {}), **(cfg.get("west_airports") or {})}
        origin_city = self._resolve_city_name(origin_icao, cities_map)
        dest_city = self._resolve_city_name(dest_icao, cities_map)

        routes_model = getattr(self.bot, "routes_model", None)
        flts: List[str] = []
        if routes_model is not None and hasattr(routes_model, "find_flight_numbers_by_icao"):
            try:
                flts = list(await routes_model.find_flight_numbers_by_icao(origin_icao, dest_icao) or [])
            except Exception as exc:
                log.debug("Could not resolve flight number for %s->%s: %s", origin_icao, dest_icao, exc)
        flight_num = str(flts[0]).strip().upper() if flts else dispatch_code

        reg = str(leg.get("registration") or "A7-XXX").strip().upper()
        aircraft_model = self._resolve_aircraft_display_name(reg)
        flight_date = self._format_ticket_date(pirep_row.get("date"))
        allocated_pax = int(leg.get("allocated_pax") or 0)

        pilot_id = leg.get("pilot_id")
        copilot_id = leg.get("copilot_id")
        p1_name = str(leg.get("pilot_name") or leg.get("pilot_callsign") or f"Pilot #{pilot_id}").strip()
        p1_callsign = str(leg.get("pilot_callsign") or p1_name).strip()
        p2_name_raw = leg.get("copilot_name") or leg.get("copilot_callsign") or (
            f"Pilot #{copilot_id}" if dual_pilot and copilot_id else ""
        )
        p2_name = str(p2_name_raw).strip() or None
        p2_callsign = str(leg.get("copilot_callsign") or p2_name or "").strip()

        recipients = [(pilot_id, p1_tickets, leg.get("pilot_discordid"), p1_name, p1_callsign)]
        if dual_pilot and copilot_id:
            recipients.append((copilot_id, p2_tickets, leg.get("copilot_discordid"), p2_name or p2_callsign, p2_callsign))

        notifications: List[Dict[str, Any]] = []
        pilots_model = getattr(self.bot, "pilots_model", None)
        for rec_pilot_id, rec_tickets, raw_did, rec_name, rec_callsign in recipients:
            if not rec_pilot_id or rec_tickets <= 0:
                continue

            if not raw_did and pilots_model is not None and hasattr(pilots_model, "get_pilot_by_id"):
                try:
                    p_row = await pilots_model.get_pilot_by_id(int(rec_pilot_id))
                    if p_row:
                        raw_did = p_row.get("discordid")
                except Exception as exc:
                    log.debug("Could not look up Discord ID for pilot %s: %s", rec_pilot_id, exc)

            did_str = str(raw_did or "").strip()
            if not did_str.isdigit():
                log.info(
                    "Skipping Reward Ticket DM for %s (%s): no numeric Discord ID.",
                    rec_callsign,
                    dispatch_code,
                )
                continue

            new_balance = await self.bot.event_transaction_model.get_strict_balance(
                int(rec_pilot_id),
                event_name=event_name,
                currency_name=ticket_currency,
            )
            png_bytes = await self._render_boarding_pass(
                dispatch_code=dispatch_code,
                flight_number=flight_num,
                origin=origin_icao,
                destination=dest_icao,
                origin_city=origin_city,
                destination_city=dest_city,
                registration=reg,
                aircraft_model=aircraft_model,
                pilot_name=p1_name,
                copilot_name=p2_name if dual_pilot else None,
                allocated_pax=allocated_pax,
                flight_date=flight_date,
                tickets_earned=rec_tickets,
            )
            notifications.append(
                {
                    "discord_id": int(did_str),
                    "pilot_id": int(rec_pilot_id),
                    "pilot_callsign": rec_callsign,
                    "pilot_name": rec_name,
                    "dispatch_code": dispatch_code,
                    "leg_number": leg_num,
                    "pirep_id": pirep_id,
                    "flight_number": flight_num,
                    "origin_icao": origin_icao,
                    "destination_icao": dest_icao,
                    "origin_city": origin_city,
                    "destination_city": dest_city,
                    "allocated_pax": allocated_pax,
                    "tickets_earned": int(rec_tickets),
                    "new_balance": int(new_balance),
                    "dual_pilot": dual_pilot,
                    "png_bytes": png_bytes,
                }
            )
        return notifications

    async def _poll_pending_pireps(self, summary: Dict[str, Any]) -> None:
        pending_legs = await self.bot.christmas_model.get_pending_pirep_legs()
        if not pending_legs:
            return

        pirep_ids = [int(leg["pirep_id"]) for leg in pending_legs if leg.get("pirep_id") is not None]
        pireps_by_id = await self.bot.pireps_model.get_pireps_statuses(pirep_ids)
        if not pireps_by_id:
            return

        cfg = self.load_config()
        ticket_per_pax = int(cfg.get("ticket_per_pax") or 1)
        event_name = self._event_name()
        ticket_currency = self._ticket_currency()

        for leg in pending_legs:
            pirep_id = int(leg["pirep_id"])
            pirep_row = pireps_by_id.get(pirep_id)
            if not pirep_row:
                continue

            status = pirep_row.get("status")
            sched_id = str(leg["schedule_id"])
            dispatch_code = str(leg["dispatch_code"])
            leg_num = int(leg["leg_number"])

            if status == 2:
                await self.bot.christmas_model.clear_pirep_link(sched_id)
                summary["rejected_legs"] += 1
                summary["board_needs_refresh"] = True
                summary["log_events"].append(
                    f"❌ **PIREP Rejected:** `{dispatch_code}` Leg {leg_num} (`PIREP #{pirep_id}`) "
                    "was rejected — link cleared so the pilot can fix and re-file via **📝 PIREPs**."
                )
                continue

            if status != 1:
                continue

            if leg.get("status") in ("DISPATCHED", "OPEN"):
                await self.bot.christmas_model.mark_leg_arrived(sched_id)

            allocated_pax = int(leg.get("allocated_pax") or 0)
            if allocated_pax <= 0:
                if await self.bot.christmas_model.mark_empty_leg_processed(sched_id):
                    summary["approved_legs"] += 1
                    summary["board_needs_refresh"] = True
                    summary["log_events"].append(
                        f"✈️ **Empty Ferry Leg Approved:** `{dispatch_code}` Leg {leg_num} "
                        f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']}, PIREP #{pirep_id})"
                    )
                continue

            credited = await self.bot.christmas_model.claim_pax_credit(sched_id)
            if not credited:
                continue

            pilot_id = leg.get("pilot_id")
            copilot_id = leg.get("copilot_id")
            dual_pilot = bool(pilot_id and copilot_id and int(pilot_id) != int(copilot_id))
            total_tickets = allocated_pax * ticket_per_pax
            p1_tickets, p2_tickets = self.split_tickets(total_tickets, dual_pilot=dual_pilot)
            reason = f"Christmas Ops {dispatch_code} Leg {leg_num} (PIREP #{pirep_id})"

            if pilot_id and p1_tickets > 0:
                already_p1 = await self.bot.event_transaction_model.check_strict_duplicate(
                    int(pilot_id),
                    reason,
                    event_name=event_name,
                    currency_name=ticket_currency,
                )
                if not already_p1:
                    await self.bot.event_transaction_model.add_strict_transaction(
                        int(pilot_id),
                        p1_tickets,
                        reason,
                        event_name=event_name,
                        currency_name=ticket_currency,
                    )

            if dual_pilot and copilot_id and p2_tickets > 0:
                already_p2 = await self.bot.event_transaction_model.check_strict_duplicate(
                    int(copilot_id),
                    reason,
                    event_name=event_name,
                    currency_name=ticket_currency,
                )
                if not already_p2:
                    await self.bot.event_transaction_model.add_strict_transaction(
                        int(copilot_id),
                        p2_tickets,
                        reason,
                        event_name=event_name,
                        currency_name=ticket_currency,
                    )

            summary["approved_legs"] += 1
            summary["board_needs_refresh"] = True

            p1_label = leg.get("pilot_callsign") or f"Pilot #{pilot_id}"
            if dual_pilot:
                p2_label = leg.get("copilot_callsign") or f"Pilot #{copilot_id}"
                award_text = f"**+{p1_tickets:,}** to `{p1_label}` & **+{p2_tickets:,}** to `{p2_label}`"
            else:
                award_text = f"**+{p1_tickets:,}** to `{p1_label}`"

            summary["log_events"].append(
                f"🎟️ **Christmas Tickets Credited:** `{dispatch_code}` Leg {leg_num} "
                f"(`{leg['origin_icao']} → {leg['destination_icao']}`, **{allocated_pax:,} PAX**, PIREP #{pirep_id}) — "
                f"{award_text}"
            )
            dm_entries = await self._build_reward_ticket_dms(
                leg=leg,
                pirep_id=pirep_id,
                pirep_row=pirep_row,
                dual_pilot=dual_pilot,
                p1_tickets=p1_tickets,
                p2_tickets=p2_tickets,
                cfg=cfg,
                event_name=event_name,
                ticket_currency=ticket_currency,
            )
            summary["dm_notifications"].extend(dm_entries)

    async def get_pilot_ticket_summary(self, pilot_id: int) -> Dict[str, Any]:
        """Return strictly isolated christmas_2026 Ticket balance, leaderboard, and recent rows."""
        ev = self._event_name()
        curr = self._ticket_currency()
        balance = await self.bot.event_transaction_model.get_strict_balance(
            int(pilot_id),
            event_name=ev,
            currency_name=curr,
        )
        top_holders = await self.bot.event_transaction_model.get_strict_top_holders(
            limit=10,
            event_name=ev,
            currency_name=curr,
        )
        recent = await self.bot.event_transaction_model.get_strict_records(
            limit=5,
            pilot_id=int(pilot_id),
            event_name=ev,
            currency_name=curr,
        )
        return {
            "balance": balance,
            "top_holders": top_holders,
            "recent": recent,
        }

    async def enrich_leg_with_recovery_copilot(self, leg: Dict[str, Any]) -> Dict[str, Any]:
        """Populate co-pilot details from StoppedFlightModel if a leg was recovered before sync ran."""
        if leg.get("copilot_id"):
            return leg
        stopped_model = getattr(self.bot, "stopped_flight_model", None)
        pilots_model = getattr(self.bot, "pilots_model", None)
        if stopped_model is None or pilots_model is None or not hasattr(stopped_model, "get_incident"):
            return leg
        try:
            incident = await stopped_model.get_incident(str(leg["schedule_id"]))
            claim_uid = str((incident or {}).get("claim_user_id") or "").strip()
            if not claim_uid:
                return leg
            rec_pilot = await pilots_model.get_active_pilot_by_ifuserid(claim_uid)
            if rec_pilot and rec_pilot.get("id") and int(rec_pilot["id"]) != int(leg.get("pilot_id") or 0):
                enriched = dict(leg)
                enriched["copilot_id"] = int(rec_pilot["id"])
                enriched["copilot_callsign"] = rec_pilot.get("callsign")
                enriched["copilot_discordid"] = rec_pilot.get("discordid")
                enriched["copilot_ifuserid"] = rec_pilot.get("ifuserid")
                await self.bot.christmas_model.update_leg_copilot(str(leg["schedule_id"]), int(rec_pilot["id"]))
                return enriched
        except Exception as exc:
            log.debug("Recovery co-pilot check failed for %s: %s", leg.get("schedule_id"), exc)
        return leg

    async def admin_adjust_tickets(
        self,
        pilot_id: int,
        amount: int,
        reason: str,
    ) -> bool:
        """Apply an admin Ticket credit/debit strictly in `christmas_2026`."""
        return await self.bot.event_transaction_model.add_strict_transaction(
            int(pilot_id),
            int(amount),
            reason,
            event_name=self._event_name(),
            currency_name=self._ticket_currency(),
        )

    async def exchange_tickets_to_cookies(
        self,
        pilot_id: int,
        ticket_amount: int,
    ) -> Dict[str, Any]:
        """Phase 2 helper stub: atomically exchange ChristmasTickets into Cookies."""
        qty = int(ticket_amount)
        if qty <= 0:
            return {"ok": False, "error": "Ticket amount must be positive."}

        ev = self._event_name()
        ticket_curr = self._ticket_currency()
        cookie_curr = self._cookie_currency()
        rate = int(self.load_config().get("ticket_to_cookie_rate") or 1)

        balance = await self.bot.event_transaction_model.get_strict_balance(
            int(pilot_id),
            event_name=ev,
            currency_name=ticket_curr,
        )
        if balance < qty:
            return {
                "ok": False,
                "error": f"Insufficient ChristmasTickets (have {balance:,}, need {qty:,}).",
            }

        cookies = qty * rate
        debited = await self.bot.event_transaction_model.add_strict_transaction(
            int(pilot_id),
            -qty,
            f"Ticket Exchange -> {cookies} {cookie_curr}",
            event_name=ev,
            currency_name=ticket_curr,
        )
        if not debited:
            return {"ok": False, "error": "Failed to debit ChristmasTickets."}

        credited = await self.bot.event_transaction_model.add_strict_transaction(
            int(pilot_id),
            cookies,
            f"Ticket Exchange <- {qty} {ticket_curr}",
            event_name=ev,
            currency_name=cookie_curr,
        )
        if not credited:
            await self.bot.event_transaction_model.add_strict_transaction(
                int(pilot_id),
                qty,
                "Rollback failed Cookie exchange",
                event_name=ev,
                currency_name=ticket_curr,
            )
            return {"ok": False, "error": "Failed to credit Cookies."}

        return {
            "ok": True,
            "tickets_spent": qty,
            "cookies_awarded": cookies,
            "remaining_tickets": balance - qty,
        }

# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] """Domain service for QRV Christmas Operations 2026."""
# [LEGACY] 
# [LEGACY] from __future__ import annotations
# [LEGACY] 
# [LEGACY] import asyncio
# [LEGACY] import json
# [LEGACY] import logging
# [LEGACY] import math
# [LEGACY] import os
# [LEGACY] import re
# [LEGACY] import time
# [LEGACY] from datetime import datetime, timezone
# [LEGACY] from typing import Any, Dict, List, Optional, Set, Tuple
# [LEGACY] 
# [LEGACY] from api.if_live_manager import (
# [LEGACY]     IFLiveError,
# [LEGACY]     IFLiveNotFoundError,
# [LEGACY]     IFLiveRateLimitError,
# [LEGACY]     IFScheduleRequest,
# [LEGACY]     PersistentAircraftVisibility,
# [LEGACY]     PersistentFlightCrewMemberRole,
# [LEGACY]     PersistentFlightType,
# [LEGACY]     ScheduledFlightStatus,
# [LEGACY] )
# [LEGACY] from cogs.airline_hubs import (
# [LEGACY]     CARGO_REGISTRATIONS,
# [LEGACY]     RETIRED_REGISTRATIONS,
# [LEGACY]     airline_name_for_registration,
# [LEGACY]     is_cargo_registration,
# [LEGACY] )
# [LEGACY] 
# [LEGACY] log = logging.getLogger(__name__)
# [LEGACY] 
# [LEGACY] DEFAULT_CONFIG_PATH = os.path.join("assets", "christmas_2026_config.json")
# [LEGACY] FLEET_FRAMES_PATH = os.path.join("assets", "fleet_frames.json")
# [LEGACY] DEFAULT_CHRISTMAS_MULTIPLIER = "300000"
# [LEGACY] DEFAULT_CHRISTMAS_MULTIPLIER_LABEL = "3x"
# [LEGACY] MULTIPLIER_LABELS = {
# [LEGACY]     "100000": "1x",
# [LEGACY]     "150000": "1.5x",
# [LEGACY]     "200000": "2x",
# [LEGACY]     "300000": "3x",
# [LEGACY] }
# [LEGACY] CHMS_FLIGHTNUM_RE = re.compile(
# [LEGACY]     r"^([A-Z0-9-]+)\s+CHMS\s+(XMAS-\d+)\s+L([12])$",
# [LEGACY]     re.IGNORECASE,
# [LEGACY] )
# [LEGACY] TERMINAL_SCHEDULE_STATUSES = {
# [LEGACY]     int(ScheduledFlightStatus.CANCELLED),
# [LEGACY]     int(ScheduledFlightStatus.ARRIVED),
# [LEGACY] }
# [LEGACY] AIRCRAFT_DISPLAY_NAMES = {
# [LEGACY]     "A388": "Airbus A380-800",
# [LEGACY]     "B77W": "Boeing 777-300ER",
# [LEGACY]     "B77L": "Boeing 777-200LR",
# [LEGACY]     "A35K": "Airbus A350-1000",
# [LEGACY]     "A359": "Airbus A350-900",
# [LEGACY]     "A333": "Airbus A330-300",
# [LEGACY]     "B788": "Boeing 787-8",
# [LEGACY]     "B787": "Boeing 787-8",
# [LEGACY]     "B789": "Boeing 787-9",
# [LEGACY] }
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _get(obj: Any, key: str, default: Any = None) -> Any:
# [LEGACY]     if isinstance(obj, dict):
# [LEGACY]         return obj.get(key, default)
# [LEGACY]     return getattr(obj, key, default)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _strip_reg(registration: str) -> str:
# [LEGACY]     return str(registration or "").strip().upper().replace("-", "")
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
# [LEGACY]     radius_nm = 3440.065
# [LEGACY]     dlat = math.radians(lat2 - lat1)
# [LEGACY]     dlon = math.radians(lon2 - lon1)
# [LEGACY]     a = (
# [LEGACY]         math.sin(dlat / 2) ** 2
# [LEGACY]         + math.cos(math.radians(lat1))
# [LEGACY]         * math.cos(math.radians(lat2))
# [LEGACY]         * math.sin(dlon / 2) ** 2
# [LEGACY]     )
# [LEGACY]     return 2.0 * radius_nm * math.asin(math.sqrt(max(0.0, min(1.0, a))))
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _schedule_status(schedule: Any) -> Optional[int]:
# [LEGACY]     try:
# [LEGACY]         raw = _get(schedule, "status")
# [LEGACY]         return int(raw) if raw is not None else None
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _crew_user_id(member: Any) -> str:
# [LEGACY]     for key in ("userId", "user_id", "ifuserid", "id"):
# [LEGACY]         val = _get(member, key)
# [LEGACY]         if val not in (None, ""):
# [LEGACY]             return str(val).strip()
# [LEGACY]     return ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _crew_role(member: Any) -> Optional[int]:
# [LEGACY]     try:
# [LEGACY]         raw = _get(member, "role")
# [LEGACY]         return int(raw) if raw is not None else None
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class ChristmasService:
# [LEGACY]     """Handles dispatch eligibility, IF Live scheduling, `/cpsc` PIREPs, and Ticket rewards."""
# [LEGACY] 
# [LEGACY]     DEFAULT_EVENT_NAME = "christmas_2026"
# [LEGACY]     DEFAULT_TICKET_CURRENCY = "ChristmasTickets"
# [LEGACY]     DEFAULT_COOKIE_CURRENCY = "Cookies"
# [LEGACY]     TOKEN_OWNER_ID = 1
# [LEGACY] 
# [LEGACY]     def __init__(self, bot: Any, config_path: str = DEFAULT_CONFIG_PATH):
# [LEGACY]         self.bot = bot
# [LEGACY]         self.config_path = config_path
# [LEGACY]         self._config_cache: Optional[Dict[str, Any]] = None
# [LEGACY]         self._fleet_frames_cache: Optional[Dict[str, Dict[str, Any]]] = None
# [LEGACY]         self._dispatch_lock = asyncio.Lock()
# [LEGACY]         self._hangar_location_cache: Dict[str, Tuple[float, str]] = {}
# [LEGACY] 
# [LEGACY]     def load_config(self, force_reload: bool = False) -> Dict[str, Any]:
# [LEGACY]         """Load Christmas 2026 operational config from JSON."""
# [LEGACY]         if self._config_cache is not None and not force_reload:
# [LEGACY]             return self._config_cache
# [LEGACY]         try:
# [LEGACY]             with open(self.config_path, "r", encoding="utf-8") as handle:
# [LEGACY]                 self._config_cache = json.load(handle)
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.error("Failed to load %s: %s", self.config_path, exc)
# [LEGACY]             self._config_cache = {}
# [LEGACY]         return self._config_cache
# [LEGACY] 
# [LEGACY]     def _load_fleet_frames(self) -> Dict[str, Dict[str, Any]]:
# [LEGACY]         if self._fleet_frames_cache is not None:
# [LEGACY]             return self._fleet_frames_cache
# [LEGACY]         try:
# [LEGACY]             if os.path.exists(FLEET_FRAMES_PATH):
# [LEGACY]                 with open(FLEET_FRAMES_PATH, "r", encoding="utf-8") as handle:
# [LEGACY]                     raw = json.load(handle)
# [LEGACY]                 self._fleet_frames_cache = {
# [LEGACY]                     _strip_reg(reg): {**meta, "registration": str(reg).strip().upper()}
# [LEGACY]                     for reg, meta in (raw or {}).items()
# [LEGACY]                 }
# [LEGACY]                 return self._fleet_frames_cache
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.warning("Could not load %s: %s", FLEET_FRAMES_PATH, exc)
# [LEGACY]         self._fleet_frames_cache = {}
# [LEGACY]         return self._fleet_frames_cache
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def format_flight_num(registration: str, dispatch_code: str, leg_number: int) -> str:
# [LEGACY]         """Build the CrewCenter flightnum string: `{reg} CHMS {dispatch_code} L{leg}`."""
# [LEGACY]         reg = str(registration or "").strip().upper()
# [LEGACY]         code = str(dispatch_code or "").strip().upper()
# [LEGACY]         return f"{reg} CHMS {code} L{int(leg_number)}"
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def parse_christmas_flightnum(flight_num: str) -> Optional[Tuple[str, str, int]]:
# [LEGACY]         """Parse `{reg} CHMS {dispatch_code} L{1|2}` into (registration, code, leg_number)."""
# [LEGACY]         match = CHMS_FLIGHTNUM_RE.match(str(flight_num or "").strip())
# [LEGACY]         if not match:
# [LEGACY]             return None
# [LEGACY]         reg, code, leg = match.groups()
# [LEGACY]         return reg.upper(), code.upper(), int(leg)
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def split_duration_minutes(total_minutes: int, dual_pilot: bool) -> Tuple[int, int]:
# [LEGACY]         """Split total minutes 50/50 for dual-pilot flights; odd minute goes to Pilot 1."""
# [LEGACY]         mins = max(0, int(total_minutes))
# [LEGACY]         if not dual_pilot:
# [LEGACY]             return mins, 0
# [LEGACY]         half = mins // 2
# [LEGACY]         p1 = half + (mins % 2)
# [LEGACY]         p2 = half
# [LEGACY]         return p1, p2
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def split_tickets(total_tickets: int, dual_pilot: bool) -> Tuple[int, int]:
# [LEGACY]         """Split ChristmasTickets 50/50; odd remainder goes to Pilot 1 (`ceil` / `floor`)."""
# [LEGACY]         total = max(0, int(total_tickets))
# [LEGACY]         if not dual_pilot:
# [LEGACY]             return total, 0
# [LEGACY]         p1 = (total + 1) // 2
# [LEGACY]         p2 = total // 2
# [LEGACY]         return p1, p2
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def format_hhmm(minutes: int) -> str:
# [LEGACY]         hrs, mins = divmod(max(0, int(minutes)), 60)
# [LEGACY]         return f"{hrs:02d}:{mins:02d}"
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def parse_hhmm_to_minutes(duration_str: str) -> Optional[int]:
# [LEGACY]         raw = str(duration_str or "").strip()
# [LEGACY]         if ":" not in raw:
# [LEGACY]             return None
# [LEGACY]         try:
# [LEGACY]             h_str, m_str = raw.split(":", 1)
# [LEGACY]             hours = int(h_str)
# [LEGACY]             minutes = int(m_str)
# [LEGACY]             if hours < 0 or minutes < 0 or minutes >= 60:
# [LEGACY]                 return None
# [LEGACY]             return hours * 60 + minutes
# [LEGACY]         except ValueError:
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]     def _event_name(self) -> str:
# [LEGACY]         return str(self.load_config().get("event_name") or self.DEFAULT_EVENT_NAME)
# [LEGACY] 
# [LEGACY]     def _ticket_currency(self) -> str:
# [LEGACY]         return str(self.load_config().get("ticket_currency_name") or self.DEFAULT_TICKET_CURRENCY)
# [LEGACY] 
# [LEGACY]     def _cookie_currency(self) -> str:
# [LEGACY]         return str(self.load_config().get("cookie_currency_name") or self.DEFAULT_COOKIE_CURRENCY)
# [LEGACY] 
# [LEGACY]     def _hub_icao(self) -> str:
# [LEGACY]         return str(self.load_config().get("hub_icao") or "OTHH").strip().upper()
# [LEGACY] 
# [LEGACY]     def _org_id(self) -> str:
# [LEGACY]         return os.getenv("IF_ORGANIZATION_ID", "").strip()
# [LEGACY] 
# [LEGACY]     def _hub_coordinates(self) -> Tuple[float, float]:
# [LEGACY]         hub = self._hub_icao()
# [LEGACY]         flightdata = getattr(self.bot, "flightdata", None)
# [LEGACY]         if flightdata is not None:
# [LEGACY]             airport = flightdata.get_airport_data(hub)
# [LEGACY]             if airport:
# [LEGACY]                 try:
# [LEGACY]                     return float(airport["latitude_deg"]), float(airport["longitude_deg"])
# [LEGACY]                 except (KeyError, TypeError, ValueError):
# [LEGACY]                     pass
# [LEGACY]         coords = self.load_config().get("hub_coords") or {}
# [LEGACY]         return float(coords.get("latitude", 25.2731)), float(coords.get("longitude", 51.6081))
# [LEGACY] 
# [LEGACY]     def _canonical_icao(self, icao: str) -> str:
# [LEGACY]         cfg = self.load_config()
# [LEGACY]         caps = cfg.get("aircraft_capacities") or {}
# [LEGACY]         norm = str(icao or "").strip().upper()
# [LEGACY]         if norm in caps:
# [LEGACY]             return norm
# [LEGACY]         alias = str((cfg.get("icao_aliases") or {}).get(norm) or "").strip().upper()
# [LEGACY]         if alias in caps:
# [LEGACY]             return alias
# [LEGACY]         return norm
# [LEGACY] 
# [LEGACY]     def is_eligible_qr_passenger_frame(
# [LEGACY]         self,
# [LEGACY]         registration: str,
# [LEGACY]         icao: str = "",
# [LEGACY]         livery_name: str = "",
# [LEGACY]         model_name: str = "",
# [LEGACY]     ) -> Tuple[bool, Optional[str], int]:
# [LEGACY]         """Validate whether a frame is an eligible Qatar Airways passenger aircraft."""
# [LEGACY]         cfg = self.load_config()
# [LEGACY]         reg_upper = str(registration or "").strip().upper()
# [LEGACY]         reg_key = _strip_reg(reg_upper)
# [LEGACY]         if not reg_key:
# [LEGACY]             return False, None, 0
# [LEGACY] 
# [LEGACY]         excluded_keys = {_strip_reg(r) for r in (cfg.get("excluded_registrations") or ())}
# [LEGACY]         excluded_keys.update(_strip_reg(r) for r in CARGO_REGISTRATIONS)
# [LEGACY]         excluded_keys.update(_strip_reg(r) for r in RETIRED_REGISTRATIONS)
# [LEGACY]         if reg_key in excluded_keys or is_cargo_registration(reg_upper) or is_cargo_registration(reg_key):
# [LEGACY]             return False, None, 0
# [LEGACY] 
# [LEGACY]         if (
# [LEGACY]             airline_name_for_registration(reg_upper) != "Qatar Airways"
# [LEGACY]             or airline_name_for_registration(reg_key) != "Qatar Airways"
# [LEGACY]         ):
# [LEGACY]             return False, None, 0
# [LEGACY] 
# [LEGACY]         frames_meta = self._load_fleet_frames()
# [LEGACY]         frame_entry = frames_meta.get(reg_key)
# [LEGACY]         if frame_entry:
# [LEGACY]             frame_livery = str(frame_entry.get("livery") or "").strip().lower()
# [LEGACY]             if frame_livery and ("cargo" in frame_livery or "qatar" not in frame_livery):
# [LEGACY]                 return False, None, 0
# [LEGACY] 
# [LEGACY]         livery_lower = str(livery_name or "").strip().lower()
# [LEGACY]         if livery_lower and livery_lower not in ("standard", "va fleet", "unknown"):
# [LEGACY]             if "cargo" in livery_lower or "qatar" not in livery_lower:
# [LEGACY]                 return False, None, 0
# [LEGACY]         elif not frame_entry and not reg_key.startswith("A7"):
# [LEGACY]             return False, None, 0
# [LEGACY] 
# [LEGACY]         caps = cfg.get("aircraft_capacities") or {}
# [LEGACY]         candidate_icao = str(icao or (frame_entry or {}).get("icao") or "").strip().upper()
# [LEGACY]         if not candidate_icao or candidate_icao == "XXXX":
# [LEGACY]             candidate_icao = self._infer_icao_from_model_name(model_name)
# [LEGACY] 
# [LEGACY]         canonical = self._canonical_icao(candidate_icao)
# [LEGACY]         capacity = int(caps.get(canonical) or 0)
# [LEGACY]         if capacity <= 0:
# [LEGACY]             return False, None, 0
# [LEGACY] 
# [LEGACY]         return True, canonical, capacity
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def _infer_icao_from_model_name(model_name: str) -> str:
# [LEGACY]         text = str(model_name or "").upper()
# [LEGACY]         if "380" in text:
# [LEGACY]             return "A388"
# [LEGACY]         if "777-300" in text or "77W" in text:
# [LEGACY]             return "B77W"
# [LEGACY]         if "350-1000" in text or "A35K" in text:
# [LEGACY]             return "A35K"
# [LEGACY]         if "350-900" in text or "A359" in text:
# [LEGACY]             return "A359"
# [LEGACY]         if "330-300" in text or "A333" in text:
# [LEGACY]             return "A333"
# [LEGACY]         if "777-200LR" in text or "B77L" in text:
# [LEGACY]             return "B77L"
# [LEGACY]         if "787-8" in text or "B788" in text or "B787" in text:
# [LEGACY]             return "B788"
# [LEGACY]         if "321NEO" in text or "A21N" in text:
# [LEGACY]             return "A21N"
# [LEGACY]         if "321" in text:
# [LEGACY]             return "A321"
# [LEGACY]         if "320" in text:
# [LEGACY]             return "A320"
# [LEGACY]         return ""
# [LEGACY] 
# [LEGACY]     async def resolve_pilot_by_discord_id(
# [LEGACY]         self,
# [LEGACY]         discord_id: int,
# [LEGACY]     ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
# [LEGACY]         """Look up active pilot by Discord ID and resolve missing ifuserid from IFC if needed."""
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         if pilots_model is None:
# [LEGACY]             return None, "Pilot database is unavailable."
# [LEGACY] 
# [LEGACY]         pilot = await pilots_model.get_pilot_by_discord_id(str(discord_id))
# [LEGACY]         if not pilot:
# [LEGACY]             return None, "No active CrewCenter pilot profile is linked to your Discord account."
# [LEGACY] 
# [LEGACY]         if_user_id = str(pilot.get("ifuserid") or "").strip()
# [LEGACY]         if not if_user_id:
# [LEGACY]             ifc_url = str(pilot.get("ifc") or "").strip()
# [LEGACY]             match = re.search(r"/u/([^/?#]+)", ifc_url, re.IGNORECASE)
# [LEGACY]             if_api = getattr(self.bot, "if_api_manager", None)
# [LEGACY]             if match and if_api is not None and hasattr(if_api, "get_user_by_ifc_username"):
# [LEGACY]                 username = match.group(1).strip()
# [LEGACY]                 try:
# [LEGACY]                     profile = await if_api.get_user_by_ifc_username(username)
# [LEGACY]                     result = (profile or {}).get("result") or {}
# [LEGACY]                     resolved = str(result.get("userId") or "").strip()
# [LEGACY]                     if resolved:
# [LEGACY]                         await pilots_model.update_ifuserid_by_id(pilot["id"], resolved)
# [LEGACY]                         pilot["ifuserid"] = resolved
# [LEGACY]                         if_user_id = resolved
# [LEGACY]                 except Exception as exc:
# [LEGACY]                     log.warning("Failed resolving ifuserid for %s: %s", username, exc)
# [LEGACY] 
# [LEGACY]         if not if_user_id:
# [LEGACY]             return None, "Your pilot profile has no Infinite Flight User ID linked. Contact staff."
# [LEGACY] 
# [LEGACY]         return pilot, None
# [LEGACY] 
# [LEGACY]     async def resolve_copilot_by_callsign(
# [LEGACY]         self,
# [LEGACY]         callsign_input: str,
# [LEGACY]     ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
# [LEGACY]         """Resolve an optional co-pilot by callsign or numeric digits (e.g. 133 -> QRV133)."""
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         if pilots_model is None:
# [LEGACY]             return None, "Pilot database is unavailable."
# [LEGACY] 
# [LEGACY]         raw = str(callsign_input or "").strip().upper()
# [LEGACY]         if not raw:
# [LEGACY]             return None, "Please provide a valid co-pilot callsign."
# [LEGACY] 
# [LEGACY]         callsign = f"QRV{raw.zfill(3)}" if raw.isdigit() else raw
# [LEGACY]         pilot = await pilots_model.get_pilot_by_callsign(callsign)
# [LEGACY]         if not pilot:
# [LEGACY]             return None, f"No active pilot found with callsign `{callsign}`."
# [LEGACY]         if not str(pilot.get("ifuserid") or "").strip():
# [LEGACY]             return None, f"Co-pilot `{callsign}` does not have an Infinite Flight User ID linked."
# [LEGACY]         return pilot, None
# [LEGACY] 
# [LEGACY]     async def get_pool_summary(self) -> Dict[str, Any]:
# [LEGACY]         """Return pool counters, board stats, and top Ticket holders."""
# [LEGACY]         cfg = self.load_config()
# [LEGACY]         target_pax = int(cfg.get("target_pax") or 5000)
# [LEGACY]         pool = await self.bot.christmas_model.get_pool_summary(target_pax)
# [LEGACY]         stats = await self.bot.christmas_model.get_board_stats()
# [LEGACY]         recent_dispatches = await self.bot.christmas_model.get_recent_dispatches(limit=3)
# [LEGACY]         top_holders = await self.bot.event_transaction_model.get_strict_top_holders(
# [LEGACY]             limit=5,
# [LEGACY]             event_name=self._event_name(),
# [LEGACY]             currency_name=self._ticket_currency(),
# [LEGACY]         )
# [LEGACY]         return {
# [LEGACY]             **pool,
# [LEGACY]             **stats,
# [LEGACY]             "recent_dispatches": recent_dispatches,
# [LEGACY]             "top_holders": top_holders,
# [LEGACY]             "west_min_ratio": float(cfg.get("west_min_pool_ratio") or 0.90),
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def _is_hangared_aircraft(ac: Any) -> bool:
# [LEGACY]         vis = _get(ac, "visibility", None)
# [LEGACY]         active_slot = _get(ac, "is_fleet_active_slot", True)
# [LEGACY]         try:
# [LEGACY]             is_hangar_vis = vis is not None and int(vis) == int(PersistentAircraftVisibility.HANGARED)
# [LEGACY]         except (TypeError, ValueError):
# [LEGACY]             is_hangar_vis = False
# [LEGACY]         return is_hangar_vis or (active_slot is False)
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def _infer_hub_from_schedules(schedules: List[Any], hub_icao: str) -> Optional[bool]:
# [LEGACY]         """Infer whether an aircraft is at hub_icao using existing org schedules (0 extra API calls)."""
# [LEGACY]         hub = str(hub_icao or "OTHH").strip().upper()
# [LEGACY]         arrived = [
# [LEGACY]             s for s in (schedules or [])
# [LEGACY]             if _schedule_status(s) == int(ScheduledFlightStatus.ARRIVED)
# [LEGACY]         ]
# [LEGACY]         if arrived:
# [LEGACY]             def _arr_sort_key(s: Any) -> Tuple[str, int]:
# [LEGACY]                 ts = str(_get(s, "actual_arrival_utc") or _get(s, "created_at") or "")
# [LEGACY]                 try:
# [LEGACY]                     seq = int(_get(s, "sequence", 0) or 0)
# [LEGACY]                 except (TypeError, ValueError):
# [LEGACY]                     seq = 0
# [LEGACY]                 return (ts, seq)
# [LEGACY] 
# [LEGACY]             latest = max(arrived, key=_arr_sort_key)
# [LEGACY]             dest = str(_get(latest, "destination_icao") or "").strip().upper()
# [LEGACY]             if dest:
# [LEGACY]                 return dest == hub
# [LEGACY] 
# [LEGACY]         non_terminal = [
# [LEGACY]             s for s in (schedules or [])
# [LEGACY]             if _schedule_status(s) not in TERMINAL_SCHEDULE_STATUSES
# [LEGACY]         ]
# [LEGACY]         if non_terminal:
# [LEGACY]             first_orig = str(_get(non_terminal[0], "origin_icao") or "").strip().upper()
# [LEGACY]             if first_orig:
# [LEGACY]                 return first_orig == hub
# [LEGACY] 
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     async def get_dispatchable_frames_at_hub(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
# [LEGACY]         """List eligible QR passenger frames parked OR hangared at OTHH without crewed schedules ahead.
# [LEGACY] 
# [LEGACY]         Uses the warm LiveFleetSnapshot if fresh (<5m) or pre-filters via 2 bulk calls
# [LEGACY]         (list_organization_aircraft + list_organization_schedules) before checking /position
# [LEGACY]         only for visible uncrewed passenger candidates (and /flights cached 5m for hangared
# [LEGACY]         candidates whose location cannot be inferred from schedules).
# [LEGACY]         """
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         org_id = self._org_id()
# [LEGACY]         if manager is None or not org_id:
# [LEGACY]             return [], "Infinite Flight Live is not configured or unavailable."
# [LEGACY] 
# [LEGACY]         active_legs = await self.bot.christmas_model.get_active_legs()
# [LEGACY]         locked_regs = {_strip_reg(leg.get("registration")) for leg in active_legs}
# [LEGACY]         hub_icao = self._hub_icao()
# [LEGACY]         hub_lat, hub_lon = self._hub_coordinates()
# [LEGACY]         radius_nm = float(self.load_config().get("hub_parked_radius_nm") or 10.0)
# [LEGACY]         db_fleet_svc = getattr(self.bot, "fleet_service", None)
# [LEGACY]         live_fleet_svc = getattr(manager, "fleet_service", None)
# [LEGACY] 
# [LEGACY]         # Path A: Use warm snapshot from sync_loop / recent live fetch (<5 min) with 0 API calls
# [LEGACY]         cached_snap = getattr(live_fleet_svc, "_cached_snapshot", None) if live_fleet_svc is not None else None
# [LEGACY]         cached_at = float(getattr(live_fleet_svc, "_snapshot_created_at", 0.0) or 0.0) if live_fleet_svc is not None else 0.0
# [LEGACY]         if cached_snap is not None and cached_at > 0.0 and (time.monotonic() - cached_at) < 300.0:
# [LEGACY]             snapshot = cached_snap
# [LEGACY]             if isinstance(snapshot, (list, tuple, set)):
# [LEGACY]                 fleet_list = list(snapshot)
# [LEGACY]             elif isinstance(getattr(snapshot, "aircraft_by_id", None), dict) and snapshot.aircraft_by_id:
# [LEGACY]                 fleet_list = list(snapshot.aircraft_by_id.values())
# [LEGACY]             else:
# [LEGACY]                 fleet_list = list(getattr(snapshot, "fleet_list", None) or [])
# [LEGACY]             if db_fleet_svc is not None and fleet_list:
# [LEGACY]                 await db_fleet_svc.enrich_fleet(fleet_list)
# [LEGACY]             return self._filter_snapshot_frames_at_hub(
# [LEGACY]                 fleet_list, locked_regs, hub_lat, hub_lon, radius_nm, hub_icao=hub_icao
# [LEGACY]             ), None
# [LEGACY] 
# [LEGACY]         # Path B: Targeted 2-bulk-call pattern (mirrors available_aircraft_cog.py)
# [LEGACY]         can_targeted = (
# [LEGACY]             live_fleet_svc is not None
# [LEGACY]             and hasattr(live_fleet_svc, "_get_fleet_list")
# [LEGACY]             and hasattr(live_fleet_svc, "_get_organization_schedules")
# [LEGACY]         )
# [LEGACY]         if can_targeted:
# [LEGACY]             try:
# [LEGACY]                 async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
# [LEGACY]                     fleet_list = list(await live_fleet_svc._get_fleet_list(client, org_id) or [])
# [LEGACY]                     schedules_list = list(await live_fleet_svc._get_organization_schedules(client, org_id) or [])
# [LEGACY]                     if db_fleet_svc is not None and fleet_list:
# [LEGACY]                         await db_fleet_svc.enrich_fleet(fleet_list)
# [LEGACY] 
# [LEGACY]                     schedules_by_ac: Dict[str, List[Any]] = {}
# [LEGACY]                     for sch in schedules_list:
# [LEGACY]                         aid = str(_get(sch, "aircraft_id") or "")
# [LEGACY]                         if aid:
# [LEGACY]                             schedules_by_ac.setdefault(aid, []).append(sch)
# [LEGACY] 
# [LEGACY]                     visible_candidates: List[Tuple[Any, str, str, str, str, int, str, str, int]] = []
# [LEGACY]                     hangar_unknown: List[Tuple[Any, str, str, str, str, int, str, str, int]] = []
# [LEGACY]                     eligible_frames: List[Dict[str, Any]] = []
# [LEGACY] 
# [LEGACY]                     for ac in fleet_list:
# [LEGACY]                         reg = str(_get(ac, "registration", "") or "").strip().upper()
# [LEGACY]                         if not reg or _strip_reg(reg) in locked_regs:
# [LEGACY]                             continue
# [LEGACY]                         if int(_get(ac, "status", 0) or 0) != 0:
# [LEGACY]                             continue
# [LEGACY] 
# [LEGACY]                         org_ac_id = str(_get(ac, "id") or _get(ac, "aircraft_id") or "")
# [LEGACY]                         if not org_ac_id:
# [LEGACY]                             continue
# [LEGACY] 
# [LEGACY]                         ac_schedules = schedules_by_ac.get(org_ac_id, [])
# [LEGACY]                         non_terminal = [
# [LEGACY]                             s for s in ac_schedules if _schedule_status(s) not in TERMINAL_SCHEDULE_STATUSES
# [LEGACY]                         ]
# [LEGACY]                         if any(_get(s, "crew", []) for s in non_terminal):
# [LEGACY]                             continue
# [LEGACY] 
# [LEGACY]                         db_ac = _get(ac, "db_aircraft") or {}
# [LEGACY]                         db_icao = str(db_ac.get("icao") or "")
# [LEGACY]                         livery_name = str(_get(ac, "livery_name") or db_ac.get("liveryname") or "")
# [LEGACY]                         model_name = str(_get(ac, "model") or db_ac.get("name") or "")
# [LEGACY]                         ok, canonical_icao, capacity = self.is_eligible_qr_passenger_frame(
# [LEGACY]                             registration=reg,
# [LEGACY]                             icao=db_icao,
# [LEGACY]                             livery_name=livery_name,
# [LEGACY]                             model_name=model_name,
# [LEGACY]                         )
# [LEGACY]                         if not ok or not canonical_icao:
# [LEGACY]                             continue
# [LEGACY] 
# [LEGACY]                         content_ac_id = str(_get(ac, "content_aircraft_id") or "")
# [LEGACY]                         if not content_ac_id:
# [LEGACY]                             raw_ac_id = str(_get(ac, "aircraft_id") or "")
# [LEGACY]                             if raw_ac_id and raw_ac_id != org_ac_id:
# [LEGACY]                                 content_ac_id = raw_ac_id
# [LEGACY] 
# [LEGACY]                         item_tuple = (
# [LEGACY]                             ac, org_ac_id, content_ac_id, reg, canonical_icao,
# [LEGACY]                             capacity, model_name, livery_name, len(non_terminal),
# [LEGACY]                         )
# [LEGACY] 
# [LEGACY]                         if self._is_hangared_aircraft(ac):
# [LEGACY]                             inferred = self._infer_hub_from_schedules(ac_schedules, hub_icao)
# [LEGACY]                             if inferred is True:
# [LEGACY]                                 eligible_frames.append({
# [LEGACY]                                     "if_org_aircraft_id": org_ac_id,
# [LEGACY]                                     "content_aircraft_id": content_ac_id,
# [LEGACY]                                     "registration": reg,
# [LEGACY]                                     "icao": canonical_icao,
# [LEGACY]                                     "model": model_name or canonical_icao,
# [LEGACY]                                     "livery_name": livery_name or "Qatar Airways",
# [LEGACY]                                     "capacity": capacity,
# [LEGACY]                                     "distance_nm": 0.0,
# [LEGACY]                                     "uncrewed_schedules_count": len(non_terminal),
# [LEGACY]                                 })
# [LEGACY]                             elif inferred is None:
# [LEGACY]                                 hangar_unknown.append(item_tuple)
# [LEGACY]                             continue
# [LEGACY] 
# [LEGACY]                         visible_candidates.append(item_tuple)
# [LEGACY] 
# [LEGACY]                     v3_positions = getattr(live_fleet_svc, "_v3_positions", {}) or {}
# [LEGACY]                     v3_ts = getattr(live_fleet_svc, "_v3_position_timestamps", {}) or {}
# [LEGACY]                     now_m = time.monotonic()
# [LEGACY]                     sem = asyncio.Semaphore(4)
# [LEGACY]                     rate_limited = False
# [LEGACY] 
# [LEGACY]                     async def _fetch_candidate_pos(aid: str):
# [LEGACY]                         nonlocal rate_limited
# [LEGACY]                         cached_p = v3_positions.get(aid)
# [LEGACY]                         if cached_p is not None and (now_m - float(v3_ts.get(aid, 0.0))) < 300.0:
# [LEGACY]                             return aid, cached_p
# [LEGACY]                         if rate_limited:
# [LEGACY]                             return aid, cached_p
# [LEGACY]                         async with sem:
# [LEGACY]                             if rate_limited:
# [LEGACY]                                 return aid, cached_p
# [LEGACY]                             try:
# [LEGACY]                                 pos = await client.get_aircraft_position(aid)
# [LEGACY]                                 v3_positions[aid] = pos
# [LEGACY]                                 v3_ts[aid] = time.monotonic()
# [LEGACY]                                 return aid, pos
# [LEGACY]                             except IFLiveRateLimitError:
# [LEGACY]                                 rate_limited = True
# [LEGACY]                                 return aid, cached_p
# [LEGACY]                             except Exception:
# [LEGACY]                                 return aid, cached_p
# [LEGACY] 
# [LEGACY]                     async def _fetch_hangar_airport(aid: str):
# [LEGACY]                         nonlocal rate_limited
# [LEGACY]                         cached_entry = self._hangar_location_cache.get(aid)
# [LEGACY]                         if cached_entry is not None and (now_m - cached_entry[0]) < 300.0:
# [LEGACY]                             return aid, cached_entry[1]
# [LEGACY]                         if rate_limited or not hasattr(client, "list_aircraft_flights"):
# [LEGACY]                             return aid, cached_entry[1] if cached_entry else ""
# [LEGACY]                         async with sem:
# [LEGACY]                             if rate_limited:
# [LEGACY]                                 return aid, cached_entry[1] if cached_entry else ""
# [LEGACY]                             try:
# [LEGACY]                                 page = await client.list_aircraft_flights(aid, page=1, page_size=1)
# [LEGACY]                                 items = getattr(page, "items", None) or []
# [LEGACY]                                 dest = str(_get(items[0], "destinationIcao") or _get(items[0], "destination_icao") or "").strip().upper() if items else ""
# [LEGACY]                                 if dest:
# [LEGACY]                                     self._hangar_location_cache[aid] = (time.monotonic(), dest)
# [LEGACY]                                 return aid, dest
# [LEGACY]                             except IFLiveRateLimitError:
# [LEGACY]                                 rate_limited = True
# [LEGACY]                                 return aid, cached_entry[1] if cached_entry else ""
# [LEGACY]                             except Exception:
# [LEGACY]                                 return aid, cached_entry[1] if cached_entry else ""
# [LEGACY] 
# [LEGACY]                     pos_results = await asyncio.gather(*(_fetch_candidate_pos(c[1]) for c in visible_candidates))
# [LEGACY]                     pos_by_id = dict(pos_results)
# [LEGACY] 
# [LEGACY]                     hangar_results = await asyncio.gather(*(_fetch_hangar_airport(c[1]) for c in hangar_unknown))
# [LEGACY]                     hangar_by_id = dict(hangar_results)
# [LEGACY] 
# [LEGACY]                     for (
# [LEGACY]                         _ac, org_ac_id, content_ac_id, reg, canonical_icao,
# [LEGACY]                         capacity, model_name, livery_name, uncrewed_cnt,
# [LEGACY]                     ) in visible_candidates:
# [LEGACY]                         pos = pos_by_id.get(org_ac_id)
# [LEGACY]                         if pos is None:
# [LEGACY]                             continue
# [LEGACY]                         state = int(_get(pos, "state", 0) or 0)
# [LEGACY]                         if state in (2, 4):  # 2=In flight, 4=Stopped
# [LEGACY]                             continue
# [LEGACY]                         if not (_get(pos, "is_on_ground", False) or state in (0, 1, 5)):
# [LEGACY]                             continue
# [LEGACY]                         try:
# [LEGACY]                             lat = float(_get(pos, "latitude"))
# [LEGACY]                             lon = float(_get(pos, "longitude"))
# [LEGACY]                         except (TypeError, ValueError):
# [LEGACY]                             continue
# [LEGACY]                         dist_nm = _haversine_nm(lat, lon, hub_lat, hub_lon)
# [LEGACY]                         if dist_nm > radius_nm:
# [LEGACY]                             continue
# [LEGACY]                         eligible_frames.append({
# [LEGACY]                             "if_org_aircraft_id": org_ac_id,
# [LEGACY]                             "content_aircraft_id": content_ac_id,
# [LEGACY]                             "registration": reg,
# [LEGACY]                             "icao": canonical_icao,
# [LEGACY]                             "model": model_name or canonical_icao,
# [LEGACY]                             "livery_name": livery_name or "Qatar Airways",
# [LEGACY]                             "capacity": capacity,
# [LEGACY]                             "distance_nm": round(dist_nm, 1),
# [LEGACY]                             "uncrewed_schedules_count": uncrewed_cnt,
# [LEGACY]                         })
# [LEGACY] 
# [LEGACY]                     for (
# [LEGACY]                         _ac, org_ac_id, content_ac_id, reg, canonical_icao,
# [LEGACY]                         capacity, model_name, livery_name, uncrewed_cnt,
# [LEGACY]                     ) in hangar_unknown:
# [LEGACY]                         if hangar_by_id.get(org_ac_id) == hub_icao:
# [LEGACY]                             eligible_frames.append({
# [LEGACY]                                 "if_org_aircraft_id": org_ac_id,
# [LEGACY]                                 "content_aircraft_id": content_ac_id,
# [LEGACY]                                 "registration": reg,
# [LEGACY]                                 "icao": canonical_icao,
# [LEGACY]                                 "model": model_name or canonical_icao,
# [LEGACY]                                 "livery_name": livery_name or "Qatar Airways",
# [LEGACY]                                 "capacity": capacity,
# [LEGACY]                                 "distance_nm": 0.0,
# [LEGACY]                                 "uncrewed_schedules_count": uncrewed_cnt,
# [LEGACY]                             })
# [LEGACY] 
# [LEGACY]                     eligible_frames.sort(key=lambda item: item["registration"])
# [LEGACY]                     return eligible_frames, None
# [LEGACY]             except IFLiveError as exc:
# [LEGACY]                 log.warning("IF Live error loading dispatchable frames: %s", exc)
# [LEGACY]                 return [], f"Infinite Flight Live API error: {exc}"
# [LEGACY]             except Exception as exc:
# [LEGACY]                 log.exception("Unexpected error in targeted dispatchable frames lookup")
# [LEGACY]                 return [], f"Could not load Infinite Flight Live fleet: {exc}"
# [LEGACY] 
# [LEGACY]         # Fallback: standard get_live_fleet (e.g. mocked manager in unit tests)
# [LEGACY]         try:
# [LEGACY]             snapshot = await manager.get_live_fleet(org_id)
# [LEGACY]         except IFLiveError as exc:
# [LEGACY]             log.warning("IF Live error loading dispatchable frames: %s", exc)
# [LEGACY]             return [], f"Infinite Flight Live API error: {exc}"
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.exception("Unexpected error loading dispatchable frames")
# [LEGACY]             return [], f"Could not load Infinite Flight Live fleet: {exc}"
# [LEGACY] 
# [LEGACY]         if isinstance(snapshot, (list, tuple, set)):
# [LEGACY]             fleet_list = list(snapshot)
# [LEGACY]         elif isinstance(getattr(snapshot, "aircraft_by_id", None), dict) and snapshot.aircraft_by_id:
# [LEGACY]             fleet_list = list(snapshot.aircraft_by_id.values())
# [LEGACY]         else:
# [LEGACY]             fleet_list = list(getattr(snapshot, "fleet_list", None) or [])
# [LEGACY] 
# [LEGACY]         if db_fleet_svc is not None and fleet_list:
# [LEGACY]             await db_fleet_svc.enrich_fleet(fleet_list)
# [LEGACY] 
# [LEGACY]         return self._filter_snapshot_frames_at_hub(
# [LEGACY]             fleet_list, locked_regs, hub_lat, hub_lon, radius_nm, hub_icao=hub_icao
# [LEGACY]         ), None
# [LEGACY] 
# [LEGACY]     def _filter_snapshot_frames_at_hub(
# [LEGACY]         self,
# [LEGACY]         fleet_list: List[Any],
# [LEGACY]         locked_regs: Set[str],
# [LEGACY]         hub_lat: float,
# [LEGACY]         hub_lon: float,
# [LEGACY]         radius_nm: float,
# [LEGACY]         hub_icao: str = "OTHH",
# [LEGACY]     ) -> List[Dict[str, Any]]:
# [LEGACY]         eligible_frames: List[Dict[str, Any]] = []
# [LEGACY]         now_m = time.monotonic()
# [LEGACY]         for ac in fleet_list:
# [LEGACY]             reg = str(_get(ac, "registration", "") or "").strip().upper()
# [LEGACY]             if not reg or _strip_reg(reg) in locked_regs:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             if int(_get(ac, "status", 0) or 0) != 0:
# [LEGACY]                 continue
# [LEGACY]             if _get(ac, "is_stopped", False) or _get(ac, "is_actively_flying", False):
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             schedules = list(_get(ac, "schedules", []) or [])
# [LEGACY]             non_terminal = [
# [LEGACY]                 s for s in schedules if _schedule_status(s) not in TERMINAL_SCHEDULE_STATUSES
# [LEGACY]             ]
# [LEGACY]             if any(_get(s, "crew", []) for s in non_terminal):
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             org_ac_id = str(_get(ac, "id") or _get(ac, "aircraft_id") or "")
# [LEGACY]             dist_nm: Optional[float] = None
# [LEGACY]             if _get(ac, "is_on_ground", False) or _get(ac, "is_parked", False):
# [LEGACY]                 try:
# [LEGACY]                     lat = float(_get(ac, "latitude"))
# [LEGACY]                     lon = float(_get(ac, "longitude"))
# [LEGACY]                     d = _haversine_nm(lat, lon, hub_lat, hub_lon)
# [LEGACY]                     if d <= radius_nm:
# [LEGACY]                         dist_nm = round(d, 1)
# [LEGACY]                 except (TypeError, ValueError):
# [LEGACY]                     dist_nm = None
# [LEGACY] 
# [LEGACY]             if dist_nm is None and self._is_hangared_aircraft(ac):
# [LEGACY]                 inferred = self._infer_hub_from_schedules(schedules, hub_icao)
# [LEGACY]                 if inferred is True:
# [LEGACY]                     dist_nm = 0.0
# [LEGACY]                 elif inferred is None and org_ac_id:
# [LEGACY]                     cached_entry = self._hangar_location_cache.get(org_ac_id)
# [LEGACY]                     if cached_entry and (now_m - cached_entry[0]) < 300.0 and cached_entry[1] == hub_icao:
# [LEGACY]                         dist_nm = 0.0
# [LEGACY] 
# [LEGACY]             if dist_nm is None:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             db_ac = _get(ac, "db_aircraft") or {}
# [LEGACY]             db_icao = str(db_ac.get("icao") or "")
# [LEGACY]             livery_name = str(_get(ac, "livery_name") or db_ac.get("liveryname") or "")
# [LEGACY]             model_name = str(_get(ac, "model") or db_ac.get("name") or "")
# [LEGACY] 
# [LEGACY]             ok, canonical_icao, capacity = self.is_eligible_qr_passenger_frame(
# [LEGACY]                 registration=reg,
# [LEGACY]                 icao=db_icao,
# [LEGACY]                 livery_name=livery_name,
# [LEGACY]                 model_name=model_name,
# [LEGACY]             )
# [LEGACY]             if not ok or not canonical_icao:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             content_ac_id = str(_get(ac, "content_aircraft_id") or "")
# [LEGACY]             if not content_ac_id:
# [LEGACY]                 raw_ac_id = str(_get(ac, "aircraft_id") or "")
# [LEGACY]                 if raw_ac_id and raw_ac_id != org_ac_id:
# [LEGACY]                     content_ac_id = raw_ac_id
# [LEGACY] 
# [LEGACY]             eligible_frames.append(
# [LEGACY]                 {
# [LEGACY]                     "if_org_aircraft_id": org_ac_id,
# [LEGACY]                     "content_aircraft_id": content_ac_id,
# [LEGACY]                     "registration": reg,
# [LEGACY]                     "icao": canonical_icao,
# [LEGACY]                     "model": model_name or canonical_icao,
# [LEGACY]                     "livery_name": livery_name or "Qatar Airways",
# [LEGACY]                     "capacity": capacity,
# [LEGACY]                     "distance_nm": dist_nm,
# [LEGACY]                     "uncrewed_schedules_count": len(non_terminal),
# [LEGACY]                 }
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         eligible_frames.sort(key=lambda item: item["registration"])
# [LEGACY]         return eligible_frames
# [LEGACY] 
# [LEGACY]     async def _resolve_matching_db_aircraft_ids(
# [LEGACY]         self,
# [LEGACY]         content_aircraft_id: str,
# [LEGACY]         canonical_icao: str,
# [LEGACY]         model_name: str = "",
# [LEGACY]     ) -> List[int]:
# [LEGACY]         """Resolve all CrewCenter aircraft.id values corresponding to a fleet frame."""
# [LEGACY]         matched_ids: Set[int] = set()
# [LEGACY]         fleet_service = getattr(self.bot, "fleet_service", None)
# [LEGACY]         if fleet_service is not None and content_aircraft_id:
# [LEGACY]             direct = await fleet_service.match_aircraft_by_if_id(content_aircraft_id)
# [LEGACY]             if direct and direct.get("id") is not None:
# [LEGACY]                 matched_ids.add(int(direct["id"]))
# [LEGACY] 
# [LEGACY]         alias_icao = str((self.load_config().get("icao_aliases") or {}).get(canonical_icao) or "").upper()
# [LEGACY]         accepted_icaos = {canonical_icao.upper()}
# [LEGACY]         if alias_icao:
# [LEGACY]             accepted_icaos.add(alias_icao)
# [LEGACY] 
# [LEGACY]         aircraft_model = getattr(self.bot, "aircraft_model", None)
# [LEGACY]         if aircraft_model is not None:
# [LEGACY]             all_rows = await aircraft_model.get_all_aircraft()
# [LEGACY]             for row in all_rows or []:
# [LEGACY]                 if row.get("id") is None:
# [LEGACY]                     continue
# [LEGACY]                 livery = str(row.get("liveryname") or "").strip().lower()
# [LEGACY]                 if "cargo" in livery:
# [LEGACY]                     continue
# [LEGACY]                 if livery and "qatar" not in livery:
# [LEGACY]                     continue
# [LEGACY]                 row_icao = str(row.get("icao") or "").strip().upper()
# [LEGACY]                 row_name = str(row.get("name") or "").strip().lower()
# [LEGACY]                 if row_icao in accepted_icaos:
# [LEGACY]                     matched_ids.add(int(row["id"]))
# [LEGACY]                 elif canonical_icao == "A35K" and "350-1000" in row_name:
# [LEGACY]                     matched_ids.add(int(row["id"]))
# [LEGACY]                 elif model_name and model_name.strip().lower() == row_name and "qatar" in livery:
# [LEGACY]                     matched_ids.add(int(row["id"]))
# [LEGACY] 
# [LEGACY]         return sorted(matched_ids)
# [LEGACY] 
# [LEGACY]     async def check_operation_and_routes(
# [LEGACY]         self,
# [LEGACY]         operation: str,
# [LEGACY]         frame: Dict[str, Any],
# [LEGACY]     ) -> Dict[str, Any]:
# [LEGACY]         """Validate EAST/WEST pool eligibility (including 90% gate) and find matching routes."""
# [LEGACY]         op = str(operation or "").strip().upper()
# [LEGACY]         if op not in ("EAST", "WEST"):
# [LEGACY]             return {"ok": False, "error": f"Unsupported operation `{operation}`."}
# [LEGACY] 
# [LEGACY]         cfg = self.load_config()
# [LEGACY]         target_pax = int(cfg.get("target_pax") or 5000)
# [LEGACY]         ratio = float(cfg.get("west_min_pool_ratio") or 0.90)
# [LEGACY]         capacity = int(frame.get("capacity") or 0)
# [LEGACY]         pool = await self.bot.christmas_model.get_pool_summary(target_pax)
# [LEGACY] 
# [LEGACY]         if op == "WEST":
# [LEGACY]             min_required = math.ceil(ratio * capacity)
# [LEGACY]             othh_available = int(pool.get("othh_available") or 0)
# [LEGACY]             if othh_available < min_required:
# [LEGACY]                 return {
# [LEGACY]                     "ok": False,
# [LEGACY]                     "error": (
# [LEGACY]                         f"⛔ **West Distribution Unavailable for {frame['registration']} ({frame['icao']})**\n"
# [LEGACY]                         f"West dispatches require at least **90%** of aircraft capacity available at `{self._hub_icao()}`.\n"
# [LEGACY]                         f"• Available at `{self._hub_icao()}`: **{othh_available:,} PAX**\n"
# [LEGACY]                         f"• Required for `{frame['icao']}` ({capacity} seats): **{min_required:,} PAX**\n\n"
# [LEGACY]                         f"Please select **🟢 East Collection** to bring more passengers into Doha first!"
# [LEGACY]                     ),
# [LEGACY]                     "pool": pool,
# [LEGACY]                 }
# [LEGACY]             allocated_pax = min(capacity, othh_available)
# [LEGACY]             airports_map = cfg.get("west_airports") or {}
# [LEGACY]         else:
# [LEGACY]             east_available = int(pool.get("east_available") or 0)
# [LEGACY]             if east_available <= 0:
# [LEGACY]                 return {
# [LEGACY]                     "ok": False,
# [LEGACY]                     "error": (
# [LEGACY]                         "🎯 **East Collection Target Reached**\n"
# [LEGACY]                         f"All **{target_pax:,} passengers** are already collected or currently dispatched inbound. "
# [LEGACY]                         "Switch to **🔵 West Distribution** to fly passengers onward from Doha!"
# [LEGACY]                     ),
# [LEGACY]                     "pool": pool,
# [LEGACY]                 }
# [LEGACY]             allocated_pax = min(capacity, east_available)
# [LEGACY]             airports_map = cfg.get("east_airports") or {}
# [LEGACY] 
# [LEGACY]         aircraft_db_ids = await self._resolve_matching_db_aircraft_ids(
# [LEGACY]             content_aircraft_id=str(frame.get("content_aircraft_id") or ""),
# [LEGACY]             canonical_icao=str(frame.get("icao") or ""),
# [LEGACY]             model_name=str(frame.get("model") or ""),
# [LEGACY]         )
# [LEGACY]         route_rows = await self.bot.routes_model.find_routes_from_origin_to_destinations_for_aircraft(
# [LEGACY]             origin_icao=self._hub_icao(),
# [LEGACY]             destination_icaos=list(airports_map.keys()),
# [LEGACY]             aircraft_ids=aircraft_db_ids,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         by_dest: Dict[str, Dict[str, Any]] = {}
# [LEGACY]         for row in route_rows:
# [LEGACY]             arr = str(row.get("arr") or "").strip().upper()
# [LEGACY]             if not arr or arr in by_dest:
# [LEGACY]                 continue
# [LEGACY]             fltnums = [f.strip() for f in str(row.get("fltnum") or "").split(",") if f.strip()]
# [LEGACY]             outbound_flt = fltnums[0] if fltnums else ""
# [LEGACY]             return_flts = await self.bot.routes_model.find_flight_numbers_by_icao(arr, self._hub_icao())
# [LEGACY]             by_dest[arr] = {
# [LEGACY]                 "icao": arr,
# [LEGACY]                 "city": airports_map.get(arr, arr),
# [LEGACY]                 "outbound_fltnum": outbound_flt,
# [LEGACY]                 "return_fltnum": return_flts[0] if return_flts else outbound_flt,
# [LEGACY]                 "duration_seconds": int(row.get("duration") or 0),
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         if not by_dest:
# [LEGACY]             region_word = "Eastern" if op == "EAST" else "Western"
# [LEGACY]             return {
# [LEGACY]                 "ok": False,
# [LEGACY]                 "error": (
# [LEGACY]                     f"❌ `{frame['registration']}` (`{frame['icao']}`) does not operate to any "
# [LEGACY]                     f"designated {region_word} airports for Christmas in our route database."
# [LEGACY]                 ),
# [LEGACY]                 "pool": pool,
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         destinations = sorted(by_dest.values(), key=lambda d: d["icao"])
# [LEGACY]         return {
# [LEGACY]             "ok": True,
# [LEGACY]             "operation": op,
# [LEGACY]             "allocated_pax": allocated_pax,
# [LEGACY]             "pool": pool,
# [LEGACY]             "destinations": destinations,
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     async def create_dispatch(
# [LEGACY]         self,
# [LEGACY]         pilot: Dict[str, Any],
# [LEGACY]         frame: Dict[str, Any],
# [LEGACY]         operation: str,
# [LEGACY]         destination: Dict[str, Any],
# [LEGACY]         copilot: Optional[Dict[str, Any]] = None,
# [LEGACY]     ) -> Dict[str, Any]:
# [LEGACY]         """Atomically reserve PAX, create 2 IF Live legs, and record the dispatch pair."""
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if manager is None:
# [LEGACY]             return {"ok": False, "error": "Infinite Flight Live is unavailable."}
# [LEGACY] 
# [LEGACY]         pilot_id = int(pilot["id"])
# [LEGACY]         pilot_if_id = str(pilot.get("ifuserid") or "").strip()
# [LEGACY]         pilot_callsign = str(pilot.get("callsign") or "PILOT")
# [LEGACY]         copilot_id = int(copilot["id"]) if copilot else None
# [LEGACY]         copilot_if_id = str(copilot.get("ifuserid") or "").strip() if copilot else None
# [LEGACY]         copilot_callsign = str(copilot.get("callsign") or "") if copilot else ""
# [LEGACY] 
# [LEGACY]         if copilot_id is not None and copilot_id == pilot_id:
# [LEGACY]             return {"ok": False, "error": "You cannot select yourself as your co-pilot."}
# [LEGACY]         if copilot_id is not None and not copilot_if_id:
# [LEGACY]             return {"ok": False, "error": "Selected co-pilot has no linked Infinite Flight User ID."}
# [LEGACY] 
# [LEGACY]         max_dispatches = int(self.load_config().get("max_active_dispatches_per_pilot") or 2)
# [LEGACY]         hub = self._hub_icao()
# [LEGACY]         dest_icao = str(destination["icao"]).strip().upper()
# [LEGACY]         reg = str(frame["registration"]).strip().upper()
# [LEGACY]         if_org_aircraft_id = str(frame["if_org_aircraft_id"])
# [LEGACY] 
# [LEGACY]         async with self._dispatch_lock:
# [LEGACY]             if await self.bot.christmas_model.count_active_dispatches_for_pilot(pilot_id) >= max_dispatches:
# [LEGACY]                 return {
# [LEGACY]                     "ok": False,
# [LEGACY]                     "error": f"You already have the maximum of **{max_dispatches}** active Christmas dispatches.",
# [LEGACY]                 }
# [LEGACY]             if (
# [LEGACY]                 copilot_id is not None
# [LEGACY]                 and await self.bot.christmas_model.count_active_dispatches_for_pilot(copilot_id) >= max_dispatches
# [LEGACY]             ):
# [LEGACY]                 return {
# [LEGACY]                     "ok": False,
# [LEGACY]                     "error": f"Co-pilot `{copilot_callsign}` already has **{max_dispatches}** active Christmas dispatches.",
# [LEGACY]                 }
# [LEGACY]             if await self.bot.christmas_model.get_active_legs_for_registration(reg):
# [LEGACY]                 return {
# [LEGACY]                     "ok": False,
# [LEGACY]                     "error": f"`{reg}` was just claimed by another pilot. Please choose a different aircraft.",
# [LEGACY]                 }
# [LEGACY] 
# [LEGACY]             recheck = await self.check_operation_and_routes(operation, frame)
# [LEGACY]             if not recheck.get("ok"):
# [LEGACY]                 return {"ok": False, "error": recheck.get("error")}
# [LEGACY]             allocated_pax = int(recheck["allocated_pax"])
# [LEGACY] 
# [LEGACY]             dispatch_code = await self.bot.christmas_model.generate_next_dispatch_code()
# [LEGACY]             leg1_callsign = str(destination.get("outbound_fltnum") or dispatch_code).strip()
# [LEGACY]             leg2_callsign = str(destination.get("return_fltnum") or leg1_callsign).strip()
# [LEGACY] 
# [LEGACY]             created_ids: List[str] = []
# [LEGACY]             async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
# [LEGACY]                 live_schedules = await client.list_aircraft_schedules(if_org_aircraft_id)
# [LEGACY]                 active_live = [
# [LEGACY]                     s for s in (live_schedules or [])
# [LEGACY]                     if _schedule_status(s) not in TERMINAL_SCHEDULE_STATUSES
# [LEGACY]                 ]
# [LEGACY]                 if any(_get(s, "crew", []) for s in active_live):
# [LEGACY]                     return {
# [LEGACY]                         "ok": False,
# [LEGACY]                         "error": f"`{reg}` now has an assigned crewed schedule on Infinite Flight Live.",
# [LEGACY]                     }
# [LEGACY] 
# [LEGACY]                 try:
# [LEGACY]                     leg1_req = IFScheduleRequest(
# [LEGACY]                         callsign=leg1_callsign,
# [LEGACY]                         flight_type=PersistentFlightType.COMMERCIAL,
# [LEGACY]                         origin_icao=hub,
# [LEGACY]                         destination_icao=dest_icao,
# [LEGACY]                         is_timeless=True,
# [LEGACY]                         briefing=f"QRV Christmas Ops 2026 | {dispatch_code} | Leg 1 ({operation})",
# [LEGACY]                     )
# [LEGACY]                     leg1_sched = await client.create_schedule(if_org_aircraft_id, leg1_req)
# [LEGACY]                     created_ids.append(str(leg1_sched.id))
# [LEGACY] 
# [LEGACY]                     leg2_req = IFScheduleRequest(
# [LEGACY]                         callsign=leg2_callsign,
# [LEGACY]                         flight_type=PersistentFlightType.COMMERCIAL,
# [LEGACY]                         origin_icao=dest_icao,
# [LEGACY]                         destination_icao=hub,
# [LEGACY]                         is_timeless=True,
# [LEGACY]                         briefing=f"QRV Christmas Ops 2026 | {dispatch_code} | Leg 2 ({operation})",
# [LEGACY]                     )
# [LEGACY]                     leg2_sched = await client.create_schedule(if_org_aircraft_id, leg2_req)
# [LEGACY]                     created_ids.append(str(leg2_sched.id))
# [LEGACY] 
# [LEGACY]                     await client.reorder_schedules(if_org_aircraft_id, str(leg1_sched.id), after_id=None)
# [LEGACY]                     await client.reorder_schedules(
# [LEGACY]                         if_org_aircraft_id,
# [LEGACY]                         str(leg2_sched.id),
# [LEGACY]                         after_id=str(leg1_sched.id),
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                     await client.assign_crew(
# [LEGACY]                         str(leg1_sched.id),
# [LEGACY]                         pilot_if_id,
# [LEGACY]                         int(PersistentFlightCrewMemberRole.CAPTAIN),
# [LEGACY]                     )
# [LEGACY]                     await client.assign_crew(
# [LEGACY]                         str(leg2_sched.id),
# [LEGACY]                         pilot_if_id,
# [LEGACY]                         int(PersistentFlightCrewMemberRole.CAPTAIN),
# [LEGACY]                     )
# [LEGACY]                     if copilot_if_id:
# [LEGACY]                         await client.assign_crew(
# [LEGACY]                             str(leg1_sched.id),
# [LEGACY]                             copilot_if_id,
# [LEGACY]                             int(PersistentFlightCrewMemberRole.FIRST_OFFICER),
# [LEGACY]                         )
# [LEGACY]                         await client.assign_crew(
# [LEGACY]                             str(leg2_sched.id),
# [LEGACY]                             copilot_if_id,
# [LEGACY]                             int(PersistentFlightCrewMemberRole.FIRST_OFFICER),
# [LEGACY]                         )
# [LEGACY] 
# [LEGACY]                     pair = await self.bot.christmas_model.create_dispatch_pair(
# [LEGACY]                         operation_type=operation,
# [LEGACY]                         registration=reg,
# [LEGACY]                         destination_icao=dest_icao,
# [LEGACY]                         allocated_pax=allocated_pax,
# [LEGACY]                         leg1_schedule_id=str(leg1_sched.id),
# [LEGACY]                         leg2_schedule_id=str(leg2_sched.id),
# [LEGACY]                         pilot_id=pilot_id,
# [LEGACY]                         copilot_id=copilot_id,
# [LEGACY]                         dispatch_code=dispatch_code,
# [LEGACY]                     )
# [LEGACY]                 except Exception as exc:
# [LEGACY]                     log.exception("Failed creating Christmas dispatch %s on %s", dispatch_code, reg)
# [LEGACY]                     for sched_id in reversed(created_ids):
# [LEGACY]                         try:
# [LEGACY]                             await client.delete_schedule(sched_id)
# [LEGACY]                         except Exception:
# [LEGACY]                             log.warning("Cleanup delete_schedule failed for %s", sched_id)
# [LEGACY]                     return {"ok": False, "error": f"Could not create dispatch: {exc}"}
# [LEGACY] 
# [LEGACY]         ticket_per_pax = int(self.load_config().get("ticket_per_pax") or 1)
# [LEGACY]         ticket_reward = allocated_pax * ticket_per_pax
# [LEGACY] 
# [LEGACY]         simbrief_leg1 = self._build_simbrief_link(hub, dest_icao, frame["icao"], pilot_callsign, leg1_callsign)
# [LEGACY]         simbrief_leg2 = self._build_simbrief_link(dest_icao, hub, frame["icao"], pilot_callsign, leg2_callsign)
# [LEGACY]         flightaware_leg1 = self._build_flightaware_link(hub, dest_icao)
# [LEGACY]         flightaware_leg2 = self._build_flightaware_link(dest_icao, hub)
# [LEGACY] 
# [LEGACY]         return {
# [LEGACY]             "ok": True,
# [LEGACY]             "dispatch_code": pair["dispatch_code"],
# [LEGACY]             "operation": operation,
# [LEGACY]             "registration": reg,
# [LEGACY]             "aircraft_icao": frame["icao"],
# [LEGACY]             "aircraft_model": frame.get("model") or frame["icao"],
# [LEGACY]             "hub_icao": hub,
# [LEGACY]             "destination_icao": dest_icao,
# [LEGACY]             "destination_city": destination.get("city") or dest_icao,
# [LEGACY]             "allocated_pax": allocated_pax,
# [LEGACY]             "ticket_reward": ticket_reward,
# [LEGACY]             "leg1_schedule_id": str(leg1_sched.id),
# [LEGACY]             "leg2_schedule_id": str(leg2_sched.id),
# [LEGACY]             "leg1_callsign": leg1_callsign,
# [LEGACY]             "leg2_callsign": leg2_callsign,
# [LEGACY]             "simbrief_leg1": simbrief_leg1,
# [LEGACY]             "simbrief_leg2": simbrief_leg2,
# [LEGACY]             "flightaware_leg1": flightaware_leg1,
# [LEGACY]             "flightaware_leg2": flightaware_leg2,
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     def _build_simbrief_link(
# [LEGACY]         self,
# [LEGACY]         origin: str,
# [LEGACY]         destination: str,
# [LEGACY]         aircraft_icao: str,
# [LEGACY]         callsign: str,
# [LEGACY]         flight_number: Optional[str] = None,
# [LEGACY]     ) -> Optional[str]:
# [LEGACY]         simbrief = getattr(self.bot, "simbrief_service", None)
# [LEGACY]         if simbrief is None:
# [LEGACY]             return None
# [LEGACY]         sb_type = "B788" if aircraft_icao == "B787" else aircraft_icao
# [LEGACY]         return simbrief.generate_dispatch_link(
# [LEGACY]             origin=origin,
# [LEGACY]             destination=destination,
# [LEGACY]             aircraft_type=sb_type,
# [LEGACY]             callsign=callsign,
# [LEGACY]             flight_number=flight_number,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     def _build_flightaware_link(self, origin: str, destination: str) -> Optional[str]:
# [LEGACY]         simbrief = getattr(self.bot, "simbrief_service", None)
# [LEGACY]         if simbrief is None or not hasattr(simbrief, "generate_flightaware_link"):
# [LEGACY]             return None
# [LEGACY]         return simbrief.generate_flightaware_link(origin=origin, destination=destination)
# [LEGACY] 
# [LEGACY]     async def _render_boarding_pass(self, **kwargs: Any) -> Optional[bytes]:
# [LEGACY]         bp_service = getattr(self.bot, "boarding_pass_service", None)
# [LEGACY]         if bp_service is None:
# [LEGACY]             return None
# [LEGACY]         try:
# [LEGACY]             return await bp_service.render_boarding_pass(kwargs)
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.warning("Boarding pass rendering failed: %s", exc)
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]     async def claim_open_return_leg(
# [LEGACY]         self,
# [LEGACY]         pilot: Dict[str, Any],
# [LEGACY]         schedule_id: str,
# [LEGACY]     ) -> Dict[str, Any]:
# [LEGACY]         """Claim an OPEN Leg 2 return flight for the given pilot."""
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if manager is None:
# [LEGACY]             return {"ok": False, "error": "Infinite Flight Live is unavailable."}
# [LEGACY] 
# [LEGACY]         pilot_id = int(pilot["id"])
# [LEGACY]         pilot_if_id = str(pilot.get("ifuserid") or "").strip()
# [LEGACY]         pilot_callsign = str(pilot.get("callsign") or "PILOT")
# [LEGACY]         max_dispatches = int(self.load_config().get("max_active_dispatches_per_pilot") or 2)
# [LEGACY] 
# [LEGACY]         async with self._dispatch_lock:
# [LEGACY]             if await self.bot.christmas_model.count_active_dispatches_for_pilot(pilot_id) >= max_dispatches:
# [LEGACY]                 return {
# [LEGACY]                     "ok": False,
# [LEGACY]                     "error": f"You already have the maximum of **{max_dispatches}** active Christmas dispatches.",
# [LEGACY]                 }
# [LEGACY] 
# [LEGACY]             leg = await self.bot.christmas_model.get_leg_by_schedule_id(schedule_id)
# [LEGACY]             if not leg or leg.get("status") != "OPEN":
# [LEGACY]                 return {"ok": False, "error": "That open return leg is no longer available."}
# [LEGACY] 
# [LEGACY]             async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
# [LEGACY]                 await client.assign_crew(
# [LEGACY]                     str(schedule_id),
# [LEGACY]                     pilot_if_id,
# [LEGACY]                     int(PersistentFlightCrewMemberRole.CAPTAIN),
# [LEGACY]                 )
# [LEGACY]                 claimed = await self.bot.christmas_model.claim_open_leg(schedule_id, pilot_id)
# [LEGACY]                 if not claimed:
# [LEGACY]                     try:
# [LEGACY]                         await client.remove_crew(str(schedule_id), pilot_if_id)
# [LEGACY]                     except Exception:
# [LEGACY]                         log.warning("Rollback remove_crew failed for open leg %s", schedule_id)
# [LEGACY]                     return {"ok": False, "error": "That open return leg was claimed by someone else."}
# [LEGACY] 
# [LEGACY]         cfg = self.load_config()
# [LEGACY]         origin = str(leg["origin_icao"]).upper()
# [LEGACY]         dest = str(leg["destination_icao"]).upper()
# [LEGACY]         frames_meta = self._load_fleet_frames()
# [LEGACY]         frame_entry = frames_meta.get(_strip_reg(leg["registration"])) or {}
# [LEGACY]         icao = self._canonical_icao(frame_entry.get("icao") or "A35K")
# [LEGACY]         allocated_pax = int(leg.get("allocated_pax") or 0)
# [LEGACY]         ticket_reward = allocated_pax * int(cfg.get("ticket_per_pax") or 1)
# [LEGACY]         return_flts = await self.bot.routes_model.find_flight_numbers_by_icao(origin, dest)
# [LEGACY]         flt = return_flts[0] if return_flts else leg["dispatch_code"]
# [LEGACY]         simbrief = self._build_simbrief_link(origin, dest, icao, pilot_callsign, flt)
# [LEGACY]         flightaware = self._build_flightaware_link(origin, dest)
# [LEGACY]         return {
# [LEGACY]             "ok": True,
# [LEGACY]             "leg": leg,
# [LEGACY]             "aircraft_icao": icao,
# [LEGACY]             "flight_number": flt,
# [LEGACY]             "simbrief_link": simbrief,
# [LEGACY]             "flightaware_link": flightaware,
# [LEGACY]             "ticket_reward": ticket_reward,
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     async def fetch_leg_v3_completed_flights(
# [LEGACY]         self,
# [LEGACY]         if_org_aircraft_id: Optional[str],
# [LEGACY]         *,
# [LEGACY]         limit: int = 4,
# [LEGACY]         page_size: int = 10,
# [LEGACY]     ) -> Dict[str, Any]:
# [LEGACY]         """Fetch latest completed IF PublicApi v3 flights for a dispatched aircraft."""
# [LEGACY]         org_ac_id = str(if_org_aircraft_id or "").strip()
# [LEGACY]         if not org_ac_id:
# [LEGACY]             return {"success": False, "flights": [], "error": "Aircraft UUID unavailable."}
# [LEGACY]         filing = getattr(self.bot, "pirep_filing_service", None)
# [LEGACY]         if filing is None or not hasattr(filing, "fetch_aircraft_completed_flights"):
# [LEGACY]             return {"success": False, "flights": [], "error": "PIREP filing service unavailable."}
# [LEGACY]         return await filing.fetch_aircraft_completed_flights(
# [LEGACY]             org_ac_id,
# [LEGACY]             limit=limit,
# [LEGACY]             page_size=page_size,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def resolve_copilot_from_v3_crew(
# [LEGACY]         self,
# [LEGACY]         crew: List[Dict[str, Any]],
# [LEGACY]         caller_pilot_id: int,
# [LEGACY]     ) -> Optional[Dict[str, Any]]:
# [LEGACY]         """Resolve a co-pilot from IF v3 flight crew excluding the filing Captain."""
# [LEGACY]         filing = getattr(self.bot, "pirep_filing_service", None)
# [LEGACY]         if filing is None or not hasattr(filing, "resolve_pilots_from_if_crew") or not crew:
# [LEGACY]             return None
# [LEGACY]         resolved = await filing.resolve_pilots_from_if_crew(crew)
# [LEGACY]         for key in ("pilot_1", "pilot_2"):
# [LEGACY]             candidate = resolved.get(key)
# [LEGACY]             if candidate and int(candidate["id"]) != int(caller_pilot_id):
# [LEGACY]                 return candidate
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     async def detect_leg_duration(
# [LEGACY]         self,
# [LEGACY]         pilot_discord_id: int,
# [LEGACY]         copilot_discord_id: Optional[int],
# [LEGACY]         origin_icao: str,
# [LEGACY]         destination_icao: str,
# [LEGACY]     ) -> Optional[Dict[str, Any]]:
# [LEGACY]         """Auto-detect flight duration from IF API v2 recent flights."""
# [LEGACY]         filing = getattr(self.bot, "pirep_filing_service", None)
# [LEGACY]         if filing is None:
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         origin = str(origin_icao).upper()
# [LEGACY]         dest = str(destination_icao).upper()
# [LEGACY]         for uid in (pilot_discord_id, copilot_discord_id):
# [LEGACY]             if not uid:
# [LEGACY]                 continue
# [LEGACY]             res = await filing.fetch_if_flights(int(uid), limit=6)
# [LEGACY]             if not res or not res.get("success"):
# [LEGACY]                 continue
# [LEGACY]             for flight in res.get("flights") or []:
# [LEGACY]                 f_dep = str(flight.get("departure") or "").upper()
# [LEGACY]                 f_arr = str(flight.get("arrival") or "").upper()
# [LEGACY]                 if f_dep == origin and f_arr == dest:
# [LEGACY]                     mins = self.parse_hhmm_to_minutes(str(flight.get("duration") or ""))
# [LEGACY]                     if mins is None and flight.get("duration_seconds"):
# [LEGACY]                         mins = int(flight["duration_seconds"]) // 60
# [LEGACY]                     if mins and mins > 0:
# [LEGACY]                         return {
# [LEGACY]                             "total_minutes": mins,
# [LEGACY]                             "duration_str": self.format_hhmm(mins),
# [LEGACY]                             "date": flight.get("date"),
# [LEGACY]                         }
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     def get_christmas_multiplier(self) -> Dict[str, str]:
# [LEGACY]         """Return fixed CrewCenter multiplier for Christmas flights (3x / 300000)."""
# [LEGACY]         cfg = self.load_config()
# [LEGACY]         raw_override = cfg.get("multiplier_override")
# [LEGACY]         raw_configured = cfg.get("pirep_multiplier")
# [LEGACY]         if raw_override is not None and str(raw_override).strip():
# [LEGACY]             code = str(raw_override).strip()
# [LEGACY]             label = MULTIPLIER_LABELS.get(code, code)
# [LEGACY]             return {"multiplier": code, "multiplier_label": label}
# [LEGACY]         if raw_configured is not None and str(raw_configured).strip():
# [LEGACY]             code = str(raw_configured).strip()
# [LEGACY]             configured_label = str(cfg.get("pirep_multiplier_label") or "").strip()
# [LEGACY]             label = configured_label or MULTIPLIER_LABELS.get(code, code)
# [LEGACY]             return {"multiplier": code, "multiplier_label": label}
# [LEGACY]         return {
# [LEGACY]             "multiplier": DEFAULT_CHRISTMAS_MULTIPLIER,
# [LEGACY]             "multiplier_label": DEFAULT_CHRISTMAS_MULTIPLIER_LABEL,
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     async def submit_cpsc_pirep(
# [LEGACY]         self,
# [LEGACY]         caller_pilot: Dict[str, Any],
# [LEGACY]         caller_discord_id: int,
# [LEGACY]         leg: Dict[str, Any],
# [LEGACY]         total_minutes: int,
# [LEGACY]         copilot_override: Optional[Dict[str, Any]] = None,
# [LEGACY]         flight_date: Optional[str] = None,
# [LEGACY]         clear_copilot: bool = False,
# [LEGACY]     ) -> Dict[str, Any]:
# [LEGACY]         """Submit Christmas PIREP(s) via CrewCenter and link Pilot 1's pirep_id."""
# [LEGACY]         cc_api = getattr(self.bot, "cc_api_manager", None)
# [LEGACY]         if cc_api is None:
# [LEGACY]             return {"ok": False, "error": "CrewCenter API is unavailable."}
# [LEGACY]         if total_minutes <= 0:
# [LEGACY]             return {"ok": False, "error": "Flight duration must be greater than 0 minutes."}
# [LEGACY] 
# [LEGACY]         schedule_id = str(leg["schedule_id"])
# [LEGACY]         fresh_leg = await self.bot.christmas_model.get_leg_by_schedule_id(schedule_id)
# [LEGACY]         if not fresh_leg or fresh_leg.get("status") == "CANCELLED":
# [LEGACY]             return {"ok": False, "error": "This dispatch leg is no longer valid."}
# [LEGACY]         if fresh_leg.get("pirep_id") is not None:
# [LEGACY]             return {
# [LEGACY]                 "ok": False,
# [LEGACY]                 "error": f"A PIREP (`#{fresh_leg['pirep_id']}`) is already linked to this leg.",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         caller_id = int(caller_pilot["id"])
# [LEGACY]         leg_pilot_id = fresh_leg.get("pilot_id")
# [LEGACY]         if leg_pilot_id is not None and int(leg_pilot_id) != caller_id:
# [LEGACY]             captain = fresh_leg.get("pilot_callsign") or f"Pilot #{leg_pilot_id}"
# [LEGACY]             return {
# [LEGACY]                 "ok": False,
# [LEGACY]                 "error": (
# [LEGACY]                     f"Only the Captain (`{captain}`) on `{fresh_leg['dispatch_code']}` "
# [LEGACY]                     "submits the PIREP for this leg (which files for both crew members)."
# [LEGACY]                 ),
# [LEGACY]             }
# [LEGACY]         if leg_pilot_id is None:
# [LEGACY]             await self.bot.christmas_model.set_leg_pilot_if_missing(schedule_id, caller_id)
# [LEGACY]             fresh_leg["pilot_id"] = caller_id
# [LEGACY] 
# [LEGACY]         if clear_copilot:
# [LEGACY]             await self.bot.christmas_model.update_leg_copilot(schedule_id, None)
# [LEGACY]             copilot_id: Optional[int] = None
# [LEGACY]             copilot_discord_id: Optional[int] = None
# [LEGACY]             copilot_callsign = ""
# [LEGACY]         elif copilot_override is not None:
# [LEGACY]             if int(copilot_override["id"]) == caller_id:
# [LEGACY]                 return {"ok": False, "error": "You cannot set yourself as co-pilot."}
# [LEGACY]             await self.bot.christmas_model.update_leg_copilot(schedule_id, int(copilot_override["id"]))
# [LEGACY]             copilot_id = int(copilot_override["id"])
# [LEGACY]             copilot_discord_id = (
# [LEGACY]                 int(copilot_override["discordid"])
# [LEGACY]                 if str(copilot_override.get("discordid") or "").isdigit()
# [LEGACY]                 else None
# [LEGACY]             )
# [LEGACY]             copilot_callsign = str(copilot_override.get("callsign") or f"Pilot #{copilot_id}")
# [LEGACY]         elif fresh_leg.get("copilot_id") is not None and int(fresh_leg["copilot_id"]) != caller_id:
# [LEGACY]             copilot_id = int(fresh_leg["copilot_id"])
# [LEGACY]             copilot_discord_id = (
# [LEGACY]                 int(fresh_leg["copilot_discordid"])
# [LEGACY]                 if str(fresh_leg.get("copilot_discordid") or "").isdigit()
# [LEGACY]                 else None
# [LEGACY]             )
# [LEGACY]             copilot_callsign = str(fresh_leg.get("copilot_callsign") or f"Pilot #{copilot_id}")
# [LEGACY]         else:
# [LEGACY]             copilot_id = None
# [LEGACY]             copilot_discord_id = None
# [LEGACY]             copilot_callsign = ""
# [LEGACY] 
# [LEGACY]         dual_pilot = copilot_id is not None
# [LEGACY]         p1_mins, p2_mins = self.split_duration_minutes(total_minutes, dual_pilot=dual_pilot)
# [LEGACY]         p1_duration = self.format_hhmm(p1_mins)
# [LEGACY]         p2_duration = self.format_hhmm(p2_mins)
# [LEGACY] 
# [LEGACY]         cfg = self.load_config()
# [LEGACY]         aircraft_id = int(cfg.get("pirep_aircraft_id") or 11)
# [LEGACY]         flight_num = self.format_flight_num(
# [LEGACY]             fresh_leg["registration"],
# [LEGACY]             fresh_leg["dispatch_code"],
# [LEGACY]             int(fresh_leg["leg_number"]),
# [LEGACY]         )
# [LEGACY]         origin = str(fresh_leg["origin_icao"]).upper()
# [LEGACY]         dest = str(fresh_leg["destination_icao"]).upper()
# [LEGACY]         raw_date = str(flight_date or "").strip()
# [LEGACY]         if raw_date:
# [LEGACY]             try:
# [LEGACY]                 datetime.strptime(raw_date, "%Y-%m-%d")
# [LEGACY]                 date_str = raw_date
# [LEGACY]             except ValueError:
# [LEGACY]                 date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
# [LEGACY]         else:
# [LEGACY]             date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
# [LEGACY] 
# [LEGACY]         mult_info = self.get_christmas_multiplier()
# [LEGACY]         mult_code = mult_info["multiplier"]
# [LEGACY]         mult_label = mult_info["multiplier_label"]
# [LEGACY] 
# [LEGACY]         p1_resp = await cc_api.submit_pirep(
# [LEGACY]             pilot_id=caller_id,
# [LEGACY]             flight_num=flight_num,
# [LEGACY]             departure=origin,
# [LEGACY]             arrival=dest,
# [LEGACY]             flight_time=p1_duration,
# [LEGACY]             date=date_str,
# [LEGACY]             aircraft_id=aircraft_id,
# [LEGACY]             fuel_used=0,
# [LEGACY]             multiplier=mult_code,
# [LEGACY]         )
# [LEGACY]         if not p1_resp or p1_resp.get("status") != 0:
# [LEGACY]             return {
# [LEGACY]                 "ok": False,
# [LEGACY]                 "error": f"CrewCenter rejected Pilot 1 PIREP submission: `{p1_resp}`",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         linked_pirep_id = await self.bot.pireps_model.find_latest_pirep_id(
# [LEGACY]             pilot_id=caller_id,
# [LEGACY]             flight_num=flight_num,
# [LEGACY]             departure=origin,
# [LEGACY]             arrival=dest,
# [LEGACY]         )
# [LEGACY]         if linked_pirep_id is None:
# [LEGACY]             await asyncio.sleep(0.5)
# [LEGACY]             linked_pirep_id = await self.bot.pireps_model.find_latest_pirep_id(
# [LEGACY]                 pilot_id=caller_id,
# [LEGACY]                 flight_num=flight_num,
# [LEGACY]                 departure=origin,
# [LEGACY]                 arrival=dest,
# [LEGACY]             )
# [LEGACY]         if linked_pirep_id is None:
# [LEGACY]             return {
# [LEGACY]                 "ok": False,
# [LEGACY]                 "error": (
# [LEGACY]                     "Pilot 1 PIREP was posted to CrewCenter, but its `pirep_id` could not yet be found in MySQL. "
# [LEGACY]                     "Wait a moment and check CrewCenter before retrying."
# [LEGACY]                 ),
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         await self.bot.christmas_model.link_pirep(schedule_id, linked_pirep_id)
# [LEGACY] 
# [LEGACY]         p2_result: Optional[Dict[str, Any]] = None
# [LEGACY]         if dual_pilot and copilot_id is not None:
# [LEGACY]             p2_resp = await cc_api.submit_pirep(
# [LEGACY]                 pilot_id=copilot_id,
# [LEGACY]                 flight_num=flight_num,
# [LEGACY]                 departure=origin,
# [LEGACY]                 arrival=dest,
# [LEGACY]                 flight_time=p2_duration,
# [LEGACY]                 date=date_str,
# [LEGACY]                 aircraft_id=aircraft_id,
# [LEGACY]                 fuel_used=0,
# [LEGACY]                 multiplier=mult_code,
# [LEGACY]             )
# [LEGACY]             p2_ok = bool(p2_resp and p2_resp.get("status") == 0)
# [LEGACY]             p2_result = {
# [LEGACY]                 "ok": p2_ok,
# [LEGACY]                 "callsign": copilot_callsign,
# [LEGACY]                 "duration": p2_duration,
# [LEGACY]                 "multiplier_label": mult_label,
# [LEGACY]                 "error": None if p2_ok else f"CrewCenter returned {p2_resp}",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         return {
# [LEGACY]             "ok": True,
# [LEGACY]             "flight_num": flight_num,
# [LEGACY]             "dispatch_code": fresh_leg["dispatch_code"],
# [LEGACY]             "leg_number": int(fresh_leg["leg_number"]),
# [LEGACY]             "origin_icao": origin,
# [LEGACY]             "destination_icao": dest,
# [LEGACY]             "pirep_id": linked_pirep_id,
# [LEGACY]             "allocated_pax": int(fresh_leg.get("allocated_pax") or 0),
# [LEGACY]             "pilot1": {
# [LEGACY]                 "callsign": caller_pilot.get("callsign") or f"Pilot #{caller_id}",
# [LEGACY]                 "duration": p1_duration,
# [LEGACY]                 "multiplier_label": mult_label,
# [LEGACY]             },
# [LEGACY]             "pilot2": p2_result,
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     async def run_sync_cycle(self) -> Dict[str, Any]:
# [LEGACY]         """Run one 2-minute sync cycle for IF Live status, recovery detection, and PIREP polling."""
# [LEGACY]         summary: Dict[str, Any] = {
# [LEGACY]             "arrived_updated": 0,
# [LEGACY]             "cancelled_dispatches": 0,
# [LEGACY]             "reopened_legs": 0,
# [LEGACY]             "approved_legs": 0,
# [LEGACY]             "rejected_legs": 0,
# [LEGACY]             "board_needs_refresh": False,
# [LEGACY]             "log_events": [],
# [LEGACY]             "dm_notifications": [],
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]         await self._sync_if_live_legs(summary)
# [LEGACY]         await self._poll_pending_pireps(summary)
# [LEGACY]         return summary
# [LEGACY] 
# [LEGACY]     async def _sync_if_live_legs(self, summary: Dict[str, Any]) -> None:
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         org_id = self._org_id()
# [LEGACY]         if manager is None or not org_id:
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         active_legs = await self.bot.christmas_model.get_active_legs()
# [LEGACY]         if not active_legs:
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             snapshot = await manager.get_live_fleet(org_id)
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.warning("Christmas sync could not fetch live fleet: %s", exc)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         schedules_by_id = {
# [LEGACY]             str(_get(s, "id")): s
# [LEGACY]             for s in (getattr(snapshot, "all_schedules", None) or [])
# [LEGACY]             if _get(s, "id")
# [LEGACY]         }
# [LEGACY]         cancelled_codes: Set[str] = set()
# [LEGACY] 
# [LEGACY]         for leg in active_legs:
# [LEGACY]             sched_id = str(leg["schedule_id"])
# [LEGACY]             dispatch_code = str(leg["dispatch_code"])
# [LEGACY]             if dispatch_code in cancelled_codes:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             sched = schedules_by_id.get(sched_id)
# [LEGACY]             if sched is None:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             status = _schedule_status(sched)
# [LEGACY]             if status == int(ScheduledFlightStatus.ARRIVED):
# [LEGACY]                 pilot_id_override, copilot_id_override = await self._resolve_arrived_crew(leg, sched)
# [LEGACY]                 if await self.bot.christmas_model.mark_leg_arrived(
# [LEGACY]                     sched_id,
# [LEGACY]                     pilot_id=pilot_id_override,
# [LEGACY]                     copilot_id=copilot_id_override,
# [LEGACY]                 ):
# [LEGACY]                     summary["arrived_updated"] += 1
# [LEGACY]                     summary["board_needs_refresh"] = True
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             crew = list(_get(sched, "crew", []) or [])
# [LEGACY]             actual_dep = _get(sched, "actual_departure_utc")
# [LEGACY]             lost_crew_before_takeoff = (not crew and not actual_dep) or (
# [LEGACY]                 status == int(ScheduledFlightStatus.CANCELLED) and not actual_dep
# [LEGACY]             )
# [LEGACY]             if not lost_crew_before_takeoff:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             if int(leg["leg_number"]) == 1:
# [LEGACY]                 await self._cancel_dispatch_with_if_live(dispatch_code)
# [LEGACY]                 cancelled_codes.add(dispatch_code)
# [LEGACY]                 summary["cancelled_dispatches"] += 1
# [LEGACY]                 summary["board_needs_refresh"] = True
# [LEGACY]                 summary["log_events"].append(
# [LEGACY]                     f"🚫 **Dispatch Cancelled (Unassigned before takeoff):** `{dispatch_code}` "
# [LEGACY]                     f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']})"
# [LEGACY]                 )
# [LEGACY]             elif int(leg["leg_number"]) == 2 and leg.get("status") == "DISPATCHED":
# [LEGACY]                 if await self.bot.christmas_model.reopen_leg(sched_id):
# [LEGACY]                     summary["reopened_legs"] += 1
# [LEGACY]                     summary["board_needs_refresh"] = True
# [LEGACY]                     summary["log_events"].append(
# [LEGACY]                         f"🔄 **Return Leg Reopened:** `{dispatch_code}` Leg 2 "
# [LEGACY]                         f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']}) "
# [LEGACY]                         "is now **OPEN** for any pilot to claim!"
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]     async def _resolve_arrived_crew(
# [LEGACY]         self,
# [LEGACY]         leg: Dict[str, Any],
# [LEGACY]         schedule: Any,
# [LEGACY]     ) -> Tuple[Optional[int], Optional[int]]:
# [LEGACY]         """Detect Captain/Co-pilot or StoppedFlightMonitor mid-flight recovery on arrived leg."""
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         if pilots_model is None:
# [LEGACY]             return None, None
# [LEGACY] 
# [LEGACY]         crew = list(_get(schedule, "crew", []) or [])
# [LEGACY]         captain_if_id = ""
# [LEGACY]         fo_if_id = ""
# [LEGACY]         for member in crew:
# [LEGACY]             uid = _crew_user_id(member)
# [LEGACY]             role = _crew_role(member)
# [LEGACY]             if not uid:
# [LEGACY]                 continue
# [LEGACY]             if role == int(PersistentFlightCrewMemberRole.CAPTAIN) and not captain_if_id:
# [LEGACY]                 captain_if_id = uid
# [LEGACY]             elif role == int(PersistentFlightCrewMemberRole.FIRST_OFFICER) and not fo_if_id:
# [LEGACY]                 fo_if_id = uid
# [LEGACY]             elif not captain_if_id:
# [LEGACY]                 captain_if_id = uid
# [LEGACY] 
# [LEGACY]         recovery_if_id = ""
# [LEGACY]         stopped_model = getattr(self.bot, "stopped_flight_model", None)
# [LEGACY]         if stopped_model is not None and hasattr(stopped_model, "get_incident"):
# [LEGACY]             try:
# [LEGACY]                 incident = await stopped_model.get_incident(str(leg["schedule_id"]))
# [LEGACY]                 if incident and incident.get("claim_user_id"):
# [LEGACY]                     recovery_if_id = str(incident["claim_user_id"]).strip()
# [LEGACY]             except Exception as exc:
# [LEGACY]                 log.debug("Could not check stopped flight incident for %s: %s", leg["schedule_id"], exc)
# [LEGACY] 
# [LEGACY]         existing_pilot_id = leg.get("pilot_id")
# [LEGACY]         existing_pilot_if = str(leg.get("pilot_ifuserid") or "").strip()
# [LEGACY] 
# [LEGACY]         async def _pilot_db_id(if_uid: str) -> Optional[int]:
# [LEGACY]             if not if_uid:
# [LEGACY]                 return None
# [LEGACY]             row = await pilots_model.get_active_pilot_by_ifuserid(if_uid)
# [LEGACY]             return int(row["id"]) if row and row.get("id") is not None else None
# [LEGACY] 
# [LEGACY]         pilot_override: Optional[int] = None
# [LEGACY]         copilot_override: Optional[int] = None
# [LEGACY] 
# [LEGACY]         if recovery_if_id and recovery_if_id != existing_pilot_if:
# [LEGACY]             rec_id = await _pilot_db_id(recovery_if_id)
# [LEGACY]             if rec_id is not None and rec_id != existing_pilot_id:
# [LEGACY]                 copilot_override = rec_id
# [LEGACY] 
# [LEGACY]         if copilot_override is None and fo_if_id:
# [LEGACY]             fo_id = await _pilot_db_id(fo_if_id)
# [LEGACY]             if fo_id is not None and fo_id != existing_pilot_id:
# [LEGACY]                 copilot_override = fo_id
# [LEGACY] 
# [LEGACY]         if copilot_override is None and captain_if_id and captain_if_id != existing_pilot_if:
# [LEGACY]             cap_id = await _pilot_db_id(captain_if_id)
# [LEGACY]             if cap_id is not None:
# [LEGACY]                 if existing_pilot_id is None:
# [LEGACY]                     pilot_override = cap_id
# [LEGACY]                 elif cap_id != existing_pilot_id:
# [LEGACY]                     copilot_override = cap_id
# [LEGACY] 
# [LEGACY]         return pilot_override, copilot_override
# [LEGACY] 
# [LEGACY]     async def _cancel_dispatch_with_if_live(self, dispatch_code: str) -> int:
# [LEGACY]         legs = await self.bot.christmas_model.get_dispatch_legs(dispatch_code)
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if manager is not None and legs:
# [LEGACY]             try:
# [LEGACY]                 async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
# [LEGACY]                     for leg in legs:
# [LEGACY]                         if leg.get("status") in ("DISPATCHED", "OPEN"):
# [LEGACY]                             try:
# [LEGACY]                                 await client.delete_schedule(str(leg["schedule_id"]))
# [LEGACY]                             except IFLiveNotFoundError:
# [LEGACY]                                 pass
# [LEGACY]                             except Exception as exc:
# [LEGACY]                                 log.warning(
# [LEGACY]                                     "Could not delete IF Live schedule %s: %s",
# [LEGACY]                                     leg["schedule_id"],
# [LEGACY]                                     exc,
# [LEGACY]                                 )
# [LEGACY]             except Exception as exc:
# [LEGACY]                 log.warning("Could not open IF Live client while cancelling %s: %s", dispatch_code, exc)
# [LEGACY]         return await self.bot.christmas_model.mark_dispatch_cancelled(dispatch_code)
# [LEGACY] 
# [LEGACY]     async def admin_cancel_dispatch(self, dispatch_code: str) -> Dict[str, Any]:
# [LEGACY]         """Cancel a dispatch cleanly on IF Live and release its reserved PAX."""
# [LEGACY]         code = str(dispatch_code or "").strip().upper()
# [LEGACY]         legs = await self.bot.christmas_model.get_dispatch_legs(code)
# [LEGACY]         if not legs:
# [LEGACY]             return {"ok": False, "error": f"No dispatch found with code `{code}`."}
# [LEGACY]         if any(int(leg.get("pax_credited") or 0) == 1 for leg in legs):
# [LEGACY]             return {
# [LEGACY]                 "ok": False,
# [LEGACY]                 "error": f"Dispatch `{code}` already has credited PAX and cannot be cancelled.",
# [LEGACY]             }
# [LEGACY]         affected = await self._cancel_dispatch_with_if_live(code)
# [LEGACY]         return {"ok": True, "dispatch_code": code, "cancelled_rows": affected}
# [LEGACY] 
# [LEGACY]     def _resolve_city_name(self, icao: str, cities_map: Dict[str, Any]) -> str:
# [LEGACY]         code = str(icao or "").strip().upper()
# [LEGACY]         if code in cities_map and cities_map[code]:
# [LEGACY]             return str(cities_map[code])
# [LEGACY]         if code == "OTHH":
# [LEGACY]             return "Doha"
# [LEGACY]         flightdata = getattr(self.bot, "flightdata", None)
# [LEGACY]         if flightdata is not None and hasattr(flightdata, "get_airport_data"):
# [LEGACY]             airport = flightdata.get_airport_data(code) or {}
# [LEGACY]             if airport.get("municipality"):
# [LEGACY]                 return str(airport["municipality"])
# [LEGACY]         return code
# [LEGACY] 
# [LEGACY]     def _resolve_aircraft_display_name(self, registration: str) -> str:
# [LEGACY]         frames_meta = self._load_fleet_frames()
# [LEGACY]         entry = frames_meta.get(_strip_reg(registration)) or {}
# [LEGACY]         if entry.get("model"):
# [LEGACY]             return str(entry["model"])
# [LEGACY]         raw_icao = str(entry.get("icao") or "").strip().upper()
# [LEGACY]         canonical = self._canonical_icao(raw_icao) if raw_icao else ""
# [LEGACY]         return (
# [LEGACY]             AIRCRAFT_DISPLAY_NAMES.get(raw_icao)
# [LEGACY]             or AIRCRAFT_DISPLAY_NAMES.get(canonical)
# [LEGACY]             or canonical
# [LEGACY]             or raw_icao
# [LEGACY]             or "Qatar Passenger"
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def _format_ticket_date(raw_date: Any) -> Optional[str]:
# [LEGACY]         if raw_date is None or raw_date == "":
# [LEGACY]             return None
# [LEGACY]         if hasattr(raw_date, "strftime"):
# [LEGACY]             return raw_date.strftime("%d %b %Y").upper()
# [LEGACY]         raw_str = str(raw_date).strip()
# [LEGACY]         if not raw_str:
# [LEGACY]             return None
# [LEGACY]         try:
# [LEGACY]             return datetime.fromisoformat(raw_str[:10]).strftime("%d %b %Y").upper()
# [LEGACY]         except ValueError:
# [LEGACY]             return raw_str.upper()
# [LEGACY] 
# [LEGACY]     async def _build_reward_ticket_dms(
# [LEGACY]         self,
# [LEGACY]         leg: Dict[str, Any],
# [LEGACY]         pirep_id: int,
# [LEGACY]         pirep_row: Dict[str, Any],
# [LEGACY]         dual_pilot: bool,
# [LEGACY]         p1_tickets: int,
# [LEGACY]         p2_tickets: int,
# [LEGACY]         cfg: Dict[str, Any],
# [LEGACY]         event_name: str,
# [LEGACY]         ticket_currency: str,
# [LEGACY]     ) -> List[Dict[str, Any]]:
# [LEGACY]         """Render per-pilot Option B v7 Reward Ticket PNGs and prepare DM payloads."""
# [LEGACY]         dispatch_code = str(leg["dispatch_code"]).strip().upper()
# [LEGACY]         leg_num = int(leg["leg_number"])
# [LEGACY]         origin_icao = str(leg["origin_icao"]).strip().upper()
# [LEGACY]         dest_icao = str(leg["destination_icao"]).strip().upper()
# [LEGACY]         cities_map = {**(cfg.get("east_airports") or {}), **(cfg.get("west_airports") or {})}
# [LEGACY]         origin_city = self._resolve_city_name(origin_icao, cities_map)
# [LEGACY]         dest_city = self._resolve_city_name(dest_icao, cities_map)
# [LEGACY] 
# [LEGACY]         routes_model = getattr(self.bot, "routes_model", None)
# [LEGACY]         flts: List[str] = []
# [LEGACY]         if routes_model is not None and hasattr(routes_model, "find_flight_numbers_by_icao"):
# [LEGACY]             try:
# [LEGACY]                 flts = list(await routes_model.find_flight_numbers_by_icao(origin_icao, dest_icao) or [])
# [LEGACY]             except Exception as exc:
# [LEGACY]                 log.debug("Could not resolve flight number for %s->%s: %s", origin_icao, dest_icao, exc)
# [LEGACY]         flight_num = str(flts[0]).strip().upper() if flts else dispatch_code
# [LEGACY] 
# [LEGACY]         reg = str(leg.get("registration") or "A7-XXX").strip().upper()
# [LEGACY]         aircraft_model = self._resolve_aircraft_display_name(reg)
# [LEGACY]         flight_date = self._format_ticket_date(pirep_row.get("date"))
# [LEGACY]         allocated_pax = int(leg.get("allocated_pax") or 0)
# [LEGACY] 
# [LEGACY]         pilot_id = leg.get("pilot_id")
# [LEGACY]         copilot_id = leg.get("copilot_id")
# [LEGACY]         p1_name = str(leg.get("pilot_name") or leg.get("pilot_callsign") or f"Pilot #{pilot_id}").strip()
# [LEGACY]         p1_callsign = str(leg.get("pilot_callsign") or p1_name).strip()
# [LEGACY]         p2_name_raw = leg.get("copilot_name") or leg.get("copilot_callsign") or (
# [LEGACY]             f"Pilot #{copilot_id}" if dual_pilot and copilot_id else ""
# [LEGACY]         )
# [LEGACY]         p2_name = str(p2_name_raw).strip() or None
# [LEGACY]         p2_callsign = str(leg.get("copilot_callsign") or p2_name or "").strip()
# [LEGACY] 
# [LEGACY]         recipients = [(pilot_id, p1_tickets, leg.get("pilot_discordid"), p1_name, p1_callsign)]
# [LEGACY]         if dual_pilot and copilot_id:
# [LEGACY]             recipients.append((copilot_id, p2_tickets, leg.get("copilot_discordid"), p2_name or p2_callsign, p2_callsign))
# [LEGACY] 
# [LEGACY]         notifications: List[Dict[str, Any]] = []
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         for rec_pilot_id, rec_tickets, raw_did, rec_name, rec_callsign in recipients:
# [LEGACY]             if not rec_pilot_id or rec_tickets <= 0:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             if not raw_did and pilots_model is not None and hasattr(pilots_model, "get_pilot_by_id"):
# [LEGACY]                 try:
# [LEGACY]                     p_row = await pilots_model.get_pilot_by_id(int(rec_pilot_id))
# [LEGACY]                     if p_row:
# [LEGACY]                         raw_did = p_row.get("discordid")
# [LEGACY]                 except Exception as exc:
# [LEGACY]                     log.debug("Could not look up Discord ID for pilot %s: %s", rec_pilot_id, exc)
# [LEGACY] 
# [LEGACY]             did_str = str(raw_did or "").strip()
# [LEGACY]             if not did_str.isdigit():
# [LEGACY]                 log.info(
# [LEGACY]                     "Skipping Reward Ticket DM for %s (%s): no numeric Discord ID.",
# [LEGACY]                     rec_callsign,
# [LEGACY]                     dispatch_code,
# [LEGACY]                 )
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             new_balance = await self.bot.event_transaction_model.get_strict_balance(
# [LEGACY]                 int(rec_pilot_id),
# [LEGACY]                 event_name=event_name,
# [LEGACY]                 currency_name=ticket_currency,
# [LEGACY]             )
# [LEGACY]             png_bytes = await self._render_boarding_pass(
# [LEGACY]                 dispatch_code=dispatch_code,
# [LEGACY]                 flight_number=flight_num,
# [LEGACY]                 origin=origin_icao,
# [LEGACY]                 destination=dest_icao,
# [LEGACY]                 origin_city=origin_city,
# [LEGACY]                 destination_city=dest_city,
# [LEGACY]                 registration=reg,
# [LEGACY]                 aircraft_model=aircraft_model,
# [LEGACY]                 pilot_name=p1_name,
# [LEGACY]                 copilot_name=p2_name if dual_pilot else None,
# [LEGACY]                 allocated_pax=allocated_pax,
# [LEGACY]                 flight_date=flight_date,
# [LEGACY]                 tickets_earned=rec_tickets,
# [LEGACY]             )
# [LEGACY]             notifications.append(
# [LEGACY]                 {
# [LEGACY]                     "discord_id": int(did_str),
# [LEGACY]                     "pilot_id": int(rec_pilot_id),
# [LEGACY]                     "pilot_callsign": rec_callsign,
# [LEGACY]                     "pilot_name": rec_name,
# [LEGACY]                     "dispatch_code": dispatch_code,
# [LEGACY]                     "leg_number": leg_num,
# [LEGACY]                     "pirep_id": pirep_id,
# [LEGACY]                     "flight_number": flight_num,
# [LEGACY]                     "origin_icao": origin_icao,
# [LEGACY]                     "destination_icao": dest_icao,
# [LEGACY]                     "origin_city": origin_city,
# [LEGACY]                     "destination_city": dest_city,
# [LEGACY]                     "allocated_pax": allocated_pax,
# [LEGACY]                     "tickets_earned": int(rec_tickets),
# [LEGACY]                     "new_balance": int(new_balance),
# [LEGACY]                     "dual_pilot": dual_pilot,
# [LEGACY]                     "png_bytes": png_bytes,
# [LEGACY]                 }
# [LEGACY]             )
# [LEGACY]         return notifications
# [LEGACY] 
# [LEGACY]     async def _poll_pending_pireps(self, summary: Dict[str, Any]) -> None:
# [LEGACY]         pending_legs = await self.bot.christmas_model.get_pending_pirep_legs()
# [LEGACY]         if not pending_legs:
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         pirep_ids = [int(leg["pirep_id"]) for leg in pending_legs if leg.get("pirep_id") is not None]
# [LEGACY]         pireps_by_id = await self.bot.pireps_model.get_pireps_statuses(pirep_ids)
# [LEGACY]         if not pireps_by_id:
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         cfg = self.load_config()
# [LEGACY]         ticket_per_pax = int(cfg.get("ticket_per_pax") or 1)
# [LEGACY]         event_name = self._event_name()
# [LEGACY]         ticket_currency = self._ticket_currency()
# [LEGACY] 
# [LEGACY]         for leg in pending_legs:
# [LEGACY]             pirep_id = int(leg["pirep_id"])
# [LEGACY]             pirep_row = pireps_by_id.get(pirep_id)
# [LEGACY]             if not pirep_row:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             status = pirep_row.get("status")
# [LEGACY]             sched_id = str(leg["schedule_id"])
# [LEGACY]             dispatch_code = str(leg["dispatch_code"])
# [LEGACY]             leg_num = int(leg["leg_number"])
# [LEGACY] 
# [LEGACY]             if status == 2:
# [LEGACY]                 await self.bot.christmas_model.clear_pirep_link(sched_id)
# [LEGACY]                 summary["rejected_legs"] += 1
# [LEGACY]                 summary["board_needs_refresh"] = True
# [LEGACY]                 summary["log_events"].append(
# [LEGACY]                     f"❌ **PIREP Rejected:** `{dispatch_code}` Leg {leg_num} (`PIREP #{pirep_id}`) "
# [LEGACY]                     "was rejected — link cleared so the pilot can fix and re-file via **📝 PIREPs**."
# [LEGACY]                 )
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             if status != 1:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             if leg.get("status") in ("DISPATCHED", "OPEN"):
# [LEGACY]                 await self.bot.christmas_model.mark_leg_arrived(sched_id)
# [LEGACY] 
# [LEGACY]             allocated_pax = int(leg.get("allocated_pax") or 0)
# [LEGACY]             if allocated_pax <= 0:
# [LEGACY]                 if await self.bot.christmas_model.mark_empty_leg_processed(sched_id):
# [LEGACY]                     summary["approved_legs"] += 1
# [LEGACY]                     summary["board_needs_refresh"] = True
# [LEGACY]                     summary["log_events"].append(
# [LEGACY]                         f"✈️ **Empty Ferry Leg Approved:** `{dispatch_code}` Leg {leg_num} "
# [LEGACY]                         f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']}, PIREP #{pirep_id})"
# [LEGACY]                     )
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             credited = await self.bot.christmas_model.claim_pax_credit(sched_id)
# [LEGACY]             if not credited:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             pilot_id = leg.get("pilot_id")
# [LEGACY]             copilot_id = leg.get("copilot_id")
# [LEGACY]             dual_pilot = bool(pilot_id and copilot_id and int(pilot_id) != int(copilot_id))
# [LEGACY]             total_tickets = allocated_pax * ticket_per_pax
# [LEGACY]             p1_tickets, p2_tickets = self.split_tickets(total_tickets, dual_pilot=dual_pilot)
# [LEGACY]             reason = f"Christmas Ops {dispatch_code} Leg {leg_num} (PIREP #{pirep_id})"
# [LEGACY] 
# [LEGACY]             if pilot_id and p1_tickets > 0:
# [LEGACY]                 already_p1 = await self.bot.event_transaction_model.check_strict_duplicate(
# [LEGACY]                     int(pilot_id),
# [LEGACY]                     reason,
# [LEGACY]                     event_name=event_name,
# [LEGACY]                     currency_name=ticket_currency,
# [LEGACY]                 )
# [LEGACY]                 if not already_p1:
# [LEGACY]                     await self.bot.event_transaction_model.add_strict_transaction(
# [LEGACY]                         int(pilot_id),
# [LEGACY]                         p1_tickets,
# [LEGACY]                         reason,
# [LEGACY]                         event_name=event_name,
# [LEGACY]                         currency_name=ticket_currency,
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]             if dual_pilot and copilot_id and p2_tickets > 0:
# [LEGACY]                 already_p2 = await self.bot.event_transaction_model.check_strict_duplicate(
# [LEGACY]                     int(copilot_id),
# [LEGACY]                     reason,
# [LEGACY]                     event_name=event_name,
# [LEGACY]                     currency_name=ticket_currency,
# [LEGACY]                 )
# [LEGACY]                 if not already_p2:
# [LEGACY]                     await self.bot.event_transaction_model.add_strict_transaction(
# [LEGACY]                         int(copilot_id),
# [LEGACY]                         p2_tickets,
# [LEGACY]                         reason,
# [LEGACY]                         event_name=event_name,
# [LEGACY]                         currency_name=ticket_currency,
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]             summary["approved_legs"] += 1
# [LEGACY]             summary["board_needs_refresh"] = True
# [LEGACY] 
# [LEGACY]             p1_label = leg.get("pilot_callsign") or f"Pilot #{pilot_id}"
# [LEGACY]             if dual_pilot:
# [LEGACY]                 p2_label = leg.get("copilot_callsign") or f"Pilot #{copilot_id}"
# [LEGACY]                 award_text = f"**+{p1_tickets:,}** to `{p1_label}` & **+{p2_tickets:,}** to `{p2_label}`"
# [LEGACY]             else:
# [LEGACY]                 award_text = f"**+{p1_tickets:,}** to `{p1_label}`"
# [LEGACY] 
# [LEGACY]             summary["log_events"].append(
# [LEGACY]                 f"🎟️ **Christmas Tickets Credited:** `{dispatch_code}` Leg {leg_num} "
# [LEGACY]                 f"(`{leg['origin_icao']} → {leg['destination_icao']}`, **{allocated_pax:,} PAX**, PIREP #{pirep_id}) — "
# [LEGACY]                 f"{award_text}"
# [LEGACY]             )
# [LEGACY]             dm_entries = await self._build_reward_ticket_dms(
# [LEGACY]                 leg=leg,
# [LEGACY]                 pirep_id=pirep_id,
# [LEGACY]                 pirep_row=pirep_row,
# [LEGACY]                 dual_pilot=dual_pilot,
# [LEGACY]                 p1_tickets=p1_tickets,
# [LEGACY]                 p2_tickets=p2_tickets,
# [LEGACY]                 cfg=cfg,
# [LEGACY]                 event_name=event_name,
# [LEGACY]                 ticket_currency=ticket_currency,
# [LEGACY]             )
# [LEGACY]             summary["dm_notifications"].extend(dm_entries)
# [LEGACY] 
# [LEGACY]     async def get_pilot_ticket_summary(self, pilot_id: int) -> Dict[str, Any]:
# [LEGACY]         """Return strictly isolated christmas_2026 Ticket balance, leaderboard, and recent rows."""
# [LEGACY]         ev = self._event_name()
# [LEGACY]         curr = self._ticket_currency()
# [LEGACY]         balance = await self.bot.event_transaction_model.get_strict_balance(
# [LEGACY]             int(pilot_id),
# [LEGACY]             event_name=ev,
# [LEGACY]             currency_name=curr,
# [LEGACY]         )
# [LEGACY]         top_holders = await self.bot.event_transaction_model.get_strict_top_holders(
# [LEGACY]             limit=10,
# [LEGACY]             event_name=ev,
# [LEGACY]             currency_name=curr,
# [LEGACY]         )
# [LEGACY]         recent = await self.bot.event_transaction_model.get_strict_records(
# [LEGACY]             limit=5,
# [LEGACY]             pilot_id=int(pilot_id),
# [LEGACY]             event_name=ev,
# [LEGACY]             currency_name=curr,
# [LEGACY]         )
# [LEGACY]         return {
# [LEGACY]             "balance": balance,
# [LEGACY]             "top_holders": top_holders,
# [LEGACY]             "recent": recent,
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     async def enrich_leg_with_recovery_copilot(self, leg: Dict[str, Any]) -> Dict[str, Any]:
# [LEGACY]         """Populate co-pilot details from StoppedFlightModel if a leg was recovered before sync ran."""
# [LEGACY]         if leg.get("copilot_id"):
# [LEGACY]             return leg
# [LEGACY]         stopped_model = getattr(self.bot, "stopped_flight_model", None)
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         if stopped_model is None or pilots_model is None or not hasattr(stopped_model, "get_incident"):
# [LEGACY]             return leg
# [LEGACY]         try:
# [LEGACY]             incident = await stopped_model.get_incident(str(leg["schedule_id"]))
# [LEGACY]             claim_uid = str((incident or {}).get("claim_user_id") or "").strip()
# [LEGACY]             if not claim_uid:
# [LEGACY]                 return leg
# [LEGACY]             rec_pilot = await pilots_model.get_active_pilot_by_ifuserid(claim_uid)
# [LEGACY]             if rec_pilot and rec_pilot.get("id") and int(rec_pilot["id"]) != int(leg.get("pilot_id") or 0):
# [LEGACY]                 enriched = dict(leg)
# [LEGACY]                 enriched["copilot_id"] = int(rec_pilot["id"])
# [LEGACY]                 enriched["copilot_callsign"] = rec_pilot.get("callsign")
# [LEGACY]                 enriched["copilot_discordid"] = rec_pilot.get("discordid")
# [LEGACY]                 enriched["copilot_ifuserid"] = rec_pilot.get("ifuserid")
# [LEGACY]                 await self.bot.christmas_model.update_leg_copilot(str(leg["schedule_id"]), int(rec_pilot["id"]))
# [LEGACY]                 return enriched
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.debug("Recovery co-pilot check failed for %s: %s", leg.get("schedule_id"), exc)
# [LEGACY]         return leg
# [LEGACY] 
# [LEGACY]     async def admin_adjust_tickets(
# [LEGACY]         self,
# [LEGACY]         pilot_id: int,
# [LEGACY]         amount: int,
# [LEGACY]         reason: str,
# [LEGACY]     ) -> bool:
# [LEGACY]         """Apply an admin Ticket credit/debit strictly in `christmas_2026`."""
# [LEGACY]         return await self.bot.event_transaction_model.add_strict_transaction(
# [LEGACY]             int(pilot_id),
# [LEGACY]             int(amount),
# [LEGACY]             reason,
# [LEGACY]             event_name=self._event_name(),
# [LEGACY]             currency_name=self._ticket_currency(),
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def exchange_tickets_to_cookies(
# [LEGACY]         self,
# [LEGACY]         pilot_id: int,
# [LEGACY]         ticket_amount: int,
# [LEGACY]     ) -> Dict[str, Any]:
# [LEGACY]         """Phase 2 helper stub: atomically exchange ChristmasTickets into Cookies."""
# [LEGACY]         qty = int(ticket_amount)
# [LEGACY]         if qty <= 0:
# [LEGACY]             return {"ok": False, "error": "Ticket amount must be positive."}
# [LEGACY] 
# [LEGACY]         ev = self._event_name()
# [LEGACY]         ticket_curr = self._ticket_currency()
# [LEGACY]         cookie_curr = self._cookie_currency()
# [LEGACY]         rate = int(self.load_config().get("ticket_to_cookie_rate") or 1)
# [LEGACY] 
# [LEGACY]         balance = await self.bot.event_transaction_model.get_strict_balance(
# [LEGACY]             int(pilot_id),
# [LEGACY]             event_name=ev,
# [LEGACY]             currency_name=ticket_curr,
# [LEGACY]         )
# [LEGACY]         if balance < qty:
# [LEGACY]             return {
# [LEGACY]                 "ok": False,
# [LEGACY]                 "error": f"Insufficient ChristmasTickets (have {balance:,}, need {qty:,}).",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         cookies = qty * rate
# [LEGACY]         debited = await self.bot.event_transaction_model.add_strict_transaction(
# [LEGACY]             int(pilot_id),
# [LEGACY]             -qty,
# [LEGACY]             f"Ticket Exchange -> {cookies} {cookie_curr}",
# [LEGACY]             event_name=ev,
# [LEGACY]             currency_name=ticket_curr,
# [LEGACY]         )
# [LEGACY]         if not debited:
# [LEGACY]             return {"ok": False, "error": "Failed to debit ChristmasTickets."}
# [LEGACY] 
# [LEGACY]         credited = await self.bot.event_transaction_model.add_strict_transaction(
# [LEGACY]             int(pilot_id),
# [LEGACY]             cookies,
# [LEGACY]             f"Ticket Exchange <- {qty} {ticket_curr}",
# [LEGACY]             event_name=ev,
# [LEGACY]             currency_name=cookie_curr,
# [LEGACY]         )
# [LEGACY]         if not credited:
# [LEGACY]             await self.bot.event_transaction_model.add_strict_transaction(
# [LEGACY]                 int(pilot_id),
# [LEGACY]                 qty,
# [LEGACY]                 "Rollback failed Cookie exchange",
# [LEGACY]                 event_name=ev,
# [LEGACY]                 currency_name=ticket_curr,
# [LEGACY]             )
# [LEGACY]             return {"ok": False, "error": "Failed to credit Cookies."}
# [LEGACY] 
# [LEGACY]         return {
# [LEGACY]             "ok": True,
# [LEGACY]             "tickets_spent": qty,
# [LEGACY]             "cookies_awarded": cookies,
# [LEGACY]             "remaining_tickets": balance - qty,
# [LEGACY]         }
# [LEGACY] 
