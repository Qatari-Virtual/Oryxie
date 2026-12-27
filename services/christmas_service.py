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
    ScheduledFlightStatus,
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
POST_TAKEOFF_SCHEDULE_STATUSES = {
    int(ScheduledFlightStatus.IN_FLIGHT),
    int(ScheduledFlightStatus.DIVERTED),
    int(ScheduledFlightStatus.TAXIING_TO_PARKING),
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
    raw = _get(schedule, "status")
    if isinstance(raw, str):
        mapping = {
            "UNKNOWN": int(ScheduledFlightStatus.UNKNOWN),
            "SCHEDULED": int(ScheduledFlightStatus.SCHEDULED),
            "BOARDING": int(ScheduledFlightStatus.BOARDING),
            "BOARDED": int(ScheduledFlightStatus.BOARDED),
            "TAXIING_TO_RUNWAY": int(ScheduledFlightStatus.TAXIING_TO_RUNWAY),
            "TAXIINGTORUNWAY": int(ScheduledFlightStatus.TAXIING_TO_RUNWAY),
            "IN_FLIGHT": int(ScheduledFlightStatus.IN_FLIGHT),
            "INFLIGHT": int(ScheduledFlightStatus.IN_FLIGHT),
            "DIVERTED": int(ScheduledFlightStatus.DIVERTED),
            "DELAYED": int(ScheduledFlightStatus.DELAYED),
            "CANCELLED": int(ScheduledFlightStatus.CANCELLED),
            "TAXIING_TO_PARKING": int(ScheduledFlightStatus.TAXIING_TO_PARKING),
            "TAXIINGTOPARKING": int(ScheduledFlightStatus.TAXIING_TO_PARKING),
            "ARRIVED": int(ScheduledFlightStatus.ARRIVED),
            "COMPLETED": int(ScheduledFlightStatus.ARRIVED),
        }
        norm = raw.strip().upper().replace(" ", "_")
        if norm in mapping:
            return mapping[norm]
    try:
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
        self._missing_schedule_seen_at: Dict[str, datetime] = {}
        self._dispatch_lock = asyncio.Lock()
        self._hangar_location_cache: Dict[str, Tuple[float, str]] = {}
        self._frame_schedule_cache: Dict[str, Tuple[float, List[Any]]] = {}
        self._frame_schedule_locks: Dict[str, asyncio.Lock] = {}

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
        """Validate whether a frame is an eligible Qatar Airways passenger aircraft using livery_name."""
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

        livery_lower = str(livery_name or "").strip().lower()
        if "qatar" not in livery_lower or "cargo" in livery_lower:
            return False, None, 0

        caps = cfg.get("aircraft_capacities") or {}
        candidate_icao = str(icao or "").strip().upper()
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
        if "787-9" in text or "B789" in text:
            return "B789"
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

    def _ticket_class_specs(self) -> Dict[str, Dict[str, Any]]:
        cfg = self.load_config()
        raw = cfg.get("ticket_classes") or {}
        defaults = {
            "FIRST": {
                "key": "FIRST",
                "label": "First Class",
                "min_minutes": 720,
                "cookie_rate": 3,
                "rate_label": "3:1",
                "currency_name": "ChristmasTickets_First",
            },
            "BUSINESS": {
                "key": "BUSINESS",
                "label": "Business Class",
                "min_minutes": 360,
                "cookie_rate": 2,
                "rate_label": "2:1",
                "currency_name": "ChristmasTickets_Business",
            },
            "ECONOMY": {
                "key": "ECONOMY",
                "label": "Economy Class",
                "min_minutes": 0,
                "cookie_rate": 1,
                "rate_label": "1:1",
                "currency_name": "ChristmasTickets_Economy",
            },
        }
        out: Dict[str, Dict[str, Any]] = {}
        for k, d in defaults.items():
            merged = {**d, **(raw.get(k) or {})}
            merged["key"] = k
            merged["min_minutes"] = int(merged.get("min_minutes") or d["min_minutes"])
            merged["cookie_rate"] = int(merged.get("cookie_rate") or d["cookie_rate"])
            out[k] = merged
        return out

    def _currency_rate_map(self) -> Dict[str, int]:
        specs = self._ticket_class_specs()
        return {spec["currency_name"]: int(spec["cookie_rate"]) for spec in specs.values()}

    def _all_ticket_currencies(self) -> List[str]:
        return list(self._currency_rate_map().keys())

    def classify_ticket_by_duration(self, total_minutes: int) -> Dict[str, Any]:
        """Classify a flight into FIRST (12h+), BUSINESS (6-12h), or ECONOMY (<6h)."""
        mins = max(0, int(total_minutes or 0))
        specs = self._ticket_class_specs()
        if mins >= specs["FIRST"]["min_minutes"]:
            return specs["FIRST"]
        if mins >= specs["BUSINESS"]["min_minutes"]:
            return specs["BUSINESS"]
        return specs["ECONOMY"]

    def classify_ticket_by_seconds(self, duration_seconds: int) -> Dict[str, Any]:
        """Classify a flight into FIRST (12h+), BUSINESS (6-12h), or ECONOMY (<6h) from seconds."""
        secs = max(0, int(duration_seconds or 0))
        specs = self._ticket_class_specs()
        if secs >= int(specs["FIRST"]["min_minutes"]) * 60:
            return specs["FIRST"]
        if secs >= int(specs["BUSINESS"]["min_minutes"]) * 60:
            return specs["BUSINESS"]
        return specs["ECONOMY"]

    async def _resolve_route_ticket_class(
        self,
        origin_icao: str,
        dest_icao: str,
        pirep_row: Dict[str, Any],
        dual_pilot: bool,
    ) -> Dict[str, Any]:
        """Classify ticket using the route's DB duration (seconds), falling back to PIREP flighttime."""
        origin = str(origin_icao or "").strip().upper()
        dest = str(dest_icao or "").strip().upper()
        routes_model = getattr(self.bot, "routes_model", None)
        if routes_model is not None and hasattr(routes_model, "find_route_by_icao") and origin and dest:
            try:
                route = await routes_model.find_route_by_icao(origin, dest)
                duration_sec = int((route or {}).get("duration") or 0)
                if duration_sec <= 0 and origin != dest:
                    rev_route = await routes_model.find_route_by_icao(dest, origin)
                    duration_sec = int((rev_route or {}).get("duration") or 0)
                if duration_sec > 0:
                    return self.classify_ticket_by_seconds(duration_sec)
            except Exception:
                log.exception("Failed to resolve route duration for %s -> %s", origin, dest)

        total_mins = self._extract_pirep_total_minutes(pirep_row, dual_pilot=dual_pilot)
        return self.classify_ticket_by_duration(total_mins)

    def _extract_pirep_total_minutes(self, pirep_row: Dict[str, Any], dual_pilot: bool) -> int:
        raw_ft = str((pirep_row or {}).get("flighttime") or "").strip()
        mins = self.parse_hhmm_to_minutes(raw_ft)
        if mins is None:
            try:
                seconds = float(raw_ft)
            except (TypeError, ValueError):
                seconds = 0.0
            raw_multi = (pirep_row or {}).get("multi")
            try:
                mult_val = float(str(raw_multi).strip()) if raw_multi is not None else 1.0
            except (TypeError, ValueError):
                mult_val = 1.0
            if 1.0 < mult_val <= 10.0:
                seconds = seconds / mult_val
            mins = int(round(seconds / 60.0)) if seconds > 0 else 0
        if dual_pilot and mins > 0:
            mins = mins * 2
        return max(0, mins)

    async def get_pool_summary(self) -> Dict[str, Any]:
        """Return pool counters, board stats, and top Ticket holders."""
        cfg = self.load_config()
        target_pax = int(cfg.get("target_pax") or 5000)
        pool = await self.bot.christmas_model.get_pool_summary(target_pax)
        stats = await self.bot.christmas_model.get_board_stats()
        recent_dispatches = await self.bot.christmas_model.get_recent_dispatches(limit=3)
        top_holders = await self.bot.event_transaction_model.get_strict_multi_currency_top_holders(
            self._currency_rate_map(),
            limit=5,
            event_name=self._event_name(),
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
            def _seq_key(s: Any) -> int:
                try:
                    return int(_get(s, "sequence", 0) or 0)
                except (TypeError, ValueError):
                    return 0

            non_terminal.sort(key=_seq_key)
            first_orig = str(_get(non_terminal[0], "origin_icao") or "").strip().upper()
            if first_orig:
                return first_orig == hub

        return None

    async def _is_hangared_frame_at_hub(
        self,
        oryxgate: Any,
        manager: Any,
        org_ac_id: str,
        registration: str,
        hub_icao: str,
        active_schedule: Any = None,
    ) -> bool:
        """Determine whether a hangared frame (no lat/lon) is at hub_icao using 5-min cached checks."""
        hub = str(hub_icao or "OTHH").strip().upper()
        cache_key = str(org_ac_id or registration).strip()
        now_m = time.monotonic()
        cached_entry = self._hangar_location_cache.get(cache_key)
        if cached_entry is not None and (now_m - cached_entry[0]) < 300.0:
            return cached_entry[1] == hub

        sched_inferred: Optional[bool] = None
        if isinstance(active_schedule, dict):
            sched_orig = str(active_schedule.get("origin_icao") or "").strip().upper()
            if sched_orig == hub:
                self._hangar_location_cache[cache_key] = (time.monotonic(), hub)
                return True
            if sched_orig:
                sched_inferred = False

        try:
            resp = await oryxgate.get_aircraft_schedules(registration or org_ac_id, include_inactive=True)
            schedules = list((resp.get("data") or {}).get("schedules") or [])
            inferred = self._infer_hub_from_schedules(schedules, hub)
            if inferred is True:
                self._hangar_location_cache[cache_key] = (time.monotonic(), hub)
                return True
            if inferred is False and sched_inferred is None:
                sched_inferred = False
        except Exception as exc:
            log.debug("OryxGate schedule inference failed for hangared %s: %s", registration, exc)

        # Verify actual latest completed IF flight when schedules are missing or point elsewhere
        # (e.g. stale YSSY / return-leg schedules on an aircraft physically parked at OTHH).
        if manager is not None and org_ac_id:
            try:
                async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
                    if hasattr(client, "list_aircraft_flights"):
                        page = await client.list_aircraft_flights(org_ac_id, page=1, page_size=1)
                        items = getattr(page, "items", None) or []
                        dest = (
                            str(_get(items[0], "destinationIcao") or _get(items[0], "destination_icao") or "")
                            .strip()
                            .upper()
                            if items
                            else ""
                        )
                        if dest:
                            self._hangar_location_cache[cache_key] = (time.monotonic(), dest)
                            return dest == hub
            except IFLiveRateLimitError:
                log.warning("IF Live rate-limited checking hangared location for %s", registration)
            except Exception as exc:
                log.debug("IF Live flights check failed for hangared %s: %s", registration, exc)

        if sched_inferred is False:
            self._hangar_location_cache[cache_key] = (time.monotonic(), "OTHER")
            return False

        return False

    async def get_dispatchable_frames_at_hub(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """List eligible QR passenger frames parked OR hangared at OTHH without crewed schedules ahead.

        Uses the warm LiveFleetSnapshot if fresh (<5m) or pre-filters via 2 bulk calls
        (list_organization_aircraft + list_organization_schedules) before checking /position
        only for visible uncrewed passenger candidates (and /flights cached 5m for hangared
        candidates whose location cannot be inferred from schedules).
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

        oryxgate = getattr(self.bot, "oryxgate_manager", None)
        if oryxgate is not None and getattr(oryxgate, "is_configured", False):
            try:
                from api.live_fleet_state import LiveFleetSnapshot

                payload = await oryxgate.get_live_fleet()
                snapshot = LiveFleetSnapshot.from_oryxgate_payload(
                    payload,
                    organization_id=org_id,
                )
                fleet_list = list(snapshot.get_parked_aircraft())
                if db_fleet_svc is not None and fleet_list:
                    await db_fleet_svc.enrich_fleet(fleet_list)

                # Auto-clear any stale OPEN Leg 2 return leg whose aircraft is already parked at OTHH
                parked_at_hub_regs: Set[str] = set()
                for ac in fleet_list:
                    ac_reg = _strip_reg(_get(ac, "registration", "") or "")
                    if not ac_reg:
                        continue
                    try:
                        ac_lat = float(_get(ac, "latitude"))
                        ac_lon = float(_get(ac, "longitude"))
                        if abs(ac_lat) >= 0.001 or abs(ac_lon) >= 0.001:
                            if _haversine_nm(ac_lat, ac_lon, hub_lat, hub_lon) <= radius_nm:
                                parked_at_hub_regs.add(ac_reg)
                    except (TypeError, ValueError):
                        pass

                stale_open_legs = [
                    leg
                    for leg in active_legs
                    if leg.get("status") == "OPEN"
                    and int(leg.get("leg_number") or 0) == 2
                    and _strip_reg(leg.get("registration")) in parked_at_hub_regs
                ]
                if stale_open_legs:
                    for stale_leg in stale_open_legs:
                        if await self.bot.christmas_model.mark_leg_cancelled(str(stale_leg["schedule_id"])):
                            locked_regs.discard(_strip_reg(stale_leg.get("registration")))
                            log.info(
                                "Auto-cancelled stale OPEN return leg %s (%s) — aircraft already parked at %s",
                                stale_leg.get("dispatch_code"),
                                stale_leg.get("registration"),
                                hub_icao,
                            )

                eligible_frames: List[Dict[str, Any]] = []
                hangar_candidates: List[Dict[str, Any]] = []
                for ac in fleet_list:
                    reg = str(_get(ac, "registration", "") or "").strip().upper()
                    if not reg or _strip_reg(reg) in locked_regs:
                        continue
                    if not (_get(ac, "is_on_ground", False) or _get(ac, "is_parked", False)):
                        continue

                    dist_nm: Optional[float] = None
                    try:
                        lat = float(_get(ac, "latitude"))
                        lon = float(_get(ac, "longitude"))
                        if abs(lat) < 0.001 and abs(lon) < 0.001:
                            dist_nm = None
                        else:
                            dist_nm = _haversine_nm(lat, lon, hub_lat, hub_lon)
                            if dist_nm > radius_nm:
                                continue
                    except (TypeError, ValueError):
                        dist_nm = None

                    content_ac_id = str(_get(ac, "content_aircraft_id") or "")
                    livery_map = getattr(self.bot, "livery_name_map", None) or {}
                    ac_name_map = getattr(self.bot, "aircraft_name_map", None) or {}
                    livery_ac_name_map = getattr(self.bot, "livery_aircraft_name_map", None) or {}
                    db_ac = _get(ac, "db_aircraft") or {}
                    db_icao = str(db_ac.get("icao") or "")
                    livery_name = str(
                        _get(ac, "livery_name")
                        or db_ac.get("liveryname")
                        or livery_map.get(content_ac_id)
                        or ""
                    )
                    model_name = str(
                        _get(ac, "model")
                        or db_ac.get("name")
                        or ac_name_map.get(content_ac_id)
                        or livery_ac_name_map.get(content_ac_id)
                        or ""
                    )
                    if not db_icao or not livery_name:
                        ff = self._load_fleet_frames().get(_strip_reg(reg))
                        if ff:
                            if not db_icao:
                                db_icao = str(ff.get("icao") or "")
                            if not livery_name:
                                livery_name = str(ff.get("livery") or "")
                    ok, canonical_icao, capacity = self.is_eligible_qr_passenger_frame(
                        registration=reg,
                        icao=db_icao,
                        livery_name=livery_name,
                        model_name=model_name,
                    )
                    if not ok or not canonical_icao:
                        continue

                    org_ac_id = str(_get(ac, "aircraft_id") or _get(ac, "id") or "")
                    frame_entry = {
                        "if_org_aircraft_id": org_ac_id,
                        "content_aircraft_id": content_ac_id,
                        "registration": reg,
                        "icao": canonical_icao,
                        "model": model_name or canonical_icao,
                        "livery_name": livery_name or "Qatar Airways",
                        "capacity": capacity,
                        "distance_nm": round(dist_nm, 1) if dist_nm is not None else 0.0,
                        "uncrewed_schedules_count": 0,
                        "is_xmas_locked": _strip_reg(reg) in locked_regs,
                    }
                    if dist_nm is not None:
                        eligible_frames.append(frame_entry)
                    else:
                        hangar_candidates.append(
                            {
                                "frame": frame_entry,
                                "active_schedule": _get(ac, "active_schedule"),
                            }
                        )

                if hangar_candidates:
                    sem = asyncio.Semaphore(3)

                    async def _check_hangar(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                        f = item["frame"]
                        async with sem:
                            at_hub = await self._is_hangared_frame_at_hub(
                                oryxgate=oryxgate,
                                manager=manager,
                                org_ac_id=f["if_org_aircraft_id"],
                                registration=f["registration"],
                                hub_icao=hub_icao,
                                active_schedule=item.get("active_schedule"),
                            )
                        return f if at_hub else None

                    checked = await asyncio.gather(*(_check_hangar(c) for c in hangar_candidates))
                    for f in checked:
                        if f is not None:
                            eligible_frames.append(f)

                eligible_frames = await self._filter_frames_with_christmas_routes(eligible_frames)
                eligible_frames.sort(key=lambda item: item["registration"])
                return eligible_frames, None
            except Exception as exc:
                log.exception("OryxGate ON_GROUND lookup failed in get_dispatchable_frames_at_hub")
                return [], f"Could not load live fleet from OryxGate: {exc}"

        # Path A: Use warm snapshot from sync_loop / recent live fetch (<5 min) with 0 API calls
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
            return self._filter_snapshot_frames_at_hub(
                fleet_list, locked_regs, hub_lat, hub_lon, radius_nm, hub_icao=hub_icao
            ), None

        # Path B: Targeted 2-bulk-call pattern (mirrors available_aircraft_cog.py)
        can_targeted = (
            live_fleet_svc is not None
            and hasattr(live_fleet_svc, "_get_fleet_list")
            and hasattr(live_fleet_svc, "_get_organization_schedules")
        )
        if can_targeted:
            try:
                async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
                    fleet_list = list(await live_fleet_svc._get_fleet_list(client, org_id) or [])
                    schedules_list = list(await live_fleet_svc._get_organization_schedules(client, org_id) or [])
                    if db_fleet_svc is not None and fleet_list:
                        await db_fleet_svc.enrich_fleet(fleet_list)

                    schedules_by_ac: Dict[str, List[Any]] = {}
                    for sch in schedules_list:
                        aid = str(_get(sch, "aircraft_id") or "")
                        if aid:
                            schedules_by_ac.setdefault(aid, []).append(sch)

                    visible_candidates: List[Tuple[Any, str, str, str, str, int, str, str, int]] = []
                    hangar_unknown: List[Tuple[Any, str, str, str, str, int, str, str, int]] = []
                    eligible_frames: List[Dict[str, Any]] = []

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

                        item_tuple = (
                            ac, org_ac_id, content_ac_id, reg, canonical_icao,
                            capacity, model_name, livery_name, len(non_terminal),
                        )

                        if self._is_hangared_aircraft(ac):
                            inferred = self._infer_hub_from_schedules(ac_schedules, hub_icao)
                            if inferred is True:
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
                            elif inferred is None:
                                hangar_unknown.append(item_tuple)
                            continue

                        visible_candidates.append(item_tuple)

                    v3_positions = getattr(live_fleet_svc, "_v3_positions", {}) or {}
                    v3_ts = getattr(live_fleet_svc, "_v3_position_timestamps", {}) or {}
                    now_m = time.monotonic()
                    sem = asyncio.Semaphore(4)
                    rate_limited = False

                    async def _fetch_candidate_pos(aid: str):
                        nonlocal rate_limited
                        cached_p = v3_positions.get(aid)
                        if cached_p is not None and (now_m - float(v3_ts.get(aid, 0.0))) < 300.0:
                            return aid, cached_p
                        if rate_limited:
                            return aid, cached_p
                        async with sem:
                            if rate_limited:
                                return aid, cached_p
                            try:
                                pos = await client.get_aircraft_position(aid)
                                v3_positions[aid] = pos
                                v3_ts[aid] = time.monotonic()
                                return aid, pos
                            except IFLiveRateLimitError:
                                rate_limited = True
                                return aid, cached_p
                            except Exception:
                                return aid, cached_p

                    async def _fetch_hangar_airport(aid: str):
                        nonlocal rate_limited
                        cached_entry = self._hangar_location_cache.get(aid)
                        if cached_entry is not None and (now_m - cached_entry[0]) < 300.0:
                            return aid, cached_entry[1]
                        if rate_limited or not hasattr(client, "list_aircraft_flights"):
                            return aid, cached_entry[1] if cached_entry else ""
                        async with sem:
                            if rate_limited:
                                return aid, cached_entry[1] if cached_entry else ""
                            try:
                                page = await client.list_aircraft_flights(aid, page=1, page_size=1)
                                items = getattr(page, "items", None) or []
                                dest = str(_get(items[0], "destinationIcao") or _get(items[0], "destination_icao") or "").strip().upper() if items else ""
                                if dest:
                                    self._hangar_location_cache[aid] = (time.monotonic(), dest)
                                return aid, dest
                            except IFLiveRateLimitError:
                                rate_limited = True
                                return aid, cached_entry[1] if cached_entry else ""
                            except Exception:
                                return aid, cached_entry[1] if cached_entry else ""

                    pos_results = await asyncio.gather(*(_fetch_candidate_pos(c[1]) for c in visible_candidates))
                    pos_by_id = dict(pos_results)

                    hangar_results = await asyncio.gather(*(_fetch_hangar_airport(c[1]) for c in hangar_unknown))
                    hangar_by_id = dict(hangar_results)

                    for (
                        _ac, org_ac_id, content_ac_id, reg, canonical_icao,
                        capacity, model_name, livery_name, uncrewed_cnt,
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

                    eligible_frames.sort(key=lambda item: item["registration"])
                    return eligible_frames, None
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

    async def _filter_frames_with_christmas_routes(
        self,
        frames: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Exclude aircraft types (e.g. A321) that have zero routes to any Christmas East/West airport."""
        if not frames:
            return frames
        routes_model = getattr(self.bot, "routes_model", None)
        if routes_model is None or not hasattr(routes_model, "find_routes_from_origin_to_destinations_for_aircraft"):
            return frames

        cfg = self.load_config()
        all_dests = sorted(
            set((cfg.get("east_airports") or {}).keys())
            | set((cfg.get("west_airports") or {}).keys())
        )
        if not all_dests:
            return frames

        hub = self._hub_icao()
        by_type_key: Dict[Tuple[str, str, str], bool] = {}
        out: List[Dict[str, Any]] = []
        for frame in frames:
            type_key = (
                str(frame.get("content_aircraft_id") or ""),
                str(frame.get("icao") or ""),
                str(frame.get("model") or ""),
            )
            if type_key not in by_type_key:
                ac_ids = await self._resolve_matching_db_aircraft_ids(
                    content_aircraft_id=type_key[0],
                    canonical_icao=type_key[1],
                    model_name=type_key[2],
                )
                if not ac_ids:
                    by_type_key[type_key] = False
                else:
                    matched_routes = await routes_model.find_routes_from_origin_to_destinations_for_aircraft(
                        origin_icao=hub,
                        destination_icaos=all_dests,
                        aircraft_ids=ac_ids,
                    )
                    by_type_key[type_key] = bool(matched_routes)
            if by_type_key[type_key]:
                out.append(frame)
        return out

    async def check_frame_schedule_availability(
        self,
        org_ac_id: str,
        registration: str = "",
    ) -> Tuple[bool, Optional[str]]:
        """Check whether the selected frame has any crewed non-terminal schedules ahead."""
        key = str(org_ac_id or registration or "").strip()
        if not key:
            return False, "Invalid aircraft identifier."

        if registration:
            christmas_model = getattr(self.bot, "christmas_model", None)
            if christmas_model is not None and hasattr(christmas_model, "get_active_legs_for_registration"):
                active_for_reg = await christmas_model.get_active_legs_for_registration(registration)
                if active_for_reg:
                    code = active_for_reg[0].get("dispatch_code") or ""
                    code_note = f" (`{code}`)" if code else ""
                    return (
                        False,
                        f"**{registration}** already has a dispatched flight booked{code_note}. Contact staff to clear it.",
                    )

        now = time.monotonic()
        cached = self._frame_schedule_cache.get(key)
        if cached and (now - cached[0]) < 60.0:
            schedules = cached[1]
        else:
            lock = self._frame_schedule_locks.setdefault(key, asyncio.Lock())
            async with lock:
                now = time.monotonic()
                cached = self._frame_schedule_cache.get(key)
                if cached and (now - cached[0]) < 60.0:
                    schedules = cached[1]
                else:
                    oryxgate = getattr(self.bot, "oryxgate_manager", None)
                    if oryxgate is not None and getattr(oryxgate, "is_configured", False):
                        try:
                            resp = await oryxgate.get_aircraft_schedules(registration or org_ac_id)
                            schedules = list((resp.get("data") or {}).get("schedules") or [])
                            self._frame_schedule_cache[key] = (time.monotonic(), schedules)
                        except Exception as exc:
                            log.warning("OryxGate schedule check failed for %s: %s", key, exc)
                            return False, f"Could not verify schedules for `{registration or org_ac_id}`: {exc}"
                    else:
                        manager = getattr(self.bot, "if_live_manager", None)
                        if manager is None:
                            return False, "Infinite Flight Live is unavailable."
                        try:
                            async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
                                schedules = list(await client.list_aircraft_schedules(org_ac_id) or [])
                            self._frame_schedule_cache[key] = (time.monotonic(), schedules)
                        except Exception as exc:
                            log.warning("IF Live schedule check failed for %s: %s", key, exc)
                            return False, f"Could not verify schedules for `{registration or org_ac_id}`: {exc}"

        non_terminal = [
            s for s in (schedules or []) if _schedule_status(s) not in TERMINAL_SCHEDULE_STATUSES
        ]
        if any(_get(s, "is_assigned") is True or bool(_get(s, "crew", [])) for s in non_terminal):
            return (
                False,
                f"**{registration or org_ac_id}** already has crewed scheduled flights ahead. Please choose another frame.",
            )
        return True, None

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
                    if cached_entry and (now_m - cached_entry[0]) < 300.0 and cached_entry[1] == hub_icao:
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
            stale_legs = await self.bot.christmas_model.get_active_legs_for_registration(reg)
            if stale_legs:
                schedules_by_id, _ = await self._fetch_schedules_by_id()
                if schedules_by_id is not None:
                    stale_codes: Set[str] = set()
                    for leg in stale_legs:
                        sched_id = str(leg["schedule_id"])
                        sched = schedules_by_id.get(sched_id)
                        if sched is None:
                            if (
                                leg.get("status") == "OPEN"
                                and len(schedules_by_id) > 0
                                and int(leg.get("pax_credited") or 0) == 0
                                and leg.get("pirep_id") is None
                            ):
                                await self.bot.christmas_model.mark_leg_cancelled(sched_id)
                            continue
                        st = _schedule_status(sched)
                        if st == int(ScheduledFlightStatus.ARRIVED):
                            await self.bot.christmas_model.mark_leg_arrived(sched_id)
                            continue
                        if int(leg.get("pax_credited") or 0) != 0 or leg.get("pirep_id") is not None:
                            continue
                        crew = list(_get(sched, "crew", []) or [])
                        actual_dep = _get(sched, "actual_departure_utc") or _get(sched, "actualDepartureUtc")
                        if (not crew and not actual_dep) or (st == int(ScheduledFlightStatus.CANCELLED) and not actual_dep):
                            if leg.get("status") == "OPEN" and int(leg.get("leg_number") or 0) == 2:
                                await self.bot.christmas_model.mark_leg_cancelled(sched_id)
                            else:
                                stale_codes.add(str(leg["dispatch_code"]))
                    for stale_code in stale_codes:
                        await self._cancel_dispatch_with_if_live(stale_code)
                    stale_legs = await self.bot.christmas_model.get_active_legs_for_registration(reg)
            if stale_legs:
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
            async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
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
                    pilot_display = str(pilot.get("name") or pilot.get("callsign") or "Pilot").strip()
                    copilot_display = (
                        str(copilot.get("name") or copilot.get("callsign") or "").strip()
                        if copilot
                        else ""
                    )
                    leg1_lines = [
                        "QRV CHRISTMAS OPERATIONS 2026 BRIEFING",
                        f"{dispatch_code} LEG 1",
                        f"Pilot name :- {pilot_display}",
                    ]
                    if copilot_display:
                        leg1_lines.append(f"Co pilot name :- {copilot_display}")
                    leg1_lines.append(
                        "Wishing you clear skies, warm tailwinds, and a magical holiday journey with Qatar Virtual"
                    )
                    leg1_briefing = "\n".join(leg1_lines)

                    leg2_lines = [
                        "QRV CHRISTMAS OPERATIONS 2026 BRIEFING",
                        f"{dispatch_code} LEG 2",
                        f"Pilot name :- {pilot_display}",
                    ]
                    if copilot_display:
                        leg2_lines.append(f"Co pilot name :- {copilot_display}")
                    leg2_lines.append(f"Pax :- {allocated_pax}")
                    leg2_lines.append(
                        "Bringing the festive spirit home to Doha! Happy holidays & smooth landings!"
                    )
                    leg2_briefing = "\n".join(leg2_lines)

                    leg1_req = IFScheduleRequest(
                        callsign=leg1_callsign,
                        flight_type=PersistentFlightType.COMMERCIAL,
                        origin_icao=hub,
                        destination_icao=dest_icao,
                        is_timeless=True,
                        briefing=leg1_briefing,
                    )
                    leg1_sched = await client.create_schedule(if_org_aircraft_id, leg1_req)
                    created_ids.append(str(leg1_sched.id))

                    leg2_req = IFScheduleRequest(
                        callsign=leg2_callsign,
                        flight_type=PersistentFlightType.COMMERCIAL,
                        origin_icao=dest_icao,
                        destination_icao=hub,
                        is_timeless=True,
                        briefing=leg2_briefing,
                    )
                    leg2_sched = await client.create_schedule(if_org_aircraft_id, leg2_req)
                    created_ids.append(str(leg2_sched.id))

                    oryxgate = getattr(self.bot, "oryxgate_manager", None)
                    if oryxgate is None or not getattr(oryxgate, "is_configured", False):
                        raise RuntimeError("OryxGate is not configured, so the legs cannot be ordered")
                    # No schedule on the frame has crew (checked above), so this puts them first.
                    await oryxgate.reorder_aircraft_schedules(
                        if_org_aircraft_id, [str(leg1_sched.id), str(leg2_sched.id)]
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

    async def manual_create_dispatch(
        self,
        pilot: Dict[str, Any],
        registration: str,
        operation: str,
        destination_icao: str,
        copilot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Staff override: look up any org frame by registration and create a 2-leg Christmas dispatch."""
        reg_input = str(registration or "").strip().upper()
        reg_key = _strip_reg(reg_input)
        if not reg_key:
            return {"ok": False, "error": "Please enter a valid aircraft registration (e.g. `A7-BAE`)."}

        op = str(operation or "").strip().upper()
        if op not in ("EAST", "WEST"):
            return {"ok": False, "error": f"Unsupported operation `{operation}`. Choose `EAST` or `WEST`."}

        dest = str(destination_icao or "").strip().upper()
        cfg = self.load_config()
        airports_map = cfg.get("east_airports" if op == "EAST" else "west_airports") or {}
        if dest not in airports_map:
            return {
                "ok": False,
                "error": f"`{dest}` is not in the designated **{op}** airport list (`{', '.join(sorted(airports_map.keys()))}`).",
            }

        org_ac_id = ""
        content_ac_id = ""
        resolved_reg = reg_input
        model_name = ""
        livery_name = ""

        oryxgate = getattr(self.bot, "oryxgate_manager", None)
        if oryxgate is not None and getattr(oryxgate, "is_configured", False):
            try:
                resp = await oryxgate.get_aircraft(reg_input)
                ac_data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
                if isinstance(ac_data.get("aircraft"), dict):
                    ac_data = ac_data["aircraft"]
                org_ac_id = str(ac_data.get("aircraft_id") or ac_data.get("id") or "")
                content_ac_id = str(ac_data.get("content_aircraft_id") or ac_data.get("livery_content_id") or "")
                resolved_reg = str(ac_data.get("registration") or reg_input).strip().upper()
                model_name = str(ac_data.get("model") or ac_data.get("aircraft_name") or "")
                livery_name = str(ac_data.get("livery_name") or "")
            except Exception as exc:
                log.info("Manual dispatch OryxGate lookup failed for %s (%s); trying IF Live", reg_input, exc)

        if not org_ac_id:
            manager = getattr(self.bot, "if_live_manager", None)
            org_id = self._org_id()
            if manager is None or not org_id:
                return {"ok": False, "error": "Infinite Flight Live is unavailable to look up this frame."}
            try:
                async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
                    org_aircraft = await client.list_organization_aircraft(org_id) or []
                for ac in org_aircraft:
                    cand_reg = str(_get(ac, "registration") or "").strip().upper()
                    if _strip_reg(cand_reg) == reg_key:
                        org_ac_id = str(_get(ac, "id") or _get(ac, "aircraft_id") or "")
                        content_ac_id = str(_get(ac, "aircraft_id") or _get(ac, "aircraftId") or "")
                        resolved_reg = cand_reg or reg_input
                        model_name = str(_get(ac, "model") or _get(ac, "aircraftName") or "")
                        livery_name = str(_get(ac, "liveryName") or _get(ac, "livery_name") or "")
                        break
            except Exception as exc:
                return {"ok": False, "error": f"Could not look up `{reg_input}` on Infinite Flight Live: {exc}"}

        if not org_ac_id:
            return {"ok": False, "error": f"Aircraft `{reg_input}` was not found in the organization fleet."}

        caps = cfg.get("aircraft_capacities") or {}
        livery_map = getattr(self.bot, "livery_name_map", None) or {}
        ac_name_map = getattr(self.bot, "aircraft_name_map", None) or {}
        livery_ac_name_map = getattr(self.bot, "livery_aircraft_name_map", None) or {}
        if not livery_name and content_ac_id:
            livery_name = str(livery_map.get(content_ac_id) or "")
        if not model_name and content_ac_id:
            model_name = str(ac_name_map.get(content_ac_id) or livery_ac_name_map.get(content_ac_id) or "")

        candidate_icao = ""
        fleet_svc = getattr(self.bot, "fleet_service", None)
        if fleet_svc is not None and content_ac_id and hasattr(fleet_svc, "match_aircraft_by_if_id"):
            try:
                matched_row = await fleet_svc.match_aircraft_by_if_id(content_ac_id)
                if matched_row:
                    candidate_icao = str(matched_row.get("icao") or "").strip().upper()
                    if not model_name:
                        model_name = str(matched_row.get("name") or "")
                    if not livery_name:
                        livery_name = str(matched_row.get("liveryname") or "")
            except Exception:
                pass

        db_ac_model = getattr(self.bot, "aircraft_model", None)
        if not candidate_icao and db_ac_model is not None and content_ac_id and hasattr(db_ac_model, "get_all_aircraft"):
            try:
                cid_low = content_ac_id.strip().casefold()
                for row in await db_ac_model.get_all_aircraft() or []:
                    if (
                        str(row.get("ifaircraftid") or "").strip().casefold() == cid_low
                        or str(row.get("ifliveryid") or "").strip().casefold() == cid_low
                    ):
                        candidate_icao = str(row.get("icao") or "").strip().upper()
                        if not model_name:
                            model_name = str(row.get("name") or "")
                        if not livery_name:
                            livery_name = str(row.get("liveryname") or "")
                        break
            except Exception:
                pass

        if not candidate_icao or candidate_icao == "XXXX":
            candidate_icao = self._infer_icao_from_model_name(model_name)
        if not candidate_icao or candidate_icao == "XXXX":
            ff = self._load_fleet_frames().get(_strip_reg(resolved_reg))
            if ff:
                candidate_icao = str(ff.get("icao") or "").strip().upper()
                if not livery_name:
                    livery_name = str(ff.get("livery") or "")
        canonical_icao = self._canonical_icao(candidate_icao)
        capacity = int(caps.get(canonical_icao) or 0)
        if not canonical_icao or capacity <= 0:
            return {
                "ok": False,
                "error": f"`{resolved_reg}` (`{candidate_icao or model_name or 'Unknown'}`) does not have a configured passenger capacity.",
            }

        frame = {
            "if_org_aircraft_id": org_ac_id,
            "content_aircraft_id": content_ac_id,
            "registration": resolved_reg,
            "icao": canonical_icao,
            "model": model_name or canonical_icao,
            "livery_name": livery_name or "Qatar Airways",
            "capacity": capacity,
            "distance_nm": 0.0,
            "uncrewed_schedules_count": 0,
        }

        hub = self._hub_icao()
        outbound_flt = ""
        return_flt = ""
        routes_model = getattr(self.bot, "routes_model", None)
        if routes_model is not None and hasattr(routes_model, "find_flight_numbers_by_icao"):
            try:
                out_flts = list(await routes_model.find_flight_numbers_by_icao(hub, dest) or [])
                ret_flts = list(await routes_model.find_flight_numbers_by_icao(dest, hub) or [])
                outbound_flt = out_flts[0] if out_flts else ""
                return_flt = ret_flts[0] if ret_flts else outbound_flt
            except Exception:
                pass

        destination = {
            "icao": dest,
            "city": airports_map.get(dest, dest),
            "outbound_fltnum": outbound_flt,
            "return_fltnum": return_flt,
            "duration_seconds": 0,
        }

        return await self.create_dispatch(
            pilot=pilot,
            frame=frame,
            operation=op,
            destination=destination,
            copilot=copilot,
        )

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
        if not pilot_if_id:
            return {"ok": False, "error": "Your Infinite Flight User ID is not linked."}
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

            schedules_by_id, sched_err = await self._fetch_schedules_by_id()
            if schedules_by_id is not None:
                live_sched = schedules_by_id.get(str(schedule_id))
                live_status = _schedule_status(live_sched) if live_sched is not None else None
                if live_sched is None or live_status in (
                    int(ScheduledFlightStatus.CANCELLED),
                    int(ScheduledFlightStatus.ARRIVED),
                ):
                    await self.bot.christmas_model.mark_leg_cancelled(str(schedule_id))
                    return {
                        "ok": False,
                        "error": "That open return leg is no longer active on Infinite Flight Live and has been cleared.",
                    }

            oryxgate = getattr(self.bot, "oryxgate_manager", None)
            reg_target = str(leg["registration"] or "").strip()
            claimed_via_oryxgate = False

            if oryxgate is not None and getattr(oryxgate, "is_configured", False):
                try:
                    await oryxgate.claim_aircraft(
                        reg_target,
                        pilot_if_id,
                        schedule_id=str(schedule_id),
                    )
                    claimed_via_oryxgate = True
                except Exception as exc:
                    log.warning(
                        "OryxGate claim_aircraft failed for %s (schedule %s), falling back to IF Live: %s",
                        reg_target,
                        schedule_id,
                        exc,
                    )

            if claimed_via_oryxgate:
                claimed = await self.bot.christmas_model.claim_open_leg(schedule_id, pilot_id)
                if not claimed:
                    try:
                        await oryxgate.release_aircraft(
                            reg_target,
                            pilot_if_user_id=pilot_if_id,
                            schedule_id=str(schedule_id),
                            reason="Open return leg claim rollback",
                        )
                    except Exception:
                        log.warning("Rollback release_aircraft failed for open leg %s", schedule_id)
                    return {"ok": False, "error": "That open return leg was claimed by someone else."}
            else:
                try:
                    async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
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
                except Exception as exc:
                    log.exception("Failed assigning crew for open return leg %s", schedule_id)
                    return {"ok": False, "error": f"Could not assign crew on Infinite Flight Live: {exc}"}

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
        """Auto-detect flight duration from OryxGate pilot flights or IF API v2 recent flights."""
        origin = str(origin_icao).upper()
        dest = str(destination_icao).upper()

        oryxgate = getattr(self.bot, "oryxgate_manager", None)
        pilots_model = getattr(self.bot, "pilots_model", None)
        if oryxgate is not None and getattr(oryxgate, "is_configured", False) and pilots_model is not None:
            for uid in (pilot_discord_id, copilot_discord_id):
                if not uid:
                    continue
                try:
                    pilot_row = await pilots_model.get_pilot_by_discord_id(str(uid))
                    if_uid = str((pilot_row or {}).get("ifuserid") or "").strip()
                    if not if_uid:
                        continue
                    resp = await oryxgate.get_pilot_flights(if_uid, limit=10)
                    for flight in (resp.get("data") or {}).get("flights") or []:
                        if not isinstance(flight, dict):
                            continue
                        f_dep = str(flight.get("origin_icao") or flight.get("departure") or "").upper()
                        f_arr = str(flight.get("destination_icao") or flight.get("arrival") or "").upper()
                        if f_dep == origin and f_arr == dest:
                            mins = self.parse_hhmm_to_minutes(str(flight.get("duration") or ""))
                            if mins is None and flight.get("duration_seconds"):
                                mins = int(flight["duration_seconds"]) // 60
                            if mins and mins > 0:
                                raw_dt = str(flight.get("created_at") or flight.get("date") or "")[:10]
                                return {
                                    "total_minutes": mins,
                                    "duration_str": self.format_hhmm(mins),
                                    "date": raw_dt or None,
                                }
                except Exception:
                    log.debug("OryxGate pilot flights lookup failed for discord_id=%s", uid, exc_info=True)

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

    def get_christmas_multiplier(self, has_active_lift: bool = False) -> Dict[str, str]:
        """Return CrewCenter multiplier for Christmas flights (3x Lift / 2x Non-Lift)."""
        cfg = self.load_config()
        raw_override = cfg.get("multiplier_override")
        if raw_override is not None and str(raw_override).strip():
            code = str(raw_override).strip()
            label = MULTIPLIER_LABELS.get(code, code)
            return {"multiplier": code, "multiplier_label": label}
        if has_active_lift:
            code = str(cfg.get("pirep_lift_multiplier") or "300000").strip()
            label = str(cfg.get("pirep_lift_multiplier_label") or MULTIPLIER_LABELS.get(code, "3x")).strip()
            return {"multiplier": code, "multiplier_label": label}
        code = str(cfg.get("pirep_multiplier") or "200000").strip()
        label = str(cfg.get("pirep_multiplier_label") or MULTIPLIER_LABELS.get(code, "2x")).strip()
        return {"multiplier": code, "multiplier_label": label}

    async def resolve_christmas_pilot_multiplier(
        self,
        pilot_data: Dict[str, Any],
        discord_id: int,
        pilot_label: str,
        lifts_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Resolve per-pilot multiplier: 3x (300000) with active org lift, else 2x (200000)."""
        filing = getattr(self.bot, "pirep_filing_service", None)
        if filing is None or not hasattr(filing, "_resolve_pilot_lift_multiplier"):
            base = self.get_christmas_multiplier(has_active_lift=False)
            return {**base, "has_active_lift": False}

        try:
            if lifts_snapshot is None and hasattr(filing, "_get_org_lifts_cache"):
                lifts_snapshot = await filing._get_org_lifts_cache()
            res = await filing._resolve_pilot_lift_multiplier(
                pilot_data=pilot_data,
                discord_id=int(discord_id or 0),
                pilot_label=pilot_label,
                lifts_snapshot=lifts_snapshot,
            )
            has_lift = bool(res.get("has_active_lift"))
        except Exception as exc:
            log.warning("Christmas lift lookup failed for %s: %s -> defaulting to 2x", pilot_label, exc)
            has_lift = False

        base = self.get_christmas_multiplier(has_active_lift=has_lift)
        return {**base, "has_active_lift": has_lift}

    async def sync_stopped_claim_for_pilot(self, pilot_id: int, discord_id: int) -> int:
        """Auto-attach a pilot who claimed a stopped Christmas flight to that unfiled leg."""
        db = getattr(self.bot, "db_manager", None)
        if db is None:
            return 0
        try:
            rows = await db.fetch_all(
                """
                SELECT cd.schedule_id, cd.pilot_id, cd.copilot_id
                FROM if_stopped_flight_incidents sfi
                JOIN christmas_dispatches cd ON cd.schedule_id = sfi.schedule_id
                WHERE sfi.claim_user_id = %s
                  AND cd.event_name = %s
                  AND cd.status != 'CANCELLED'
                  AND cd.pirep_id IS NULL
                """,
                (str(discord_id), self._event_name()),
            )
        except Exception as exc:
            log.debug("Stopped-flight claim lookup skipped: %s", exc)
            return 0

        attached = 0
        for row in rows or []:
            sched_id = str(row["schedule_id"])
            leg_pid = row.get("pilot_id")
            leg_copid = row.get("copilot_id")
            if leg_pid is None:
                await self.bot.christmas_model.set_leg_pilot_if_missing(sched_id, int(pilot_id))
                attached += 1
            elif int(leg_pid) != int(pilot_id) and leg_copid is None:
                await self.bot.christmas_model.update_leg_copilot(sched_id, int(pilot_id))
                attached += 1
        return attached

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
        leg_copilot_id = fresh_leg.get("copilot_id")
        is_captain = leg_pilot_id is not None and int(leg_pilot_id) == caller_id
        is_copilot = leg_copilot_id is not None and int(leg_copilot_id) == caller_id

        if leg_pilot_id is not None and not is_captain and not is_copilot:
            captain = fresh_leg.get("pilot_callsign") or f"Pilot #{leg_pilot_id}"
            return {
                "ok": False,
                "error": f"You are not assigned as Captain or Co-pilot on `{fresh_leg['dispatch_code']}` (Captain: `{captain}`).",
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
        elif is_copilot and leg_pilot_id is not None and int(leg_pilot_id) != caller_id:
            copilot_id = int(leg_pilot_id)
            copilot_discord_id = (
                int(fresh_leg["pilot_discordid"])
                if str(fresh_leg.get("pilot_discordid") or "").isdigit()
                else None
            )
            copilot_callsign = str(fresh_leg.get("pilot_callsign") or f"Pilot #{copilot_id}")
        elif leg_copilot_id is not None and int(leg_copilot_id) != caller_id:
            copilot_id = int(leg_copilot_id)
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

        lifts_snapshot: Optional[Dict[str, Any]] = None
        filing = getattr(self.bot, "pirep_filing_service", None)
        if filing is not None and hasattr(filing, "_get_org_lifts_cache"):
            try:
                lifts_snapshot = await filing._get_org_lifts_cache()
            except Exception as exc:
                log.warning("Could not fetch org lifts cache for Christmas PIREP: %s", exc)

        p1_mult = await self.resolve_christmas_pilot_multiplier(
            caller_pilot,
            caller_discord_id,
            "Pilot 1",
            lifts_snapshot=lifts_snapshot,
        )
        p1_mult_code = p1_mult["multiplier"]
        p1_mult_label = p1_mult["multiplier_label"]

        p1_resp = await cc_api.submit_pirep(
            pilot_id=caller_id,
            flight_num=flight_num,
            departure=origin,
            arrival=dest,
            flight_time=p1_duration,
            date=date_str,
            aircraft_id=aircraft_id,
            fuel_used=0,
            multiplier=p1_mult_code,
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
            p2_pilot_data = (
                copilot_override
                if copilot_override is not None
                else {
                    "id": copilot_id,
                    "callsign": copilot_callsign,
                    "ifuserid": fresh_leg.get("copilot_ifuserid"),
                    "discordid": copilot_discord_id,
                }
            )
            p2_mult = await self.resolve_christmas_pilot_multiplier(
                p2_pilot_data,
                copilot_discord_id or 0,
                "Pilot 2",
                lifts_snapshot=lifts_snapshot,
            )
            p2_mult_code = p2_mult["multiplier"]
            p2_mult_label = p2_mult["multiplier_label"]

            p2_resp = await cc_api.submit_pirep(
                pilot_id=copilot_id,
                flight_num=flight_num,
                departure=origin,
                arrival=dest,
                flight_time=p2_duration,
                date=date_str,
                aircraft_id=aircraft_id,
                fuel_used=0,
                multiplier=p2_mult_code,
            )
            p2_ok = bool(p2_resp and p2_resp.get("status") == 0)
            p2_result = {
                "ok": p2_ok,
                "callsign": copilot_callsign,
                "duration": p2_duration,
                "multiplier_label": p2_mult_label,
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
                "multiplier_label": p1_mult_label,
            },
            "pilot2": p2_result,
        }

    async def run_sync_cycle(self) -> Dict[str, Any]:
        """Run one 2-minute sync cycle for IF Live status, recovery detection, and PIREP polling."""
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

        await self._sync_if_live_legs(summary)
        await self._poll_pending_pireps(summary)
        return summary

    async def _sync_if_live_legs(self, summary: Dict[str, Any]) -> None:
        manager = getattr(self.bot, "if_live_manager", None)
        org_id = self._org_id()
        if manager is None or not org_id:
            return

        active_legs = await self.bot.christmas_model.get_active_legs()
        if not active_legs:
            return

        oryxgate = getattr(self.bot, "oryxgate_manager", None)
        if oryxgate is not None and getattr(oryxgate, "is_configured", False):
            try:
                sched_resp = await oryxgate.get_fleet_schedules(include_inactive=True)
                schedules_by_id = {
                    str(_get(s, "id")): s
                    for s in ((sched_resp.get("data") or {}).get("schedules") or [])
                    if _get(s, "id")
                }
            except Exception as exc:
                log.warning("Christmas sync could not fetch OryxGate schedules: %s", exc)
                return
        else:
            try:
                snapshot = await manager.get_live_fleet(org_id)
            except Exception as exc:
                log.warning("Christmas sync could not fetch live fleet: %s", exc)
                return

            schedules_by_id = {
                str(_get(s, "id")): s
                for s in (getattr(snapshot, "all_schedules", None) or [])
                if _get(s, "id")
            }
        cancelled_codes: Set[str] = set()
        aircraft_scheds_cache: Dict[str, Dict[str, Any]] = {}

        for leg in active_legs:
            sched_id = str(leg["schedule_id"])
            dispatch_code = str(leg["dispatch_code"])
            if dispatch_code in cancelled_codes:
                continue

            sched = schedules_by_id.get(sched_id)
            if sched is None and oryxgate is not None and getattr(oryxgate, "is_configured", False):
                reg = str(leg.get("registration") or "").strip().upper()
                if reg and reg not in aircraft_scheds_cache:
                    try:
                        ac_resp = await oryxgate.get_aircraft_schedules(reg, include_inactive=True)
                        aircraft_scheds_cache[reg] = {
                            str(_get(s, "id")): s
                            for s in ((ac_resp.get("data") or {}).get("schedules") or [])
                            if _get(s, "id")
                        }
                    except Exception as exc:
                        log.debug("Could not fetch aircraft schedules for %s: %s", reg, exc)
                        aircraft_scheds_cache[reg] = {}
                sched = (aircraft_scheds_cache.get(reg) or {}).get(sched_id)

            if sched is not None:
                self._missing_schedule_seen_at.pop(sched_id, None)

            if sched is None:
                now_utc = datetime.now(timezone.utc)
                if (
                    leg.get("status") == "OPEN"
                    and len(schedules_by_id) > 0
                    and int(leg.get("pax_credited") or 0) == 0
                    and leg.get("pirep_id") is None
                ):
                    created_at = leg.get("created_at")
                    is_old_enough = True
                    if isinstance(created_at, datetime):
                        created_utc = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
                        is_old_enough = (now_utc - created_utc).total_seconds() >= 120
                    if is_old_enough and await self.bot.christmas_model.mark_leg_cancelled(sched_id):
                        summary["cancelled_dispatches"] += 1
                        summary["board_needs_refresh"] = True
                        summary["log_events"].append(
                            f"🚫 **Orphaned Open Leg Cleared (Schedule missing on IF Live):** `{dispatch_code}` Leg {leg.get('leg_number')} "
                            f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']})"
                        )
                elif (
                    leg.get("status") == "DISPATCHED"
                    and len(schedules_by_id) > 0
                    and int(leg.get("pax_credited") or 0) == 0
                    and leg.get("pirep_id") is None
                ):
                    first_missing = self._missing_schedule_seen_at.setdefault(sched_id, now_utc)
                    if (now_utc - first_missing).total_seconds() < 900:
                        continue

                    # 15+ minutes missing: check IF Live flight history first in case they landed!
                    landed_match = False
                    history_checked = False
                    ac_id = str(leg.get("aircraft_id") or "").strip()
                    if ac_id:
                        try:
                            client = await manager.get_client(self.TOKEN_OWNER_ID)
                            if hasattr(client, "list_aircraft_flights"):
                                page = await client.list_aircraft_flights(ac_id, page=1, page_size=5)
                                history_checked = True
                                orig = str(leg.get("origin_icao") or "").strip().upper()
                                dest = str(leg.get("destination_icao") or "").strip().upper()
                                created_at = leg.get("created_at")
                                created_utc = (
                                    created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
                                ) if isinstance(created_at, datetime) else None
                                for flt in (getattr(page, "items", None) or []):
                                    f_orig = str(_get(flt, "origin_icao") or _get(flt, "originIcao") or "").strip().upper()
                                    f_dest = str(_get(flt, "destination_icao") or _get(flt, "destinationIcao") or "").strip().upper()
                                    if f_orig == orig and f_dest == dest:
                                        if created_utc is None:
                                            landed_match = True
                                            break
                                        f_end = _get(flt, "end_time") or _get(flt, "landing_time") or _get(flt, "created_at")
                                        if isinstance(f_end, str):
                                            try:
                                                f_end = datetime.fromisoformat(f_end.replace("Z", "+00:00"))
                                            except ValueError:
                                                f_end = None
                                        if isinstance(f_end, datetime):
                                            f_end_utc = f_end if f_end.tzinfo else f_end.replace(tzinfo=timezone.utc)
                                            if f_end_utc >= created_utc - timedelta(minutes=10):
                                                landed_match = True
                                                break
                                        else:
                                            landed_match = True
                                            break
                        except Exception as exc:
                            log.debug("Could not verify flight history for missing schedule %s: %s", sched_id, exc)

                    if landed_match:
                        if await self.bot.christmas_model.mark_leg_arrived(sched_id):
                            summary["arrived_updated"] += 1
                            summary["board_needs_refresh"] = True
                        self._missing_schedule_seen_at.pop(sched_id, None)
                    elif history_checked and await self.bot.christmas_model.mark_leg_cancelled(sched_id):
                        self._missing_schedule_seen_at.pop(sched_id, None)
                        summary["cancelled_dispatches"] += 1
                        summary["board_needs_refresh"] = True
                        summary["log_events"].append(
                            f"🚫 **Orphaned Leg Cleared (Missing >15m & no flight on IF Live):** `{dispatch_code}` Leg {leg.get('leg_number')} "
                            f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']})"
                        )
                continue

            status = _schedule_status(sched)
            if leg.get("status") == "OPEN" and status == int(ScheduledFlightStatus.CANCELLED):
                if await self.bot.christmas_model.mark_leg_cancelled(sched_id):
                    summary["cancelled_dispatches"] += 1
                    summary["board_needs_refresh"] = True
                    summary["log_events"].append(
                        f"🚫 **Stale Open Return Leg Cleared (Cancelled on IF Live):** `{dispatch_code}` Leg 2 "
                        f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']})"
                    )
                continue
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
                await self._cancel_dispatch_with_if_live(dispatch_code)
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

    async def _cancel_dispatch_with_if_live(self, dispatch_code: str) -> int:
        legs = await self.bot.christmas_model.get_dispatch_legs(dispatch_code)
        manager = getattr(self.bot, "if_live_manager", None)
        if manager is not None and legs:
            try:
                async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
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

    async def admin_restore_leg(self, dispatch_code: str, leg_number: int) -> Dict[str, Any]:
        """Restore a CANCELLED unfiled leg back to ARRIVED so its pilot can file a PIREP."""
        code = str(dispatch_code or "").strip().upper()
        if not code or leg_number not in (1, 2):
            return {"ok": False, "error": "Provide a valid dispatch code (e.g. XMAS-1059) and leg_number (1 or 2)."}
        row = await self.bot.christmas_model.restore_cancelled_leg(code, leg_number)
        if not row:
            return {"ok": False, "error": f"No leg found for `{code}` Leg {leg_number}."}
        if row.get("status") != "ARRIVED":
            return {
                "ok": False,
                "error": f"`{code}` Leg {leg_number} is `{row.get('status')}` (already active/filed) and was not changed.",
            }
        return {"ok": True, "leg": row}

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
        affected = await self._cancel_dispatch_with_if_live(code)
        return {"ok": True, "dispatch_code": code, "cancelled_rows": affected}

    @staticmethod
    def _has_leg_taken_off(leg: Dict[str, Any], schedule: Any) -> bool:
        """Return True if a leg has already departed, arrived, or been credited/filed."""
        if str(leg.get("status") or "").upper() == "ARRIVED":
            return True
        if int(leg.get("pax_credited") or 0) == 1 or leg.get("pirep_id") is not None:
            return True
        if schedule is not None:
            if _get(schedule, "actual_departure_utc") or _get(schedule, "actualDepartureUtc"):
                return True
            if _schedule_status(schedule) in POST_TAKEOFF_SCHEDULE_STATUSES:
                return True
        return False

    async def _fetch_schedules_by_id(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Fetch live schedules keyed by schedule ID via OryxGate with IF Live fallback."""
        oryxgate = getattr(self.bot, "oryxgate_manager", None)
        if oryxgate is not None and getattr(oryxgate, "is_configured", False):
            try:
                sched_resp = await oryxgate.get_fleet_schedules(include_inactive=True)
                schedules_by_id = {
                    str(_get(s, "id")): s
                    for s in ((sched_resp.get("data") or {}).get("schedules") or [])
                    if _get(s, "id")
                }
                return schedules_by_id, None
            except Exception as exc:
                log.warning("Could not fetch OryxGate schedules: %s", exc)
                return None, f"Could not verify live flight status on OryxGate right now: {exc}"

        manager = getattr(self.bot, "if_live_manager", None)
        org_id = self._org_id()
        if manager is None or not org_id:
            return None, "Infinite Flight Live is unavailable."
        try:
            snapshot = await manager.get_live_fleet(org_id)
        except Exception as exc:
            log.warning("Could not fetch IF Live fleet: %s", exc)
            return None, f"Could not verify live flight status on Infinite Flight Live right now: {exc}"

        schedules_by_id = {
            str(_get(s, "id")): s
            for s in (getattr(snapshot, "all_schedules", None) or [])
            if _get(s, "id")
        }
        return schedules_by_id, None

    async def remove_pilot_dispatch(
        self,
        pilot: Dict[str, Any],
        dispatch_code: str,
    ) -> Dict[str, Any]:
        """Allow a pilot to remove their own dispatch/claim if it has not taken off yet."""
        manager = getattr(self.bot, "if_live_manager", None)
        if manager is None:
            return {"ok": False, "error": "Infinite Flight Live is unavailable."}

        code = str(dispatch_code or "").strip().upper()
        pilot_id = int(pilot["id"])
        pilot_if_id = str(pilot.get("ifuserid") or "").strip()

        async with self._dispatch_lock:
            legs = await self.bot.christmas_model.get_dispatch_legs(code)
            if not legs:
                return {"ok": False, "error": f"No dispatch found with code `{code}`."}

            my_active_legs = [
                leg
                for leg in legs
                if leg.get("status") == "DISPATCHED"
                and (
                    leg.get("pilot_id") == pilot_id
                    or leg.get("copilot_id") == pilot_id
                )
            ]
            if not my_active_legs:
                return {
                    "ok": False,
                    "error": f"You do not have an active dispatch for `{code}`.",
                }

            schedules_by_id, sched_err = await self._fetch_schedules_by_id()
            if sched_err or schedules_by_id is None:
                return {
                    "ok": False,
                    "error": sched_err or "Could not verify live flight status right now. Please try again.",
                }

            captain_legs = [leg for leg in my_active_legs if leg.get("pilot_id") == pilot_id]
            if not captain_legs:
                for leg in my_active_legs:
                    sched = schedules_by_id.get(str(leg["schedule_id"]))
                    if self._has_leg_taken_off(leg, sched):
                        return {
                            "ok": False,
                            "error": f"You cannot remove yourself from `{code}` because Leg {leg['leg_number']} has already taken off.",
                        }
                async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
                    for leg in my_active_legs:
                        if pilot_if_id:
                            try:
                                await client.remove_crew(str(leg["schedule_id"]), pilot_if_id)
                            except IFLiveNotFoundError:
                                pass
                            except Exception as exc:
                                log.warning(
                                    "Could not remove co-pilot %s from IF Live schedule %s: %s",
                                    pilot_if_id,
                                    leg["schedule_id"],
                                    exc,
                                )
                        await self.bot.christmas_model.update_leg_copilot(str(leg["schedule_id"]), None)
                return {
                    "ok": True,
                    "action": "copilot_removed",
                    "dispatch_code": code,
                    "registration": my_active_legs[0]["registration"],
                    "origin_icao": my_active_legs[0]["origin_icao"],
                    "destination_icao": my_active_legs[0]["destination_icao"],
                }

            leg1 = next((leg for leg in legs if int(leg["leg_number"]) == 1), None)
            leg2 = next((leg for leg in legs if int(leg["leg_number"]) == 2), None)

            if leg1 and leg1.get("status") == "DISPATCHED" and leg1.get("pilot_id") == pilot_id:
                sched1 = schedules_by_id.get(str(leg1["schedule_id"]))
                if self._has_leg_taken_off(leg1, sched1):
                    return {
                        "ok": False,
                        "error": f"Dispatch `{code}` cannot be removed because Leg 1 has already taken off.",
                    }
                if leg2 and leg2.get("status") == "DISPATCHED":
                    sched2 = schedules_by_id.get(str(leg2["schedule_id"]))
                    if self._has_leg_taken_off(leg2, sched2):
                        return {
                            "ok": False,
                            "error": f"Dispatch `{code}` cannot be removed because Leg 2 has already taken off.",
                        }
                affected = await self._cancel_dispatch_with_if_live(code)
                return {
                    "ok": True,
                    "action": "dispatch_cancelled",
                    "dispatch_code": code,
                    "registration": leg1["registration"],
                    "origin_icao": leg1["origin_icao"],
                    "destination_icao": leg1["destination_icao"],
                    "cancelled_rows": affected,
                }

            if leg2 and leg2.get("status") == "DISPATCHED" and leg2.get("pilot_id") == pilot_id:
                sched2 = schedules_by_id.get(str(leg2["schedule_id"]))
                if self._has_leg_taken_off(leg2, sched2):
                    return {
                        "ok": False,
                        "error": f"Return leg `{code} L2` cannot be removed because it has already taken off.",
                    }
                async with await manager.get_client(self.TOKEN_OWNER_ID) as client:
                    for uid in (pilot_if_id, str(leg2.get("copilot_ifuserid") or "").strip()):
                        if not uid:
                            continue
                        try:
                            await client.remove_crew(str(leg2["schedule_id"]), uid)
                        except IFLiveNotFoundError:
                            pass
                        except Exception as exc:
                            log.warning(
                                "Could not remove crew %s from IF Live schedule %s: %s",
                                uid,
                                leg2["schedule_id"],
                                exc,
                            )
                reopened = await self.bot.christmas_model.reopen_leg(str(leg2["schedule_id"]))
                if not reopened:
                    return {
                        "ok": False,
                        "error": f"Could not reopen return leg `{code} L2`.",
                    }
                return {
                    "ok": True,
                    "action": "return_leg_reopened",
                    "dispatch_code": code,
                    "registration": leg2["registration"],
                    "origin_icao": leg2["origin_icao"],
                    "destination_icao": leg2["destination_icao"],
                }

            return {
                "ok": False,
                "error": f"Dispatch `{code}` has already departed or is no longer removable.",
            }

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
        class_spec: Dict[str, Any],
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

            rate_map = self._currency_rate_map()
            balances_map = await self.bot.event_transaction_model.get_strict_balances_by_currencies(
                int(rec_pilot_id),
                list(rate_map.keys()),
                event_name=event_name,
            )
            new_balance = sum(balances_map.values())
            cookie_value = sum(int(balances_map.get(c, 0)) * int(r) for c, r in rate_map.items())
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
                ticket_class=class_spec["key"],
                cookie_rate_label=class_spec["rate_label"],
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
                    "ticket_class": class_spec["key"],
                    "ticket_class_label": class_spec["label"],
                    "cookie_rate": int(class_spec["cookie_rate"]),
                    "cookie_rate_label": class_spec["rate_label"],
                    "new_balance": int(new_balance),
                    "cookie_value": int(cookie_value),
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
        all_ticket_currencies = self._all_ticket_currencies()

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
            class_spec = await self._resolve_route_ticket_class(
                origin_icao=str(leg.get("origin_icao") or ""),
                dest_icao=str(leg.get("destination_icao") or ""),
                pirep_row=pirep_row,
                dual_pilot=dual_pilot,
            )
            ticket_currency = class_spec["currency_name"]

            total_tickets = allocated_pax * ticket_per_pax
            p1_tickets, p2_tickets = self.split_tickets(total_tickets, dual_pilot=dual_pilot)
            reason = f"Christmas Ops {dispatch_code} Leg {leg_num} [{class_spec['label']}] (PIREP #{pirep_id})"
            dup_pattern = f"Christmas Ops {dispatch_code} Leg {leg_num}%(PIREP #{pirep_id})%"

            if pilot_id and p1_tickets > 0:
                already_p1 = await self.bot.event_transaction_model.check_strict_duplicate_any(
                    int(pilot_id),
                    dup_pattern,
                    all_ticket_currencies,
                    event_name=event_name,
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
                already_p2 = await self.bot.event_transaction_model.check_strict_duplicate_any(
                    int(copilot_id),
                    dup_pattern,
                    all_ticket_currencies,
                    event_name=event_name,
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
                f"🎟️ **{class_spec['label']} ({class_spec['rate_label']}) Credited:** `{dispatch_code}` Leg {leg_num} "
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
                class_spec=class_spec,
            )
            summary["dm_notifications"].extend(dm_entries)

    async def get_pilot_ticket_summary(self, pilot_id: int) -> Dict[str, Any]:
        """Return strictly isolated christmas_2026 3-class Ticket balances, Cookie Value, leaderboard, and recent rows."""
        ev = self._event_name()
        specs = self._ticket_class_specs()
        rate_map = self._currency_rate_map()
        currencies = list(rate_map.keys())

        balances_map = await self.bot.event_transaction_model.get_strict_balances_by_currencies(
            int(pilot_id),
            currencies,
            event_name=ev,
        )
        first_bal = int(balances_map.get(specs["FIRST"]["currency_name"], 0))
        biz_bal = int(balances_map.get(specs["BUSINESS"]["currency_name"], 0))
        eco_bal = int(balances_map.get(specs["ECONOMY"]["currency_name"], 0))
        total_balance = first_bal + biz_bal + eco_bal
        cookie_value = (
            first_bal * int(specs["FIRST"]["cookie_rate"])
            + biz_bal * int(specs["BUSINESS"]["cookie_rate"])
            + eco_bal * int(specs["ECONOMY"]["cookie_rate"])
        )

        top_holders = await self.bot.event_transaction_model.get_strict_multi_currency_top_holders(
            rate_map,
            limit=10,
            event_name=ev,
        )
        recent = await self.bot.event_transaction_model.get_strict_records_any(
            limit=5,
            pilot_id=int(pilot_id),
            currency_names=currencies,
            event_name=ev,
        )
        return {
            "balance": total_balance,
            "first_balance": first_bal,
            "business_balance": biz_bal,
            "economy_balance": eco_bal,
            "cookie_value": cookie_value,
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
        ticket_class: str = "ECONOMY",
    ) -> bool:
        """Apply an admin Ticket credit/debit strictly in `christmas_2026` for a cabin class."""
        specs = self._ticket_class_specs()
        cls_key = str(ticket_class or "ECONOMY").strip().upper()
        spec = specs.get(cls_key, specs["ECONOMY"])
        return await self.bot.event_transaction_model.add_strict_transaction(
            int(pilot_id),
            int(amount),
            reason,
            event_name=self._event_name(),
            currency_name=spec["currency_name"],
        )

    async def exchange_tickets_to_cookies(
        self,
        pilot_id: int,
        ticket_amount: int,
        ticket_class: str = "ECONOMY",
    ) -> Dict[str, Any]:
        """Phase 2 helper: atomically exchange tiered ChristmasTickets into Cookies."""
        qty = int(ticket_amount)
        if qty <= 0:
            return {"ok": False, "error": "Ticket amount must be positive."}

        ev = self._event_name()
        specs = self._ticket_class_specs()
        spec = specs.get(str(ticket_class or "ECONOMY").strip().upper(), specs["ECONOMY"])
        ticket_curr = spec["currency_name"]
        cookie_curr = self._cookie_currency()
        rate = int(spec["cookie_rate"])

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
