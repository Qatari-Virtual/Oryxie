"""Selective, disk-persisted live fleet state engine for Infinite Flight (v3 + v2).

Replaces 39-aircraft periodic `/position` sweeps with:
  - State-driven selective `get_aircraft_position` scheduling (within <= 12 LOW req/min)
  - Free IF Public API v2 active-flight correlation (0 v3 quota) + 1-hour v3 safety checks
    for long-haul `ENROUTE` flights, tightening near TOD/ETA or on v2 drop-off
  - Immediate crash/restart hydration from atomic local JSON (`cache/live_fleet_snapshot.json`
    with OS temp fallback) plus read-only baseline recovery from existing MySQL tables
  - Optimistic in-place schedule updates on crew/schedule mutations
  - Shared single coordinator loop eliminating competing Cog `@tasks.loop` timers
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

try:
    import airportsdata
    _AIRPORTS_DB: Optional[Dict[str, Dict[str, Any]]] = airportsdata.load("ICAO")
except Exception:
    _AIRPORTS_DB = None

from api.if_live_manager import (
    AircraftPersistenceState,
    IFAircraft,
    IFAircraftPosition,
    IFLiveAuthError,
    IFLiveForbiddenError,
    IFLiveRateLimitError,
    IFSchedule,
    PersistentAircraftVisibility,
    RequestPriority,
    ScheduledFlightStatus,
    if_live_context,
)

log = logging.getLogger("oryxie.live_fleet_state")

# Mandatory minimum caching intervals per Infinite Flight rules (https://infiniteflight.com/llms/live-api-v3.txt)
TTL_SESSIONS_SECONDS = 600.0        # 10 minutes
TTL_FLIGHTS_SECONDS = 20.0          # 20 seconds (>= 15s rule)
TTL_ROUTES_SECONDS = 60.0           # 60 seconds (>= 15s rule)
TTL_ORGANIZATION_AIRCRAFT = 300.0   # 5 minutes
TTL_ORGANIZATION_SCHEDULES = float(os.getenv("IF_V3_SCHEDULES_TTL_SECONDS", "75.0") or 75.0)
TTL_ORGANIZATION_MEMBERS = 900.0    # 15 minutes
TTL_AIRCRAFT_POSITIONS = 30.0       # 30 seconds minimum per-aircraft rule
MAX_CACHE_EXPIRY_SECONDS = 3600.0   # 1 hour max safety ceiling for active flight checks

# Selective polling & coordinator cadences
COORDINATOR_INTERVAL_SECONDS = max(30.0, float(os.getenv("IF_LIVE_COORDINATOR_SECONDS", "60.0") or 60.0))
SNAPSHOT_REUSE_SECONDS = max(30.0, COORDINATOR_INTERVAL_SECONDS - 5.0)
MAX_POSITIONS_PER_TICK = max(1, int(os.getenv("IF_V3_MAX_POSITIONS_PER_TICK", "4") or 4))

ENROUTE_V2_SAFETY_SECONDS = float(os.getenv("IF_V3_ENROUTE_SAFETY_SECONDS", "3600.0") or 3600.0)   # 1 hour safety check
ENROUTE_NEAR_TOD_SECONDS = 300.0    # 5m when ETA <= 90m
ENROUTE_FINAL_SECONDS = 180.0       # 3m when ETA <= 45m
ENROUTE_SOLO_CHECK_SECONDS = 900.0  # 15m if airborne without v2 visibility
STOPPED_RECHECK_SECONDS = 900.0     # 15m recheck for STOPPED airborne aircraft
PARKED_CREWED_VERIFY_SECONDS = 1800.0  # 30m verify for parked crewed aircraft (Takeoff Monitor)
PARKED_IDLE_TRICKLE_SECONDS = 21600.0  # 6h optional ultra-low trickle for uncrewed parked tails
DEMAND_CACHE_SECONDS = 6 * 3600.0   # 6h cache for 7-day demand flight counts
VERBOSE_SELECT_LOGS = os.getenv("IF_LIVE_DEBUG_VERBOSE", "0").strip() in ("1", "true", "TRUE", "yes")


def parse_utc(value: Any) -> Optional[datetime]:
    """Parse string, epoch, or datetime into naive UTC datetime."""
    if not value:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.replace(tzinfo=None)
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 100_000_000_000:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)
    try:
        val_str = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(val_str)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except (ValueError, TypeError):
        return None


def utcnow() -> datetime:
    """Current UTC datetime without tzinfo."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso_or_none(dt: Optional[datetime]) -> Optional[str]:
    return dt.replace(tzinfo=timezone.utc).isoformat() if dt else None


def _has_valid_coords(lat: Any, lon: Any) -> bool:
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return False
    return not (abs(lat_f) < 1e-4 and abs(lon_f) < 1e-4)


_CALLSIGN_STRIP_SUFFIXES = {
    "HISTORIC",
    "CARGO",
    "CHARTER",
    "VIP",
    "FERRY",
    "TRAINING",
    "TEST",
    "OPERATED",
    "BY",
}

_AIRLINE_ICAO_IATA = {
    "QR": "QTR",
    "QTR": "QR",
    "BA": "BAW",
    "BAW": "BA",
    "EK": "UAE",
    "UAE": "EK",
    "EY": "ETD",
    "ETD": "EY",
    "WY": "OMA",
    "OMA": "WY",
    "SV": "SVA",
    "SVA": "SV",
    "MS": "MSR",
    "MSR": "MS",
    "RJ": "RJA",
    "RJA": "RJ",
    "LH": "DLH",
    "DLH": "LH",
    "AF": "AFR",
    "AFR": "AF",
    "KL": "KLM",
    "KLM": "KL",
}


def clean_callsign_tokens(raw: str) -> Set[str]:
    """Generate normalized lookup tokens for a callsign or registration."""
    if not raw:
        return set()
    cleaned = str(raw).strip().upper()
    if not cleaned:
        return set()

    tokens: Set[str] = set()
    no_space_hyphen = cleaned.replace(" ", "").replace("-", "")
    if no_space_hyphen:
        tokens.add(no_space_hyphen)

    parts = [p.replace("-", "") for p in cleaned.split() if p.replace("-", "")]
    if parts:
        first = parts[0]
        if first not in _CALLSIGN_STRIP_SUFFIXES:
            tokens.add(first)
        if len(parts) >= 2 and parts[1].isdigit():
            tokens.add(first + parts[1])
        content_parts = [p for p in parts if p not in _CALLSIGN_STRIP_SUFFIXES]
        if content_parts:
            tokens.add("".join(content_parts))

    expanded: Set[str] = set()
    for tok in tokens:
        expanded.add(tok)
        m = re.match(r"^([A-Z]{2,3})(\d+[A-Z]?)$", tok)
        if m:
            airline_code, flt_num = m.groups()
            mapped = _AIRLINE_ICAO_IATA.get(airline_code)
            if mapped:
                expanded.add(f"{mapped}{flt_num}")
    return expanded


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate great circle distance between two points in nautical miles."""
    r = 3440.065
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(max(0.0, min(1.0, a))))


def _bearing_diff(b1: float, b2: float) -> float:
    diff = abs(b1 - b2) % 360.0
    return 360.0 - diff if diff > 180.0 else diff


def _initial_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_lat1, r_lon1, r_lat2, r_lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlon = r_lon2 - r_lon1
    x = math.sin(dlon) * math.cos(r_lat2)
    y = math.cos(r_lat1) * math.sin(r_lat2) - (math.sin(r_lat1) * math.cos(r_lat2) * math.cos(dlon))
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def _route_corridor_score(
    cand_lat: float,
    cand_lon: float,
    origin_icao: str,
    dest_icao: str,
    heading: Optional[float] = None,
    speed: Optional[float] = None,
    alt: Optional[float] = None,
) -> float:
    """Score bonus or penalty based on whether a flight's position aligns with the scheduled route."""
    if not _AIRPORTS_DB or not origin_icao or not dest_icao:
        return 0.0
    orig = _AIRPORTS_DB.get(str(origin_icao).strip().upper())
    dest = _AIRPORTS_DB.get(str(dest_icao).strip().upper())
    if not orig or not dest:
        return 0.0

    try:
        orig_lat, orig_lon = float(orig.get("lat", 0.0)), float(orig.get("lon", 0.0))
        dest_lat, dest_lon = float(dest.get("lat", 0.0)), float(dest.get("lon", 0.0))
    except (TypeError, ValueError):
        return 0.0

    dist_orig = _haversine_nm(cand_lat, cand_lon, orig_lat, orig_lon)
    dist_dest = _haversine_nm(cand_lat, cand_lon, dest_lat, dest_lon)
    route_len = _haversine_nm(orig_lat, orig_lon, dest_lat, dest_lon)

    if route_len <= 10.0:
        return 0.0

    score = 0.0
    bearing_to_dest = _initial_bearing(cand_lat, cand_lon, dest_lat, dest_lon)
    h_diff = _bearing_diff(float(heading), bearing_to_dest) if heading is not None else None

    cur_alt = float(alt or 0.0)
    cur_speed = float(speed or 0.0)
    if dist_orig <= 120.0 and cur_alt <= 20000.0:
        if h_diff is not None and h_diff <= 60.0:
            score += 300.0
        elif h_diff is not None and h_diff >= 120.0:
            score -= 150.0
        else:
            score += 150.0

    if dist_dest <= 120.0 and cur_alt <= 20000.0:
        if h_diff is not None and h_diff <= 60.0:
            score += 250.0

    excess = (dist_orig + dist_dest) - route_len
    if excess <= max(100.0, route_len * 0.08):
        score += 200.0
    elif excess <= max(250.0, route_len * 0.15):
        score += 100.0
    elif excess >= 500.0:
        score -= 250.0

    if cur_speed >= 100.0 and h_diff is not None:
        if h_diff <= 45.0:
            score += 100.0
        elif h_diff >= 120.0:
            score -= 150.0

    return score


def _nearest_airport_from_coords(lat: float, lon: float, extra_db: Optional[Dict[str, Any]] = None) -> Optional[str]:
    if not _has_valid_coords(lat, lon):
        return None
    db = extra_db or _AIRPORTS_DB
    if not db:
        return None
    best_icao = None
    best_dist = float("inf")
    for icao, row in db.items():
        try:
            alat = row.get("lat") if "lat" in row else row.get("latitude_deg")
            alon = row.get("lon") if "lon" in row else row.get("longitude_deg")
            d = _haversine_nm(lat, lon, float(alat), float(alon))
        except (TypeError, ValueError):
            continue
        if d < best_dist:
            best_dist = d
            best_icao = str(icao).strip().upper()
    return best_icao if best_dist <= 25.0 else None


@dataclass
class LiveAircraftState:
    """Consolidated live representation of an organization aircraft."""

    # v3 Fleet metadata
    aircraft_id: str
    content_aircraft_id: str
    registration: str
    organization_id: str
    status: int
    visibility: int = 1
    fleet_rank: int = 0
    is_fleet_active_slot: bool = True

    # Position telemetry (consolidated from v3, v2, or persistent disk/DB baseline)
    is_on_ground: bool = True
    latitude: float = 0.0
    longitude: float = 0.0
    altitude: float = 0.0
    speed: float = 0.0
    heading: float = 0.0
    vertical_speed: float = 0.0
    persistence_state: int = int(AircraftPersistenceState.UNKNOWN)

    # v2 Multiplayer Link
    is_in_multiplayer: bool = False
    v2_flight_id: Optional[str] = None
    multiplayer_session_name: Optional[str] = None
    multiplayer_callsign: Optional[str] = None
    multiplayer_is_connected: Optional[bool] = None

    # Stopped / AP+ / Lifecycle detection
    is_stopped: bool = False
    is_actively_flying: bool = False
    is_parked: bool = False
    stopped_since: Optional[datetime] = None
    stopped_at_tod: bool = False
    last_pilot_id: Optional[str] = None
    last_pilot_username: Optional[str] = None
    v3_updated_at: Optional[datetime] = None

    # Selective-polling & state-machine metadata
    status_category: str = "UNKNOWN"
    airport_icao: Optional[str] = None
    position_stale: bool = False
    took_off_at: Optional[datetime] = None
    parked_since: Optional[datetime] = None
    position_fetched_at: Optional[datetime] = None
    next_position_check_at: Optional[datetime] = None

    # Optional route and schedule data
    route_last_point: Optional[Dict[str, Any]] = None
    schedules: List[Any] = field(default_factory=list)
    active_schedule: Optional[Any] = None
    has_active_routes: bool = False

    @property
    def id(self) -> str:
        """Alias for aircraft_id to support legacy access patterns."""
        return self.aircraft_id

    def __getitem__(self, key: str) -> Any:
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)

    @property
    def is_hangared(self) -> bool:
        return int(self.visibility) == int(PersistentAircraftVisibility.HANGARED)

    @property
    def stopped_duration(self) -> Optional[timedelta]:
        if not self.stopped_since:
            return None
        return utcnow() - self.stopped_since

    @property
    def stopped_duration_seconds(self) -> Optional[float]:
        duration = self.stopped_duration
        return duration.total_seconds() if duration else None

    @property
    def formatted_status(self) -> str:
        if self.is_stopped:
            return "STOPPED (Needs Pilot)"
        if self.is_actively_flying:
            return "IN_FLIGHT (Active Live)"
        if self.is_hangared:
            return "HANGARED"
        if self.is_parked:
            return f"PARKED AT {self.airport_icao}" if self.airport_icao else "ON_GROUND"
        return "UNKNOWN"

    @property
    def stopped_display_time(self) -> str:
        seconds = self.stopped_duration_seconds
        if seconds is None:
            return "N/A"
        minutes = seconds / 60
        if minutes < 120:
            return f"{minutes:.0f}m ago"
        hours = minutes / 60
        if hours < 24:
            return f"{hours:.1f}h ago"
        days = hours / 24
        return f"{days:.1f}d ago"

    def get_coordinates(self) -> Tuple[float, float]:
        return (self.latitude, self.longitude)

    def to_position_dict(self) -> Dict[str, Any]:
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
            "altitude": self.altitude,
            "speed": self.speed,
            "heading": self.heading,
            "verticalSpeed": self.vertical_speed,
            "v2_flight_id": self.v2_flight_id,
            "airport_icao": self.airport_icao,
            "position_stale": self.position_stale,
            "state": (
                int(AircraftPersistenceState.STOPPED)
                if self.is_stopped
                else (
                    int(AircraftPersistenceState.IN_FLIGHT)
                    if self.is_actively_flying
                    else self.persistence_state
                )
            ),
            "is_on_ground": self.is_on_ground,
            "last_pilot_id": self.last_pilot_id,
            "last_pilot_username": self.last_pilot_username,
            "updated_at": (
                self.stopped_since.isoformat()
                if self.stopped_since
                else (self.v3_updated_at.isoformat() if self.v3_updated_at else None)
            ),
        }


@dataclass
class LiveFleetSnapshot:
    """Consolidated snapshot of the entire fleet at a point in time."""

    aircraft_by_id: Dict[str, LiveAircraftState] = field(default_factory=dict)
    aircraft_by_reg: Dict[str, LiveAircraftState] = field(default_factory=dict)
    fleet_list: List[Any] = field(default_factory=list)
    all_schedules: List[Any] = field(default_factory=list)
    schedules_by_aircraft: Dict[str, List[Any]] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=utcnow)
    refetch_count: int = 0
    cache_age_seconds: float = 0.0

    def __len__(self) -> int:
        return len(self.aircraft_by_id)

    def __iter__(self):
        return iter(self.aircraft_by_id.values())

    def get(self, identifier: str) -> Optional[LiveAircraftState]:
        if not identifier:
            return None
        if identifier in self.aircraft_by_id:
            return self.aircraft_by_id[identifier]
        norm = identifier.strip().upper()
        if norm in self.aircraft_by_reg:
            return self.aircraft_by_reg[norm]
        no_hyphen = norm.replace("-", "")
        for reg, state in self.aircraft_by_reg.items():
            if reg.replace("-", "") == no_hyphen:
                return state
        return None

    def get_stopped_aircraft(self) -> List[LiveAircraftState]:
        return [ac for ac in self.aircraft_by_id.values() if ac.is_stopped]

    def get_active_flights(self) -> List[LiveAircraftState]:
        return [ac for ac in self.aircraft_by_id.values() if ac.is_actively_flying and ac.is_in_multiplayer]

    def get_parked_aircraft(self) -> List[LiveAircraftState]:
        return [ac for ac in self.aircraft_by_id.values() if ac.is_parked]

    def to_positions_dict(self) -> Dict[str, Dict[str, Any]]:
        return {
            ac.aircraft_id: ac.to_position_dict()
            for ac in self.aircraft_by_id.values()
        }


@dataclass
class _TailPersistenceMeta:
    """Internal per-tail state persisted across restarts in local JSON."""

    aircraft_id: str
    registration: str = ""
    status_category: str = "UNKNOWN"
    persistence_state: int = int(AircraftPersistenceState.UNKNOWN)
    visibility: int = int(PersistentAircraftVisibility.VISIBLE)
    is_on_ground: bool = True
    latitude: float = 0.0
    longitude: float = 0.0
    altitude: float = 0.0
    speed: float = 0.0
    heading: float = 0.0
    vertical_speed: float = 0.0
    airport_icao: Optional[str] = None
    last_pilot_id: Optional[str] = None
    last_pilot_username: Optional[str] = None
    v3_updated_at_utc: Optional[datetime] = None
    position_fetched_at_utc: Optional[datetime] = None
    next_position_check_at_utc: Optional[datetime] = None
    took_off_at_utc: Optional[datetime] = None
    parked_since_utc: Optional[datetime] = None
    stopped_since_utc: Optional[datetime] = None
    stopped_at_tod: bool = False
    v2_flight_id: Optional[str] = None
    was_in_v2: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "aircraft_id": self.aircraft_id,
            "registration": self.registration,
            "status_category": self.status_category,
            "persistence_state": int(self.persistence_state),
            "visibility": int(self.visibility),
            "is_on_ground": bool(self.is_on_ground),
            "latitude": float(self.latitude),
            "longitude": float(self.longitude),
            "altitude": float(self.altitude),
            "speed": float(self.speed),
            "heading": float(self.heading),
            "vertical_speed": float(self.vertical_speed),
            "airport_icao": self.airport_icao,
            "last_pilot_id": self.last_pilot_id,
            "last_pilot_username": self.last_pilot_username,
            "v3_updated_at_utc": _iso_or_none(self.v3_updated_at_utc),
            "position_fetched_at_utc": _iso_or_none(self.position_fetched_at_utc),
            "next_position_check_at_utc": _iso_or_none(self.next_position_check_at_utc),
            "took_off_at_utc": _iso_or_none(self.took_off_at_utc),
            "parked_since_utc": _iso_or_none(self.parked_since_utc),
            "stopped_since_utc": _iso_or_none(self.stopped_since_utc),
            "stopped_at_tod": bool(self.stopped_at_tod),
            "v2_flight_id": self.v2_flight_id,
            "was_in_v2": bool(self.was_in_v2),
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "_TailPersistenceMeta":
        return cls(
            aircraft_id=str(raw.get("aircraft_id") or ""),
            registration=str(raw.get("registration") or ""),
            status_category=str(raw.get("status_category") or "UNKNOWN"),
            persistence_state=int(raw.get("persistence_state", int(AircraftPersistenceState.UNKNOWN))),
            visibility=int(raw.get("visibility", int(PersistentAircraftVisibility.VISIBLE))),
            is_on_ground=bool(raw.get("is_on_ground", True)),
            latitude=float(raw.get("latitude", 0.0) or 0.0),
            longitude=float(raw.get("longitude", 0.0) or 0.0),
            altitude=float(raw.get("altitude", 0.0) or 0.0),
            speed=float(raw.get("speed", 0.0) or 0.0),
            heading=float(raw.get("heading", 0.0) or 0.0),
            vertical_speed=float(raw.get("vertical_speed", 0.0) or 0.0),
            airport_icao=raw.get("airport_icao"),
            last_pilot_id=raw.get("last_pilot_id"),
            last_pilot_username=raw.get("last_pilot_username"),
            v3_updated_at_utc=parse_utc(raw.get("v3_updated_at_utc")),
            position_fetched_at_utc=parse_utc(raw.get("position_fetched_at_utc")),
            next_position_check_at_utc=parse_utc(raw.get("next_position_check_at_utc")),
            took_off_at_utc=parse_utc(raw.get("took_off_at_utc")),
            parked_since_utc=parse_utc(raw.get("parked_since_utc")),
            stopped_since_utc=parse_utc(raw.get("stopped_since_utc")),
            stopped_at_tod=bool(raw.get("stopped_at_tod", False)),
            v2_flight_id=raw.get("v2_flight_id"),
            was_in_v2=bool(raw.get("was_in_v2", False)),
        )


class LiveFleetService:
    """Unified, disk-backed, rate-safe live fleet state manager & coordinator."""

    def __init__(self, v3_manager, v2_api=None):
        self.v3_manager = v3_manager
        self.v2_api = v2_api

        # Shared RAM caches
        self._fleet_list: Optional[List[IFAircraft]] = None
        self._fleet_list_fetched_at: float = 0.0

        self._v3_positions: Dict[str, IFAircraftPosition] = {}
        self._v3_position_timestamps: Dict[str, float] = {}
        self._v3_positions_fetched_at: float = 0.0

        self._schedules: List[Any] = []
        self._schedules_fetched_at: float = 0.0
        self._prev_schedule_statuses: Dict[str, int] = {}

        self._org_members: Optional[List[Any]] = None
        self._org_members_fetched_at: float = 0.0
        self._members_forbidden_until: float = 0.0

        self._v2_sessions: List[Dict[str, Any]] = []
        self._v2_sessions_fetched_at: float = 0.0

        self._v2_flights: Dict[str, Dict[str, Any]] = {}
        self._v2_flights_fetched_at: float = 0.0

        self._v2_routes: Dict[str, Dict[str, Any]] = {}
        self._v2_routes_fetched_at: Dict[str, float] = {}

        # Per-aircraft selective-polling metadata & caches
        self._tail_meta: Dict[str, _TailPersistenceMeta] = {}
        self._aircraft_flight_ids: Dict[str, str] = {}
        self._v3_flight_lookup_cooldown: Dict[str, float] = {}
        self._demand_cache: Dict[str, Tuple[datetime, int]] = {}

        # Cached consolidated snapshot
        self._cached_snapshot: Optional[LiveFleetSnapshot] = None
        self._snapshot_created_at: float = 0.0

        # Persistence & lifecycle
        self._cache_path: Optional[str] = None
        self._dirty: bool = False
        self._last_disk_save_at: float = 0.0
        self._hydrated: bool = False
        self._hydrate_lock = asyncio.Lock()
        self._lock = asyncio.Lock()
        self._members_lock = asyncio.Lock()

        # Coordinator loop & cog callbacks
        self._consumers: Dict[str, Callable[[LiveFleetSnapshot], Awaitable[None]]] = {}
        self._coordinator_task: Optional[asyncio.Task] = None
        self._coordinator_stop = False

        # Stats & metrics
        self.refetch_count: int = 0
        self.cache_hits: int = 0
        self.last_refetch_time: Optional[datetime] = None
        self.api_call_counts: Dict[str, int] = {
            "v3_aircraft": 0,
            "v3_schedules": 0,
            "v3_positions": 0,
            "v3_members": 0,
            "v2_sessions": 0,
            "v2_flights": 0,
            "v2_routes": 0,
        }
        self.last_select_summary: Dict[str, int] = {}

        if hasattr(self.v3_manager, "register_cooldown_hook"):
            self.v3_manager.register_cooldown_hook(self._on_rate_limit_cooldown)

    def _on_rate_limit_cooldown(self, _cooldown_until_utc: Optional[datetime]) -> None:
        self._dirty = True
        try:
            self._save_disk_snapshot_sync()
        except Exception:
            pass

    def _resolve_cache_path(self) -> str:
        if self._cache_path:
            return self._cache_path
        override = os.getenv("LIVE_FLEET_CACHE_PATH", "").strip()
        candidates = []
        if override:
            candidates.append(override)
        candidates.append(os.path.join(os.getcwd(), "cache", "live_fleet_snapshot.json"))
        candidates.append(os.path.join(tempfile.gettempdir(), "oryxie_live_fleet_snapshot.json"))

        for candidate in candidates:
            parent = os.path.dirname(os.path.abspath(candidate))
            try:
                os.makedirs(parent, exist_ok=True)
                probe = os.path.join(parent, ".oryxie_write_probe.tmp")
                with open(probe, "w", encoding="utf-8") as fh:
                    fh.write("ok")
                os.remove(probe)
                self._cache_path = os.path.abspath(candidate)
                log.info("[LIVE-STATE] Persistent disk snapshot path: %s", self._cache_path)
                return self._cache_path
            except Exception as exc:
                log.warning("[LIVE-STATE] Cache path %s unavailable (%s); trying fallback", candidate, exc)

        self._cache_path = os.path.join(tempfile.gettempdir(), "oryxie_live_fleet_snapshot.json")
        return self._cache_path

    def _serialize_fleet_item(self, ac: IFAircraft) -> Dict[str, Any]:
        return {
            "id": ac.id,
            "aircraft_id": ac.aircraft_id,
            "organization_id": ac.organization_id,
            "registration": ac.registration,
            "status": int(ac.status),
            "visibility": int(ac.visibility),
            "fleet_priority": ac.fleet_priority,
            "fleet_rank": int(getattr(ac, "fleet_rank", 0) or 0),
            "is_fleet_active_slot": bool(getattr(ac, "is_fleet_active_slot", True)),
            "created_at": ac.created_at,
        }

    def _serialize_schedule_item(self, sch: Any) -> Dict[str, Any]:
        if isinstance(sch, dict):
            return dict(sch)
        return {
            "id": sch.id,
            "status": int(sch.status),
            "callsign": sch.callsign,
            "organization_id": sch.organization_id,
            "aircraft_id": sch.aircraft_id,
            "flight_type": int(sch.flight_type),
            "origin_icao": sch.origin_icao,
            "destination_icao": sch.destination_icao,
            "scheduled_departure_utc": sch.scheduled_departure_utc,
            "scheduled_arrival_utc": sch.scheduled_arrival_utc,
            "is_timeless": bool(sch.is_timeless),
            "actual_departure_utc": sch.actual_departure_utc,
            "actual_arrival_utc": sch.actual_arrival_utc,
            "briefing": sch.briefing,
            "debriefing": sch.debriefing,
            "flight_plan": sch.flight_plan,
            "crew": list(sch.crew or []),
            "sequence": int(sch.sequence or 0),
            "created_at": sch.created_at,
            "updated_at": sch.updated_at,
        }

    def _deserialize_schedule_item(self, raw: Dict[str, Any]) -> IFSchedule:
        return IFSchedule(
            id=str(raw.get("id") or ""),
            status=int(raw.get("status", 0) or 0),
            callsign=str(raw.get("callsign") or ""),
            organization_id=str(raw.get("organization_id") or ""),
            aircraft_id=str(raw.get("aircraft_id") or ""),
            flight_type=int(raw.get("flight_type", 0) or 0),
            origin_icao=str(raw.get("origin_icao") or ""),
            destination_icao=str(raw.get("destination_icao") or ""),
            scheduled_departure_utc=str(raw.get("scheduled_departure_utc") or ""),
            scheduled_arrival_utc=str(raw.get("scheduled_arrival_utc") or ""),
            is_timeless=bool(raw.get("is_timeless", False)),
            actual_departure_utc=raw.get("actual_departure_utc"),
            actual_arrival_utc=raw.get("actual_arrival_utc"),
            briefing=raw.get("briefing"),
            debriefing=raw.get("debriefing"),
            flight_plan=raw.get("flight_plan"),
            crew=list(raw.get("crew") or []),
            sequence=int(raw.get("sequence", 0) or 0),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
        )

    def _save_disk_snapshot_sync(self) -> None:
        path = self._resolve_cache_path()
        rl_state = self.v3_manager.get_rate_limit_state() if hasattr(self.v3_manager, "get_rate_limit_state") else {}
        payload = {
            "version": 1,
            "saved_at_utc": _iso_or_none(utcnow()),
            "org_id": os.getenv("IF_ORGANIZATION_ID", "").strip(),
            "rate_limited_until_utc": rl_state.get("cooldown_until_utc"),
            "fleet": [self._serialize_fleet_item(ac) for ac in (self._fleet_list or [])],
            "schedules": [self._serialize_schedule_item(s) for s in (self._schedules or [])],
            "aircraft_states": {
                aid: meta.to_dict()
                for aid, meta in self._tail_meta.items()
                if aid
            },
            "aircraft_flight_ids": dict(self._aircraft_flight_ids),
            "demand_cache": {
                aid: {"fetched_at_utc": _iso_or_none(dt), "count": int(cnt)}
                for aid, (dt, cnt) in self._demand_cache.items()
            },
        }
        tmp_path = f"{path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        self._dirty = False
        self._last_disk_save_at = time.monotonic()

    async def save_disk_snapshot(self, force: bool = False) -> None:
        if not force and not self._dirty:
            return
        if not force and (time.monotonic() - self._last_disk_save_at < 5.0):
            return
        try:
            await asyncio.to_thread(self._save_disk_snapshot_sync)
        except Exception as exc:
            log.warning("[LIVE-STATE] Could not persist disk snapshot: %s", exc)

    def _load_disk_snapshot_sync(self) -> Optional[Dict[str, Any]]:
        path = self._resolve_cache_path()
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception as exc:
            log.warning("[LIVE-STATE] Failed reading disk snapshot %s (%s); falling back to MySQL seed", path, exc)
            return None

    async def hydrate_on_startup(self) -> None:
        """Load local JSON snapshot + existing MySQL rows on cold/crash boot using 0 v3 API calls."""
        if self._hydrated:
            return
        async with self._hydrate_lock:
            if self._hydrated:
                return
            now_mono = time.monotonic()
            now_utc = utcnow()
            loaded_tails = 0
            seeded_from_db = 0

            disk_data = await asyncio.to_thread(self._load_disk_snapshot_sync)
            if isinstance(disk_data, dict):
                saved_at = parse_utc(disk_data.get("saved_at_utc"))
                age_s = (now_utc - saved_at).total_seconds() if saved_at else None

                cooldown_dt = parse_utc(disk_data.get("rate_limited_until_utc"))
                if cooldown_dt and hasattr(self.v3_manager, "restore_persisted_cooldown"):
                    rem = self.v3_manager.restore_persisted_cooldown(cooldown_dt)
                    if rem > 0:
                        log.warning("[LIVE-STATE] Boot preserved active 429 cooldown: %.1fs remaining", rem)

                raw_fleet = disk_data.get("fleet") or []
                if raw_fleet:
                    self._fleet_list = [
                        IFAircraft(
                            id=str(item["id"]),
                            aircraft_id=str(item["aircraft_id"]),
                            organization_id=str(item.get("organization_id") or ""),
                            registration=str(item.get("registration") or ""),
                            status=int(item.get("status", 0)),
                            visibility=int(item.get("visibility", 1)),
                            fleet_priority=item.get("fleet_priority"),
                            fleet_rank=int(item.get("fleet_rank", 0) or 0),
                            is_fleet_active_slot=bool(item.get("is_fleet_active_slot", True)),
                            created_at=str(item.get("created_at") or ""),
                        )
                        for item in raw_fleet
                        if item.get("id")
                    ]
                    if age_s is not None and age_s < TTL_ORGANIZATION_AIRCRAFT:
                        self._fleet_list_fetched_at = now_mono - max(0.0, age_s)

                raw_schedules = disk_data.get("schedules") or []
                if raw_schedules:
                    self._schedules = [self._deserialize_schedule_item(s) for s in raw_schedules if s.get("id")]
                    if age_s is not None and age_s < TTL_ORGANIZATION_SCHEDULES:
                        self._schedules_fetched_at = now_mono - max(0.0, age_s)

                for aid, raw_meta in (disk_data.get("aircraft_states") or {}).items():
                    meta = _TailPersistenceMeta.from_dict(raw_meta)
                    if not meta.aircraft_id:
                        meta.aircraft_id = str(aid)
                    self._tail_meta[str(aid)] = meta
                    if _has_valid_coords(meta.latitude, meta.longitude):
                        self._v3_positions[str(aid)] = IFAircraftPosition(
                            id=str(aid),
                            state=int(meta.persistence_state),
                            is_on_ground=bool(meta.is_on_ground),
                            latitude=float(meta.latitude),
                            longitude=float(meta.longitude),
                            altitude=float(meta.altitude),
                            heading=float(meta.heading),
                            speed=float(meta.speed),
                            vertical_speed=float(meta.vertical_speed),
                            last_pilot_id=meta.last_pilot_id,
                            last_pilot_username=meta.last_pilot_username,
                            updated_at=_iso_or_none(meta.v3_updated_at_utc) or "",
                        )
                        if meta.position_fetched_at_utc:
                            p_age = max(0.0, (now_utc - meta.position_fetched_at_utc).total_seconds())
                            if p_age < MAX_CACHE_EXPIRY_SECONDS:
                                self._v3_position_timestamps[str(aid)] = max(0.0, now_mono - p_age)
                    loaded_tails += 1

                for aid, fid in (disk_data.get("aircraft_flight_ids") or {}).items():
                    if aid and fid:
                        self._aircraft_flight_ids[str(aid)] = str(fid)

                for aid, d_entry in (disk_data.get("demand_cache") or {}).items():
                    dt = parse_utc(d_entry.get("fetched_at_utc"))
                    if dt and (now_utc - dt).total_seconds() < DEMAND_CACHE_SECONDS:
                        self._demand_cache[str(aid)] = (dt, int(d_entry.get("count", 0)))

            # Read-only MySQL baseline recovery (fills gaps without modifying DB schema)
            bot = getattr(self.v3_manager, "bot", None)
            sf_model = getattr(bot, "stopped_flight_model", None) if bot else None
            db_mgr = getattr(bot, "db_manager", None) if bot else None
            airports_db = getattr(getattr(bot, "flightdata", None), "airports_db", None) if bot else None

            if sf_model and getattr(db_mgr, "_pool", None) is not None:
                try:
                    statuses = await sf_model.get_aircraft_statuses()
                    for aid, status_text in (statuses or {}).items():
                        aid_s = str(aid)
                        meta = self._tail_meta.get(aid_s) or _TailPersistenceMeta(aircraft_id=aid_s)
                        if not _has_valid_coords(meta.latitude, meta.longitude):
                            up = str(status_text or "").upper()
                            if up.startswith(("PARKED AT ", "LANDED AT ")):
                                icao = up.split(" AT ", 1)[1].split(" ", 1)[0].strip()
                                ap_row = (airports_db or {}).get(icao) or (_AIRPORTS_DB or {}).get(icao)
                                if ap_row:
                                    lat = ap_row.get("latitude_deg") if "latitude_deg" in ap_row else ap_row.get("lat")
                                    lon = ap_row.get("longitude_deg") if "longitude_deg" in ap_row else ap_row.get("lon")
                                    if lat is not None and lon is not None:
                                        meta.latitude = float(lat)
                                        meta.longitude = float(lon)
                                        meta.airport_icao = icao
                                        meta.is_on_ground = True
                                        meta.persistence_state = int(AircraftPersistenceState.ON_GROUND)
                                        meta.status_category = "PARKED"
                                        seeded_from_db += 1
                            elif up.startswith("MAINTENANCE"):
                                meta.status_category = "MAINTENANCE"
                                meta.persistence_state = int(AircraftPersistenceState.MAINTENANCE)
                                seeded_from_db += 1
                            elif up.startswith("STOPPED IN AIR"):
                                meta.status_category = "STOPPED_AIR"
                                meta.is_on_ground = False
                                meta.persistence_state = int(AircraftPersistenceState.STOPPED)
                                seeded_from_db += 1
                        self._tail_meta[aid_s] = meta

                    active_incidents = await sf_model.list_incidents(("monitoring", "available", "claiming"))
                    for inc in active_incidents or []:
                        aid_s = str(inc.get("aircraft_id") or "")
                        if aid_s:
                            meta = self._tail_meta.setdefault(aid_s, _TailPersistenceMeta(aircraft_id=aid_s))
                            meta.status_category = "STOPPED_AIR"
                            meta.is_on_ground = False
                            meta.persistence_state = int(AircraftPersistenceState.STOPPED)
                            seeded_from_db += 1
                except Exception as exc:
                    log.debug("[LIVE-STATE] Non-fatal MySQL status seed skipped: %s", exc)

                try:
                    rows = await db_mgr.fetch_all(
                        "SELECT aircraft_id, parked_icao, assigned_since FROM if_ground_takeoff_monitor_state"
                    )
                    for row in rows or []:
                        aid_s = str(row.get("aircraft_id") or "")
                        if not aid_s:
                            continue
                        meta = self._tail_meta.setdefault(aid_s, _TailPersistenceMeta(aircraft_id=aid_s))
                        if not meta.airport_icao and row.get("parked_icao"):
                            icao = str(row["parked_icao"]).strip().upper()
                            meta.airport_icao = icao
                            if not _has_valid_coords(meta.latitude, meta.longitude):
                                ap_row = (airports_db or {}).get(icao) or (_AIRPORTS_DB or {}).get(icao)
                                if ap_row:
                                    lat = ap_row.get("latitude_deg") if "latitude_deg" in ap_row else ap_row.get("lat")
                                    lon = ap_row.get("longitude_deg") if "longitude_deg" in ap_row else ap_row.get("lon")
                                    if lat is not None and lon is not None:
                                        meta.latitude = float(lat)
                                        meta.longitude = float(lon)
                                        seeded_from_db += 1
                        if meta.parked_since_utc is None and row.get("assigned_since"):
                            meta.parked_since_utc = parse_utc(row["assigned_since"])
                except Exception:
                    pass

            if self._fleet_list and self._tail_meta and self._cached_snapshot is None:
                self._cached_snapshot = self._assemble_snapshot(
                    fleet=self._fleet_list,
                    schedules_list=self._schedules,
                    v2_flights=self._v2_flights,
                    matched_v2_by_aircraft={},
                    route_last_points={},
                    snapshot_time=now_utc,
                )
                self._snapshot_created_at = max(0.0, now_mono - 30.0)

            self._hydrated = True
            log.info(
                "[LIVE-STATE] Startup hydration complete (0 v3 calls): disk_tails=%d db_seeded=%d cached_fleet=%d",
                loaded_tails,
                seeded_from_db,
                len(self._fleet_list or []),
            )

    def get_cache_stats(self) -> Dict[str, Any]:
        return {
            "refetch_count": self.refetch_count,
            "cache_hits": self.cache_hits,
            "last_refetch_time": self.last_refetch_time.isoformat() if self.last_refetch_time else None,
            "api_call_counts": self.api_call_counts.copy(),
            "cached_aircraft_count": len(self._fleet_list) if self._fleet_list else 0,
            "cached_active_flights_count": len(self._v2_flights),
            "last_select_summary": dict(self.last_select_summary),
            "rate_limit": self.v3_manager.get_rate_limit_state() if hasattr(self.v3_manager, "get_rate_limit_state") else {},
        }

    def invalidate_cache(self) -> None:
        self._fleet_list_fetched_at = 0.0
        self._v3_positions.clear()
        self._v3_position_timestamps.clear()
        self._v3_positions_fetched_at = 0.0
        self._schedules_fetched_at = 0.0
        self._org_members = None
        self._org_members_fetched_at = 0.0
        self._members_forbidden_until = 0.0
        self._v2_sessions_fetched_at = 0.0
        self._v2_flights_fetched_at = 0.0
        self._v2_routes_fetched_at.clear()
        self._cached_snapshot = None
        self._snapshot_created_at = 0.0

    # --- Demand History Cache (Shared by StoppedFlightMonitor to prevent 5-page storms) ---

    def get_cached_demand_count(self, aircraft_id: str) -> Optional[int]:
        entry = self._demand_cache.get(str(aircraft_id))
        if not entry:
            return None
        fetched_at, count = entry
        if (utcnow() - fetched_at).total_seconds() < DEMAND_CACHE_SECONDS:
            return count
        return None

    def set_cached_demand_count(self, aircraft_id: str, count: int) -> None:
        self._demand_cache[str(aircraft_id)] = (utcnow(), int(count))
        self._dirty = True

    # --- Optimistic Cache Patching on Writes ---

    def apply_schedule_mutation(self, action: str, **payload: Any) -> None:
        """Immediately patch in-memory & disk schedule cache after a successful API mutation."""
        schedule = payload.get("schedule")
        schedule_id = str(payload.get("schedule_id") or getattr(schedule, "id", "") or "")
        aircraft_id = str(payload.get("aircraft_id") or getattr(schedule, "aircraft_id", "") or "")

        changed = False
        if action in ("create_schedule", "update_schedule", "update_flightplan", "assign_crew", "remove_crew") and schedule is not None:
            sid = str(getattr(schedule, "id", "") or schedule_id)
            replaced = False
            for idx, existing in enumerate(self._schedules):
                eid = str(existing.get("id") if isinstance(existing, dict) else getattr(existing, "id", ""))
                if eid == sid:
                    self._schedules[idx] = schedule
                    replaced = True
                    changed = True
                    break
            if not replaced and action == "create_schedule":
                self._schedules.append(schedule)
                changed = True
        elif action == "delete_schedule" and schedule_id:
            before = len(self._schedules)
            self._schedules = [
                s for s in self._schedules
                if str(s.get("id") if isinstance(s, dict) else getattr(s, "id", "")) != schedule_id
            ]
            changed = len(self._schedules) != before
        elif action == "reorder_schedules" and aircraft_id and schedule_id:
            after_id = payload.get("after_id")
            ac_list = [
                s for s in self._schedules
                if str(s.get("aircraft_id") if isinstance(s, dict) else getattr(s, "aircraft_id", "")) == aircraft_id
            ]
            others = [s for s in self._schedules if s not in ac_list]
            moving = next((s for s in ac_list if str(getattr(s, "id", "")) == schedule_id), None)
            if moving is not None:
                rem = [s for s in ac_list if s is not moving]
                if after_id is None:
                    ordered = [moving] + rem
                else:
                    ordered = []
                    inserted = False
                    for item in rem:
                        ordered.append(item)
                        if str(getattr(item, "id", "")) == str(after_id):
                            ordered.append(moving)
                            inserted = True
                    if not inserted:
                        ordered.append(moving)
                for idx, item in enumerate(ordered):
                    if isinstance(item, dict):
                        item["sequence"] = idx
                    else:
                        item.sequence = idx
                self._schedules = others + ordered
                changed = True

        if changed:
            self._dirty = True
            if self._cached_snapshot is not None and self._fleet_list is not None:
                self._cached_snapshot.all_schedules = list(self._schedules)
                by_ac: Dict[str, List[Any]] = {}
                for sch in self._schedules:
                    aid = str(sch.get("aircraft_id") if isinstance(sch, dict) else getattr(sch, "aircraft_id", ""))
                    if aid:
                        by_ac.setdefault(aid, []).append(sch)
                for aid, lst in by_ac.items():
                    lst.sort(key=lambda s: int(s.get("sequence", 0) if isinstance(s, dict) else getattr(s, "sequence", 0)))
                self._cached_snapshot.schedules_by_aircraft = by_ac
                for aid, ac_state in self._cached_snapshot.aircraft_by_id.items():
                    ac_state.schedules = by_ac.get(aid, [])
            log.info("[LIVE-STATE] Optimistic schedule cache patched (%s ac=%s sch=%s)", action, aircraft_id or "-", schedule_id or "-")

    # --- Shared Fleet & Schedules Fetchers ---

    async def _get_fleet_list(self, client, org_id: str, force: bool = False) -> List[IFAircraft]:
        now = time.monotonic()
        if not force and self._fleet_list is not None and (now - self._fleet_list_fetched_at < TTL_ORGANIZATION_AIRCRAFT):
            return self._fleet_list

        try:
            self.api_call_counts["v3_aircraft"] += 1
            client_caller = getattr(client, "_default_caller", None)
            ctx_caller = "LiveFleet.org_aircraft" if not client_caller or client_caller == "unknown" else None
            with if_live_context(ctx_caller, None):
                fleet = await client.list_organization_aircraft(org_id)
            if fleet:
                self._fleet_list = fleet
                self._fleet_list_fetched_at = now
                self._dirty = True
                for ac in fleet:
                    meta = self._tail_meta.setdefault(str(ac.id), _TailPersistenceMeta(aircraft_id=str(ac.id)))
                    meta.registration = str(ac.registration or meta.registration)
                    meta.visibility = int(ac.visibility)
        except IFLiveRateLimitError:
            if self._fleet_list is not None:
                log.warning("[LIVE-STATE] Rate limited on org_aircraft; using cached %d frames", len(self._fleet_list))
                return self._fleet_list
            raise
        return self._fleet_list or []

    async def _get_organization_schedules(self, client, org_id: str, force: bool = False) -> List[Any]:
        now = time.monotonic()
        if not force and self._schedules and (now - self._schedules_fetched_at < TTL_ORGANIZATION_SCHEDULES):
            return self._schedules

        try:
            schedules = []
            page_number = 1
            total_pages = 1
            while page_number <= total_pages:
                self.api_call_counts["v3_schedules"] += 1
                client_caller = getattr(client, "_default_caller", None)
                ctx_caller = "LiveFleet.org_schedules" if not client_caller or client_caller == "unknown" else None
                with if_live_context(ctx_caller, None):
                    page = await client.list_organization_schedules(org_id, page=page_number, page_size=100)
                if page is None or not hasattr(page, "items"):
                    raise RuntimeError("Infinite Flight returned an invalid schedule page")
                schedules.extend(page.items or [])
                total_pages = max(1, int(page.total_pages or 1))
                page_number += 1

            self._schedules = schedules
            self._schedules_fetched_at = now
            self._dirty = True
        except IFLiveRateLimitError:
            if self._schedules is not None:
                log.warning("[LIVE-STATE] Rate limited on org_schedules; serving %d cached schedules", len(self._schedules))
                return self._schedules
            raise
        return self._schedules

    # --- Selective Position Decision Engine ---

    def _estimate_eta_minutes(
        self,
        lat: float,
        lon: float,
        speed: float,
        ac_schedules: List[Any],
    ) -> Optional[float]:
        if speed < 50.0 or not _has_valid_coords(lat, lon) or not _AIRPORTS_DB:
            return None
        dest_icao = None
        for sch in ac_schedules:
            st = int(sch.get("status", 0) if isinstance(sch, dict) else getattr(sch, "status", 0) or 0)
            if st in (int(ScheduledFlightStatus.IN_FLIGHT), int(ScheduledFlightStatus.DIVERTED)):
                dest_icao = str(sch.get("destination_icao") if isinstance(sch, dict) else getattr(sch, "destination_icao", "") or "").strip().upper()
                break
        if not dest_icao and ac_schedules:
            for sch in ac_schedules:
                st = int(sch.get("status", 0) if isinstance(sch, dict) else getattr(sch, "status", 0) or 0)
                if st not in (int(ScheduledFlightStatus.CANCELLED), int(ScheduledFlightStatus.ARRIVED)):
                    dest_icao = str(sch.get("destination_icao") if isinstance(sch, dict) else getattr(sch, "destination_icao", "") or "").strip().upper()
                    break
        if not dest_icao or dest_icao not in _AIRPORTS_DB:
            return None
        ap = _AIRPORTS_DB[dest_icao]
        try:
            d_nm = _haversine_nm(lat, lon, float(ap["lat"]), float(ap["lon"]))
        except (TypeError, ValueError, KeyError):
            return None
        return (d_nm * 60.0) / max(100.0, speed)

    def _plan_selective_position_fetch(
        self,
        ac: IFAircraft,
        ac_schedules: List[Any],
        v2_flight: Optional[Dict[str, Any]],
        meta: _TailPersistenceMeta,
        newly_arrived_ids: Set[str],
        now_utc: datetime,
    ) -> Tuple[bool, int, str]:
        """Return (due_now, priority_score, reason) for polling `get_aircraft_position`."""
        terminal = {int(ScheduledFlightStatus.CANCELLED), int(ScheduledFlightStatus.ARRIVED)}
        has_crewed_active = any(
            int(s.get("status") if isinstance(s, dict) else getattr(s, "status")) not in terminal
            and bool(s.get("crew") if isinstance(s, dict) else getattr(s, "crew", None))
            for s in ac_schedules
        )
        has_in_flight_sch = any(
            int(s.get("status") if isinstance(s, dict) else getattr(s, "status"))
            in (int(ScheduledFlightStatus.IN_FLIGHT), int(ScheduledFlightStatus.DIVERTED))
            for s in ac_schedules
        )

        is_hangared = int(ac.visibility) == int(PersistentAircraftVisibility.HANGARED)
        is_maint = int(meta.persistence_state) == int(AircraftPersistenceState.MAINTENANCE)
        last_fetch = meta.position_fetched_at_utc
        pos_age = (now_utc - last_fetch).total_seconds() if last_fetch else None
        has_coords = _has_valid_coords(meta.latitude, meta.longitude)

        # 1. Dropped off v2 multiplayer since previous tick -> check immediately (landed vs stopped/crashed)
        if meta.was_in_v2 and v2_flight is None:
            if pos_age is None or pos_age >= TTL_AIRCRAFT_POSITIONS:
                return True, 100, "V2_DROPPED"

        # 2. Schedule newly transitioned to ARRIVED -> verify landing coordinates once -> PARKED
        if str(ac.id) in newly_arrived_ids and (pos_age is None or pos_age >= TTL_AIRCRAFT_POSITIONS):
            return True, 92, "SCHEDULE_ARRIVED"

        # 3. STOPPED in air: Takeoff Monitor skips; Stopped Monitor checks every 15m or on v2 recovery spawn
        if meta.status_category == "STOPPED_AIR" or int(meta.persistence_state) == int(AircraftPersistenceState.STOPPED):
            if v2_flight is not None:
                return True, 96, "STOPPED_RECOVERED_V2"
            if pos_age is None or pos_age >= STOPPED_RECHECK_SECONDS:
                return True, 75, "STOPPED_RECHECK_15M"
            return False, 0, "SKIP_STOPPED_COOLDOWN"

        # 4. HANGARED / MAINTENANCE without flight activity -> 0 calls
        if (is_hangared or is_maint) and v2_flight is None and not has_in_flight_sch and not has_crewed_active:
            return False, 0, "SKIP_HANGAR_OR_MAINT"

        # 5. Live on v2 multiplayer (0-quota continuous telemetry!)
        if v2_flight is not None:
            v2_spd = float(v2_flight.get("speed", 0.0) or 0.0)
            v2_alt = float(v2_flight.get("altitude", 0.0) or 0.0)
            v2_lat = float(v2_flight.get("latitude", 0.0) or 0.0)
            v2_lon = float(v2_flight.get("longitude", 0.0) or 0.0)
            airborne = v2_spd >= 50.0 or v2_alt >= 1000.0
            if airborne:
                if meta.took_off_at_utc is None:
                    meta.took_off_at_utc = now_utc
                    meta.parked_since_utc = None
                eta_min = self._estimate_eta_minutes(v2_lat, v2_lon, v2_spd, ac_schedules)
                since_takeoff = (now_utc - meta.took_off_at_utc).total_seconds()

                # Near final approach / TOD
                if eta_min is not None and eta_min <= 45.0:
                    if pos_age is None or pos_age >= ENROUTE_FINAL_SECONDS:
                        return True, 72, "ENROUTE_FINAL_ETA"
                    return False, 0, "SKIP_ENROUTE_FINAL_COOL"
                if eta_min is not None and eta_min <= 90.0:
                    if pos_age is None or pos_age >= ENROUTE_NEAR_TOD_SECONDS:
                        return True, 65, "ENROUTE_NEAR_TOD"
                    return False, 0, "SKIP_ENROUTE_TOD_COOL"

                # +1h wait after takeoff & 1h long-haul safety check (e.g. B77L -> NZAA 15h)
                if since_takeoff < ENROUTE_V2_SAFETY_SECONDS and pos_age is not None:
                    return False, 0, "SKIP_ENROUTE_1H_HOLD"
                if pos_age is None or pos_age >= ENROUTE_V2_SAFETY_SECONDS:
                    return True, 55, "ENROUTE_1H_SAFETY"
                return False, 0, "SKIP_ENROUTE_1H_OK"
            else:
                # On ground in v2: only verify transition if previously airborne
                if meta.status_category in ("ENROUTE_V2", "ENROUTE_SOLO", "STOPPED_AIR"):
                    return True, 88, "V2_LANDED_TRANSITION"
                return False, 0, "SKIP_V2_ON_GROUND"

        # 6. Schedule says IN_FLIGHT / DIVERTED without v2 match (e.g. Solo flight)
        if has_in_flight_sch or meta.status_category == "ENROUTE_SOLO":
            if pos_age is None or pos_age >= ENROUTE_SOLO_CHECK_SECONDS:
                return True, 70, "ENROUTE_SOLO_15M"
            return False, 0, "SKIP_SOLO_COOLDOWN"

        # 7. Truly cold tail (no coordinates from disk or MySQL yet) -> budget-paced hydration
        if not has_coords:
            return True, (62 if has_crewed_active else 42), "COLD_BOOT_NO_COORDS"
        if pos_age is None:
            return True, (30 if has_crewed_active else 15), "COLD_BOOT_VERIFY_DB_SEED"

        # 8. Crewed PARKED leg waiting for takeoff -> check conservatively (v2 + schedules watch departures free)
        if has_crewed_active:
            if pos_age >= PARKED_CREWED_VERIFY_SECONDS:
                return True, 25, "PARKED_CREWED_30M"
            return False, 0, "SKIP_PARKED_CREWED"

        # 9. Uncrewed PARKED aircraft -> Stopped Monitor NEVER polls; optional 6h ultra-low idle trickle
        if pos_age >= PARKED_IDLE_TRICKLE_SECONDS:
            return True, 10, "PARKED_IDLE_6H_TRICKLE"
        return False, 0, "SKIP_PARKED"

    async def _run_selective_positions(
        self,
        client,
        fleet: List[IFAircraft],
        schedules_by_aircraft: Dict[str, List[Any]],
        v2_by_aircraft: Dict[str, Dict[str, Any]],
        newly_arrived_ids: Set[str],
        *,
        allow_network: bool = True,
    ) -> Dict[str, IFAircraftPosition]:
        now_utc = utcnow()
        now_mono = time.monotonic()

        skip_counts: Dict[str, int] = {}
        due_candidates: List[Tuple[int, str, str, IFAircraft]] = []

        for ac in fleet:
            aid = str(ac.id)
            meta = self._tail_meta.setdefault(
                aid,
                _TailPersistenceMeta(aircraft_id=aid, registration=str(ac.registration or "")),
            )
            meta.registration = str(ac.registration or meta.registration)
            meta.visibility = int(ac.visibility)

            due, score, reason = self._plan_selective_position_fetch(
                ac=ac,
                ac_schedules=schedules_by_aircraft.get(aid, []),
                v2_flight=v2_by_aircraft.get(aid),
                meta=meta,
                newly_arrived_ids=newly_arrived_ids,
                now_utc=now_utc,
            )
            if due:
                due_candidates.append((score, aid, reason, ac))
            else:
                skip_counts[reason] = skip_counts.get(reason, 0) + 1

        due_candidates.sort(key=lambda item: (-item[0], item[1]))
        fetched = 0
        budget = self.v3_manager.available_low_budget() if allow_network else 0
        max_to_run = min(len(due_candidates), budget, MAX_POSITIONS_PER_TICK) if allow_network else 0

        if VERBOSE_SELECT_LOGS:
            log.info(
                "[LIVE-STATE-SELECT] due=%d budget=%d running=%d skips=%s targets=%s",
                len(due_candidates),
                budget,
                max_to_run,
                skip_counts,
                [(ac.registration, rsn, sc) for sc, _, rsn, ac in due_candidates[:max_to_run]],
            )

        for score, aid, reason, ac in due_candidates[:max_to_run]:
            try:
                self.api_call_counts["v3_positions"] += 1
                with if_live_context(f"LiveFleet.pos:{reason}", RequestPriority.LOW):
                    pos = await client.get_aircraft_position(aid)
                fetch_mono = time.monotonic()
                fetch_utc = utcnow()
                meta = self._tail_meta[aid]

                # Never overwrite valid coords with (0.0, 0.0) if upstream returns an uninitialized point
                if _has_valid_coords(pos.latitude, pos.longitude):
                    meta.latitude = float(pos.latitude)
                    meta.longitude = float(pos.longitude)
                    meta.airport_icao = _nearest_airport_from_coords(meta.latitude, meta.longitude) if pos.is_on_ground else None
                meta.altitude = float(pos.altitude)
                meta.speed = float(pos.speed)
                meta.heading = float(pos.heading)
                meta.vertical_speed = float(pos.vertical_speed)
                meta.is_on_ground = bool(pos.is_on_ground)
                meta.persistence_state = int(pos.state)
                meta.last_pilot_id = pos.last_pilot_id
                meta.last_pilot_username = pos.last_pilot_username
                meta.v3_updated_at_utc = parse_utc(pos.updated_at) or fetch_utc
                meta.position_fetched_at_utc = fetch_utc

                if pos.is_on_ground and int(pos.state) != int(AircraftPersistenceState.STOPPED):
                    if meta.status_category in ("ENROUTE_V2", "ENROUTE_SOLO", "STOPPED_AIR", "UNKNOWN"):
                        meta.parked_since_utc = fetch_utc
                    meta.took_off_at_utc = None
                    meta.stopped_since_utc = None
                    meta.status_category = "MAINTENANCE" if int(pos.state) == int(AircraftPersistenceState.MAINTENANCE) else "PARKED"
                elif int(pos.state) == int(AircraftPersistenceState.STOPPED):
                    meta.status_category = "STOPPED_AIR"
                    if meta.stopped_since_utc is None:
                        meta.stopped_since_utc = meta.v3_updated_at_utc or fetch_utc
                else:
                    if meta.took_off_at_utc is None:
                        meta.took_off_at_utc = fetch_utc
                    meta.status_category = "ENROUTE_V2" if v2_by_aircraft.get(aid) else "ENROUTE_SOLO"

                self._v3_positions[aid] = IFAircraftPosition(
                    id=aid,
                    state=int(pos.state),
                    is_on_ground=bool(pos.is_on_ground),
                    latitude=meta.latitude,
                    longitude=meta.longitude,
                    altitude=meta.altitude,
                    heading=meta.heading,
                    speed=meta.speed,
                    vertical_speed=meta.vertical_speed,
                    last_pilot_id=meta.last_pilot_id,
                    last_pilot_username=meta.last_pilot_username,
                    updated_at=pos.updated_at,
                )
                self._v3_position_timestamps[aid] = fetch_mono
                self._dirty = True
                fetched += 1
            except IFLiveRateLimitError as exc:
                log.warning("[LIVE-STATE] Paused selective position batch after %d/%d (%s)", fetched, max_to_run, exc)
                break
            except Exception as exc:
                log.debug("[LIVE-STATE] Selective position check failed for %s (%s): %s", ac.registration, aid, exc)

        self._v3_positions_fetched_at = now_mono
        self.last_select_summary = {
            "due": len(due_candidates),
            "fetched": fetched,
            "deferred": max(0, len(due_candidates) - fetched),
            **skip_counts,
        }
        return self._v3_positions

    async def _get_v3_positions(self, client, fleet: List[IFAircraft], force: bool = False) -> Dict[str, IFAircraftPosition]:
        """Backward-compatible wrapper delegating to selective position polling."""
        return await self._run_selective_positions(
            client=client,
            fleet=fleet,
            schedules_by_aircraft={},
            v2_by_aircraft={},
            newly_arrived_ids=set(),
            allow_network=True,
        )

    # --- Existing / Kept Org Member & v2 Helpers ---

    @staticmethod
    def _normalize_org_member(member: Any) -> Optional[Dict[str, Any]]:
        if isinstance(member, dict):
            user_id = member.get("userId") or member.get("user_id")
            username = member.get("username")
            role = member.get("role", 0)
            raw_lifts = member.get("activeLifts")
            if raw_lifts is None:
                raw_lifts = member.get("active_lifts", 0)
        else:
            user_id = getattr(member, "user_id", None) or getattr(member, "userId", None)
            username = getattr(member, "username", None)
            role = getattr(member, "role", 0)
            raw_lifts = getattr(member, "active_lifts", None)
            if raw_lifts is None:
                raw_lifts = getattr(member, "activeLifts", 0)

        uid = str(user_id or "").strip()
        if not uid:
            return None
        try:
            active_lifts = int(raw_lifts or 0)
        except (TypeError, ValueError):
            active_lifts = 0
        try:
            role_int = int(role if role is not None else 0)
        except (TypeError, ValueError):
            role_int = 0
        return {
            "user_id": uid,
            "username": str(username).strip() if username else None,
            "role": role_int,
            "active_lifts": max(0, active_lifts),
        }

    @classmethod
    def _index_org_members(cls, members: List[Any]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], int]:
        by_user_id: Dict[str, Dict[str, Any]] = {}
        by_username: Dict[str, Dict[str, Any]] = {}
        members_with_lifts = 0
        for member in members or []:
            info = cls._normalize_org_member(member)
            if not info:
                continue
            by_user_id[info["user_id"].lower()] = info
            if info["username"]:
                by_username[info["username"].lower()] = info
            if info["active_lifts"] > 0:
                members_with_lifts += 1
        return by_user_id, by_username, members_with_lifts

    def _get_cached_org_members_locked(self, now: float, force: bool = False) -> Tuple[Optional[List[Any]], Optional[float]]:
        age = (now - self._org_members_fetched_at) if self._org_members_fetched_at > 0 else None
        if self._org_members is not None and age is not None and age >= MAX_CACHE_EXPIRY_SECONDS:
            self._org_members = None
            self._org_members_fetched_at = 0.0
            return None, None
        if not force and self._org_members is not None and age is not None and age < TTL_ORGANIZATION_MEMBERS:
            return self._org_members, age
        return None, age

    def _record_org_members_locked(self, members: Any, source: str, org_id: str) -> List[Any]:
        self._org_members = members if isinstance(members, list) else []
        self._org_members_fetched_at = time.monotonic()
        self._members_forbidden_until = 0.0
        return self._org_members

    async def get_organization_members_lifts(
        self,
        organization_id: Optional[str] = None,
        force_refresh: bool = False,
        pilot_id: int = 1,
    ) -> Dict[str, Any]:
        org_id = (organization_id or os.getenv("IF_ORGANIZATION_ID", "")).strip()
        if not org_id:
            return {
                "success": False,
                "cache_hit": False,
                "cache_age_seconds": None,
                "ttl_seconds": TTL_ORGANIZATION_MEMBERS,
                "total_members": 0,
                "members_with_lifts": 0,
                "by_user_id": {},
                "by_username": {},
                "stale_fallback": False,
                "error": "IF_ORGANIZATION_ID is not configured.",
            }

        async with self._members_lock:
            now = time.monotonic()
            cached, age = self._get_cached_org_members_locked(now, force=force_refresh)
            if cached is not None:
                by_uid, by_uname, lifts_count = self._index_org_members(cached)
                return {
                    "success": True,
                    "cache_hit": True,
                    "cache_age_seconds": age,
                    "ttl_seconds": TTL_ORGANIZATION_MEMBERS,
                    "total_members": len(by_uid),
                    "members_with_lifts": lifts_count,
                    "by_user_id": by_uid,
                    "by_username": by_uname,
                    "stale_fallback": False,
                    "error": None,
                }
            try:
                async with await self.v3_manager.get_client(pilot_id, caller="LiveFleet.members_lifts", priority=RequestPriority.HIGH) as client:
                    if not hasattr(client, "list_organization_members"):
                        raise RuntimeError("IF Live client does not support list_organization_members")
                    self.api_call_counts["v3_members"] += 1
                    raw_members = await client.list_organization_members(org_id)
                members = self._record_org_members_locked(raw_members, source="lifts_lookup", org_id=org_id)
                by_uid, by_uname, lifts_count = self._index_org_members(members)
                return {
                    "success": True,
                    "cache_hit": False,
                    "cache_age_seconds": 0.0,
                    "ttl_seconds": TTL_ORGANIZATION_MEMBERS,
                    "total_members": len(by_uid),
                    "members_with_lifts": lifts_count,
                    "by_user_id": by_uid,
                    "by_username": by_uname,
                    "stale_fallback": False,
                    "error": None,
                }
            except Exception as exc:
                if (
                    self._org_members is not None
                    and age is not None
                    and age < MAX_CACHE_EXPIRY_SECONDS
                    and not isinstance(exc, (IFLiveAuthError, IFLiveForbiddenError))
                ):
                    by_uid, by_uname, lifts_count = self._index_org_members(self._org_members)
                    return {
                        "success": True,
                        "cache_hit": True,
                        "cache_age_seconds": age,
                        "ttl_seconds": TTL_ORGANIZATION_MEMBERS,
                        "total_members": len(by_uid),
                        "members_with_lifts": lifts_count,
                        "by_user_id": by_uid,
                        "by_username": by_uname,
                        "stale_fallback": True,
                        "error": str(exc),
                    }
                return {
                    "success": False,
                    "cache_hit": False,
                    "cache_age_seconds": age,
                    "ttl_seconds": TTL_ORGANIZATION_MEMBERS,
                    "total_members": 0,
                    "members_with_lifts": 0,
                    "by_user_id": {},
                    "by_username": {},
                    "stale_fallback": False,
                    "error": str(exc),
                }

    async def _get_organization_members(self, client, org_id: str, force: bool = False) -> List[Any]:
        async with self._members_lock:
            now = time.monotonic()
            if not force and now < self._members_forbidden_until:
                return []
            cached, _ = self._get_cached_org_members_locked(now, force=force)
            if cached is not None:
                return self._org_members or []
            # Only fetch org members if background budget permits (members are optional enrichment)
            if not force and self.v3_manager.available_low_budget() < 3:
                return self._org_members or []
            if hasattr(client, "list_organization_members"):
                try:
                    self.api_call_counts["v3_members"] += 1
                    with if_live_context("LiveFleet.org_members", RequestPriority.LOW):
                        members = await client.list_organization_members(org_id)
                    return self._record_org_members_locked(members, source="fleet_sync", org_id=org_id)
                except IFLiveForbiddenError:
                    self._members_forbidden_until = time.monotonic() + TTL_ORGANIZATION_MEMBERS
                    return []
                except Exception:
                    return self._org_members or []
            return self._org_members or []

    async def _get_v2_active_flights(self, force: bool = False) -> Dict[str, Dict[str, Any]]:
        if not self.v2_api:
            return {}
        now = time.monotonic()
        if not force and self._v2_flights and (now - self._v2_flights_fetched_at < TTL_FLIGHTS_SECONDS):
            return self._v2_flights

        if force or not self._v2_sessions or (now - self._v2_sessions_fetched_at >= TTL_SESSIONS_SECONDS):
            try:
                self.api_call_counts["v2_sessions"] += 1
                resp = await self.v2_api.get_sessions()
                self._v2_sessions = resp.get("result", []) if resp else []
                self._v2_sessions_fetched_at = now
            except Exception as e:
                log.warning("[LIVE-STATE] Could not fetch v2 sessions: %s", e)

        flights_map: Dict[str, Dict[str, Any]] = {}
        for session in self._v2_sessions:
            sid = session.get("id")
            sname = session.get("name", "Unknown")
            if not sid:
                continue
            try:
                self.api_call_counts["v2_flights"] += 1
                resp = await self.v2_api.get_flights(sid)
                for f in resp.get("result", []) if resp else []:
                    fid = f.get("flightId")
                    if fid:
                        f["session_name"] = sname
                        flights_map[fid] = f
            except Exception as e:
                log.debug("Could not fetch v2 flights for session %s: %s", sname, e)

        self._v2_flights = flights_map
        self._v2_flights_fetched_at = now
        return self._v2_flights

    async def _resolve_flight_id_for_aircraft(
        self,
        client: Any,
        aircraft_id: str,
        pilot_user_id: Optional[str] = None,
    ) -> Optional[str]:
        cached = self._aircraft_flight_ids.get(aircraft_id)
        if cached:
            return cached

        # Check FREE Public API v2 user flights FIRST before consuming v3 quota
        if pilot_user_id and self.v2_api:
            try:
                resp = None
                if hasattr(self.v2_api, "get_user_flights"):
                    resp = await self.v2_api.get_user_flights(pilot_user_id)
                elif hasattr(self.v2_api, "get_user_flights_page"):
                    resp = await self.v2_api.get_user_flights_page(pilot_user_id)
                if isinstance(resp, dict):
                    res = resp.get("result")
                    data = res.get("data") if isinstance(res, dict) else res
                    if isinstance(data, list) and data:
                        fid = str(data[0].get("id") or data[0].get("flightId") or "").strip()
                        if fid:
                            self._aircraft_flight_ids[aircraft_id] = fid
                            self._dirty = True
                            return fid
            except Exception as e:
                log.debug("v2 get_user_flights lookup failed for %s: %s", pilot_user_id, e)

        now = time.monotonic()
        if (
            hasattr(client, "list_aircraft_flights")
            and now >= self._v3_flight_lookup_cooldown.get(aircraft_id, 0.0)
            and self.v3_manager.available_low_budget() >= 3
        ):
            self._v3_flight_lookup_cooldown[aircraft_id] = now + 900.0
            try:
                with if_live_context("LiveFleet.resolve_flight_id", RequestPriority.LOW):
                    page = await client.list_aircraft_flights(aircraft_id, page=1, page_size=1)
                items = (
                    getattr(page, "items", None)
                    or (page.get("items") if isinstance(page, dict) else None)
                    or []
                )
                if items:
                    f = items[0]
                    fid = str(
                        f.get("id")
                        if isinstance(f, dict)
                        else getattr(f, "id", None)
                        or (f.get("flightId") if isinstance(f, dict) else getattr(f, "flightId", None))
                        or ""
                    ).strip()
                    if fid:
                        self._aircraft_flight_ids[aircraft_id] = fid
                        self._dirty = True
                        return fid
            except Exception as e:
                log.debug("v3 list_aircraft_flights fallback failed for %s: %s", aircraft_id, e)

        return aircraft_id

    async def _get_v2_last_route_point(self, flight_id: str, force: bool = False) -> Optional[Dict[str, Any]]:
        if not self.v2_api or not flight_id:
            return None
        now = time.monotonic()
        fetched_at = self._v2_routes_fetched_at.get(flight_id, 0.0)
        if not force and flight_id in self._v2_routes and (now - fetched_at < TTL_ROUTES_SECONDS):
            return self._v2_routes[flight_id]
        try:
            self.api_call_counts["v2_routes"] += 1
            resp = await self.v2_api.get_flight_route(flight_id)
            points = resp.get("result", []) if resp else []
            last_pt = points[-1] if points else None
            self._v2_routes[flight_id] = last_pt
            self._v2_routes_fetched_at[flight_id] = now
            return last_pt
        except Exception:
            return None

    # --- V2 Correlation & Consolidated Snapshot Builder ---

    def _match_v2_flights(
        self,
        fleet: List[IFAircraft],
        schedules_by_aircraft: Dict[str, List[Any]],
        v2_flights: Dict[str, Dict[str, Any]],
        org_members: List[Any],
    ) -> Dict[str, Dict[str, Any]]:
        v2_by_callsign: Dict[str, List[Dict[str, Any]]] = {}
        for f in v2_flights.values() if isinstance(v2_flights, dict) else []:
            if isinstance(f, dict):
                for tok in clean_callsign_tokens(str(f.get("callsign") or "")):
                    v2_by_callsign.setdefault(tok, []).append(f)

        known_org_uids: Set[str] = set()
        for m in org_members or []:
            uid = str(getattr(m, "user_id", None) or (m.get("userId") if isinstance(m, dict) else "") or "").strip()
            if uid:
                known_org_uids.add(uid)
        for sch in self._schedules or []:
            crew_list = getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])
            for member in crew_list:
                uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
                if uid:
                    known_org_uids.add(uid)
        for pos in self._v3_positions.values():
            if pos and pos.last_pilot_id:
                known_org_uids.add(str(pos.last_pilot_id).strip())

        matched: Dict[str, Dict[str, Any]] = {}
        claimed: Set[str] = set()

        # Pass 1: Exclusive registration & active schedule callsign match
        for ac in fleet:
            ac_id = str(ac.id)
            reg = str(ac.registration or "Unknown").strip().upper()
            pos = self._v3_positions.get(ac_id)
            ac_last_uid = str(pos.last_pilot_id).strip() if (pos and pos.last_pilot_id) else None

            ac_crew_uids: Set[str] = set()
            for sch in schedules_by_aircraft.get(ac_id, []):
                for member in (getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])):
                    uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
                    if uid:
                        ac_crew_uids.add(uid)

            assigned_uids = set(ac_crew_uids)
            if not assigned_uids and ac_last_uid:
                assigned_uids.add(ac_last_uid)

            flight = None
            ac_content_id = str(ac.aircraft_id or "").strip()
            for tok in clean_callsign_tokens(reg):
                for cand in v2_by_callsign.get(tok, []):
                    cid = cand.get("flightId")
                    if not cid or cid in claimed:
                        continue
                    c_type = str(cand.get("aircraftId") or "").strip()
                    if c_type and ac_content_id and c_type != ac_content_id:
                        continue
                    c_uid = str(cand.get("userId") or "").strip()
                    if assigned_uids and c_uid not in assigned_uids:
                        continue
                    if known_org_uids and c_uid not in known_org_uids:
                        continue
                    flight = cand
                    break
                if flight:
                    break

            if flight:
                matched[ac_id] = flight
                claimed.add(flight["flightId"])
                continue

            for sch in schedules_by_aircraft.get(ac_id, []):
                s_raw = sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "") or ""
                s_crew: Set[str] = set()
                for member in (getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])):
                    uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
                    if uid:
                        s_crew.add(uid)
                m_flight = None
                for tok in clean_callsign_tokens(s_raw):
                    for cand in v2_by_callsign.get(tok, []):
                        cid = cand.get("flightId")
                        if not cid or cid in claimed:
                            continue
                        c_type = str(cand.get("aircraftId") or "").strip()
                        if c_type and ac_content_id and c_type != ac_content_id:
                            continue
                        c_uid = str(cand.get("userId") or "").strip()
                        if s_crew and c_uid not in s_crew:
                            continue
                        if assigned_uids and c_uid not in assigned_uids:
                            continue
                        if known_org_uids and c_uid not in known_org_uids:
                            continue
                        m_flight = cand
                        break
                    if m_flight:
                        break
                if m_flight:
                    matched[ac_id] = m_flight
                    claimed.add(m_flight["flightId"])
                    break

        # Pass 2: Pilot userId + model + corridor scoring
        unclaimed = [
            f for f in (v2_flights.values() if isinstance(v2_flights, dict) else [])
            if isinstance(f, dict) and f.get("flightId") and f.get("flightId") not in claimed
        ]
        unmatched_ac = [ac for ac in fleet if str(ac.id) not in matched]
        ac_pilot_map: Dict[str, Set[str]] = {}
        for ac in unmatched_ac:
            aid = str(ac.id)
            uids: Set[str] = set()
            for sch in schedules_by_aircraft.get(aid, []):
                for member in (getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])):
                    uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
                    if uid:
                        uids.add(uid)
            ac_pilot_map[aid] = uids

        for cand in unclaimed:
            cid = cand.get("flightId")
            c_uid = str(cand.get("userId") or "").strip()
            if not cid or cid in claimed or not c_uid:
                continue

            c_cs = str(cand.get("callsign") or "").strip().upper()
            c_toks = clean_callsign_tokens(c_cs)
            c_type = str(cand.get("aircraftId") or "").strip()
            c_liv = str(cand.get("liveryId") or "").strip()
            c_spd = float(cand.get("speed", 0.0) or 0.0)
            c_alt = float(cand.get("altitude", 0.0) or 0.0)
            c_lat = float(cand.get("latitude", 0.0) or 0.0)
            c_lon = float(cand.get("longitude", 0.0) or 0.0)
            c_hdg = float(cand["heading"]) if cand.get("heading") is not None else None
            is_air = c_spd >= 50.0 or c_alt >= 1000.0

            best_ac = None
            best_score = 0.0
            for ac in unmatched_ac:
                aid = str(ac.id)
                if aid in matched or c_uid not in ac_pilot_map.get(aid, set()):
                    continue
                reg = str(ac.registration or "Unknown").strip().upper()
                reg_toks = clean_callsign_tokens(reg)
                if c_cs.startswith("A7") and not c_toks.intersection(reg_toks):
                    continue

                ac_schs = schedules_by_aircraft.get(aid, [])
                matches_sch = any(
                    c_toks.intersection(clean_callsign_tokens(sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "") or ""))
                    for sch in ac_schs
                )
                matches_reg = bool(c_toks.intersection(reg_toks))
                is_va_prefix = any(c_cs.startswith(p) for p in ("QTR", "QRV", "QR", "QATAR", "A7", "IF"))
                if not matches_reg and not matches_sch and not is_va_prefix:
                    continue

                if _AIRPORTS_DB and ac_schs:
                    orig_mismatch = False
                    for sch in ac_schs:
                        o_icao = str(sch.get("origin_icao") if isinstance(sch, dict) else getattr(sch, "origin_icao", "") or "").strip().upper()
                        if o_icao in _AIRPORTS_DB:
                            o_data = _AIRPORTS_DB[o_icao]
                            if c_alt < 25000.0 and _haversine_nm(c_lat, c_lon, float(o_data["lat"]), float(o_data["lon"])) > 250.0:
                                orig_mismatch = True
                                break
                    if orig_mismatch:
                        continue

                score = 20.0
                ac_content_id = str(ac.aircraft_id or "").strip()
                if ac_content_id:
                    if c_type:
                        score += 200.0 if ac_content_id == c_type else -300.0
                    elif c_liv and ac_content_id == c_liv:
                        score += 200.0

                pos = self._v3_positions.get(aid)
                if pos:
                    p_spd = float(pos.speed or 0.0)
                    p_gnd = bool(pos.is_on_ground) or p_spd < 50.0
                    if is_air:
                        score += 150.0 if not p_gnd else -400.0
                    else:
                        score += 100.0 if p_gnd else -200.0

                for sch in ac_schs:
                    st = int(sch.get("status") if isinstance(sch, dict) else getattr(sch, "status", 0) or 0)
                    if st == int(ScheduledFlightStatus.IN_FLIGHT):
                        score += 100.0
                        break

                if matches_reg:
                    score += 350.0
                elif matches_sch:
                    score += 300.0

                best_corridor = -999.0
                has_route = False
                for sch in ac_schs:
                    o_i = sch.get("origin_icao") if isinstance(sch, dict) else getattr(sch, "origin_icao", "")
                    d_i = sch.get("destination_icao") if isinstance(sch, dict) else getattr(sch, "destination_icao", "")
                    if o_i and d_i:
                        has_route = True
                        best_corridor = max(best_corridor, _route_corridor_score(c_lat, c_lon, o_i, d_i, heading=c_hdg, speed=c_spd, alt=c_alt))
                if has_route and best_corridor != -999.0:
                    if best_corridor >= 150.0:
                        score += 300.0
                    elif best_corridor <= -150.0:
                        score -= 400.0
                    else:
                        score += best_corridor

                if score > best_score:
                    best_score = score
                    best_ac = ac

            if best_ac and best_score > 0:
                chosen_id = str(best_ac.id)
                matched[chosen_id] = cand
                claimed.add(cid)
                self._aircraft_flight_ids[chosen_id] = str(cid)

        return matched

    def _assemble_snapshot(
        self,
        fleet: List[IFAircraft],
        schedules_list: List[Any],
        v2_flights: Dict[str, Dict[str, Any]],
        matched_v2_by_aircraft: Dict[str, Dict[str, Any]],
        route_last_points: Dict[str, Any],
        snapshot_time: datetime,
    ) -> LiveFleetSnapshot:
        schedules_by_aircraft: Dict[str, List[Any]] = {}
        for sch in schedules_list or []:
            aid = str(sch.get("aircraft_id") if isinstance(sch, dict) else getattr(sch, "aircraft_id", ""))
            if aid:
                schedules_by_aircraft.setdefault(aid, []).append(sch)

        for aid, slist in schedules_by_aircraft.items():
            slist.sort(key=lambda s: int(s.get("sequence", 0) if isinstance(s, dict) else getattr(s, "sequence", 0)))

        terminal = {int(ScheduledFlightStatus.CANCELLED), int(ScheduledFlightStatus.ARRIVED)}
        aircraft_by_id: Dict[str, LiveAircraftState] = {}
        aircraft_by_reg: Dict[str, LiveAircraftState] = {}

        def _sch_status(sch):
            try:
                return int(sch.get("status") if isinstance(sch, dict) else getattr(sch, "status"))
            except (TypeError, ValueError):
                return None

        for ac in fleet:
            aid = str(ac.id)
            reg = str(ac.registration or "Unknown").strip().upper()
            pos = self._v3_positions.get(aid)
            meta = self._tail_meta.setdefault(aid, _TailPersistenceMeta(aircraft_id=aid, registration=reg))
            v2_flight = matched_v2_by_aircraft.get(aid)
            route_pt = route_last_points.get(aid)

            state = LiveAircraftState(
                aircraft_id=aid,
                content_aircraft_id=str(ac.aircraft_id),
                registration=reg,
                organization_id=str(ac.organization_id),
                status=int(ac.status),
                visibility=int(ac.visibility),
                fleet_rank=int(getattr(ac, "fleet_rank", 0) or 0),
                is_fleet_active_slot=bool(getattr(ac, "is_fleet_active_slot", True)),
                airport_icao=meta.airport_icao,
                took_off_at=meta.took_off_at_utc,
                parked_since=meta.parked_since_utc,
                position_fetched_at=meta.position_fetched_at_utc,
                next_position_check_at=meta.next_position_check_at_utc,
            )

            if pos:
                state.last_pilot_id = str(pos.last_pilot_id) if pos.last_pilot_id else meta.last_pilot_id
                state.last_pilot_username = str(pos.last_pilot_username) if pos.last_pilot_username else meta.last_pilot_username
                state.v3_updated_at = parse_utc(pos.updated_at) or meta.v3_updated_at_utc
                state.persistence_state = int(pos.state)
            else:
                state.last_pilot_id = meta.last_pilot_id
                state.last_pilot_username = meta.last_pilot_username
                state.v3_updated_at = meta.v3_updated_at_utc
                state.persistence_state = int(meta.persistence_state)

            if v2_flight is not None:
                state.is_in_multiplayer = True
                state.v2_flight_id = str(v2_flight.get("flightId") or "")
                if state.v2_flight_id:
                    self._aircraft_flight_ids[aid] = state.v2_flight_id
                state.multiplayer_session_name = v2_flight.get("session_name")
                state.multiplayer_callsign = v2_flight.get("callsign")
                state.multiplayer_is_connected = v2_flight.get("isConnected")
                state.latitude = float(v2_flight.get("latitude", 0.0))
                state.longitude = float(v2_flight.get("longitude", 0.0))
                state.altitude = float(v2_flight.get("altitude", 0.0))
                state.speed = float(v2_flight.get("speed", 0.0))
                state.heading = float(v2_flight.get("heading", 0.0))
                state.vertical_speed = float(v2_flight.get("verticalSpeed", 0.0))
                state.is_on_ground = bool(state.speed < 50.0)
                state.is_actively_flying = not state.is_on_ground
                state.is_parked = state.is_on_ground
                state.is_stopped = False
                state.status_category = "PARKED" if state.is_on_ground else "ENROUTE_V2"
                if state.is_on_ground:
                    state.airport_icao = _nearest_airport_from_coords(state.latitude, state.longitude) or meta.airport_icao
                    if meta.parked_since_utc is None:
                        meta.parked_since_utc = snapshot_time
                    state.parked_since = meta.parked_since_utc
                else:
                    if meta.took_off_at_utc is None:
                        meta.took_off_at_utc = snapshot_time
                    state.took_off_at = meta.took_off_at_utc
                    meta.parked_since_utc = None
                if v2_flight.get("userId"):
                    state.last_pilot_id = str(v2_flight["userId"])
                if v2_flight.get("username"):
                    state.last_pilot_username = str(v2_flight["username"])
                meta.was_in_v2 = True

            elif pos and (
                not bool(pos.is_on_ground)
                or int(pos.state) == int(AircraftPersistenceState.IN_FLIGHT)
                or int(pos.state) == int(AircraftPersistenceState.STOPPED)
                or int(ac.status) == int(AircraftPersistenceState.STOPPED)
            ):
                state.is_stopped = True
                state.is_actively_flying = False
                state.is_parked = False
                state.is_on_ground = False
                state.status_category = "STOPPED_AIR"
                if route_pt is not None:
                    state.route_last_point = route_pt
                    state.stopped_at_tod = True
                    state.latitude = float(route_pt.get("latitude", 0.0))
                    state.longitude = float(route_pt.get("longitude", 0.0))
                    state.altitude = float(route_pt.get("altitude", 0.0))
                    state.speed = float(route_pt.get("groundSpeed", 0.0))
                    state.heading = float(route_pt.get("track", 0.0))
                    state.stopped_since = parse_utc(route_pt.get("date"))
                else:
                    state.latitude = float(pos.latitude)
                    state.longitude = float(pos.longitude)
                    state.altitude = float(pos.altitude)
                    state.speed = 0.0
                    state.vertical_speed = 0.0
                    state.heading = float(pos.heading)
                    state.stopped_since = meta.stopped_since_utc or state.v3_updated_at
                meta.was_in_v2 = False

            elif pos or _has_valid_coords(meta.latitude, meta.longitude):
                state.is_parked = True
                state.is_on_ground = True
                state.is_stopped = False
                state.is_actively_flying = False
                state.latitude = float(pos.latitude) if pos and _has_valid_coords(pos.latitude, pos.longitude) else float(meta.latitude)
                state.longitude = float(pos.longitude) if pos and _has_valid_coords(pos.latitude, pos.longitude) else float(meta.longitude)
                state.altitude = float(pos.altitude) if pos else float(meta.altitude)
                state.speed = float(pos.speed) if pos else float(meta.speed)
                state.heading = float(pos.heading) if pos else float(meta.heading)
                state.airport_icao = meta.airport_icao or _nearest_airport_from_coords(state.latitude, state.longitude)
                state.status_category = (
                    "HANGARED"
                    if int(ac.visibility) == int(PersistentAircraftVisibility.HANGARED)
                    else ("MAINTENANCE" if int(meta.persistence_state) == int(AircraftPersistenceState.MAINTENANCE) else "PARKED")
                )
                if meta.position_fetched_at_utc is None:
                    state.position_stale = True
                meta.was_in_v2 = False

            else:
                state.is_parked = True
                state.is_on_ground = True
                state.position_stale = True
                state.status_category = "HANGARED" if int(ac.visibility) == int(PersistentAircraftVisibility.HANGARED) else "UNKNOWN"
                meta.was_in_v2 = False

            if not state.v2_flight_id and aid in self._aircraft_flight_ids:
                state.v2_flight_id = self._aircraft_flight_ids[aid]

            ac_schedules = schedules_by_aircraft.get(aid, [])
            state.schedules = ac_schedules
            state.has_active_routes = any(_sch_status(s) not in terminal for s in ac_schedules)

            if state.is_stopped:
                state.active_schedule = next((s for s in ac_schedules if _sch_status(s) == int(ScheduledFlightStatus.IN_FLIGHT)), None)
                if state.active_schedule is None:
                    state.active_schedule = next(
                        (s for s in ac_schedules if _sch_status(s) not in terminal and (s.get("crew") if isinstance(s, dict) else getattr(s, "crew", None))),
                        None,
                    )
                if state.active_schedule is None and ac_schedules:
                    state.active_schedule = ac_schedules[0]
            elif state.is_actively_flying:
                state.active_schedule = next(
                    (s for s in ac_schedules if _sch_status(s) in {int(ScheduledFlightStatus.IN_FLIGHT), int(ScheduledFlightStatus.DIVERTED)}),
                    None,
                )
                if state.active_schedule is None and v2_flight and v2_flight.get("callsign"):
                    cs_toks = clean_callsign_tokens(v2_flight.get("callsign"))
                    state.active_schedule = next(
                        (s for s in ac_schedules if clean_callsign_tokens(s.get("callsign") if isinstance(s, dict) else getattr(s, "callsign", "")).intersection(cs_toks)),
                        None,
                    )
                if state.active_schedule is None:
                    state.active_schedule = next(
                        (s for s in ac_schedules if _sch_status(s) not in terminal and (s.get("crew") if isinstance(s, dict) else getattr(s, "crew", None))),
                        None,
                    )
                if state.active_schedule is None and ac_schedules:
                    state.active_schedule = ac_schedules[0]

            aircraft_by_id[aid] = state
            aircraft_by_reg[reg] = state

        return LiveFleetSnapshot(
            aircraft_by_id=aircraft_by_id,
            aircraft_by_reg=aircraft_by_reg,
            fleet_list=list(fleet),
            all_schedules=list(schedules_list),
            schedules_by_aircraft=schedules_by_aircraft,
            timestamp=snapshot_time,
            refetch_count=self.refetch_count,
            cache_age_seconds=0.0,
        )

    async def get_live_fleet(
        self,
        organization_id: Optional[str] = None,
        force_refresh: bool = False,
        pilot_id: int = 1,
    ) -> LiveFleetSnapshot:
        """Return consolidated live fleet snapshot using selective, budget-safe refreshing."""
        await self.hydrate_on_startup()
        now = time.monotonic()
        org_id = (organization_id or os.getenv("IF_ORGANIZATION_ID", "")).strip()
        if not org_id:
            raise ValueError("IF_ORGANIZATION_ID is not configured.")

        if not force_refresh and self._cached_snapshot is not None:
            cache_age = now - self._snapshot_created_at
            if cache_age < SNAPSHOT_REUSE_SECONDS:
                self.cache_hits += 1
                self._cached_snapshot.cache_age_seconds = cache_age
                return self._cached_snapshot

        async with self._lock:
            now_inner = time.monotonic()
            if not force_refresh and self._cached_snapshot is not None:
                cache_age = now_inner - self._snapshot_created_at
                if cache_age < SNAPSHOT_REUSE_SECONDS:
                    self.cache_hits += 1
                    self._cached_snapshot.cache_age_seconds = cache_age
                    return self._cached_snapshot

            if force_refresh and self._cached_snapshot is not None and (now_inner - self._snapshot_created_at < 20.0):
                self.cache_hits += 1
                self._cached_snapshot.cache_age_seconds = now_inner - self._snapshot_created_at
                return self._cached_snapshot

            try:
                async with await self.v3_manager.get_client(pilot_id, caller="LiveFleet.tick", priority=RequestPriority.LOW) as client:
                    fleet = await self._get_fleet_list(client, org_id, force=force_refresh)
                    schedules_list = await self._get_organization_schedules(client, org_id, force=force_refresh)

                    # Detect schedules newly marked ARRIVED since last tick
                    newly_arrived_ids: Set[str] = set()
                    curr_sch_statuses: Dict[str, int] = {}
                    for sch in schedules_list:
                        sid = str(sch.get("id") if isinstance(sch, dict) else getattr(sch, "id", ""))
                        aid = str(sch.get("aircraft_id") if isinstance(sch, dict) else getattr(sch, "aircraft_id", ""))
                        st = int(sch.get("status") if isinstance(sch, dict) else getattr(sch, "status", 0) or 0)
                        if sid:
                            curr_sch_statuses[sid] = st
                            prev_st = self._prev_schedule_statuses.get(sid)
                            if st == int(ScheduledFlightStatus.ARRIVED) and prev_st is not None and prev_st != int(ScheduledFlightStatus.ARRIVED):
                                if aid:
                                    newly_arrived_ids.add(aid)
                    if curr_sch_statuses:
                        self._prev_schedule_statuses = curr_sch_statuses

                    v2_flights = await self._get_v2_active_flights(force=force_refresh)

                    schedules_by_aircraft: Dict[str, List[Any]] = {}
                    for sch in schedules_list:
                        aid = str(sch.get("aircraft_id") if isinstance(sch, dict) else getattr(sch, "aircraft_id", ""))
                        if aid:
                            schedules_by_aircraft.setdefault(aid, []).append(sch)

                    org_members = await self._get_organization_members(client, org_id, force=False)
                    matched_v2 = self._match_v2_flights(fleet, schedules_by_aircraft, v2_flights, org_members)

                    await self._run_selective_positions(
                        client,
                        fleet,
                        schedules_by_aircraft,
                        matched_v2,
                        newly_arrived_ids,
                        allow_network=True,
                    )

                    # Only fetch v2 route breadcrumbs (FREE v2 API) for STOPPED/unmatched airborne tails
                    candidate_stopped: List[Tuple[str, Optional[str]]] = []
                    for ac in fleet:
                        aid = str(ac.id)
                        pos = self._v3_positions.get(aid)
                        if not pos or aid in matched_v2:
                            continue
                        is_stopped = int(ac.status) == int(AircraftPersistenceState.STOPPED) or int(pos.state) == int(AircraftPersistenceState.STOPPED)
                        if is_stopped or not bool(pos.is_on_ground) or int(pos.state) == int(AircraftPersistenceState.IN_FLIGHT):
                            candidate_stopped.append((aid, str(pos.last_pilot_id) if pos.last_pilot_id else None))

                    route_last_points: Dict[str, Any] = {}
                    if candidate_stopped and self.v2_api:
                        resolved_fids = await asyncio.gather(
                            *(self._resolve_flight_id_for_aircraft(client, aid, pilot_user_id=pid) for aid, pid in candidate_stopped)
                        )
                        route_targets = [(aid, fid) for (aid, _), fid in zip(candidate_stopped, resolved_fids) if fid]
                        if route_targets:
                            route_results = await asyncio.gather(
                                *(self._get_v2_last_route_point(fid, force=force_refresh) for _, fid in route_targets)
                            )
                            for (aid, _), pt in zip(route_targets, route_results):
                                if pt:
                                    route_last_points[aid] = pt

                    snapshot_time = utcnow()
                    self.refetch_count += 1
                    self.last_refetch_time = snapshot_time
                    self._snapshot_created_at = time.monotonic()
                    self._cached_snapshot = self._assemble_snapshot(
                        fleet=fleet,
                        schedules_list=schedules_list,
                        v2_flights=v2_flights,
                        matched_v2_by_aircraft=matched_v2,
                        route_last_points=route_last_points,
                        snapshot_time=snapshot_time,
                    )
                    await self.save_disk_snapshot()
                    return self._cached_snapshot

            except IFLiveRateLimitError:
                if self._cached_snapshot is not None:
                    self._cached_snapshot.cache_age_seconds = max(0.0, time.monotonic() - self._snapshot_created_at)
                    log.warning("[LIVE-STATE] Returning warm cached snapshot during 429 cooldown (age=%.0fs)", self._cached_snapshot.cache_age_seconds)
                    return self._cached_snapshot
                raise

    # --- Unified Background Coordinator ---

    def register_consumer(self, name: str, callback: Callable[[LiveFleetSnapshot], Awaitable[None]]) -> None:
        self._consumers[name] = callback
        log.info("[LIVE-COORDINATOR] Registered consumer: %s (total=%d)", name, len(self._consumers))

    def unregister_consumer(self, name: str) -> None:
        if name in self._consumers:
            self._consumers.pop(name, None)
            log.info("[LIVE-COORDINATOR] Unregistered consumer: %s", name)

    def start_coordinator(self) -> None:
        if self._coordinator_task is not None and not self._coordinator_task.done():
            return
        self._coordinator_stop = False
        self._coordinator_task = asyncio.create_task(self._coordinator_loop(), name="if_live_coordinator")
        log.info("[LIVE-COORDINATOR] Started single unified background loop (interval=%.0fs)", COORDINATOR_INTERVAL_SECONDS)

    async def shutdown(self) -> None:
        self._coordinator_stop = True
        if self._coordinator_task is not None and not self._coordinator_task.done():
            self._coordinator_task.cancel()
            try:
                await self._coordinator_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        await self.save_disk_snapshot(force=True)

    async def _coordinator_loop(self) -> None:
        bot = getattr(self.v3_manager, "bot", None)
        if bot is not None and hasattr(bot, "wait_until_ready"):
            await bot.wait_until_ready()
        await self.hydrate_on_startup()

        while not self._coordinator_stop:
            t0 = time.monotonic()
            try:
                org_id = os.getenv("IF_ORGANIZATION_ID", "").strip()
                if org_id:
                    snapshot = await self.get_live_fleet(org_id, pilot_id=1)
                    for name, callback in list(self._consumers.items()):
                        try:
                            await callback(snapshot)
                        except Exception:
                            log.exception("[LIVE-COORDINATOR] Consumer '%s' failed on tick", name)
                    if hasattr(self.v3_manager, "log_window_summary"):
                        sel = self.last_select_summary
                        note = f"pos_fetched={sel.get('fetched', 0)}/{sel.get('due', 0)} hits={self.cache_hits}"
                        self.v3_manager.log_window_summary(note)
            except asyncio.CancelledError:
                break
            except IFLiveRateLimitError as exc:
                log.warning("[LIVE-COORDINATOR] Cycle skipped due to active 429 cooldown: %s", exc)
            except Exception:
                log.exception("[LIVE-COORDINATOR] Unexpected error in coordinator cycle")

            elapsed = time.monotonic() - t0
            sleep_for = max(5.0, COORDINATOR_INTERVAL_SECONDS - elapsed)
            try:
                await asyncio.sleep(sleep_for)
            except asyncio.CancelledError:
                break


# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] """Live fleet state and caching layer for Infinite Flight (v3 + v2).
# [LEGACY] 
# [LEGACY] Provides cached, consolidated live aircraft representations adhering to Infinite Flight's
# [LEGACY] mandatory caching and polling interval rules (https://infiniteflight.com/llms/live-api-v3.txt):
# [LEGACY]   - Sessions: 10 minutes minimum cache (server-cached upstream)
# [LEGACY]   - Multiplayer flights list: 15+ seconds cache
# [LEGACY]   - Flight route breadcrumbs: 15+ seconds cache
# [LEGACY]   - Organization aircraft roster: 5 minutes cache
# [LEGACY]   - Individual positions: 30 seconds cache
# [LEGACY]   - Max live cache duration: 1 hour
# [LEGACY] 
# [LEGACY] Detects active multiplayer flights, ground aircraft, and stopped airborne flights (including
# [LEGACY] AP+ holding at TOD) using true route breadcrumbs.
# [LEGACY] """
# [LEGACY] 
# [LEGACY] from __future__ import annotations
# [LEGACY] 
# [LEGACY] import asyncio
# [LEGACY] import logging
# [LEGACY] import math
# [LEGACY] import os
# [LEGACY] import re
# [LEGACY] import time
# [LEGACY] from dataclasses import dataclass, field
# [LEGACY] from datetime import datetime, timezone, timedelta
# [LEGACY] from typing import Any, Dict, List, Optional, Set, Tuple
# [LEGACY] 
# [LEGACY] try:
# [LEGACY]     import airportsdata
# [LEGACY]     _AIRPORTS_DB: Optional[Dict[str, Dict[str, Any]]] = airportsdata.load("ICAO")
# [LEGACY] except Exception:
# [LEGACY]     _AIRPORTS_DB = None
# [LEGACY] 
# [LEGACY] from api.if_live_manager import (
# [LEGACY]     AircraftPersistenceState,
# [LEGACY]     IFAircraft,
# [LEGACY]     IFAircraftPosition,
# [LEGACY]     IFLiveAuthError,
# [LEGACY]     IFLiveForbiddenError,
# [LEGACY]     IFLiveRateLimitError,
# [LEGACY]     ScheduledFlightStatus,
# [LEGACY] )
# [LEGACY] 
# [LEGACY] log = logging.getLogger(__name__)
# [LEGACY] 
# [LEGACY] # Mandatory minimum caching intervals per Infinite Flight rules
# [LEGACY] TTL_SESSIONS_SECONDS = 600.0        # 10 minutes
# [LEGACY] TTL_FLIGHTS_SECONDS = 20.0          # 20 seconds (>= 15s rule)
# [LEGACY] TTL_ROUTES_SECONDS = 60.0           # 60 seconds (>= 15s rule)
# [LEGACY] TTL_ORGANIZATION_AIRCRAFT = 300.0   # 5 minutes
# [LEGACY] TTL_ORGANIZATION_SCHEDULES = 60.0   # 60 seconds (open schedules list)
# [LEGACY] TTL_ORGANIZATION_MEMBERS = 900.0     # 15 minutes
# [LEGACY] TTL_AIRCRAFT_POSITIONS = 30.0       # 30 seconds
# [LEGACY] MAX_CACHE_EXPIRY_SECONDS = 3600.0   # 1 hour maximum lifetime
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def parse_utc(value: Any) -> Optional[datetime]:
# [LEGACY]     """Parse string or timestamp into UTC datetime without tzinfo."""
# [LEGACY]     if not value:
# [LEGACY]         return None
# [LEGACY]     if isinstance(value, datetime):
# [LEGACY]         return value.replace(tzinfo=None)
# [LEGACY]     try:
# [LEGACY]         val_str = str(value).replace("Z", "+00:00")
# [LEGACY]         dt = datetime.fromisoformat(val_str)
# [LEGACY]         if dt.tzinfo is not None:
# [LEGACY]             dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
# [LEGACY]         return dt
# [LEGACY]     except (ValueError, TypeError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def utcnow() -> datetime:
# [LEGACY]     """Current UTC datetime without tzinfo."""
# [LEGACY]     return datetime.now(timezone.utc).replace(tzinfo=None)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] _CALLSIGN_STRIP_SUFFIXES = {
# [LEGACY]     "HISTORIC",
# [LEGACY]     "CARGO",
# [LEGACY]     "CHARTER",
# [LEGACY]     "VIP",
# [LEGACY]     "FERRY",
# [LEGACY]     "TRAINING",
# [LEGACY]     "TEST",
# [LEGACY]     "OPERATED",
# [LEGACY]     "BY",
# [LEGACY] }
# [LEGACY] 
# [LEGACY] _AIRLINE_ICAO_IATA = {
# [LEGACY]     "QR": "QTR",
# [LEGACY]     "QTR": "QR",
# [LEGACY]     "BA": "BAW",
# [LEGACY]     "BAW": "BA",
# [LEGACY]     "EK": "UAE",
# [LEGACY]     "UAE": "EK",
# [LEGACY]     "EY": "ETD",
# [LEGACY]     "ETD": "EY",
# [LEGACY]     "WY": "OMA",
# [LEGACY]     "OMA": "WY",
# [LEGACY]     "SV": "SVA",
# [LEGACY]     "SVA": "SV",
# [LEGACY]     "MS": "MSR",
# [LEGACY]     "MSR": "MS",
# [LEGACY]     "RJ": "RJA",
# [LEGACY]     "RJA": "RJ",
# [LEGACY]     "LH": "DLH",
# [LEGACY]     "DLH": "LH",
# [LEGACY]     "AF": "AFR",
# [LEGACY]     "AFR": "AF",
# [LEGACY]     "KL": "KLM",
# [LEGACY]     "KLM": "KL",
# [LEGACY] }
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def clean_callsign_tokens(raw: str) -> Set[str]:
# [LEGACY]     """Generate normalized lookup tokens for a callsign or registration.
# [LEGACY] 
# [LEGACY]     Handles:
# [LEGACY]     - Suffixes like ' HISTORIC', ' CARGO'
# [LEGACY]     - Spaces and hyphens ('QR 843', 'A7-BCB' -> 'QR843', 'A7BCB')
# [LEGACY]     - Airline code interchangeability (IATA 'QR843' <-> ICAO 'QTR843')
# [LEGACY]     """
# [LEGACY]     if not raw:
# [LEGACY]         return set()
# [LEGACY]     cleaned = str(raw).strip().upper()
# [LEGACY]     if not cleaned:
# [LEGACY]         return set()
# [LEGACY] 
# [LEGACY]     tokens: Set[str] = set()
# [LEGACY] 
# [LEGACY]     # Exact cleaned variant with spaces/hyphens removed
# [LEGACY]     no_space_hyphen = cleaned.replace(" ", "").replace("-", "")
# [LEGACY]     if no_space_hyphen:
# [LEGACY]         tokens.add(no_space_hyphen)
# [LEGACY] 
# [LEGACY]     # Word-based extraction: e.g. 'QR843 HISTORIC' -> 'QR843', 'QR 843 HISTORIC' -> 'QR843'
# [LEGACY]     parts = [p.replace("-", "") for p in cleaned.split() if p.replace("-", "")]
# [LEGACY]     if parts:
# [LEGACY]         first = parts[0]
# [LEGACY]         if first not in _CALLSIGN_STRIP_SUFFIXES:
# [LEGACY]             tokens.add(first)
# [LEGACY] 
# [LEGACY]         # Check if first word is airline code and second word is flight number (e.g. 'QR 843')
# [LEGACY]         if len(parts) >= 2 and parts[1].isdigit():
# [LEGACY]             tokens.add(first + parts[1])
# [LEGACY] 
# [LEGACY]         # Filter out trailing descriptor tokens
# [LEGACY]         content_parts = [p for p in parts if p not in _CALLSIGN_STRIP_SUFFIXES]
# [LEGACY]         if content_parts:
# [LEGACY]             tokens.add("".join(content_parts))
# [LEGACY] 
# [LEGACY]     # Expand each token with IATA/ICAO airline code mapping
# [LEGACY]     expanded: Set[str] = set()
# [LEGACY]     for tok in tokens:
# [LEGACY]         expanded.add(tok)
# [LEGACY]         m = re.match(r"^([A-Z]{2,3})(\d+[A-Z]?)$", tok)
# [LEGACY]         if m:
# [LEGACY]             airline_code, flt_num = m.groups()
# [LEGACY]             mapped = _AIRLINE_ICAO_IATA.get(airline_code)
# [LEGACY]             if mapped:
# [LEGACY]                 expanded.add(f"{mapped}{flt_num}")
# [LEGACY] 
# [LEGACY]     return expanded
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
# [LEGACY]     """Calculate great circle distance between two points in nautical miles."""
# [LEGACY]     r = 3440.065
# [LEGACY]     dlat = math.radians(lat2 - lat1)
# [LEGACY]     dlon = math.radians(lon2 - lon1)
# [LEGACY]     a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
# [LEGACY]     return 2 * r * math.asin(math.sqrt(max(0.0, min(1.0, a))))
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _bearing_diff(b1: float, b2: float) -> float:
# [LEGACY]     diff = abs(b1 - b2) % 360.0
# [LEGACY]     return 360.0 - diff if diff > 180.0 else diff
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _initial_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
# [LEGACY]     r_lat1, r_lon1, r_lat2, r_lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
# [LEGACY]     dlon = r_lon2 - r_lon1
# [LEGACY]     x = math.sin(dlon) * math.cos(r_lat2)
# [LEGACY]     y = math.cos(r_lat1) * math.sin(r_lat2) - (math.sin(r_lat1) * math.cos(r_lat2) * math.cos(dlon))
# [LEGACY]     return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_corridor_score(
# [LEGACY]     cand_lat: float,
# [LEGACY]     cand_lon: float,
# [LEGACY]     origin_icao: str,
# [LEGACY]     dest_icao: str,
# [LEGACY]     heading: Optional[float] = None,
# [LEGACY]     speed: Optional[float] = None,
# [LEGACY]     alt: Optional[float] = None,
# [LEGACY] ) -> float:
# [LEGACY]     """Score bonus or penalty based on whether a flight's position aligns with the scheduled route."""
# [LEGACY]     if not _AIRPORTS_DB or not origin_icao or not dest_icao:
# [LEGACY]         return 0.0
# [LEGACY]     orig = _AIRPORTS_DB.get(str(origin_icao).strip().upper())
# [LEGACY]     dest = _AIRPORTS_DB.get(str(dest_icao).strip().upper())
# [LEGACY]     if not orig or not dest:
# [LEGACY]         return 0.0
# [LEGACY] 
# [LEGACY]     try:
# [LEGACY]         orig_lat, orig_lon = float(orig.get("lat", 0.0)), float(orig.get("lon", 0.0))
# [LEGACY]         dest_lat, dest_lon = float(dest.get("lat", 0.0)), float(dest.get("lon", 0.0))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return 0.0
# [LEGACY] 
# [LEGACY]     dist_orig = _haversine_nm(cand_lat, cand_lon, orig_lat, orig_lon)
# [LEGACY]     dist_dest = _haversine_nm(cand_lat, cand_lon, dest_lat, dest_lon)
# [LEGACY]     route_len = _haversine_nm(orig_lat, orig_lon, dest_lat, dest_lon)
# [LEGACY] 
# [LEGACY]     if route_len <= 10.0:
# [LEGACY]         return 0.0
# [LEGACY] 
# [LEGACY]     score = 0.0
# [LEGACY]     bearing_to_dest = _initial_bearing(cand_lat, cand_lon, dest_lat, dest_lon)
# [LEGACY]     h_diff = _bearing_diff(float(heading), bearing_to_dest) if heading is not None else None
# [LEGACY] 
# [LEGACY]     # Departure bonus: flight within 120 NM of origin and at lower altitude
# [LEGACY]     cur_alt = float(alt or 0.0)
# [LEGACY]     cur_speed = float(speed or 0.0)
# [LEGACY]     if dist_orig <= 120.0 and cur_alt <= 20000.0:
# [LEGACY]         if h_diff is not None and h_diff <= 60.0:
# [LEGACY]             score += 300.0
# [LEGACY]         elif h_diff is not None and h_diff >= 120.0:
# [LEGACY]             score -= 150.0
# [LEGACY]         else:
# [LEGACY]             score += 150.0
# [LEGACY] 
# [LEGACY]     # Arrival bonus: flight within 120 NM of destination
# [LEGACY]     if dist_dest <= 120.0 and cur_alt <= 20000.0:
# [LEGACY]         if h_diff is not None and h_diff <= 60.0:
# [LEGACY]             score += 250.0
# [LEGACY] 
# [LEGACY]     # Corridor excess: dist(P, Origin) + dist(P, Destination) - dist(Origin, Destination)
# [LEGACY]     excess = (dist_orig + dist_dest) - route_len
# [LEGACY] 
# [LEGACY]     if excess <= max(100.0, route_len * 0.08):
# [LEGACY]         score += 200.0  # Directly along scheduled route corridor
# [LEGACY]     elif excess <= max(250.0, route_len * 0.15):
# [LEGACY]         score += 100.0  # Reasonable corridor alignment
# [LEGACY]     elif excess >= 500.0:
# [LEGACY]         score -= 250.0  # Severely off-route (e.g. completely different region/corridor)
# [LEGACY] 
# [LEGACY]     # Heading alignment toward destination while enroute
# [LEGACY]     if cur_speed >= 100.0 and h_diff is not None:
# [LEGACY]         if h_diff <= 45.0:
# [LEGACY]             score += 100.0
# [LEGACY]         elif h_diff >= 120.0:
# [LEGACY]             score -= 150.0
# [LEGACY] 
# [LEGACY]     return score
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class LiveAircraftState:
# [LEGACY]     """Consolidated live representation of an organization aircraft."""
# [LEGACY] 
# [LEGACY]     # v3 Fleet metadata
# [LEGACY]     aircraft_id: str                      # Persistent organization aircraft UUID
# [LEGACY]     content_aircraft_id: str              # Model / livery content UUID
# [LEGACY]     registration: str                     # e.g. "A7-APC"
# [LEGACY]     organization_id: str
# [LEGACY]     status: int                           # 0 = active slot
# [LEGACY]     visibility: int = 1
# [LEGACY]     fleet_rank: int = 0
# [LEGACY]     is_fleet_active_slot: bool = True
# [LEGACY] 
# [LEGACY]     @property
# [LEGACY]     def id(self) -> str:
# [LEGACY]         """Alias for aircraft_id to ensure compatibility with IFAircraft."""
# [LEGACY]         return self.aircraft_id
# [LEGACY] 
# [LEGACY]     # Position telemetry (consolidated from v3 or v2)
# [LEGACY]     is_on_ground: bool = True
# [LEGACY]     latitude: float = 0.0
# [LEGACY]     longitude: float = 0.0
# [LEGACY]     altitude: float = 0.0
# [LEGACY]     speed: float = 0.0                   # Ground speed (kts)
# [LEGACY]     heading: float = 0.0
# [LEGACY]     vertical_speed: float = 0.0
# [LEGACY]     persistence_state: int = int(AircraftPersistenceState.UNKNOWN)
# [LEGACY] 
# [LEGACY]     # v2 Multiplayer Link
# [LEGACY]     is_in_multiplayer: bool = False
# [LEGACY]     v2_flight_id: Optional[str] = None
# [LEGACY]     multiplayer_session_name: Optional[str] = None
# [LEGACY]     multiplayer_callsign: Optional[str] = None
# [LEGACY]     multiplayer_is_connected: Optional[bool] = None
# [LEGACY] 
# [LEGACY]     # Stopped / AP+ detection
# [LEGACY]     is_stopped: bool = False              # True if stopped in air (AP+ TOD or paused)
# [LEGACY]     is_actively_flying: bool = False      # True if airborne and actively in multiplayer
# [LEGACY]     is_parked: bool = False               # True if on the ground
# [LEGACY]     stopped_since: Optional[datetime] = None
# [LEGACY]     stopped_at_tod: bool = False          # True if stopped coordinates came from final breadcrumb
# [LEGACY]     last_pilot_id: Optional[str] = None
# [LEGACY]     last_pilot_username: Optional[str] = None
# [LEGACY]     v3_updated_at: Optional[datetime] = None
# [LEGACY] 
# [LEGACY]     # Optional route and schedule data
# [LEGACY]     route_last_point: Optional[Dict[str, Any]] = None
# [LEGACY]     schedules: List[Any] = field(default_factory=list)
# [LEGACY]     active_schedule: Optional[Any] = None
# [LEGACY]     has_active_routes: bool = False
# [LEGACY] 
# [LEGACY]     @property
# [LEGACY]     def id(self) -> str:
# [LEGACY]         """Alias for aircraft_id to support legacy access patterns."""
# [LEGACY]         return self.aircraft_id
# [LEGACY] 
# [LEGACY]     def __getitem__(self, key: str) -> Any:
# [LEGACY]         """Support dict-style access."""
# [LEGACY]         if hasattr(self, key):
# [LEGACY]             return getattr(self, key)
# [LEGACY]         raise KeyError(key)
# [LEGACY] 
# [LEGACY]     @property
# [LEGACY]     def stopped_duration(self) -> Optional[timedelta]:
# [LEGACY]         """Time elapsed since the aircraft was stopped."""
# [LEGACY]         if not self.stopped_since:
# [LEGACY]             return None
# [LEGACY]         return utcnow() - self.stopped_since
# [LEGACY] 
# [LEGACY]     @property
# [LEGACY]     def stopped_duration_seconds(self) -> Optional[float]:
# [LEGACY]         """Seconds elapsed since the aircraft was stopped."""
# [LEGACY]         duration = self.stopped_duration
# [LEGACY]         return duration.total_seconds() if duration else None
# [LEGACY] 
# [LEGACY]     @property
# [LEGACY]     def formatted_status(self) -> str:
# [LEGACY]         """User-friendly status string."""
# [LEGACY]         if self.is_stopped:
# [LEGACY]             return "STOPPED (Needs Pilot)"
# [LEGACY]         if self.is_actively_flying:
# [LEGACY]             return "IN_FLIGHT (Active Live)"
# [LEGACY]         if self.is_parked:
# [LEGACY]             return "ON_GROUND"
# [LEGACY]         return "UNKNOWN"
# [LEGACY] 
# [LEGACY]     @property
# [LEGACY]     def stopped_display_time(self) -> str:
# [LEGACY]         """Human-readable stopped duration (e.g. '7.0h ago', '42m ago')."""
# [LEGACY]         seconds = self.stopped_duration_seconds
# [LEGACY]         if seconds is None:
# [LEGACY]             return "N/A"
# [LEGACY]         minutes = seconds / 60
# [LEGACY]         if minutes < 120:
# [LEGACY]             return f"{minutes:.0f}m ago"
# [LEGACY]         hours = minutes / 60
# [LEGACY]         if hours < 24:
# [LEGACY]             return f"{hours:.1f}h ago"
# [LEGACY]         days = hours / 24
# [LEGACY]         return f"{days:.1f}d ago"
# [LEGACY] 
# [LEGACY]     def get_coordinates(self) -> Tuple[float, float]:
# [LEGACY]         """Return (latitude, longitude) tuple."""
# [LEGACY]         return (self.latitude, self.longitude)
# [LEGACY] 
# [LEGACY]     def to_position_dict(self) -> Dict[str, Any]:
# [LEGACY]         """Convert state to a position mapping compatible with legacy position parsers."""
# [LEGACY]         return {
# [LEGACY]             "latitude": self.latitude,
# [LEGACY]             "longitude": self.longitude,
# [LEGACY]             "altitude": self.altitude,
# [LEGACY]             "speed": self.speed,
# [LEGACY]             "heading": self.heading,
# [LEGACY]             "verticalSpeed": self.vertical_speed,
# [LEGACY]             "v2_flight_id": self.v2_flight_id,
# [LEGACY]             "state": (
# [LEGACY]                 int(AircraftPersistenceState.STOPPED)
# [LEGACY]                 if self.is_stopped
# [LEGACY]                 else (
# [LEGACY]                     int(AircraftPersistenceState.IN_FLIGHT)
# [LEGACY]                     if self.is_actively_flying
# [LEGACY]                     else self.persistence_state
# [LEGACY]                 )
# [LEGACY]             ),
# [LEGACY]             "is_on_ground": self.is_on_ground,
# [LEGACY]             "last_pilot_id": self.last_pilot_id,
# [LEGACY]             "last_pilot_username": self.last_pilot_username,
# [LEGACY]             "updated_at": (
# [LEGACY]                 self.stopped_since.isoformat()
# [LEGACY]                 if self.stopped_since
# [LEGACY]                 else (self.v3_updated_at.isoformat() if self.v3_updated_at else None)
# [LEGACY]             ),
# [LEGACY]         }
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class LiveFleetSnapshot:
# [LEGACY]     """An immutable-style snapshot of the entire fleet at a given time."""
# [LEGACY] 
# [LEGACY]     aircraft_by_id: Dict[str, LiveAircraftState] = field(default_factory=dict)
# [LEGACY]     aircraft_by_reg: Dict[str, LiveAircraftState] = field(default_factory=dict)
# [LEGACY]     fleet_list: List[Any] = field(default_factory=list)
# [LEGACY]     all_schedules: List[Any] = field(default_factory=list)
# [LEGACY]     schedules_by_aircraft: Dict[str, List[Any]] = field(default_factory=dict)
# [LEGACY]     timestamp: datetime = field(default_factory=utcnow)
# [LEGACY]     refetch_count: int = 0
# [LEGACY]     cache_age_seconds: float = 0.0
# [LEGACY] 
# [LEGACY]     def __len__(self) -> int:
# [LEGACY]         return len(self.aircraft_by_id)
# [LEGACY] 
# [LEGACY]     def __iter__(self):
# [LEGACY]         return iter(self.aircraft_by_id.values())
# [LEGACY] 
# [LEGACY]     def get(self, identifier: str) -> Optional[LiveAircraftState]:
# [LEGACY]         """Look up aircraft by ID or registration (case-insensitive)."""
# [LEGACY]         if not identifier:
# [LEGACY]             return None
# [LEGACY]         # Try ID match
# [LEGACY]         if identifier in self.aircraft_by_id:
# [LEGACY]             return self.aircraft_by_id[identifier]
# [LEGACY]         # Try registration match
# [LEGACY]         norm = identifier.strip().upper()
# [LEGACY]         if norm in self.aircraft_by_reg:
# [LEGACY]             return self.aircraft_by_reg[norm]
# [LEGACY]         # Try registration without hyphens
# [LEGACY]         no_hyphen = norm.replace("-", "")
# [LEGACY]         for reg, state in self.aircraft_by_reg.items():
# [LEGACY]             if reg.replace("-", "") == no_hyphen:
# [LEGACY]                 return state
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     def get_stopped_aircraft(self) -> List[LiveAircraftState]:
# [LEGACY]         """All aircraft currently stopped in the air (requiring a pilot)."""
# [LEGACY]         return [ac for ac in self.aircraft_by_id.values() if ac.is_stopped]
# [LEGACY] 
# [LEGACY]     def get_active_flights(self) -> List[LiveAircraftState]:
# [LEGACY]         """All aircraft currently actively flying in multiplayer."""
# [LEGACY]         return [ac for ac in self.aircraft_by_id.values() if ac.is_actively_flying and ac.is_in_multiplayer]
# [LEGACY] 
# [LEGACY]     def get_parked_aircraft(self) -> List[LiveAircraftState]:
# [LEGACY]         """All aircraft currently on the ground."""
# [LEGACY]         return [ac for ac in self.aircraft_by_id.values() if ac.is_parked]
# [LEGACY] 
# [LEGACY]     def to_positions_dict(self) -> Dict[str, Dict[str, Any]]:
# [LEGACY]         """Return a mapping of aircraft_id -> position dict for all aircraft in the snapshot."""
# [LEGACY]         return {
# [LEGACY]             ac.aircraft_id: ac.to_position_dict()
# [LEGACY]             for ac in self.aircraft_by_id.values()
# [LEGACY]         }
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class LiveFleetService:
# [LEGACY]     """Service that caches and consolidates v3 organization fleet and v2 multiplayer state."""
# [LEGACY] 
# [LEGACY]     def __init__(self, v3_manager, v2_api=None):
# [LEGACY]         self.v3_manager = v3_manager
# [LEGACY]         self.v2_api = v2_api
# [LEGACY] 
# [LEGACY]         # Cache entries
# [LEGACY]         self._fleet_list: Optional[List[IFAircraft]] = None
# [LEGACY]         self._fleet_list_fetched_at: float = 0.0
# [LEGACY] 
# [LEGACY]         self._v3_positions: Dict[str, IFAircraftPosition] = {}
# [LEGACY]         self._v3_position_timestamps: Dict[str, float] = {}
# [LEGACY]         self._v3_positions_fetched_at: float = 0.0
# [LEGACY] 
# [LEGACY]         self._schedules: List[Any] = []
# [LEGACY]         self._schedules_fetched_at: float = 0.0
# [LEGACY] 
# [LEGACY]         self._org_members: Optional[List[Any]] = None
# [LEGACY]         self._org_members_fetched_at: float = 0.0
# [LEGACY]         self._members_forbidden_until: float = 0.0
# [LEGACY] 
# [LEGACY]         self._v2_sessions: List[Dict[str, Any]] = []
# [LEGACY]         self._v2_sessions_fetched_at: float = 0.0
# [LEGACY] 
# [LEGACY]         self._v2_flights: Dict[str, Dict[str, Any]] = {}
# [LEGACY]         self._v2_flights_fetched_at: float = 0.0
# [LEGACY] 
# [LEGACY]         self._v2_routes: Dict[str, Dict[str, Any]] = {}
# [LEGACY]         self._v2_routes_fetched_at: Dict[str, float] = {}
# [LEGACY] 
# [LEGACY]         # Known mapping of aircraft_id -> active/last known v2 flight_id
# [LEGACY]         self._aircraft_flight_ids: Dict[str, str] = {}
# [LEGACY] 
# [LEGACY]         # Cached consolidated snapshot
# [LEGACY]         self._cached_snapshot: Optional[LiveFleetSnapshot] = None
# [LEGACY]         self._snapshot_created_at: float = 0.0
# [LEGACY] 
# [LEGACY]         # Stats & Metrics
# [LEGACY]         self.refetch_count: int = 0
# [LEGACY]         self.cache_hits: int = 0
# [LEGACY]         self.last_refetch_time: Optional[datetime] = None
# [LEGACY]         self.api_call_counts: Dict[str, int] = {
# [LEGACY]             "v3_aircraft": 0,
# [LEGACY]             "v3_schedules": 0,
# [LEGACY]             "v3_positions": 0,
# [LEGACY]             "v3_members": 0,
# [LEGACY]             "v2_sessions": 0,
# [LEGACY]             "v2_flights": 0,
# [LEGACY]             "v2_routes": 0,
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]         self._lock = asyncio.Lock()
# [LEGACY]         self._members_lock = asyncio.Lock()
# [LEGACY] 
# [LEGACY]     def get_cache_stats(self) -> Dict[str, Any]:
# [LEGACY]         """Return current cache usage and refetch statistics."""
# [LEGACY]         return {
# [LEGACY]             "refetch_count": self.refetch_count,
# [LEGACY]             "cache_hits": self.cache_hits,
# [LEGACY]             "last_refetch_time": self.last_refetch_time.isoformat() if self.last_refetch_time else None,
# [LEGACY]             "api_call_counts": self.api_call_counts.copy(),
# [LEGACY]             "cached_aircraft_count": len(self._fleet_list) if self._fleet_list else 0,
# [LEGACY]             "cached_active_flights_count": len(self._v2_flights),
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     def invalidate_cache(self) -> None:
# [LEGACY]         """Clear all cached data to force a fresh fetch on next call."""
# [LEGACY]         self._fleet_list_fetched_at = 0.0
# [LEGACY]         self._v3_positions.clear()
# [LEGACY]         self._v3_position_timestamps.clear()
# [LEGACY]         self._v3_positions_fetched_at = 0.0
# [LEGACY]         self._schedules_fetched_at = 0.0
# [LEGACY]         self._org_members = None
# [LEGACY]         self._org_members_fetched_at = 0.0
# [LEGACY]         self._members_forbidden_until = 0.0
# [LEGACY]         self._v2_sessions_fetched_at = 0.0
# [LEGACY]         self._v2_flights_fetched_at = 0.0
# [LEGACY]         self._v2_routes_fetched_at.clear()
# [LEGACY]         self._cached_snapshot = None
# [LEGACY]         self._snapshot_created_at = 0.0
# [LEGACY] 
# [LEGACY]     async def _get_fleet_list(self, client, org_id: str, force: bool = False) -> List[IFAircraft]:
# [LEGACY]         now = time.monotonic()
# [LEGACY]         if not force and self._fleet_list is not None and (now - self._fleet_list_fetched_at < TTL_ORGANIZATION_AIRCRAFT):
# [LEGACY]             return self._fleet_list
# [LEGACY] 
# [LEGACY]         self.api_call_counts["v3_aircraft"] += 1
# [LEGACY]         fleet = await client.list_organization_aircraft(org_id)
# [LEGACY]         self._fleet_list = fleet or []
# [LEGACY]         self._fleet_list_fetched_at = now
# [LEGACY]         return self._fleet_list
# [LEGACY] 
# [LEGACY]     async def _get_v3_positions(self, client, fleet: List[IFAircraft], force: bool = False) -> Dict[str, IFAircraftPosition]:
# [LEGACY]         now = time.monotonic()
# [LEGACY]         if not force and self._v3_positions and (now - self._v3_positions_fetched_at < TTL_AIRCRAFT_POSITIONS):
# [LEGACY]             return self._v3_positions
# [LEGACY] 
# [LEGACY]         # Discard any stale entries past the 1-hour IF API ceiling.
# [LEGACY]         for stale_id in [
# [LEGACY]             aid for aid, ts in self._v3_position_timestamps.items()
# [LEGACY]             if now - ts >= MAX_CACHE_EXPIRY_SECONDS
# [LEGACY]         ]:
# [LEGACY]             self._v3_positions.pop(stale_id, None)
# [LEGACY]             self._v3_position_timestamps.pop(stale_id, None)
# [LEGACY] 
# [LEGACY]         sem = asyncio.Semaphore(4)
# [LEGACY]         rate_limited = False
# [LEGACY] 
# [LEGACY]         async def _fetch_one(ac_id: str):
# [LEGACY]             nonlocal rate_limited
# [LEGACY]             if rate_limited:
# [LEGACY]                 return ac_id, None
# [LEGACY]             async with sem:
# [LEGACY]                 if rate_limited:
# [LEGACY]                     return ac_id, None
# [LEGACY]                 try:
# [LEGACY]                     self.api_call_counts["v3_positions"] += 1
# [LEGACY]                     return ac_id, await client.get_aircraft_position(ac_id)
# [LEGACY]                 except IFLiveRateLimitError as e:
# [LEGACY]                     rate_limited = True
# [LEGACY]                     log.warning("Rate limited fetching v3 position for %s (%s); preserving <1h cached positions.", ac_id, e)
# [LEGACY]                     return ac_id, None
# [LEGACY]                 except Exception as e:
# [LEGACY]                     log.debug("Could not fetch v3 position for %s: %s", ac_id, e)
# [LEGACY]                     return ac_id, None
# [LEGACY] 
# [LEGACY]         fleet_ids = [str(ac.id) for ac in fleet]
# [LEGACY]         results = await asyncio.gather(*(_fetch_one(aid) for aid in fleet_ids))
# [LEGACY]         fetch_now = time.monotonic()
# [LEGACY] 
# [LEGACY]         merged: Dict[str, IFAircraftPosition] = {}
# [LEGACY]         for aid, pos in results:
# [LEGACY]             if pos is not None:
# [LEGACY]                 merged[aid] = pos
# [LEGACY]                 self._v3_position_timestamps[aid] = fetch_now
# [LEGACY]             elif aid in self._v3_positions:
# [LEGACY]                 prev_ts = self._v3_position_timestamps.get(aid, 0.0)
# [LEGACY]                 if fetch_now - prev_ts < MAX_CACHE_EXPIRY_SECONDS:
# [LEGACY]                     merged[aid] = self._v3_positions[aid]
# [LEGACY] 
# [LEGACY]         self._v3_positions = merged
# [LEGACY]         self._v3_positions_fetched_at = fetch_now
# [LEGACY]         return self._v3_positions
# [LEGACY] 
# [LEGACY]     async def _get_organization_schedules(self, client, org_id: str, force: bool = False) -> List[Any]:
# [LEGACY]         now = time.monotonic()
# [LEGACY]         if not force and self._schedules and (now - self._schedules_fetched_at < TTL_ORGANIZATION_SCHEDULES):
# [LEGACY]             return self._schedules
# [LEGACY] 
# [LEGACY]         schedules = []
# [LEGACY]         page_number = 1
# [LEGACY]         total_pages = 1
# [LEGACY]         while page_number <= total_pages:
# [LEGACY]             self.api_call_counts["v3_schedules"] += 1
# [LEGACY]             page = await client.list_organization_schedules(
# [LEGACY]                 org_id, page=page_number, page_size=100
# [LEGACY]             )
# [LEGACY]             if page is None or not hasattr(page, "items"):
# [LEGACY]                 raise RuntimeError("Infinite Flight returned an invalid schedule page")
# [LEGACY]             schedules.extend(page.items or [])
# [LEGACY]             total_pages = max(1, int(page.total_pages or 1))
# [LEGACY]             page_number += 1
# [LEGACY] 
# [LEGACY]         self._schedules = schedules
# [LEGACY]         self._schedules_fetched_at = now
# [LEGACY]         return self._schedules
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def _normalize_org_member(member: Any) -> Optional[Dict[str, Any]]:
# [LEGACY]         """Extract normalized user_id, username, role, and active_lifts from a member entry."""
# [LEGACY]         if isinstance(member, dict):
# [LEGACY]             user_id = member.get("userId") or member.get("user_id")
# [LEGACY]             username = member.get("username")
# [LEGACY]             role = member.get("role", 0)
# [LEGACY]             raw_lifts = member.get("activeLifts")
# [LEGACY]             if raw_lifts is None:
# [LEGACY]                 raw_lifts = member.get("active_lifts", 0)
# [LEGACY]         else:
# [LEGACY]             user_id = getattr(member, "user_id", None) or getattr(member, "userId", None)
# [LEGACY]             username = getattr(member, "username", None)
# [LEGACY]             role = getattr(member, "role", 0)
# [LEGACY]             raw_lifts = getattr(member, "active_lifts", None)
# [LEGACY]             if raw_lifts is None:
# [LEGACY]                 raw_lifts = getattr(member, "activeLifts", 0)
# [LEGACY] 
# [LEGACY]         uid = str(user_id or "").strip()
# [LEGACY]         if not uid:
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             active_lifts = int(raw_lifts or 0)
# [LEGACY]         except (TypeError, ValueError):
# [LEGACY]             active_lifts = 0
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             role_int = int(role if role is not None else 0)
# [LEGACY]         except (TypeError, ValueError):
# [LEGACY]             role_int = 0
# [LEGACY] 
# [LEGACY]         clean_username = str(username).strip() if username else None
# [LEGACY]         return {
# [LEGACY]             "user_id": uid,
# [LEGACY]             "username": clean_username,
# [LEGACY]             "role": role_int,
# [LEGACY]             "active_lifts": max(0, active_lifts),
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     @classmethod
# [LEGACY]     def _index_org_members(
# [LEGACY]         cls, members: List[Any]
# [LEGACY]     ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], int]:
# [LEGACY]         """Build case-insensitive lookup maps by IF user_id and username."""
# [LEGACY]         by_user_id: Dict[str, Dict[str, Any]] = {}
# [LEGACY]         by_username: Dict[str, Dict[str, Any]] = {}
# [LEGACY]         members_with_lifts = 0
# [LEGACY]         for member in members or []:
# [LEGACY]             info = cls._normalize_org_member(member)
# [LEGACY]             if not info:
# [LEGACY]                 continue
# [LEGACY]             by_user_id[info["user_id"].lower()] = info
# [LEGACY]             if info["username"]:
# [LEGACY]                 by_username[info["username"].lower()] = info
# [LEGACY]             if info["active_lifts"] > 0:
# [LEGACY]                 members_with_lifts += 1
# [LEGACY]         return by_user_id, by_username, members_with_lifts
# [LEGACY] 
# [LEGACY]     def _get_cached_org_members_locked(
# [LEGACY]         self, now: float, force: bool = False
# [LEGACY]     ) -> Tuple[Optional[List[Any]], Optional[float]]:
# [LEGACY]         """Return cached org members if within 15m TTL, discarding entries past 1h max age."""
# [LEGACY]         age = (now - self._org_members_fetched_at) if self._org_members_fetched_at > 0 else None
# [LEGACY]         if self._org_members is not None and age is not None and age >= MAX_CACHE_EXPIRY_SECONDS:
# [LEGACY]             log.info(
# [LEGACY]                 "[LIFTS-CACHE] Discarding org members cache after %.1fs (>= %.0fs max TTL)",
# [LEGACY]                 age,
# [LEGACY]                 MAX_CACHE_EXPIRY_SECONDS,
# [LEGACY]             )
# [LEGACY]             self._org_members = None
# [LEGACY]             self._org_members_fetched_at = 0.0
# [LEGACY]             return None, None
# [LEGACY] 
# [LEGACY]         if (
# [LEGACY]             not force
# [LEGACY]             and self._org_members is not None
# [LEGACY]             and age is not None
# [LEGACY]             and age < TTL_ORGANIZATION_MEMBERS
# [LEGACY]         ):
# [LEGACY]             return self._org_members, age
# [LEGACY] 
# [LEGACY]         return None, age
# [LEGACY] 
# [LEGACY]     def _record_org_members_locked(self, members: Any, source: str, org_id: str) -> List[Any]:
# [LEGACY]         """Store refreshed org members in the 15-minute RAM cache and log summary."""
# [LEGACY]         self._org_members = members if isinstance(members, list) else []
# [LEGACY]         self._org_members_fetched_at = time.monotonic()
# [LEGACY]         self._members_forbidden_until = 0.0
# [LEGACY]         by_uid, _, lifts_count = self._index_org_members(self._org_members)
# [LEGACY]         log.info(
# [LEGACY]             "[LIFTS-CACHE] Refreshed org %s members (%s): total_members=%d, members_with_active_lifts=%d, ttl=%.0fs",
# [LEGACY]             org_id,
# [LEGACY]             source,
# [LEGACY]             len(by_uid),
# [LEGACY]             lifts_count,
# [LEGACY]             TTL_ORGANIZATION_MEMBERS,
# [LEGACY]         )
# [LEGACY]         return self._org_members
# [LEGACY] 
# [LEGACY]     async def get_organization_members_lifts(
# [LEGACY]         self,
# [LEGACY]         organization_id: Optional[str] = None,
# [LEGACY]         force_refresh: bool = False,
# [LEGACY]         pilot_id: int = 1,
# [LEGACY]     ) -> Dict[str, Any]:
# [LEGACY]         """Return cached organization members indexed by IF user_id and username for lift checks.
# [LEGACY] 
# [LEGACY]         Uses a 15-minute TTL cache (TTL_ORGANIZATION_MEMBERS = 900s) and discards entries
# [LEGACY]         older than 1 hour (MAX_CACHE_EXPIRY_SECONDS = 3600s) per IF API rules.
# [LEGACY]         """
# [LEGACY]         org_id = (organization_id or os.getenv("IF_ORGANIZATION_ID", "")).strip()
# [LEGACY]         if not org_id:
# [LEGACY]             return {
# [LEGACY]                 "success": False,
# [LEGACY]                 "cache_hit": False,
# [LEGACY]                 "cache_age_seconds": None,
# [LEGACY]                 "ttl_seconds": TTL_ORGANIZATION_MEMBERS,
# [LEGACY]                 "total_members": 0,
# [LEGACY]                 "members_with_lifts": 0,
# [LEGACY]                 "by_user_id": {},
# [LEGACY]                 "by_username": {},
# [LEGACY]                 "stale_fallback": False,
# [LEGACY]                 "error": "IF_ORGANIZATION_ID is not configured.",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         async with self._members_lock:
# [LEGACY]             now = time.monotonic()
# [LEGACY]             cached, age = self._get_cached_org_members_locked(now, force=force_refresh)
# [LEGACY]             if cached is not None:
# [LEGACY]                 by_uid, by_uname, lifts_count = self._index_org_members(cached)
# [LEGACY]                 log.info(
# [LEGACY]                     "[LIFTS-CACHE] Cache HIT for org %s: members=%d, members_with_active_lifts=%d, age=%.1fs/%.0fs (next refresh in %.1fs)",
# [LEGACY]                     org_id,
# [LEGACY]                     len(by_uid),
# [LEGACY]                     lifts_count,
# [LEGACY]                     age,
# [LEGACY]                     TTL_ORGANIZATION_MEMBERS,
# [LEGACY]                     max(0.0, TTL_ORGANIZATION_MEMBERS - (age or 0.0)),
# [LEGACY]                 )
# [LEGACY]                 return {
# [LEGACY]                     "success": True,
# [LEGACY]                     "cache_hit": True,
# [LEGACY]                     "cache_age_seconds": age,
# [LEGACY]                     "ttl_seconds": TTL_ORGANIZATION_MEMBERS,
# [LEGACY]                     "total_members": len(by_uid),
# [LEGACY]                     "members_with_lifts": lifts_count,
# [LEGACY]                     "by_user_id": by_uid,
# [LEGACY]                     "by_username": by_uname,
# [LEGACY]                     "stale_fallback": False,
# [LEGACY]                     "error": None,
# [LEGACY]                 }
# [LEGACY] 
# [LEGACY]             log.info(
# [LEGACY]                 "[LIFTS-CACHE] Cache MISS for org %s (force=%s, prev_age=%s) -> querying /live/organizations/%s/members",
# [LEGACY]                 org_id,
# [LEGACY]                 force_refresh,
# [LEGACY]                 f"{age:.1f}s" if age is not None else "none",
# [LEGACY]                 org_id,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             try:
# [LEGACY]                 async with await self.v3_manager.get_client(pilot_id) as client:
# [LEGACY]                     if not hasattr(client, "list_organization_members"):
# [LEGACY]                         raise RuntimeError("IF Live client does not support list_organization_members")
# [LEGACY]                     self.api_call_counts["v3_members"] += 1
# [LEGACY]                     raw_members = await client.list_organization_members(org_id)
# [LEGACY] 
# [LEGACY]                 members = self._record_org_members_locked(raw_members, source="lifts_lookup", org_id=org_id)
# [LEGACY]                 by_uid, by_uname, lifts_count = self._index_org_members(members)
# [LEGACY]                 return {
# [LEGACY]                     "success": True,
# [LEGACY]                     "cache_hit": False,
# [LEGACY]                     "cache_age_seconds": 0.0,
# [LEGACY]                     "ttl_seconds": TTL_ORGANIZATION_MEMBERS,
# [LEGACY]                     "total_members": len(by_uid),
# [LEGACY]                     "members_with_lifts": lifts_count,
# [LEGACY]                     "by_user_id": by_uid,
# [LEGACY]                     "by_username": by_uname,
# [LEGACY]                     "stale_fallback": False,
# [LEGACY]                     "error": None,
# [LEGACY]                 }
# [LEGACY]             except Exception as exc:
# [LEGACY]                 log.warning(
# [LEGACY]                     "[LIFTS-CACHE] Failed to fetch org %s members from IF v3 API: %s",
# [LEGACY]                     org_id,
# [LEGACY]                     exc,
# [LEGACY]                 )
# [LEGACY]                 if (
# [LEGACY]                     self._org_members is not None
# [LEGACY]                     and age is not None
# [LEGACY]                     and age < MAX_CACHE_EXPIRY_SECONDS
# [LEGACY]                     and not isinstance(exc, (IFLiveAuthError, IFLiveForbiddenError))
# [LEGACY]                 ):
# [LEGACY]                     by_uid, by_uname, lifts_count = self._index_org_members(self._org_members)
# [LEGACY]                     log.warning(
# [LEGACY]                         "[LIFTS-CACHE] Serving stale (<1h) org %s members cache after transient error (age=%.1fs, members=%d)",
# [LEGACY]                         org_id,
# [LEGACY]                         age,
# [LEGACY]                         len(by_uid),
# [LEGACY]                     )
# [LEGACY]                     return {
# [LEGACY]                         "success": True,
# [LEGACY]                         "cache_hit": True,
# [LEGACY]                         "cache_age_seconds": age,
# [LEGACY]                         "ttl_seconds": TTL_ORGANIZATION_MEMBERS,
# [LEGACY]                         "total_members": len(by_uid),
# [LEGACY]                         "members_with_lifts": lifts_count,
# [LEGACY]                         "by_user_id": by_uid,
# [LEGACY]                         "by_username": by_uname,
# [LEGACY]                         "stale_fallback": True,
# [LEGACY]                         "error": str(exc),
# [LEGACY]                     }
# [LEGACY] 
# [LEGACY]                 return {
# [LEGACY]                     "success": False,
# [LEGACY]                     "cache_hit": False,
# [LEGACY]                     "cache_age_seconds": age,
# [LEGACY]                     "ttl_seconds": TTL_ORGANIZATION_MEMBERS,
# [LEGACY]                     "total_members": 0,
# [LEGACY]                     "members_with_lifts": 0,
# [LEGACY]                     "by_user_id": {},
# [LEGACY]                     "by_username": {},
# [LEGACY]                     "stale_fallback": False,
# [LEGACY]                     "error": str(exc),
# [LEGACY]                 }
# [LEGACY] 
# [LEGACY]     async def _get_organization_members(self, client, org_id: str, force: bool = False) -> List[Any]:
# [LEGACY]         async with self._members_lock:
# [LEGACY]             return await self._get_organization_members_unlocked(client, org_id, force=force)
# [LEGACY] 
# [LEGACY]     async def _get_organization_members_unlocked(self, client, org_id: str, force: bool = False) -> List[Any]:
# [LEGACY]         now = time.monotonic()
# [LEGACY]         if not force and now < self._members_forbidden_until:
# [LEGACY]             return []
# [LEGACY]         cached, age = self._get_cached_org_members_locked(now, force=force)
# [LEGACY]         if cached is not None:
# [LEGACY]             return self._org_members
# [LEGACY] 
# [LEGACY]         if hasattr(client, "list_organization_members"):
# [LEGACY]             try:
# [LEGACY]                 self.api_call_counts["v3_members"] += 1
# [LEGACY]                 members = await client.list_organization_members(org_id)
# [LEGACY]                 if isinstance(members, list):
# [LEGACY]                     self._org_members = members
# [LEGACY]                 else:
# [LEGACY]                     self._org_members = []
# [LEGACY]                 self._record_org_members_locked(self._org_members, source="fleet_sync", org_id=org_id)
# [LEGACY]                 return self._org_members
# [LEGACY]             except Exception as e:
# [LEGACY]                 log.warning("Could not fetch organization members: %s", e)
# [LEGACY]                 if isinstance(e, IFLiveForbiddenError):
# [LEGACY]                     self._members_forbidden_until = time.monotonic() + TTL_ORGANIZATION_MEMBERS
# [LEGACY]                 if (
# [LEGACY]                     isinstance(e, (IFLiveAuthError, IFLiveForbiddenError))
# [LEGACY]                     or age is None
# [LEGACY]                     or age >= MAX_CACHE_EXPIRY_SECONDS
# [LEGACY]                 ):
# [LEGACY]                     return []
# [LEGACY]                 return self._org_members or []
# [LEGACY]         return self._org_members or []
# [LEGACY] 
# [LEGACY]     async def _get_v2_active_flights(self, force: bool = False) -> Dict[str, Dict[str, Any]]:
# [LEGACY]         if not self.v2_api:
# [LEGACY]             return {}
# [LEGACY] 
# [LEGACY]         now = time.monotonic()
# [LEGACY]         if not force and self._v2_flights and (now - self._v2_flights_fetched_at < TTL_FLIGHTS_SECONDS):
# [LEGACY]             return self._v2_flights
# [LEGACY] 
# [LEGACY]         # 1. Sessions check (10 min TTL)
# [LEGACY]         if force or not self._v2_sessions or (now - self._v2_sessions_fetched_at >= TTL_SESSIONS_SECONDS):
# [LEGACY]             try:
# [LEGACY]                 self.api_call_counts["v2_sessions"] += 1
# [LEGACY]                 resp = await self.v2_api.get_sessions()
# [LEGACY]                 self._v2_sessions = resp.get("result", []) if resp else []
# [LEGACY]                 self._v2_sessions_fetched_at = now
# [LEGACY]             except Exception as e:
# [LEGACY]                 log.warning("Could not fetch v2 sessions: %s", e)
# [LEGACY] 
# [LEGACY]         # 2. Query flights across sessions (20s TTL)
# [LEGACY]         flights_map: Dict[str, Dict[str, Any]] = {}
# [LEGACY]         for session in self._v2_sessions:
# [LEGACY]             sid = session.get("id")
# [LEGACY]             sname = session.get("name", "Unknown")
# [LEGACY]             if not sid:
# [LEGACY]                 continue
# [LEGACY]             try:
# [LEGACY]                 self.api_call_counts["v2_flights"] += 1
# [LEGACY]                 resp = await self.v2_api.get_flights(sid)
# [LEGACY]                 for f in resp.get("result", []) if resp else []:
# [LEGACY]                     fid = f.get("flightId")
# [LEGACY]                     if fid:
# [LEGACY]                         f["session_name"] = sname
# [LEGACY]                         flights_map[fid] = f
# [LEGACY]             except Exception as e:
# [LEGACY]                 log.debug("Could not fetch flights for session %s: %s", sname, e)
# [LEGACY] 
# [LEGACY]         self._v2_flights = flights_map
# [LEGACY]         self._v2_flights_fetched_at = now
# [LEGACY]         return self._v2_flights
# [LEGACY] 
# [LEGACY]     async def _resolve_flight_id_for_aircraft(
# [LEGACY]         self,
# [LEGACY]         client: Any,
# [LEGACY]         aircraft_id: str,
# [LEGACY]         pilot_user_id: Optional[str] = None,
# [LEGACY]     ) -> Optional[str]:
# [LEGACY]         # 1. In-memory cache from active or recent multiplayer detection
# [LEGACY]         cached = self._aircraft_flight_ids.get(aircraft_id)
# [LEGACY]         if cached:
# [LEGACY]             return cached
# [LEGACY] 
# [LEGACY]         # 2. Check organization flight history for this aircraft
# [LEGACY]         if hasattr(client, "list_aircraft_flights"):
# [LEGACY]             try:
# [LEGACY]                 page = await client.list_aircraft_flights(aircraft_id, page=1, page_size=1)
# [LEGACY]                 items = (
# [LEGACY]                     getattr(page, "items", None)
# [LEGACY]                     or (page.get("items") if isinstance(page, dict) else None)
# [LEGACY]                     or []
# [LEGACY]                 )
# [LEGACY]                 if items:
# [LEGACY]                     f = items[0]
# [LEGACY]                     fid = str(
# [LEGACY]                         f.get("id")
# [LEGACY]                         if isinstance(f, dict)
# [LEGACY]                         else getattr(f, "id", None)
# [LEGACY]                         or (f.get("flightId") if isinstance(f, dict) else getattr(f, "flightId", None))
# [LEGACY]                         or ""
# [LEGACY]                     ).strip()
# [LEGACY]                     if fid:
# [LEGACY]                         self._aircraft_flight_ids[aircraft_id] = fid
# [LEGACY]                         return fid
# [LEGACY]             except Exception as e:
# [LEGACY]                 log.debug("Could not resolve flight_id from list_aircraft_flights for %s: %s", aircraft_id, e)
# [LEGACY] 
# [LEGACY]         # 3. Check pilot's recent flights via public v2 API
# [LEGACY]         if pilot_user_id and self.v2_api:
# [LEGACY]             try:
# [LEGACY]                 resp = None
# [LEGACY]                 if hasattr(self.v2_api, "get_user_flights"):
# [LEGACY]                     resp = await self.v2_api.get_user_flights(pilot_user_id)
# [LEGACY]                 elif hasattr(self.v2_api, "get_user_flights_page"):
# [LEGACY]                     resp = await self.v2_api.get_user_flights_page(pilot_user_id)
# [LEGACY]                 if isinstance(resp, dict):
# [LEGACY]                     res = resp.get("result")
# [LEGACY]                     data = res.get("data") if isinstance(res, dict) else res
# [LEGACY]                     if isinstance(data, list) and data:
# [LEGACY]                         f = data[0]
# [LEGACY]                         fid = str(f.get("id") or f.get("flightId") or "").strip()
# [LEGACY]                         if fid:
# [LEGACY]                             self._aircraft_flight_ids[aircraft_id] = fid
# [LEGACY]                             return fid
# [LEGACY]             except Exception as e:
# [LEGACY]                 log.debug("Could not resolve flight_id from get_user_flights for %s: %s", pilot_user_id, e)
# [LEGACY] 
# [LEGACY]         # Fallback to aircraft_id directly in case test mocks or legacy setups used it
# [LEGACY]         return aircraft_id
# [LEGACY] 
# [LEGACY]     async def _get_v2_last_route_point(self, flight_id: str, force: bool = False) -> Optional[Dict[str, Any]]:
# [LEGACY]         if not self.v2_api or not flight_id:
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         now = time.monotonic()
# [LEGACY]         fetched_at = self._v2_routes_fetched_at.get(flight_id, 0.0)
# [LEGACY]         if not force and flight_id in self._v2_routes and (now - fetched_at < TTL_ROUTES_SECONDS):
# [LEGACY]             return self._v2_routes[flight_id]
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             self.api_call_counts["v2_routes"] += 1
# [LEGACY]             resp = await self.v2_api.get_flight_route(flight_id)
# [LEGACY]             points = resp.get("result", []) if resp else []
# [LEGACY]             last_pt = points[-1] if points else None
# [LEGACY]             self._v2_routes[flight_id] = last_pt
# [LEGACY]             self._v2_routes_fetched_at[flight_id] = now
# [LEGACY]             return last_pt
# [LEGACY]         except Exception as e:
# [LEGACY]             log.debug("Could not fetch v2 route for flight %s: %s", flight_id, e)
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]     async def get_live_fleet(
# [LEGACY]         self,
# [LEGACY]         organization_id: Optional[str] = None,
# [LEGACY]         force_refresh: bool = False,
# [LEGACY]         pilot_id: int = 1,
# [LEGACY]     ) -> LiveFleetSnapshot:
# [LEGACY]         """Fetch or return cached snapshot of the organization's fleet states."""
# [LEGACY]         now = time.monotonic()
# [LEGACY]         org_id = organization_id or os.getenv("IF_ORGANIZATION_ID", "").strip()
# [LEGACY]         if not org_id:
# [LEGACY]             raise ValueError("IF_ORGANIZATION_ID is not configured.")
# [LEGACY] 
# [LEGACY]         # Check snapshot cache (TTL matching individual position freshness)
# [LEGACY]         if not force_refresh and self._cached_snapshot is not None:
# [LEGACY]             cache_age = now - self._snapshot_created_at
# [LEGACY]             if cache_age < TTL_AIRCRAFT_POSITIONS:
# [LEGACY]                 self.cache_hits += 1
# [LEGACY]                 self._cached_snapshot.cache_age_seconds = cache_age
# [LEGACY]                 return self._cached_snapshot
# [LEGACY] 
# [LEGACY]         async with self._lock:
# [LEGACY]             # Double check after acquiring lock
# [LEGACY]             if not force_refresh and self._cached_snapshot is not None:
# [LEGACY]                 cache_age = time.monotonic() - self._snapshot_created_at
# [LEGACY]                 if cache_age < TTL_AIRCRAFT_POSITIONS:
# [LEGACY]                     self.cache_hits += 1
# [LEGACY]                     self._cached_snapshot.cache_age_seconds = cache_age
# [LEGACY]                     return self._cached_snapshot
# [LEGACY] 
# [LEGACY]             async with await self.v3_manager.get_client(pilot_id) as client:
# [LEGACY]                 fleet = await self._get_fleet_list(client, org_id, force=force_refresh)
# [LEGACY]                 v3_positions = await self._get_v3_positions(client, fleet, force=force_refresh)
# [LEGACY]                 schedules_list = await self._get_organization_schedules(client, org_id, force=force_refresh)
# [LEGACY]                 v2_flights = await self._get_v2_active_flights(force=force_refresh)
# [LEGACY] 
# [LEGACY]                 # Group schedules by aircraft and sort by sequence
# [LEGACY]                 schedules_by_aircraft: Dict[str, List[Any]] = {}
# [LEGACY]                 for schedule in schedules_list:
# [LEGACY]                     ac_uuid = str(
# [LEGACY]                         schedule.get("aircraft_id")
# [LEGACY]                         if isinstance(schedule, dict)
# [LEGACY]                         else getattr(schedule, "aircraft_id", "")
# [LEGACY]                     )
# [LEGACY]                     if ac_uuid:
# [LEGACY]                         schedules_by_aircraft.setdefault(ac_uuid, []).append(schedule)
# [LEGACY] 
# [LEGACY]                 def _get_seq(sch):
# [LEGACY]                     try:
# [LEGACY]                         return int(sch.get("sequence", 0) if isinstance(sch, dict) else getattr(sch, "sequence", 0))
# [LEGACY]                     except (TypeError, ValueError):
# [LEGACY]                         return 0
# [LEGACY] 
# [LEGACY]                 for aid, sch_list in schedules_by_aircraft.items():
# [LEGACY]                     sch_list.sort(key=_get_seq)
# [LEGACY] 
# [LEGACY]                 # Build lookup indexes for matching v2 multiplayer flights to organization aircraft
# [LEGACY]                 v2_by_user: Dict[str, List[Dict[str, Any]]] = {}
# [LEGACY]                 v2_by_callsign: Dict[str, List[Dict[str, Any]]] = {}
# [LEGACY]                 for f in v2_flights.values() if isinstance(v2_flights, dict) else []:
# [LEGACY]                     if isinstance(f, dict):
# [LEGACY]                         uid = str(f.get("userId") or "").strip()
# [LEGACY]                         if uid:
# [LEGACY]                             v2_by_user.setdefault(uid, []).append(f)
# [LEGACY]                         raw_cs = str(f.get("callsign") or "").strip()
# [LEGACY]                         for tok in clean_callsign_tokens(raw_cs):
# [LEGACY]                             v2_by_callsign.setdefault(tok, []).append(f)
# [LEGACY] 
# [LEGACY]                 # Precompute known organization user IDs
# [LEGACY]                 known_org_uids: Set[str] = set()
# [LEGACY]                 org_members = await self._get_organization_members(client, org_id, force=force_refresh)
# [LEGACY]                 if isinstance(org_members, list):
# [LEGACY]                     for m in org_members:
# [LEGACY]                         uid = str(getattr(m, "user_id", None) or (m.get("userId") if isinstance(m, dict) else "") or "").strip()
# [LEGACY]                         if uid:
# [LEGACY]                             known_org_uids.add(uid)
# [LEGACY]                 for sch in schedules_list:
# [LEGACY]                     crew_list = getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])
# [LEGACY]                     for member in crew_list:
# [LEGACY]                         m_uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
# [LEGACY]                         if m_uid:
# [LEGACY]                             known_org_uids.add(m_uid)
# [LEGACY]                 for pos in v3_positions.values():
# [LEGACY]                     if pos and pos.last_pilot_id:
# [LEGACY]                         p_uid = str(pos.last_pilot_id).strip()
# [LEGACY]                         if p_uid:
# [LEGACY]                             known_org_uids.add(p_uid)
# [LEGACY] 
# [LEGACY]                 matched_v2_by_aircraft: Dict[str, Dict[str, Any]] = {}
# [LEGACY]                 claimed_v2_flight_ids: Set[str] = set()
# [LEGACY] 
# [LEGACY]                 # Pass 1: Direct registration or active schedule callsign matches (exclusive)
# [LEGACY]                 for ac in fleet:
# [LEGACY]                     ac_id = str(ac.id)
# [LEGACY]                     reg = str(ac.registration or "Unknown").strip().upper()
# [LEGACY]                     reg_tokens = clean_callsign_tokens(reg)
# [LEGACY]                     pos = v3_positions.get(ac_id)
# [LEGACY]                     ac_last_pilot_uid = str(pos.last_pilot_id).strip() if (pos and pos.last_pilot_id) else None
# [LEGACY] 
# [LEGACY]                     ac_crew_uids: Set[str] = set()
# [LEGACY]                     for sch in schedules_by_aircraft.get(ac_id, []):
# [LEGACY]                         crew_list = getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])
# [LEGACY]                         for member in crew_list:
# [LEGACY]                             m_uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
# [LEGACY]                             if m_uid:
# [LEGACY]                                 ac_crew_uids.add(m_uid)
# [LEGACY] 
# [LEGACY]                     ac_assigned_uids = set(ac_crew_uids)
# [LEGACY]                     if not ac_assigned_uids and ac_last_pilot_uid:
# [LEGACY]                         ac_assigned_uids.add(ac_last_pilot_uid)
# [LEGACY] 
# [LEGACY]                     flight = None
# [LEGACY]                     ac_content_id = str(ac.aircraft_id or "").strip()
# [LEGACY]                     for token in reg_tokens:
# [LEGACY]                         for cand in v2_by_callsign.get(token, []):
# [LEGACY]                             cand_id = cand.get("flightId")
# [LEGACY]                             if not cand_id or cand_id in claimed_v2_flight_ids:
# [LEGACY]                                 continue
# [LEGACY]                             cand_ac_type = str(cand.get("aircraftId") or "").strip()
# [LEGACY]                             if cand_ac_type and ac_content_id and cand_ac_type != ac_content_id:
# [LEGACY]                                 continue
# [LEGACY]                             cand_uid = str(cand.get("userId") or "").strip()
# [LEGACY]                             if ac_assigned_uids and cand_uid not in ac_assigned_uids:
# [LEGACY]                                 continue
# [LEGACY]                             if known_org_uids and cand_uid not in known_org_uids:
# [LEGACY]                                 continue
# [LEGACY]                             flight = cand
# [LEGACY]                             break
# [LEGACY]                         if flight:
# [LEGACY]                             break
# [LEGACY] 
# [LEGACY]                     if flight:
# [LEGACY]                         matched_v2_by_aircraft[ac_id] = flight
# [LEGACY]                         claimed_v2_flight_ids.add(flight["flightId"])
# [LEGACY]                         continue
# [LEGACY] 
# [LEGACY]                     for sch in schedules_by_aircraft.get(ac_id, []):
# [LEGACY]                         sch_raw = sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "") or ""
# [LEGACY]                         sch_tokens = clean_callsign_tokens(sch_raw)
# [LEGACY]                         sch_crew_uids: Set[str] = set()
# [LEGACY]                         crew_list = getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])
# [LEGACY]                         for member in crew_list:
# [LEGACY]                             m_uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
# [LEGACY]                             if m_uid:
# [LEGACY]                                 sch_crew_uids.add(m_uid)
# [LEGACY] 
# [LEGACY]                         matched_sch_flight = None
# [LEGACY]                         for tok in sch_tokens:
# [LEGACY]                             for cand in v2_by_callsign.get(tok, []):
# [LEGACY]                                 cand_id = cand.get("flightId")
# [LEGACY]                                 if not cand_id or cand_id in claimed_v2_flight_ids:
# [LEGACY]                                     continue
# [LEGACY]                                 cand_ac_type = str(cand.get("aircraftId") or "").strip()
# [LEGACY]                                 if cand_ac_type and ac_content_id and cand_ac_type != ac_content_id:
# [LEGACY]                                     continue
# [LEGACY]                                 cand_uid = str(cand.get("userId") or "").strip()
# [LEGACY]                                 # If the schedule is crewed, candidate MUST be the assigned crew member!
# [LEGACY]                                 if sch_crew_uids and cand_uid not in sch_crew_uids:
# [LEGACY]                                     continue
# [LEGACY]                                 # If the aircraft has assigned crew, candidate MUST be associated with this aircraft
# [LEGACY]                                 if ac_assigned_uids and cand_uid not in ac_assigned_uids:
# [LEGACY]                                     continue
# [LEGACY]                                 # In all cases, candidate must be a known org member
# [LEGACY]                                 if known_org_uids and cand_uid not in known_org_uids:
# [LEGACY]                                     continue
# [LEGACY]                                 matched_sch_flight = cand
# [LEGACY]                                 break
# [LEGACY]                             if matched_sch_flight:
# [LEGACY]                                 break
# [LEGACY] 
# [LEGACY]                         if matched_sch_flight:
# [LEGACY]                             matched_v2_by_aircraft[ac_id] = matched_sch_flight
# [LEGACY]                             claimed_v2_flight_ids.add(matched_sch_flight["flightId"])
# [LEGACY]                             break
# [LEGACY] 
# [LEGACY]                 # Pass 2: Pilot User ID matches (for pilots who fly without matching callsign)
# [LEGACY]                 # Evaluates all candidate aircraft for each unclaimed flight and assigns the flight
# [LEGACY]                 # to the aircraft that best matches the aircraft model, flight phase, and route.
# [LEGACY]                 unclaimed_flights = [
# [LEGACY]                     f for f in (v2_flights.values() if isinstance(v2_flights, dict) else [])
# [LEGACY]                     if isinstance(f, dict) and f.get("flightId") and f.get("flightId") not in claimed_v2_flight_ids
# [LEGACY]                 ]
# [LEGACY] 
# [LEGACY]                 # Precompute pilot UIDs for each unmatched aircraft
# [LEGACY]                 unmatched_ac = [ac for ac in fleet if str(ac.id) not in matched_v2_by_aircraft]
# [LEGACY]                 ac_pilot_map: Dict[str, Set[str]] = {}
# [LEGACY]                 for ac in unmatched_ac:
# [LEGACY]                     ac_id = str(ac.id)
# [LEGACY]                     uids: Set[str] = set()
# [LEGACY]                     for sch in schedules_by_aircraft.get(ac_id, []):
# [LEGACY]                         crew_list = getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])
# [LEGACY]                         for member in crew_list:
# [LEGACY]                             m_uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
# [LEGACY]                             if m_uid:
# [LEGACY]                                 uids.add(m_uid)
# [LEGACY]                     # OLD CODE:
# [LEGACY]                     # pos = v3_positions.get(ac_id)
# [LEGACY]                     # if not uids and pos and pos.last_pilot_id:
# [LEGACY]                     #     p_uid = str(pos.last_pilot_id).strip()
# [LEGACY]                     #     if p_uid:
# [LEGACY]                     #         uids.add(p_uid)
# [LEGACY]                     # NEW CODE: Do not fall back to last_pilot_id for unassigned aircraft in Pass 2 to prevent hijacking casual flights
# [LEGACY]                     ac_pilot_map[ac_id] = uids
# [LEGACY] 
# [LEGACY]                 for cand in unclaimed_flights:
# [LEGACY]                     cand_id = cand.get("flightId")
# [LEGACY]                     if not cand_id or cand_id in claimed_v2_flight_ids:
# [LEGACY]                         continue
# [LEGACY]                     cand_uid = str(cand.get("userId") or "").strip()
# [LEGACY]                     if not cand_uid:
# [LEGACY]                         continue
# [LEGACY] 
# [LEGACY]                     cand_cs = str(cand.get("callsign") or "").strip().upper()
# [LEGACY]                     cand_tokens = clean_callsign_tokens(cand_cs)
# [LEGACY]                     cand_aircraft_type = str(cand.get("aircraftId") or "").strip()
# [LEGACY]                     cand_livery_id = str(cand.get("liveryId") or "").strip()
# [LEGACY]                     cand_speed = float(cand.get("speed", 0.0) or 0.0)
# [LEGACY]                     cand_alt = float(cand.get("altitude", 0.0) or 0.0)
# [LEGACY]                     cand_lat = float(cand.get("latitude", 0.0) or 0.0)
# [LEGACY]                     cand_lon = float(cand.get("longitude", 0.0) or 0.0)
# [LEGACY]                     cand_heading = float(cand["heading"]) if cand.get("heading") is not None else None
# [LEGACY]                     is_cand_airborne = cand_speed >= 50 or cand_alt >= 1000
# [LEGACY] 
# [LEGACY]                     # Find all candidate aircraft associated with this pilot
# [LEGACY]                     best_ac = None
# [LEGACY]                     best_score = 0
# [LEGACY] 
# [LEGACY]                     for ac in unmatched_ac:
# [LEGACY]                         ac_id = str(ac.id)
# [LEGACY]                         if ac_id in matched_v2_by_aircraft:
# [LEGACY]                             continue
# [LEGACY]                         if cand_uid not in ac_pilot_map.get(ac_id, set()):
# [LEGACY]                             continue
# [LEGACY] 
# [LEGACY]                         pos = v3_positions.get(ac_id)
# [LEGACY]                         reg = str(ac.registration or "Unknown").strip().upper()
# [LEGACY]                         reg_tokens = clean_callsign_tokens(reg)
# [LEGACY] 
# [LEGACY]                         # OLD CODE:
# [LEGACY]                         # # Hard contradiction: callsign starts with A7 but is a different registration
# [LEGACY]                         # if cand_cs.startswith("A7") and not cand_tokens.intersection(reg_tokens):
# [LEGACY]                         #     continue
# [LEGACY]                         # NEW CODE: Strict callsign and origin validation to prevent claiming non-VA or casual flights:
# [LEGACY]                         if cand_cs.startswith("A7") and not cand_tokens.intersection(reg_tokens):
# [LEGACY]                             continue
# [LEGACY] 
# [LEGACY]                         # Check if callsign matches registration, assigned schedule callsign, or authorized airline prefix
# [LEGACY]                         ac_schedules = schedules_by_aircraft.get(ac_id, [])
# [LEGACY]                         matches_schedule_cs = any(
# [LEGACY]                             cand_tokens.intersection(clean_callsign_tokens(sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "") or ""))
# [LEGACY]                             for sch in ac_schedules
# [LEGACY]                         )
# [LEGACY]                         matches_reg = bool(cand_tokens.intersection(reg_tokens))
# [LEGACY]                         is_va_prefix = any(cand_cs.startswith(p) for p in ("QTR", "QRV", "QR", "QATAR", "A7", "IF"))
# [LEGACY] 
# [LEGACY]                         # Disqualify flights flying under unrelated airlines (e.g. Air India 'AIC', Emirates 'UAE', etc.)
# [LEGACY]                         if not matches_reg and not matches_schedule_cs and not is_va_prefix:
# [LEGACY]                             continue
# [LEGACY] 
# [LEGACY]                         # Origin airport geofence check:
# [LEGACY]                         # An aircraft scheduled to depart from origin_icao cannot be claimed if the flight took off
# [LEGACY]                         # far away from the origin airport (e.g. taking off in India VAAH when departing Doha OTHH).
# [LEGACY]                         if _AIRPORTS_DB and ac_schedules:
# [LEGACY]                             orig_mismatch = False
# [LEGACY]                             for sch in ac_schedules:
# [LEGACY]                                 o_icao = str(sch.get("origin_icao") if isinstance(sch, dict) else getattr(sch, "origin_icao", "") or "").strip().upper()
# [LEGACY]                                 if o_icao and o_icao in _AIRPORTS_DB:
# [LEGACY]                                     o_data = _AIRPORTS_DB[o_icao]
# [LEGACY]                                     d_orig = _haversine_nm(cand_lat, cand_lon, float(o_data["lat"]), float(o_data["lon"]))
# [LEGACY]                                     if cand_alt < 25000 and d_orig > 250.0:
# [LEGACY]                                         orig_mismatch = True
# [LEGACY]                                         break
# [LEGACY]                             if orig_mismatch:
# [LEGACY]                                 continue
# [LEGACY] 
# [LEGACY]                         score = 20  # Base match for pilot ID
# [LEGACY] 
# [LEGACY]                         # 1. Aircraft Model / Livery match
# [LEGACY]                         ac_content_id = str(ac.aircraft_id or "").strip()
# [LEGACY]                         if ac_content_id:
# [LEGACY]                             if cand_aircraft_type:
# [LEGACY]                                 if ac_content_id == cand_aircraft_type:
# [LEGACY]                                     score += 200  # Exact 3D model match
# [LEGACY]                                 else:
# [LEGACY]                                     score -= 300  # Strong model mismatch penalty (e.g. 787 vs 350)
# [LEGACY]                             elif cand_livery_id and ac_content_id == cand_livery_id:
# [LEGACY]                                 score += 200
# [LEGACY] 
# [LEGACY]                         # 2. Airborne vs Ground match
# [LEGACY]                         if pos:
# [LEGACY]                             pos_speed = float(getattr(pos, "speed", 0.0) or 0.0)
# [LEGACY]                             pos_is_ground = bool(pos.is_on_ground) or pos_speed < 50.0
# [LEGACY]                             pos_state = int(pos.state)
# [LEGACY]                             pos_airborne = not pos_is_ground and pos_speed >= 50.0
# [LEGACY]                             if is_cand_airborne:
# [LEGACY]                                 if pos_airborne:
# [LEGACY]                                     score += 150  # Both airborne
# [LEGACY]                                 elif pos_is_ground:
# [LEGACY]                                     score -= 400  # Cruising flight should never steal a parked ground aircraft
# [LEGACY]                             else:
# [LEGACY]                                 if pos_is_ground:
# [LEGACY]                                     score += 100
# [LEGACY]                                 elif pos_airborne:
# [LEGACY]                                     score -= 200
# [LEGACY] 
# [LEGACY]                         # 3. Schedule status and route match
# [LEGACY]                         ac_schedules = schedules_by_aircraft.get(ac_id, [])
# [LEGACY]                         for sch in ac_schedules:
# [LEGACY]                             sch_stat = None
# [LEGACY]                             try:
# [LEGACY]                                 sch_stat = int(sch.get("status") if isinstance(sch, dict) else getattr(sch, "status"))
# [LEGACY]                             except (TypeError, ValueError):
# [LEGACY]                                 pass
# [LEGACY]                             if sch_stat == int(ScheduledFlightStatus.IN_FLIGHT):
# [LEGACY]                                 score += 100
# [LEGACY]                                 break
# [LEGACY] 
# [LEGACY]                         # 4. Schedule callsign token match & Registration match
# [LEGACY]                         if cand_tokens.intersection(reg_tokens):
# [LEGACY]                             score += 350
# [LEGACY]                         else:
# [LEGACY]                             for sch in ac_schedules:
# [LEGACY]                                 s_cs = sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "")
# [LEGACY]                                 if cand_tokens.intersection(clean_callsign_tokens(s_cs)):
# [LEGACY]                                     score += 300
# [LEGACY]                                     break
# [LEGACY] 
# [LEGACY]                         # 5. Route corridor alignment match (origin -> destination)
# [LEGACY]                         best_corridor_score = -999.0
# [LEGACY]                         has_route = False
# [LEGACY]                         for sch in ac_schedules:
# [LEGACY]                             o_icao = sch.get("origin_icao") if isinstance(sch, dict) else getattr(sch, "origin_icao", "")
# [LEGACY]                             d_icao = sch.get("destination_icao") if isinstance(sch, dict) else getattr(sch, "destination_icao", "")
# [LEGACY]                             if o_icao and d_icao:
# [LEGACY]                                 has_route = True
# [LEGACY]                                 c_score = _route_corridor_score(
# [LEGACY]                                     cand_lat,
# [LEGACY]                                     cand_lon,
# [LEGACY]                                     o_icao,
# [LEGACY]                                     d_icao,
# [LEGACY]                                     heading=cand_heading,
# [LEGACY]                                     speed=cand_speed,
# [LEGACY]                                     alt=cand_alt,
# [LEGACY]                                 )
# [LEGACY]                                 if c_score > best_corridor_score:
# [LEGACY]                                     best_corridor_score = c_score
# [LEGACY] 
# [LEGACY]                         if has_route and best_corridor_score != -999.0:
# [LEGACY]                             if best_corridor_score >= 150.0:
# [LEGACY]                                 score += 300.0  # Strong corridor match
# [LEGACY]                             elif best_corridor_score <= -150.0:
# [LEGACY]                                 score -= 400.0  # Severely off-route penalty
# [LEGACY]                             else:
# [LEGACY]                                 score += best_corridor_score
# [LEGACY] 
# [LEGACY]                         if score > best_score:
# [LEGACY]                             best_score = score
# [LEGACY]                             best_ac = ac
# [LEGACY] 
# [LEGACY]                     if best_ac and best_score > 0:
# [LEGACY]                         chosen_id = str(best_ac.id)
# [LEGACY]                         matched_v2_by_aircraft[chosen_id] = cand
# [LEGACY]                         claimed_v2_flight_ids.add(cand_id)
# [LEGACY]                         if cand_id:
# [LEGACY]                             self._aircraft_flight_ids[chosen_id] = str(cand_id)
# [LEGACY] 
# [LEGACY]                 def _find_v2_flight(ac_id: str, pos: Optional[IFAircraftPosition] = None, reg: str = "") -> Optional[Dict[str, Any]]:
# [LEGACY]                     return matched_v2_by_aircraft.get(ac_id)
# [LEGACY] 
# [LEGACY]                 # Identify stopped/AP+ aircraft that require v2 route breadcrumbs
# [LEGACY]                 candidate_aircraft: List[Tuple[str, Optional[str]]] = []  # (ac_id, pilot_user_id)
# [LEGACY]                 for ac in fleet:
# [LEGACY]                     ac_id = str(ac.id)
# [LEGACY]                     reg = str(ac.registration or "Unknown").strip().upper()
# [LEGACY]                     pos = v3_positions.get(ac_id)
# [LEGACY]                     if not pos:
# [LEGACY]                         continue
# [LEGACY]                     is_ground = bool(pos.is_on_ground)
# [LEGACY]                     state_val = int(pos.state)
# [LEGACY]                     ac_status = int(ac.status)
# [LEGACY]                     is_stopped = (
# [LEGACY]                         ac_status == int(AircraftPersistenceState.STOPPED)
# [LEGACY]                         or state_val == int(AircraftPersistenceState.STOPPED)
# [LEGACY]                     )
# [LEGACY]                     matched_v2 = _find_v2_flight(ac_id, pos, reg)
# [LEGACY]                     # Airborne or stopped but not reporting in v2 live multiplayer => stopped / AP+ TOD
# [LEGACY]                     if not matched_v2 and (is_stopped or not is_ground or state_val == int(AircraftPersistenceState.IN_FLIGHT)):
# [LEGACY]                         pilot_user_id = str(pos.last_pilot_id) if pos.last_pilot_id else None
# [LEGACY]                         candidate_aircraft.append((ac_id, pilot_user_id))
# [LEGACY] 
# [LEGACY]                 route_last_points: Dict[str, Any] = {}
# [LEGACY]                 if candidate_aircraft and self.v2_api:
# [LEGACY]                     resolved_fids = await asyncio.gather(
# [LEGACY]                         *(self._resolve_flight_id_for_aircraft(client, aid, pilot_user_id=pid) for aid, pid in candidate_aircraft)
# [LEGACY]                     )
# [LEGACY]                     route_fetch_targets = [
# [LEGACY]                         (aid, fid) for (aid, _), fid in zip(candidate_aircraft, resolved_fids) if fid
# [LEGACY]                     ]
# [LEGACY]                     if route_fetch_targets:
# [LEGACY]                         route_results = await asyncio.gather(
# [LEGACY]                             *(self._get_v2_last_route_point(fid, force=force_refresh) for _, fid in route_fetch_targets)
# [LEGACY]                         )
# [LEGACY]                         for (aid, _), pt in zip(route_fetch_targets, route_results):
# [LEGACY]                             if pt:
# [LEGACY]                                 route_last_points[aid] = pt
# [LEGACY] 
# [LEGACY]                 # Build consolidated LiveAircraftState for every aircraft
# [LEGACY]                 snapshot_time = utcnow()
# [LEGACY]                 aircraft_by_id: Dict[str, LiveAircraftState] = {}
# [LEGACY]                 aircraft_by_reg: Dict[str, LiveAircraftState] = {}
# [LEGACY] 
# [LEGACY]                 for ac in fleet:
# [LEGACY]                     ac_id = str(ac.id)
# [LEGACY]                     reg = str(ac.registration or "Unknown").strip().upper()
# [LEGACY]                     pos = v3_positions.get(ac_id)
# [LEGACY]                     v2_flight = _find_v2_flight(ac_id, pos, reg)
# [LEGACY]                     route_pt = route_last_points.get(ac_id)
# [LEGACY] 
# [LEGACY]                     state = LiveAircraftState(
# [LEGACY]                         aircraft_id=ac_id,
# [LEGACY]                         content_aircraft_id=str(ac.aircraft_id),
# [LEGACY]                         registration=reg,
# [LEGACY]                         organization_id=str(ac.organization_id),
# [LEGACY]                         status=int(ac.status),
# [LEGACY]                         visibility=int(ac.visibility),
# [LEGACY]                         fleet_rank=int(getattr(ac, "fleet_rank", 0) or 0),
# [LEGACY]                         is_fleet_active_slot=bool(getattr(ac, "is_fleet_active_slot", True)),
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                     if pos:
# [LEGACY]                         state.last_pilot_id = str(pos.last_pilot_id) if pos.last_pilot_id else None
# [LEGACY]                         state.last_pilot_username = str(pos.last_pilot_username) if pos.last_pilot_username else None
# [LEGACY]                         state.v3_updated_at = parse_utc(pos.updated_at)
# [LEGACY]                         state.persistence_state = int(pos.state)
# [LEGACY] 
# [LEGACY]                     if v2_flight is not None:
# [LEGACY]                         # Case 1: Actively flying in live multiplayer
# [LEGACY]                         state.is_in_multiplayer = True
# [LEGACY]                         state.v2_flight_id = str(v2_flight.get("flightId") or "")
# [LEGACY]                         if state.v2_flight_id:
# [LEGACY]                             self._aircraft_flight_ids[ac_id] = state.v2_flight_id
# [LEGACY]                         state.multiplayer_session_name = v2_flight.get("session_name")
# [LEGACY]                         state.multiplayer_callsign = v2_flight.get("callsign")
# [LEGACY]                         state.multiplayer_is_connected = v2_flight.get("isConnected")
# [LEGACY] 
# [LEGACY]                         state.latitude = float(v2_flight.get("latitude", 0.0))
# [LEGACY]                         state.longitude = float(v2_flight.get("longitude", 0.0))
# [LEGACY]                         state.altitude = float(v2_flight.get("altitude", 0.0))
# [LEGACY]                         state.speed = float(v2_flight.get("speed", 0.0))
# [LEGACY]                         state.heading = float(v2_flight.get("heading", 0.0))
# [LEGACY]                         state.vertical_speed = float(v2_flight.get("verticalSpeed", 0.0))
# [LEGACY] 
# [LEGACY]                         # Ground speed threshold for ground vs airborne:
# [LEGACY]                         # Airliners cannot fly below 50 knots (stall speed > 120 kts),
# [LEGACY]                         # and taxi speeds in Infinite Flight commonly reach 35 knots.
# [LEGACY]                         state.is_on_ground = bool(state.speed < 50)
# [LEGACY]                         state.is_actively_flying = not state.is_on_ground
# [LEGACY]                         state.is_parked = state.is_on_ground
# [LEGACY]                         state.is_stopped = False
# [LEGACY]                         if v2_flight.get("userId"):
# [LEGACY]                             state.last_pilot_id = str(v2_flight["userId"])
# [LEGACY]                         if v2_flight.get("username"):
# [LEGACY]                             state.last_pilot_username = str(v2_flight["username"])
# [LEGACY] 
# [LEGACY]                     elif pos and (
# [LEGACY]                         not bool(pos.is_on_ground)
# [LEGACY]                         or int(pos.state) == int(AircraftPersistenceState.IN_FLIGHT)
# [LEGACY]                         or int(pos.state) == int(AircraftPersistenceState.STOPPED)
# [LEGACY]                         or int(ac.status) == int(AircraftPersistenceState.STOPPED)
# [LEGACY]                     ):
# [LEGACY]                         # Case 2: Airborne in persistence but not reporting in active multiplayer.
# [LEGACY]                         # IF v3 API does not reliably flag aircraft as STOPPED in pos.state (it stays IN_FLIGHT)
# [LEGACY]                         # or pos.speed (it stays at cruise speed). When an aircraft is airborne but not
# [LEGACY]                         # connected to any live multiplayer session, it is stopped/paused in air (e.g. AP+ holding
# [LEGACY]                         # at TOD or sim paused) and requires a pilot to resume or land ('Stopped / Needs a pilot').
# [LEGACY]                         state.is_stopped = True
# [LEGACY]                         state.is_actively_flying = False
# [LEGACY]                         state.is_parked = False
# [LEGACY]                         state.is_on_ground = False
# [LEGACY] 
# [LEGACY]                         if route_pt is not None:
# [LEGACY]                             # True final position from v2 route breadcrumb
# [LEGACY]                             state.route_last_point = route_pt
# [LEGACY]                             state.stopped_at_tod = True
# [LEGACY]                             state.latitude = float(route_pt.get("latitude", 0.0))
# [LEGACY]                             state.longitude = float(route_pt.get("longitude", 0.0))
# [LEGACY]                             state.altitude = float(route_pt.get("altitude", 0.0))
# [LEGACY]                             state.speed = float(route_pt.get("groundSpeed", 0.0))
# [LEGACY]                             state.heading = float(route_pt.get("track", 0.0))
# [LEGACY]                             state.stopped_since = parse_utc(route_pt.get("date"))
# [LEGACY]                         else:
# [LEGACY]                             state.latitude = float(pos.latitude)
# [LEGACY]                             state.longitude = float(pos.longitude)
# [LEGACY]                             state.altitude = float(pos.altitude)
# [LEGACY]                             state.speed = 0.0
# [LEGACY]                             state.vertical_speed = 0.0
# [LEGACY]                             state.heading = float(pos.heading)
# [LEGACY]                             state.stopped_since = state.v3_updated_at
# [LEGACY] 
# [LEGACY]                     elif pos:
# [LEGACY]                         # Case 3: Parked on the ground
# [LEGACY]                         state.is_parked = True
# [LEGACY]                         state.is_on_ground = True
# [LEGACY]                         state.is_stopped = False
# [LEGACY]                         state.is_actively_flying = False
# [LEGACY]                         state.latitude = float(pos.latitude)
# [LEGACY]                         state.longitude = float(pos.longitude)
# [LEGACY]                         state.altitude = float(pos.altitude)
# [LEGACY]                         state.speed = float(pos.speed)
# [LEGACY]                         state.heading = float(pos.heading)
# [LEGACY] 
# [LEGACY]                     if not state.v2_flight_id:
# [LEGACY]                         cached_fid = self._aircraft_flight_ids.get(ac_id)
# [LEGACY]                         if cached_fid:
# [LEGACY]                             state.v2_flight_id = cached_fid
# [LEGACY] 
# [LEGACY]                     # Associate schedules and route availability
# [LEGACY]                     ac_schedules = schedules_by_aircraft.get(ac_id, [])
# [LEGACY]                     state.schedules = ac_schedules
# [LEGACY] 
# [LEGACY]                     terminal_statuses = {
# [LEGACY]                         int(ScheduledFlightStatus.CANCELLED),
# [LEGACY]                         int(ScheduledFlightStatus.ARRIVED),
# [LEGACY]                     }
# [LEGACY] 
# [LEGACY]                     def _sch_status(sch):
# [LEGACY]                         try:
# [LEGACY]                             return int(sch.get("status") if isinstance(sch, dict) else getattr(sch, "status"))
# [LEGACY]                         except (TypeError, ValueError):
# [LEGACY]                             return None
# [LEGACY] 
# [LEGACY]                     state.has_active_routes = any(
# [LEGACY]                         _sch_status(sch) not in terminal_statuses
# [LEGACY]                         for sch in ac_schedules
# [LEGACY]                     )
# [LEGACY] 
# [LEGACY]                     # Determine active schedule
# [LEGACY]                     if state.is_stopped:
# [LEGACY]                         # Prefer in-flight schedule
# [LEGACY]                         state.active_schedule = next(
# [LEGACY]                             (sch for sch in ac_schedules if _sch_status(sch) == int(ScheduledFlightStatus.IN_FLIGHT)),
# [LEGACY]                             None
# [LEGACY]                         )
# [LEGACY]                         if state.active_schedule is None:
# [LEGACY]                             # Prefer crewed active schedule in sequence order
# [LEGACY]                             state.active_schedule = next(
# [LEGACY]                                 (
# [LEGACY]                                     sch for sch in ac_schedules
# [LEGACY]                                     if _sch_status(sch) not in terminal_statuses
# [LEGACY]                                     and (sch.get("crew") if isinstance(sch, dict) else getattr(sch, "crew", None))
# [LEGACY]                                 ),
# [LEGACY]                                 None
# [LEGACY]                             )
# [LEGACY]                         if state.active_schedule is None and ac_schedules:
# [LEGACY]                             state.active_schedule = ac_schedules[0]
# [LEGACY]                     elif state.is_actively_flying:
# [LEGACY]                         state.active_schedule = next(
# [LEGACY]                             (sch for sch in ac_schedules if _sch_status(sch) in {int(ScheduledFlightStatus.IN_FLIGHT), int(ScheduledFlightStatus.DIVERTED)}),
# [LEGACY]                             None
# [LEGACY]                         )
# [LEGACY]                         if state.active_schedule is None and v2_flight and v2_flight.get("callsign"):
# [LEGACY]                             cs_tokens = clean_callsign_tokens(v2_flight.get("callsign"))
# [LEGACY]                             state.active_schedule = next(
# [LEGACY]                                 (
# [LEGACY]                                     sch for sch in ac_schedules
# [LEGACY]                                     if clean_callsign_tokens(sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "")).intersection(cs_tokens)
# [LEGACY]                                 ),
# [LEGACY]                                 None
# [LEGACY]                             )
# [LEGACY]                         if state.active_schedule is None:
# [LEGACY]                             # Prefer crewed active schedule in sequence order
# [LEGACY]                             state.active_schedule = next(
# [LEGACY]                                 (
# [LEGACY]                                     sch for sch in ac_schedules
# [LEGACY]                                     if _sch_status(sch) not in terminal_statuses
# [LEGACY]                                     and (sch.get("crew") if isinstance(sch, dict) else getattr(sch, "crew", None))
# [LEGACY]                                 ),
# [LEGACY]                                 None
# [LEGACY]                             )
# [LEGACY]                         if state.active_schedule is None and ac_schedules:
# [LEGACY]                             state.active_schedule = ac_schedules[0]
# [LEGACY] 
# [LEGACY]                     aircraft_by_id[ac_id] = state
# [LEGACY]                     aircraft_by_reg[reg] = state
# [LEGACY] 
# [LEGACY]                 self.refetch_count += 1
# [LEGACY]                 self.last_refetch_time = snapshot_time
# [LEGACY]                 self._snapshot_created_at = time.monotonic()
# [LEGACY] 
# [LEGACY]                 snapshot = LiveFleetSnapshot(
# [LEGACY]                     aircraft_by_id=aircraft_by_id,
# [LEGACY]                     aircraft_by_reg=aircraft_by_reg,
# [LEGACY]                     fleet_list=list(self._fleet_list or []),
# [LEGACY]                     all_schedules=schedules_list,
# [LEGACY]                     schedules_by_aircraft=schedules_by_aircraft,
# [LEGACY]                     timestamp=snapshot_time,
# [LEGACY]                     refetch_count=self.refetch_count,
# [LEGACY]                     cache_age_seconds=0.0,
# [LEGACY]                 )
# [LEGACY]                 self._cached_snapshot = snapshot
# [LEGACY]                 return snapshot
