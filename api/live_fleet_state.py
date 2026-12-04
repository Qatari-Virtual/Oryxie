"""Live fleet state and caching layer for Infinite Flight (v3 + v2).

Provides cached, consolidated live aircraft representations adhering to Infinite Flight's
mandatory caching and polling interval rules (https://infiniteflight.com/llms/live-api-v3.txt):
  - Sessions: 10 minutes minimum cache (server-cached upstream)
  - Multiplayer flights list: 15+ seconds cache
  - Flight route breadcrumbs: 15+ seconds cache
  - Organization aircraft roster: 5 minutes cache
  - Individual positions: 30 seconds cache
  - Max live cache duration: 1 hour

Detects active multiplayer flights, ground aircraft, and stopped airborne flights (including
AP+ holding at TOD) using true route breadcrumbs.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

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
    ScheduledFlightStatus,
)

log = logging.getLogger(__name__)

# Mandatory minimum caching intervals per Infinite Flight rules
TTL_SESSIONS_SECONDS = 600.0        # 10 minutes
TTL_FLIGHTS_SECONDS = 30.0          # 30 seconds (>= 15s rule)
TTL_ROUTES_SECONDS = 60.0           # 60 seconds (>= 15s rule)
TTL_ORGANIZATION_AIRCRAFT = 300.0   # 5 minutes
TTL_ORGANIZATION_SCHEDULES = 60.0   # 60 seconds (open schedules list)
TTL_ORGANIZATION_MEMBERS = 900.0     # 15 minutes
TTL_AIRCRAFT_POSITIONS = 30.0       # 30 seconds
TTL_PARKED_POSITIONS = 180.0        # 3 minutes for stationary scheduled aircraft
MAX_CACHE_EXPIRY_SECONDS = 3600.0   # 1 hour maximum lifetime


def parse_utc(value: Any) -> Optional[datetime]:
    """Parse string or timestamp into UTC datetime without tzinfo."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        val_str = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(val_str)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except (ValueError, TypeError):
        return None


def utcnow() -> datetime:
    """Current UTC datetime without tzinfo."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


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
    "CX": "CPA",
    "CPA": "CX",
    "IB": "IBE",
    "IBE": "IB",
    "JL": "JAL",
    "JAL": "JL",
    "QF": "QFA",
    "QFA": "QF",
    "AA": "AAL",
    "AAL": "AA",
    "LA": "LAN",
    "LAN": "LA",
    "JJ": "TAM",
    "TAM": "JJ",
}

_VA_AND_PARTNER_PREFIXES = (
    "QTR", "QRV", "QR", "QATAR", "A7", "IF",
    "BAW", "BA", "CPA", "CX", "IBE", "IB",
    "JAL", "JL", "QFA", "QF", "AAL", "AA",
    "TAM", "LAN", "LA", "JJ",
)


def clean_callsign_tokens(raw: str) -> Set[str]:
    """Generate normalized lookup tokens for a callsign or registration.

    Handles:
    - Suffixes like ' HISTORIC', ' CARGO'
    - Spaces and hyphens ('QR 843', 'A7-BCB' -> 'QR843', 'A7BCB')
    - Airline code interchangeability (IATA 'QR843' <-> ICAO 'QTR843')
    """
    if not raw:
        return set()
    cleaned = str(raw).strip().upper()
    if not cleaned:
        return set()

    tokens: Set[str] = set()

    # Exact cleaned variant with spaces/hyphens removed
    no_space_hyphen = cleaned.replace(" ", "").replace("-", "")
    if no_space_hyphen:
        tokens.add(no_space_hyphen)

    # Word-based extraction: e.g. 'QR843 HISTORIC' -> 'QR843', 'QR 843 HISTORIC' -> 'QR843'
    parts = [p.replace("-", "") for p in cleaned.split() if p.replace("-", "")]
    if parts:
        first = parts[0]
        if first not in _CALLSIGN_STRIP_SUFFIXES:
            tokens.add(first)

        # Check if first word is airline code and second word is flight number (e.g. 'QR 843')
        if len(parts) >= 2 and parts[1].isdigit():
            tokens.add(first + parts[1])

        # Filter out trailing descriptor tokens
        content_parts = [p for p in parts if p not in _CALLSIGN_STRIP_SUFFIXES]
        if content_parts:
            tokens.add("".join(content_parts))

    # Expand each token with IATA/ICAO airline code mapping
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

    # Departure bonus: flight within 120 NM of origin and at lower altitude
    cur_alt = float(alt or 0.0)
    cur_speed = float(speed or 0.0)
    if dist_orig <= 120.0 and cur_alt <= 20000.0:
        if h_diff is not None and h_diff <= 60.0:
            score += 300.0
        elif h_diff is not None and h_diff >= 120.0:
            score -= 150.0
        else:
            score += 150.0

    # Arrival bonus: flight within 120 NM of destination
    if dist_dest <= 120.0 and cur_alt <= 20000.0:
        if h_diff is not None and h_diff <= 60.0:
            score += 250.0

    # Corridor excess: dist(P, Origin) + dist(P, Destination) - dist(Origin, Destination)
    excess = (dist_orig + dist_dest) - route_len

    if excess <= max(100.0, route_len * 0.08):
        score += 200.0  # Directly along scheduled route corridor
    elif excess <= max(250.0, route_len * 0.15):
        score += 100.0  # Reasonable corridor alignment
    elif excess >= 500.0:
        score -= 250.0  # Severely off-route (e.g. completely different region/corridor)

    # Heading alignment toward destination while enroute
    if cur_speed >= 100.0 and h_diff is not None:
        if h_diff <= 45.0:
            score += 100.0
        elif h_diff >= 120.0:
            score -= 150.0

    return score


def _content_id_matches(ac_content_id: str, flight: Dict[str, Any]) -> Optional[bool]:
    """Check whether IFAircraft.aircraftId matches FlightEntry.aircraftId or FlightEntry.liveryId.

    Per Infinite Flight PublicApi v3 docs, IFAircraft.aircraftId can hold either
    an aircraft model UUID or a livery UUID. Returns True on match, False on mismatch,
    or None if either side has no content identifier to compare.
    """
    content_id = str(ac_content_id or "").strip()
    if not content_id:
        return None
    cand_type = str(flight.get("aircraftId") or "").strip()
    cand_livery = str(flight.get("liveryId") or "").strip()
    if not cand_type and not cand_livery:
        return None
    return content_id == cand_type or content_id == cand_livery


def _classify_multiplayer_flight(state: "LiveAircraftState", flight: Dict[str, Any]) -> None:
    """Populate LiveAircraftState telemetry and classification from a FlightEntry dict."""
    state.is_in_multiplayer = True
    state.v2_flight_id = str(flight.get("flightId") or "")
    state.multiplayer_session_id = flight.get("session_id")
    state.multiplayer_session_name = flight.get("session_name")
    state.multiplayer_callsign = flight.get("callsign")
    state.multiplayer_is_connected = flight.get("isConnected")
    raw_pilot_state = flight.get("pilotState")
    try:
        state.multiplayer_pilot_state = int(raw_pilot_state) if raw_pilot_state is not None else None
    except (TypeError, ValueError):
        state.multiplayer_pilot_state = None

    state.latitude = float(flight.get("latitude", 0.0))
    state.longitude = float(flight.get("longitude", 0.0))
    state.altitude = float(flight.get("altitude", 0.0))
    state.speed = float(flight.get("speed", 0.0))
    state.heading = float(flight.get("heading", 0.0))
    state.vertical_speed = float(flight.get("verticalSpeed", 0.0))

    # Ground vs airborne: FlightEntry has no isOnGround field.
    # Airliners cannot fly under 50 kts; PilotState.AwayParked (2) also indicates parked on ground.
    is_away_parked = state.multiplayer_pilot_state == 2 and state.speed < 80
    state.is_on_ground = bool(state.speed < 50 or is_away_parked)
    state.is_actively_flying = not state.is_on_ground
    state.is_parked = state.is_on_ground
    state.is_stopped = False
    if flight.get("isConnected") is False and not state.is_on_ground:
        state.is_actively_flying = False
        state.is_parked = False
        state.is_stopped = True
    if flight.get("userId"):
        state.last_pilot_id = str(flight["userId"])
    if flight.get("username"):
        state.last_pilot_username = str(flight["username"])


def _is_airborne_persistence(pos: Optional[IFAircraftPosition]) -> bool:
    """Return True if v3 AircraftPosition indicates an airborne or stopped-in-air aircraft."""
    if pos is None:
        return False
    state_val = int(pos.state)
    if state_val == int(AircraftPersistenceState.STOPPED):
        return True
    if state_val in (
        int(AircraftPersistenceState.ON_GROUND),
        int(AircraftPersistenceState.CANCELLED),
        int(AircraftPersistenceState.MAINTENANCE),
    ):
        return False
    return (not bool(pos.is_on_ground)) or state_val == int(AircraftPersistenceState.IN_FLIGHT)


@dataclass
class LiveAircraftState:
    """Consolidated live representation of an organization aircraft."""

    # v3 Fleet metadata
    aircraft_id: str                      # Persistent organization aircraft UUID
    content_aircraft_id: str              # Model / livery content UUID
    registration: str                     # e.g. "A7-APC"
    organization_id: str
    status: int                           # 0 = active slot
    visibility: int = 1
    fleet_rank: int = 0
    is_fleet_active_slot: bool = True

    @property
    def id(self) -> str:
        """Alias for aircraft_id to ensure compatibility with IFAircraft."""
        return self.aircraft_id

    # Position telemetry (consolidated from v3 or v2)
    is_on_ground: bool = True
    latitude: float = 0.0
    longitude: float = 0.0
    altitude: float = 0.0
    speed: float = 0.0                   # Ground speed (kts)
    heading: float = 0.0
    vertical_speed: float = 0.0
    persistence_state: int = int(AircraftPersistenceState.UNKNOWN)

    # v2 Multiplayer Link
    is_in_multiplayer: bool = False
    v2_flight_id: Optional[str] = None
    multiplayer_session_id: Optional[str] = None
    multiplayer_session_name: Optional[str] = None
    multiplayer_callsign: Optional[str] = None
    multiplayer_is_connected: Optional[bool] = None
    multiplayer_pilot_state: Optional[int] = None

    # Stopped / AP+ detection
    is_stopped: bool = False              # True if stopped in air (AP+ TOD or paused)
    is_actively_flying: bool = False      # True if airborne and actively in multiplayer
    is_parked: bool = False               # True if on the ground
    stopped_since: Optional[datetime] = None
    stopped_at_tod: bool = False          # True if stopped coordinates came from final breadcrumb
    last_pilot_id: Optional[str] = None
    last_pilot_username: Optional[str] = None
    v3_updated_at: Optional[datetime] = None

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
        """Support dict-style access."""
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)

    @property
    def stopped_duration(self) -> Optional[timedelta]:
        """Time elapsed since the aircraft was stopped."""
        if not self.stopped_since:
            return None
        return utcnow() - self.stopped_since

    @property
    def stopped_duration_seconds(self) -> Optional[float]:
        """Seconds elapsed since the aircraft was stopped."""
        duration = self.stopped_duration
        return duration.total_seconds() if duration else None

    @property
    def formatted_status(self) -> str:
        """User-friendly status string."""
        if self.is_stopped:
            return "STOPPED (Needs Pilot)"
        if self.is_actively_flying:
            return "IN_FLIGHT (Active Live)"
        if self.is_parked:
            return "ON_GROUND"
        return "UNKNOWN"

    @property
    def stopped_display_time(self) -> str:
        """Human-readable stopped duration (e.g. '7.0h ago', '42m ago')."""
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
        """Return (latitude, longitude) tuple."""
        return (self.latitude, self.longitude)

    def to_position_dict(self) -> Dict[str, Any]:
        """Convert state to a position mapping compatible with legacy position parsers."""
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
            "altitude": self.altitude,
            "speed": self.speed,
            "heading": self.heading,
            "verticalSpeed": self.vertical_speed,
            "v2_flight_id": self.v2_flight_id,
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
            "pilot_state": self.multiplayer_pilot_state,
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
    """An immutable-style snapshot of the entire fleet at a given time."""

    aircraft_by_id: Dict[str, LiveAircraftState] = field(default_factory=dict)
    aircraft_by_reg: Dict[str, LiveAircraftState] = field(default_factory=dict)
    fleet_list: List[Any] = field(default_factory=list)
    all_schedules: List[Any] = field(default_factory=list)
    schedules_by_aircraft: Dict[str, List[Any]] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=utcnow)
    refetch_count: int = 0
    cache_age_seconds: float = 0.0
    flights_fetch_ok: bool = True

    def __len__(self) -> int:
        return len(self.aircraft_by_id)

    def __iter__(self):
        return iter(self.aircraft_by_id.values())

    def get(self, identifier: str) -> Optional[LiveAircraftState]:
        """Look up aircraft by ID or registration (case-insensitive)."""
        if not identifier:
            return None
        # Try ID match
        if identifier in self.aircraft_by_id:
            return self.aircraft_by_id[identifier]
        # Try registration match
        norm = identifier.strip().upper()
        if norm in self.aircraft_by_reg:
            return self.aircraft_by_reg[norm]
        # Try registration without hyphens
        no_hyphen = norm.replace("-", "")
        for reg, state in self.aircraft_by_reg.items():
            if reg.replace("-", "") == no_hyphen:
                return state
        return None

    def get_stopped_aircraft(self) -> List[LiveAircraftState]:
        """All aircraft currently stopped in the air (requiring a pilot)."""
        return [ac for ac in self.aircraft_by_id.values() if ac.is_stopped]

    def get_active_flights(self) -> List[LiveAircraftState]:
        """All aircraft currently actively flying in multiplayer."""
        return [ac for ac in self.aircraft_by_id.values() if ac.is_actively_flying and ac.is_in_multiplayer]

    def get_parked_aircraft(self) -> List[LiveAircraftState]:
        """All aircraft currently on the ground."""
        return [ac for ac in self.aircraft_by_id.values() if ac.is_parked]

    def to_positions_dict(self) -> Dict[str, Dict[str, Any]]:
        """Return a mapping of aircraft_id -> position dict for all aircraft in the snapshot."""
        return {
            ac.aircraft_id: ac.to_position_dict()
            for ac in self.aircraft_by_id.values()
        }


class LiveFleetService:
    """Service that caches and consolidates v3 organization fleet and v2 multiplayer state."""

    def __init__(self, v3_manager, v2_api=None):
        self.v3_manager = v3_manager
        self.v2_api = v2_api

        # Cache entries
        self._fleet_list: Optional[List[IFAircraft]] = None
        self._fleet_list_fetched_at: float = 0.0

        self._v3_positions: Dict[str, IFAircraftPosition] = {}
        self._v3_position_timestamps: Dict[str, float] = {}
        self._v3_positions_fetched_at: float = 0.0

        self._schedules: List[Any] = []
        self._schedules_fetched_at: float = 0.0

        self._org_members: Optional[List[Any]] = None
        self._org_members_fetched_at: float = 0.0
        self._members_forbidden_until: float = 0.0

        self._v2_sessions: List[Dict[str, Any]] = []
        self._v2_sessions_fetched_at: float = 0.0

        self._v2_flights: Dict[str, Dict[str, Any]] = {}
        self._v2_flights_fetched_at: float = 0.0

        self._v2_routes: Dict[str, Dict[str, Any]] = {}
        self._v2_routes_fetched_at: Dict[str, float] = {}

        # Known mapping of aircraft_id -> active/last known v2 flight_id
        self._aircraft_flight_ids: Dict[str, str] = {}

        # Cached consolidated snapshot
        self._cached_snapshot: Optional[LiveFleetSnapshot] = None
        self._snapshot_created_at: float = 0.0

        # Stats & Metrics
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

        self._lock = asyncio.Lock()
        self._members_lock = asyncio.Lock()
        self._v3_positions_cooldown_until: float = 0.0
        self._fleet_list_cooldown_until: float = 0.0
        self._schedules_cooldown_until: float = 0.0
        self._members_cooldown_until: float = 0.0
        self._sessions_cooldown_until: float = 0.0
        self._flights_cooldown_until: float = 0.0
        self._aircraft_flights_cooldown_until: float = 0.0

    @staticmethod
    def _parse_cooldown_seconds(exc: Exception, default: float = 60.0) -> float:
        m = re.search(r"(\d+)\s*second", str(exc))
        return max(5.0, float(m.group(1)) + 2.0) if m else default

    @staticmethod
    def _is_ignored_session(session: Dict[str, Any]) -> bool:
        if not isinstance(session, dict) or not session.get("id"):
            return True
        if session.get("worldType") == 0 or session.get("userCount") == 0:
            return True
        sname = str(session.get("name") or "").strip().lower()
        return sname in {"staging", "beta"} or "staging" in sname

    @staticmethod
    def _is_position_confirmed_stopped(
        pos: Any,
        ac_status: Optional[int] = None,
        route_pt: Optional[Dict[str, Any]] = None,
        stale_minutes: float = 5.0,
    ) -> bool:
        """Return True only when an airborne position is confirmed stopped (not actively updating).

        Note: Only AircraftPosition.state uses AircraftPersistenceState (4 = STOPPED).
        Aircraft.status uses PersistentAircraftRecordStatus (0 = Active, 1 = Deleted).
        """
        if pos is None:
            return False
        state_val = int(pos.state)
        if state_val == int(AircraftPersistenceState.STOPPED):
            return True
        if bool(pos.is_on_ground) or state_val in (
            int(AircraftPersistenceState.ON_GROUND),
            int(AircraftPersistenceState.CANCELLED),
            int(AircraftPersistenceState.MAINTENANCE),
        ):
            return False

        now = utcnow()
        cutoff = timedelta(minutes=stale_minutes)
        route_dt = parse_utc(route_pt.get("date")) if isinstance(route_pt, dict) else None
        if route_dt is not None:
            return (now - route_dt) >= cutoff

        v3_dt = parse_utc(getattr(pos, "updated_at", None))
        if v3_dt is not None:
            return (now - v3_dt) >= cutoff

        return state_val == int(AircraftPersistenceState.IN_FLIGHT) or not bool(pos.is_on_ground)

    def get_cache_stats(self) -> Dict[str, Any]:
        """Return current cache usage and refetch statistics."""
        return {
            "refetch_count": self.refetch_count,
            "cache_hits": self.cache_hits,
            "last_refetch_time": self.last_refetch_time.isoformat() if self.last_refetch_time else None,
            "api_call_counts": self.api_call_counts.copy(),
            "cached_aircraft_count": len(self._fleet_list) if self._fleet_list else 0,
            "cached_active_flights_count": len(self._v2_flights),
        }

    def invalidate_cache(self) -> None:
        """Clear all cached data to force a fresh fetch on next call."""
        self._fleet_list_fetched_at = 0.0
        self._v3_positions.clear()
        self._v3_position_timestamps.clear()
        self._v3_positions_fetched_at = 0.0
        self._v3_positions_cooldown_until = 0.0
        self._fleet_list_cooldown_until = 0.0
        self._schedules_cooldown_until = 0.0
        self._members_cooldown_until = 0.0
        self._sessions_cooldown_until = 0.0
        self._flights_cooldown_until = 0.0
        self._aircraft_flights_cooldown_until = 0.0
        self._schedules_fetched_at = 0.0
        self._org_members = None
        self._org_members_fetched_at = 0.0
        self._members_forbidden_until = 0.0
        self._v2_sessions_fetched_at = 0.0
        self._v2_flights_fetched_at = 0.0
        self._v2_routes_fetched_at.clear()
        self._cached_snapshot = None
        self._snapshot_created_at = 0.0

    async def _get_fleet_list(self, client, org_id: str, force: bool = False) -> List[IFAircraft]:
        now = time.monotonic()
        cache_age = now - self._fleet_list_fetched_at
        if self._fleet_list is not None and cache_age < MAX_CACHE_EXPIRY_SECONDS:
            if now < self._fleet_list_cooldown_until:
                return self._fleet_list
            if not force and cache_age < TTL_ORGANIZATION_AIRCRAFT:
                return self._fleet_list

        try:
            self.api_call_counts["v3_aircraft"] += 1
            fleet = await client.list_organization_aircraft(org_id)
            self._fleet_list = fleet or []
            self._fleet_list_fetched_at = time.monotonic()
            return self._fleet_list
        except IFLiveRateLimitError as e:
            cooldown = self._parse_cooldown_seconds(e)
            self._fleet_list_cooldown_until = max(
                self._fleet_list_cooldown_until,
                time.monotonic() + cooldown,
            )
            if self._fleet_list is not None and (time.monotonic() - self._fleet_list_fetched_at < MAX_CACHE_EXPIRY_SECONDS):
                log.warning("Rate limited fetching org aircraft (%s); using <1h cached fleet list for %.0fs.", e, cooldown)
                return self._fleet_list
            raise

    async def _get_targeted_v3_positions(
        self,
        client,
        target_ids: Set[str],
        ttl_by_id: Optional[Dict[str, float]] = None,
        force: bool = False,
    ) -> Dict[str, IFAircraftPosition]:
        """Fetch v3 positions only for targeted aircraft IDs (respecting TTL, rate-limit cooldown, and 1h max age)."""
        now = time.monotonic()
        for stale_id in [
            aid for aid, ts in self._v3_position_timestamps.items()
            if now - ts >= MAX_CACHE_EXPIRY_SECONDS
        ]:
            self._v3_positions.pop(stale_id, None)
            self._v3_position_timestamps.pop(stale_id, None)

        if now < self._v3_positions_cooldown_until:
            return self._v3_positions

        ttl_map = ttl_by_id or {}
        due_ids = [
            aid for aid in target_ids
            if force or aid not in self._v3_positions
            or (now - self._v3_position_timestamps.get(aid, 0.0) >= ttl_map.get(aid, TTL_AIRCRAFT_POSITIONS))
        ]
        if not due_ids:
            return self._v3_positions

        # Prioritize active/stopped (30s TTL) first and stagger large batches (max 6 per cycle)
        due_ids.sort(key=lambda aid: (ttl_map.get(aid, TTL_AIRCRAFT_POSITIONS), aid))
        if not force and len(due_ids) > 6:
            due_ids = due_ids[:6]

        sem = asyncio.Semaphore(2)
        rate_limited = False

        async def _fetch_one(ac_id: str):
            nonlocal rate_limited
            if rate_limited or time.monotonic() < self._v3_positions_cooldown_until:
                return ac_id, None
            async with sem:
                if rate_limited or time.monotonic() < self._v3_positions_cooldown_until:
                    return ac_id, None
                try:
                    self.api_call_counts["v3_positions"] += 1
                    return ac_id, await client.get_aircraft_position(ac_id)
                except IFLiveRateLimitError as e:
                    rate_limited = True
                    m = re.search(r"(\d+)\s*second", str(e))
                    cooldown = float(m.group(1)) + 2.0 if m else 60.0
                    self._v3_positions_cooldown_until = max(
                        self._v3_positions_cooldown_until,
                        time.monotonic() + cooldown,
                    )
                    log.warning("Rate limited fetching v3 position for %s (%s); cooling down %.0fs and preserving <1h cached positions.", ac_id, e, cooldown)
                    return ac_id, None
                except Exception as e:
                    log.debug("Could not fetch v3 position for %s: %s", ac_id, e)
                    return ac_id, None

        results = await asyncio.gather(*(_fetch_one(aid) for aid in due_ids))
        fetch_now = time.monotonic()
        for aid, pos in results:
            if pos is not None:
                self._v3_positions[aid] = pos
                self._v3_position_timestamps[aid] = fetch_now

        self._v3_positions_fetched_at = fetch_now
        return self._v3_positions

    async def _get_v3_positions(self, client, fleet: List[IFAircraft], force: bool = False) -> Dict[str, IFAircraftPosition]:
        now = time.monotonic()
        if not force and self._v3_positions and (now - self._v3_positions_fetched_at < TTL_AIRCRAFT_POSITIONS):
            return self._v3_positions

        # Discard any stale entries past the 1-hour IF API ceiling.
        for stale_id in [
            aid for aid, ts in self._v3_position_timestamps.items()
            if now - ts >= MAX_CACHE_EXPIRY_SECONDS
        ]:
            self._v3_positions.pop(stale_id, None)
            self._v3_position_timestamps.pop(stale_id, None)

        sem = asyncio.Semaphore(4)
        rate_limited = False

        async def _fetch_one(ac_id: str):
            nonlocal rate_limited
            if rate_limited:
                return ac_id, None
            async with sem:
                if rate_limited:
                    return ac_id, None
                try:
                    self.api_call_counts["v3_positions"] += 1
                    return ac_id, await client.get_aircraft_position(ac_id)
                except IFLiveRateLimitError as e:
                    rate_limited = True
                    log.warning("Rate limited fetching v3 position for %s (%s); preserving <1h cached positions.", ac_id, e)
                    return ac_id, None
                except Exception as e:
                    log.debug("Could not fetch v3 position for %s: %s", ac_id, e)
                    return ac_id, None

        fleet_ids = [str(ac.id) for ac in fleet]
        results = await asyncio.gather(*(_fetch_one(aid) for aid in fleet_ids))
        fetch_now = time.monotonic()

        merged: Dict[str, IFAircraftPosition] = {}
        for aid, pos in results:
            if pos is not None:
                merged[aid] = pos
                self._v3_position_timestamps[aid] = fetch_now
            elif aid in self._v3_positions:
                prev_ts = self._v3_position_timestamps.get(aid, 0.0)
                if fetch_now - prev_ts < MAX_CACHE_EXPIRY_SECONDS:
                    merged[aid] = self._v3_positions[aid]

        self._v3_positions = merged
        self._v3_positions_fetched_at = fetch_now
        return self._v3_positions

    async def _get_organization_schedules(self, client, org_id: str, force: bool = False) -> List[Any]:
        now = time.monotonic()
        cache_age = now - self._schedules_fetched_at
        if self._schedules and cache_age < MAX_CACHE_EXPIRY_SECONDS:
            if now < self._schedules_cooldown_until:
                return self._schedules
            if not force and cache_age < TTL_ORGANIZATION_SCHEDULES:
                return self._schedules

        schedules = []
        page_number = 1
        total_pages = 1
        try:
            while page_number <= total_pages:
                self.api_call_counts["v3_schedules"] += 1
                page = await client.list_organization_schedules(
                    org_id, page=page_number, page_size=100
                )
                if page is None or not hasattr(page, "items"):
                    raise RuntimeError("Infinite Flight returned an invalid schedule page")
                schedules.extend(page.items or [])
                total_pages = max(1, int(page.total_pages or 1))
                page_number += 1
        except IFLiveRateLimitError as e:
            cooldown = self._parse_cooldown_seconds(e)
            self._schedules_cooldown_until = max(
                self._schedules_cooldown_until,
                time.monotonic() + cooldown,
            )
            if self._schedules and (time.monotonic() - self._schedules_fetched_at < MAX_CACHE_EXPIRY_SECONDS):
                log.warning("Rate limited fetching org schedules (%s); using <1h cached schedules for %.0fs.", e, cooldown)
                return self._schedules
            raise

        self._schedules = schedules
        self._schedules_fetched_at = time.monotonic()
        return self._schedules

    @staticmethod
    def _normalize_org_member(member: Any) -> Optional[Dict[str, Any]]:
        """Extract normalized user_id, username, role, and active_lifts from a member entry."""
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

        clean_username = str(username).strip() if username else None
        return {
            "user_id": uid,
            "username": clean_username,
            "role": role_int,
            "active_lifts": max(0, active_lifts),
        }

    @classmethod
    def _index_org_members(
        cls, members: List[Any]
    ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], int]:
        """Build case-insensitive lookup maps by IF user_id and username."""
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

    def _get_cached_org_members_locked(
        self, now: float, force: bool = False
    ) -> Tuple[Optional[List[Any]], Optional[float]]:
        """Return cached org members if within 15m TTL, discarding entries past 1h max age."""
        age = (now - self._org_members_fetched_at) if self._org_members_fetched_at > 0 else None
        if self._org_members is not None and age is not None and age >= MAX_CACHE_EXPIRY_SECONDS:
            log.info(
                "[LIFTS-CACHE] Discarding org members cache after %.1fs (>= %.0fs max TTL)",
                age,
                MAX_CACHE_EXPIRY_SECONDS,
            )
            self._org_members = None
            self._org_members_fetched_at = 0.0
            return None, None

        if (
            not force
            and self._org_members is not None
            and age is not None
            and age < TTL_ORGANIZATION_MEMBERS
        ):
            return self._org_members, age

        return None, age

    def _record_org_members_locked(self, members: Any, source: str, org_id: str) -> List[Any]:
        """Store refreshed org members in the 15-minute RAM cache and log summary."""
        self._org_members = members if isinstance(members, list) else []
        self._org_members_fetched_at = time.monotonic()
        self._members_forbidden_until = 0.0
        by_uid, _, lifts_count = self._index_org_members(self._org_members)
        log.info(
            "[LIFTS-CACHE] Refreshed org %s members (%s): total_members=%d, members_with_active_lifts=%d, ttl=%.0fs",
            org_id,
            source,
            len(by_uid),
            lifts_count,
            TTL_ORGANIZATION_MEMBERS,
        )
        return self._org_members

    async def get_organization_members_lifts(
        self,
        organization_id: Optional[str] = None,
        force_refresh: bool = False,
        pilot_id: int = 1,
    ) -> Dict[str, Any]:
        """Return cached organization members indexed by IF user_id and username for lift checks.

        Uses a 15-minute TTL cache (TTL_ORGANIZATION_MEMBERS = 900s) and discards entries
        older than 1 hour (MAX_CACHE_EXPIRY_SECONDS = 3600s) per IF API rules.
        """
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
                log.debug(
                    "[LIFTS-CACHE] Cache HIT for org %s: members=%d, members_with_active_lifts=%d, age=%.1fs/%.0fs (next refresh in %.1fs)",
                    org_id,
                    len(by_uid),
                    lifts_count,
                    age,
                    TTL_ORGANIZATION_MEMBERS,
                    max(0.0, TTL_ORGANIZATION_MEMBERS - (age or 0.0)),
                )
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

            log.info(
                "[LIFTS-CACHE] Cache MISS for org %s (force=%s, prev_age=%s) -> querying /live/organizations/%s/members",
                org_id,
                force_refresh,
                f"{age:.1f}s" if age is not None else "none",
                org_id,
            )

            try:
                async with await self.v3_manager.get_client(pilot_id) as client:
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
                log.warning(
                    "[LIFTS-CACHE] Failed to fetch org %s members from IF v3 API: %s",
                    org_id,
                    exc,
                )
                if (
                    self._org_members is not None
                    and age is not None
                    and age < MAX_CACHE_EXPIRY_SECONDS
                    and not isinstance(exc, (IFLiveAuthError, IFLiveForbiddenError))
                ):
                    by_uid, by_uname, lifts_count = self._index_org_members(self._org_members)
                    log.warning(
                        "[LIFTS-CACHE] Serving stale (<1h) org %s members cache after transient error (age=%.1fs, members=%d)",
                        org_id,
                        age,
                        len(by_uid),
                    )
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
            return await self._get_organization_members_unlocked(client, org_id, force=force)

    async def _get_organization_members_unlocked(self, client, org_id: str, force: bool = False) -> List[Any]:
        now = time.monotonic()
        if not force and now < self._members_forbidden_until:
            return []
        cached, age = self._get_cached_org_members_locked(now, force=force)
        if cached is not None:
            return self._org_members
        if now < self._members_cooldown_until and self._org_members is not None and age is not None and age < MAX_CACHE_EXPIRY_SECONDS:
            return self._org_members

        if hasattr(client, "list_organization_members"):
            try:
                self.api_call_counts["v3_members"] += 1
                members = await client.list_organization_members(org_id)
                if isinstance(members, list):
                    self._org_members = members
                else:
                    self._org_members = []
                self._record_org_members_locked(self._org_members, source="fleet_sync", org_id=org_id)
                return self._org_members
            except Exception as e:
                log.warning("Could not fetch organization members: %s", e)
                if isinstance(e, IFLiveForbiddenError):
                    self._members_forbidden_until = time.monotonic() + TTL_ORGANIZATION_MEMBERS
                elif isinstance(e, IFLiveRateLimitError):
                    self._members_cooldown_until = max(
                        self._members_cooldown_until,
                        time.monotonic() + self._parse_cooldown_seconds(e),
                    )
                if (
                    isinstance(e, (IFLiveAuthError, IFLiveForbiddenError))
                    or age is None
                    or age >= MAX_CACHE_EXPIRY_SECONDS
                ):
                    return []
                return self._org_members or []
        return self._org_members or []

    async def _get_active_multiplayer_flights(
        self,
        force: bool = False,
        pilot_id: int = 1,
        min_ttl: float = TTL_FLIGHTS_SECONDS,
    ) -> Tuple[Dict[str, Dict[str, Any]], bool]:
        """Fetch active multiplayer flights via v3 public endpoints (parallel per session) with v2 fallback."""
        now = time.monotonic()
        effective_ttl = max(15.0, min_ttl)
        if not force and self._v2_flights and (now - self._v2_flights_fetched_at < effective_ttl):
            return self._v2_flights, True
        if now < self._flights_cooldown_until:
            return self._v2_flights, False

        use_v3_public = False
        pub_client = None
        has_s2s = bool(
            getattr(self.v3_manager, "has_s2s_credentials", False)
            or (
                getattr(self.v3_manager, "s2s_client_id", "")
                and getattr(self.v3_manager, "s2s_client_secret", "")
            )
        )
        # Preserve the 20 req/min user token for /live/... endpoints:
        # only poll public /sessions/* via v3 when S2S (100 req/min) is configured or v2_api is absent.
        if (has_s2s or not self.v2_api) and hasattr(self.v3_manager, "get_public_client"):
            try:
                pub_client = await self.v3_manager.get_public_client(pilot_id)
                if hasattr(pub_client, "get_sessions") and hasattr(pub_client, "get_session_flights"):
                    use_v3_public = True
            except Exception as e:
                log.debug("Could not obtain v3 public client, falling back to v2: %s", e)

        if use_v3_public and pub_client is not None:
            try:
                async with pub_client as client:
                    sessions_stale = (now - self._v2_sessions_fetched_at >= TTL_SESSIONS_SECONDS)
                    if (not self._v2_sessions or sessions_stale) and now >= self._sessions_cooldown_until:
                        try:
                            self.api_call_counts["v2_sessions"] += 1
                            self._v2_sessions = await client.get_sessions() or []
                            self._v2_sessions_fetched_at = time.monotonic()
                        except IFLiveRateLimitError as exc:
                            self._sessions_cooldown_until = max(
                                self._sessions_cooldown_until,
                                time.monotonic() + self._parse_cooldown_seconds(exc),
                            )
                            if not self._v2_sessions:
                                raise

                    if not self._v2_sessions:
                        return self._v2_flights, False

                    async def _fetch_v3_session(session):
                        if self._is_ignored_session(session):
                            return True, []
                        sid = session.get("id")
                        sname = session.get("name", "Unknown")
                        try:
                            self.api_call_counts["v2_flights"] += 1
                            flights = await client.get_session_flights(sid)
                            tagged = []
                            for f in flights or []:
                                if isinstance(f, dict):
                                    f["session_id"] = sid
                                    f["session_name"] = sname
                                    f["source"] = "v3"
                                    tagged.append(f)
                            return True, tagged
                        except IFLiveRateLimitError as exc:
                            self._flights_cooldown_until = max(
                                self._flights_cooldown_until,
                                time.monotonic() + self._parse_cooldown_seconds(exc),
                            )
                            log.warning("Could not fetch v3 flights for session %s: %s", sname, exc)
                            return False, []
                        except Exception as exc:
                            log.warning("Could not fetch v3 flights for session %s: %s", sname, exc)
                            return False, []

                    results = await asyncio.gather(*(_fetch_v3_session(s) for s in self._v2_sessions))
                    all_ok = all(ok for ok, _ in results)
                    if not all_ok:
                        if self.v2_api:
                            raise RuntimeError("Incomplete v3 session flights fetch; falling back to v2")
                        return self._v2_flights, False

                    flights_map: Dict[str, Dict[str, Any]] = {}
                    for _, tagged in results:
                        for f in tagged:
                            fid = f.get("flightId")
                            if fid:
                                flights_map[str(fid)] = f

                    self._v2_flights = flights_map
                    self._v2_flights_fetched_at = time.monotonic()
                    return self._v2_flights, True
            except Exception as e:
                log.warning("v3 public multiplayer fetch failed (%s); falling back to v2.", e)

        if not self.v2_api:
            return self._v2_flights, False

        sessions_stale = (now - self._v2_sessions_fetched_at >= TTL_SESSIONS_SECONDS)
        if (not self._v2_sessions or sessions_stale) and now >= self._sessions_cooldown_until:
            try:
                self.api_call_counts["v2_sessions"] += 1
                resp = await self.v2_api.get_sessions()
                self._v2_sessions = resp.get("result", []) if resp else []
                self._v2_sessions_fetched_at = time.monotonic()
            except Exception as e:
                log.warning("Could not fetch v2 sessions: %s", e)

        if not self._v2_sessions:
            return self._v2_flights, False

        async def _fetch_v2_session(session):
            if self._is_ignored_session(session):
                return True, []
            sid = session.get("id")
            sname = session.get("name", "Unknown")
            try:
                self.api_call_counts["v2_flights"] += 1
                resp = await self.v2_api.get_flights(sid)
                if not resp or not isinstance(resp, dict):
                    return False, []
                tagged = []
                for f in resp.get("result", []) or []:
                    if isinstance(f, dict):
                        f["session_id"] = sid
                        f["session_name"] = sname
                        f["source"] = "v2"
                        tagged.append(f)
                return True, tagged
            except Exception as exc:
                log.debug("Could not fetch v2 flights for session %s: %s", sname, exc)
                return False, []

        results = await asyncio.gather(*(_fetch_v2_session(s) for s in self._v2_sessions))
        all_ok = all(ok for ok, _ in results)
        if not all_ok:
            return self._v2_flights, False

        flights_map = {}
        for _, tagged in results:
            for f in tagged:
                fid = f.get("flightId")
                if fid:
                    flights_map[str(fid)] = f

        self._v2_flights = flights_map
        self._v2_flights_fetched_at = time.monotonic()
        return self._v2_flights, True

    async def _get_v2_active_flights(self, force: bool = False) -> Dict[str, Dict[str, Any]]:
        if not self.v2_api:
            return {}

        now = time.monotonic()
        if not force and self._v2_flights and (now - self._v2_flights_fetched_at < TTL_FLIGHTS_SECONDS):
            return self._v2_flights

        # 1. Sessions check (10 min TTL)
        if force or not self._v2_sessions or (now - self._v2_sessions_fetched_at >= TTL_SESSIONS_SECONDS):
            try:
                self.api_call_counts["v2_sessions"] += 1
                resp = await self.v2_api.get_sessions()
                self._v2_sessions = resp.get("result", []) if resp else []
                self._v2_sessions_fetched_at = now
            except Exception as e:
                log.warning("Could not fetch v2 sessions: %s", e)

        # 2. Query flights across sessions (20s TTL)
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
                log.debug("Could not fetch flights for session %s: %s", sname, e)

        self._v2_flights = flights_map
        self._v2_flights_fetched_at = now
        return self._v2_flights

    async def _resolve_flight_id_for_aircraft(
        self,
        client: Any,
        aircraft_id: str,
        pilot_user_id: Optional[str] = None,
        allow_v3_flight_history: bool = True,
        active_flights: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        # 1. In-memory cache from active or recent multiplayer detection
        cached = self._aircraft_flight_ids.get(aircraft_id)
        if cached:
            return cached

        # 2. Check pilot's recent flights via 100 req/min v2 API ONLY if the flight is currently in active_flights
        if pilot_user_id and self.v2_api and isinstance(active_flights, dict):
            try:
                resp = None
                if hasattr(self.v2_api, "get_user_flights"):
                    resp = await self.v2_api.get_user_flights(pilot_user_id)
                elif hasattr(self.v2_api, "get_user_flights_page"):
                    resp = await self.v2_api.get_user_flights_page(pilot_user_id)
                if isinstance(resp, dict):
                    res = resp.get("result")
                    data = res.get("data") if isinstance(res, dict) else res
                    if isinstance(data, list):
                        for f in data[:5]:
                            fid = str(f.get("id") or f.get("flightId") or "").strip()
                            if fid and fid in active_flights:
                                self._aircraft_flight_ids[aircraft_id] = fid
                                return fid
            except Exception as e:
                log.debug("Could not resolve flight_id from get_user_flights for %s: %s", pilot_user_id, e)

        # 3. Check organization flight history for this aircraft only when explicitly permitted
        if (
            allow_v3_flight_history
            and hasattr(client, "list_aircraft_flights")
            and time.monotonic() >= self._aircraft_flights_cooldown_until
        ):
            try:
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
                        return fid
            except IFLiveRateLimitError as e:
                cooldown = self._parse_cooldown_seconds(e)
                self._aircraft_flights_cooldown_until = max(
                    self._aircraft_flights_cooldown_until,
                    time.monotonic() + cooldown,
                )
                log.warning("Rate limited resolving flight_id for %s (%s); cooling down %.0fs.", aircraft_id, e, cooldown)
            except Exception as e:
                log.debug("Could not resolve flight_id from list_aircraft_flights for %s: %s", aircraft_id, e)

        return None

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
        except Exception as e:
            log.debug("Could not fetch v2 route for flight %s: %s", flight_id, e)
            return None

    async def get_live_fleet(
        self,
        organization_id: Optional[str] = None,
        force_refresh: bool = False,
        pilot_id: int = 1,
    ) -> LiveFleetSnapshot:
        """Fetch or return cached snapshot of the organization's fleet states."""
        now = time.monotonic()
        org_id = organization_id or os.getenv("IF_ORGANIZATION_ID", "").strip()
        if not org_id:
            raise ValueError("IF_ORGANIZATION_ID is not configured.")

        # Check snapshot cache (TTL matching individual position freshness)
        if not force_refresh and self._cached_snapshot is not None:
            cache_age = now - self._snapshot_created_at
            if cache_age < TTL_AIRCRAFT_POSITIONS:
                self.cache_hits += 1
                self._cached_snapshot.cache_age_seconds = cache_age
                return self._cached_snapshot

        async with self._lock:
            # Double check after acquiring lock
            if not force_refresh and self._cached_snapshot is not None:
                cache_age = time.monotonic() - self._snapshot_created_at
                if cache_age < TTL_AIRCRAFT_POSITIONS:
                    self.cache_hits += 1
                    self._cached_snapshot.cache_age_seconds = cache_age
                    return self._cached_snapshot

            async with await self.v3_manager.get_client(pilot_id) as client:
                fleet = await self._get_fleet_list(client, org_id, force=force_refresh)
                # v3_positions is fetched selectively after v3 flight matching
                v3_positions = self._v3_positions
                schedules_list = await self._get_organization_schedules(client, org_id, force=force_refresh)
                v2_flights, flights_fetch_ok = await self._get_active_multiplayer_flights(
                    force=force_refresh,
                    pilot_id=pilot_id,
                )

                # Group schedules by aircraft and sort by sequence
                schedules_by_aircraft: Dict[str, List[Any]] = {}
                for schedule in schedules_list:
                    ac_uuid = str(
                        schedule.get("aircraft_id")
                        if isinstance(schedule, dict)
                        else getattr(schedule, "aircraft_id", "")
                    )
                    if ac_uuid:
                        schedules_by_aircraft.setdefault(ac_uuid, []).append(schedule)

                def _get_seq(sch):
                    try:
                        return int(sch.get("sequence", 0) if isinstance(sch, dict) else getattr(sch, "sequence", 0))
                    except (TypeError, ValueError):
                        return 0

                for aid, sch_list in schedules_by_aircraft.items():
                    sch_list.sort(key=_get_seq)

                # Build lookup indexes for matching multiplayer flights (v3 & v2) to organization aircraft
                v2_by_user: Dict[str, List[Dict[str, Any]]] = {}
                v2_by_callsign: Dict[str, List[Dict[str, Any]]] = {}
                for f in v2_flights.values() if isinstance(v2_flights, dict) else []:
                    if isinstance(f, dict):
                        uid = str(f.get("userId") or "").strip()
                        if uid:
                            v2_by_user.setdefault(uid, []).append(f)
                        raw_cs = str(f.get("callsign") or "").strip()
                        for tok in clean_callsign_tokens(raw_cs):
                            v2_by_callsign.setdefault(tok, []).append(f)

                # Precompute known organization user IDs
                known_org_uids: Set[str] = set()
                org_members = await self._get_organization_members(client, org_id, force=force_refresh)
                if isinstance(org_members, list):
                    for m in org_members:
                        uid = str(getattr(m, "user_id", None) or (m.get("userId") if isinstance(m, dict) else "") or "").strip()
                        if uid:
                            known_org_uids.add(uid)
                for sch in schedules_list:
                    crew_list = getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])
                    for member in crew_list:
                        m_uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
                        if m_uid:
                            known_org_uids.add(m_uid)
                for pos in v3_positions.values():
                    if pos and pos.last_pilot_id:
                        p_uid = str(pos.last_pilot_id).strip()
                        if p_uid:
                            known_org_uids.add(p_uid)

                matched_v2_by_aircraft: Dict[str, Dict[str, Any]] = {}
                claimed_v2_flight_ids: Set[str] = set()

                # Direct 1:1 UUID match for public flights across both v3 and v2 (Aircraft.id == FlightEntry.flightId)
                fleet_ids_set: Set[str] = {str(ac.id) for ac in fleet}
                for fid, f in (v2_flights.items() if isinstance(v2_flights, dict) else ()):
                    if isinstance(f, dict) and fid in fleet_ids_set:
                        matched_v2_by_aircraft[fid] = f
                        claimed_v2_flight_ids.add(fid)

                # Secondary direct match via previously observed live flightId / AircraftFlight.id cache
                for ac in fleet:
                    aid = str(ac.id)
                    if aid in matched_v2_by_aircraft:
                        continue
                    known_fid = self._aircraft_flight_ids.get(aid)
                    if (
                        known_fid
                        and isinstance(v2_flights, dict)
                        and known_fid in v2_flights
                        and known_fid not in claimed_v2_flight_ids
                        and isinstance(v2_flights[known_fid], dict)
                    ):
                        matched_v2_by_aircraft[aid] = v2_flights[known_fid]
                        claimed_v2_flight_ids.add(known_fid)

                prev_snapshot = self._cached_snapshot
                target_pos_ids: Set[str] = set()
                ttl_by_id: Dict[str, float] = {}
                for ac in fleet:
                    aid = str(ac.id)
                    if aid in matched_v2_by_aircraft:
                        continue
                    ac_schs = schedules_by_aircraft.get(aid, [])
                    has_in_flight_sch = any(
                        (sch.get("status") if isinstance(sch, dict) else getattr(sch, "status", None)) in (6, 7, 10)
                        for sch in ac_schs
                    )
                    has_crewed_sch = any(
                        bool(sch.get("crew") if isinstance(sch, dict) else getattr(sch, "crew", None))
                        for sch in ac_schs
                    )
                    prev_ac = prev_snapshot.aircraft_by_id.get(aid) if prev_snapshot else None
                    was_airborne_or_stopped = bool(prev_ac and (prev_ac.is_stopped or prev_ac.is_actively_flying))
                    cold_small_fleet = (aid not in self._v3_positions and len(fleet) <= 20)
                    if has_in_flight_sch or has_crewed_sch or was_airborne_or_stopped or cold_small_fleet:
                        target_pos_ids.add(aid)
                        ttl_by_id[aid] = (
                            TTL_AIRCRAFT_POSITIONS
                            if (has_in_flight_sch or was_airborne_or_stopped)
                            else TTL_PARKED_POSITIONS
                        )

                v3_positions = await self._get_targeted_v3_positions(
                    client,
                    target_pos_ids,
                    ttl_by_id=ttl_by_id,
                    force=force_refresh,
                )
                for pos in v3_positions.values():
                    if pos and pos.last_pilot_id:
                        p_uid = str(pos.last_pilot_id).strip()
                        if p_uid:
                            known_org_uids.add(p_uid)

                # Pass 1: Direct registration or active schedule callsign matches (v2 fallback only)
                v2_pass1 = True
                for ac in fleet:
                    ac_id = str(ac.id)
                    reg = str(ac.registration or "Unknown").strip().upper()
                    reg_tokens = clean_callsign_tokens(reg)
                    pos = v3_positions.get(ac_id)
                    if ac_id in matched_v2_by_aircraft:
                        continue
                    ac_last_pilot_uid = str(pos.last_pilot_id).strip() if (pos and pos.last_pilot_id) else None

                    ac_crew_uids: Set[str] = set()
                    for sch in schedules_by_aircraft.get(ac_id, []):
                        crew_list = getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])
                        for member in crew_list:
                            m_uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
                            if m_uid:
                                ac_crew_uids.add(m_uid)

                    ac_assigned_uids = set(ac_crew_uids)
                    if not ac_assigned_uids and ac_last_pilot_uid:
                        ac_assigned_uids.add(ac_last_pilot_uid)

                    flight = None
                    ac_content_id = str(ac.aircraft_id or "").strip()
                    for token in reg_tokens:
                        for cand in v2_by_callsign.get(token, []):
                            cand_id = cand.get("flightId")
                            if not cand_id or cand_id in claimed_v2_flight_ids:
                                continue
                            if _content_id_matches(ac_content_id, cand) is False:
                                continue
                            cand_uid = str(cand.get("userId") or "").strip()
                            if ac_assigned_uids and cand_uid not in ac_assigned_uids:
                                continue
                            if known_org_uids and cand_uid not in known_org_uids:
                                continue
                            flight = cand
                            break
                        if flight:
                            break

                    if flight:
                        matched_v2_by_aircraft[ac_id] = flight
                        claimed_v2_flight_ids.add(flight["flightId"])
                        continue

                    for sch in schedules_by_aircraft.get(ac_id, []):
                        sch_raw = sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "") or ""
                        sch_tokens = clean_callsign_tokens(sch_raw)
                        sch_crew_uids: Set[str] = set()
                        crew_list = getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])
                        for member in crew_list:
                            m_uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
                            if m_uid:
                                sch_crew_uids.add(m_uid)

                        matched_sch_flight = None
                        for tok in sch_tokens:
                            for cand in v2_by_callsign.get(tok, []):
                                cand_id = cand.get("flightId")
                                if not cand_id or cand_id in claimed_v2_flight_ids:
                                    continue
                                if _content_id_matches(ac_content_id, cand) is False:
                                    continue
                                cand_uid = str(cand.get("userId") or "").strip()
                                # If the schedule is crewed, candidate MUST be the assigned crew member!
                                if sch_crew_uids and cand_uid not in sch_crew_uids:
                                    continue
                                # If the aircraft has assigned crew, candidate MUST be associated with this aircraft
                                if ac_assigned_uids and cand_uid not in ac_assigned_uids:
                                    continue
                                # In all cases, candidate must be a known org member
                                if known_org_uids and cand_uid not in known_org_uids:
                                    continue
                                matched_sch_flight = cand
                                break
                            if matched_sch_flight:
                                break

                        if matched_sch_flight:
                            matched_v2_by_aircraft[ac_id] = matched_sch_flight
                            claimed_v2_flight_ids.add(matched_sch_flight["flightId"])
                            break

                # Pass 2: Pilot User ID matches (for pilots who fly without matching callsign)
                # Evaluates all candidate aircraft for each unclaimed flight and assigns the flight
                # to the aircraft that best matches the aircraft model, flight phase, and route.
                unclaimed_flights = [
                    f for f in (v2_flights.values() if isinstance(v2_flights, dict) else [])
                    if isinstance(f, dict) and f.get("flightId") and f.get("flightId") not in claimed_v2_flight_ids
                ]

                # Precompute pilot UIDs for each unmatched aircraft
                unmatched_ac = [ac for ac in fleet if str(ac.id) not in matched_v2_by_aircraft]
                ac_pilot_map: Dict[str, Set[str]] = {}
                for ac in unmatched_ac:
                    ac_id = str(ac.id)
                    uids: Set[str] = set()
                    for sch in schedules_by_aircraft.get(ac_id, []):
                        crew_list = getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])
                        for member in crew_list:
                            m_uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
                            if m_uid:
                                uids.add(m_uid)
                    # OLD CODE:
                    # pos = v3_positions.get(ac_id)
                    # if not uids and pos and pos.last_pilot_id:
                    #     p_uid = str(pos.last_pilot_id).strip()
                    #     if p_uid:
                    #         uids.add(p_uid)
                    # NEW CODE: Do not fall back to last_pilot_id for unassigned aircraft in Pass 2 to prevent hijacking casual flights
                    ac_pilot_map[ac_id] = uids

                for cand in unclaimed_flights:
                    cand_id = cand.get("flightId")
                    if not cand_id or cand_id in claimed_v2_flight_ids:
                        continue
                    cand_uid = str(cand.get("userId") or "").strip()
                    if not cand_uid:
                        continue

                    cand_cs = str(cand.get("callsign") or "").strip().upper()
                    cand_tokens = clean_callsign_tokens(cand_cs)
                    cand_aircraft_type = str(cand.get("aircraftId") or "").strip()
                    cand_livery_id = str(cand.get("liveryId") or "").strip()
                    cand_speed = float(cand.get("speed", 0.0) or 0.0)
                    cand_alt = float(cand.get("altitude", 0.0) or 0.0)
                    cand_lat = float(cand.get("latitude", 0.0) or 0.0)
                    cand_lon = float(cand.get("longitude", 0.0) or 0.0)
                    cand_heading = float(cand["heading"]) if cand.get("heading") is not None else None
                    is_cand_airborne = cand_speed >= 50 or cand_alt >= 1000

                    # Find all candidate aircraft associated with this pilot
                    best_ac = None
                    best_score = 0

                    for ac in unmatched_ac:
                        ac_id = str(ac.id)
                        if ac_id in matched_v2_by_aircraft:
                            continue
                        if cand_uid not in ac_pilot_map.get(ac_id, set()):
                            continue

                        pos = v3_positions.get(ac_id)
                        reg = str(ac.registration or "Unknown").strip().upper()
                        reg_tokens = clean_callsign_tokens(reg)

                        # OLD CODE:
                        # # Hard contradiction: callsign starts with A7 but is a different registration
                        # if cand_cs.startswith("A7") and not cand_tokens.intersection(reg_tokens):
                        #     continue
                        # NEW CODE: Strict callsign and origin validation to prevent claiming non-VA or casual flights:
                        if cand_cs.startswith("A7") and not cand_tokens.intersection(reg_tokens):
                            continue

                        # Check if callsign matches registration, assigned schedule callsign, or authorized airline prefix
                        ac_schedules = schedules_by_aircraft.get(ac_id, [])
                        matches_schedule_cs = any(
                            cand_tokens.intersection(clean_callsign_tokens(sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "") or ""))
                            for sch in ac_schedules
                        )
                        matches_reg = bool(cand_tokens.intersection(reg_tokens))
                        is_va_prefix = any(cand_cs.startswith(p) for p in _VA_AND_PARTNER_PREFIXES)

                        # Disqualify flights flying under unrelated airlines unless assigned crew matches exact aircraft model
                        if not matches_reg and not matches_schedule_cs and not is_va_prefix:
                            continue

                        # Origin/destination airport geofence check:
                        # Allow flights departing within 250 NM of ANY assigned schedule's origin OR arriving within 250 NM of its destination.
                        if _AIRPORTS_DB and ac_schedules and cand_alt < 25000:
                            any_sch_near_endpoint = False
                            has_known_endpoint = False
                            for sch in ac_schedules:
                                o_icao = str(sch.get("origin_icao") if isinstance(sch, dict) else getattr(sch, "origin_icao", "") or "").strip().upper()
                                d_icao = str(sch.get("destination_icao") if isinstance(sch, dict) else getattr(sch, "destination_icao", "") or "").strip().upper()
                                o_data = _AIRPORTS_DB.get(o_icao) if o_icao else None
                                d_data = _AIRPORTS_DB.get(d_icao) if d_icao else None
                                if o_data:
                                    has_known_endpoint = True
                                    if _haversine_nm(cand_lat, cand_lon, float(o_data["lat"]), float(o_data["lon"])) <= 250.0:
                                        any_sch_near_endpoint = True
                                        break
                                if d_data:
                                    has_known_endpoint = True
                                    if _haversine_nm(cand_lat, cand_lon, float(d_data["lat"]), float(d_data["lon"])) <= 250.0:
                                        any_sch_near_endpoint = True
                                        break
                            if has_known_endpoint and not any_sch_near_endpoint:
                                continue

                        score = 20  # Base match for pilot ID

                        # 1. Aircraft Model / Livery match (IFAircraft.aircraftId may be model ID or livery ID)
                        ac_content_id = str(ac.aircraft_id or "").strip()
                        content_match = _content_id_matches(ac_content_id, cand)
                        if content_match is True:
                            score += 200
                        elif content_match is False:
                            score -= 300

                        # 2. Airborne vs Ground match
                        if pos:
                            pos_speed = float(getattr(pos, "speed", 0.0) or 0.0)
                            pos_is_ground = bool(pos.is_on_ground) or pos_speed < 50.0
                            pos_state = int(pos.state)
                            pos_airborne = not pos_is_ground and pos_speed >= 50.0
                            pos_fetched_ts = self._v3_position_timestamps.get(ac_id, 0.0)
                            pos_is_fresh = pos_fetched_ts > 0 and (time.monotonic() - pos_fetched_ts) < 60.0
                            if is_cand_airborne:
                                if pos_airborne:
                                    score += 150  # Both airborne
                                elif pos_is_ground and pos_is_fresh:
                                    score -= 100  # Soft tie-breaker only; do not kill recent takeoffs
                            else:
                                if pos_is_ground:
                                    score += 100
                                elif pos_airborne:
                                    score -= 200

                        # 3. Schedule status and route match
                        ac_schedules = schedules_by_aircraft.get(ac_id, [])
                        for sch in ac_schedules:
                            sch_stat = None
                            try:
                                sch_stat = int(sch.get("status") if isinstance(sch, dict) else getattr(sch, "status"))
                            except (TypeError, ValueError):
                                pass
                            if sch_stat == int(ScheduledFlightStatus.IN_FLIGHT):
                                score += 100
                                break

                        # 4. Schedule callsign token match & Registration match
                        if cand_tokens.intersection(reg_tokens):
                            score += 350
                        else:
                            for sch in ac_schedules:
                                s_cs = sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "")
                                if cand_tokens.intersection(clean_callsign_tokens(s_cs)):
                                    score += 300
                                    break

                        # 5. Route corridor alignment match (origin -> destination)
                        best_corridor_score = -999.0
                        has_route = False
                        for sch in ac_schedules:
                            o_icao = sch.get("origin_icao") if isinstance(sch, dict) else getattr(sch, "origin_icao", "")
                            d_icao = sch.get("destination_icao") if isinstance(sch, dict) else getattr(sch, "destination_icao", "")
                            if o_icao and d_icao:
                                has_route = True
                                c_score = _route_corridor_score(
                                    cand_lat,
                                    cand_lon,
                                    o_icao,
                                    d_icao,
                                    heading=cand_heading,
                                    speed=cand_speed,
                                    alt=cand_alt,
                                )
                                if c_score > best_corridor_score:
                                    best_corridor_score = c_score

                        if has_route and best_corridor_score != -999.0:
                            if best_corridor_score >= 150.0:
                                score += 300.0  # Strong corridor match
                            elif best_corridor_score <= -150.0:
                                score -= 400.0  # Severely off-route penalty
                            else:
                                score += best_corridor_score

                        if score > best_score:
                            best_score = score
                            best_ac = ac

                    if best_ac and best_score > 0:
                        chosen_id = str(best_ac.id)
                        matched_v2_by_aircraft[chosen_id] = cand
                        claimed_v2_flight_ids.add(cand_id)
                        if cand_id:
                            self._aircraft_flight_ids[chosen_id] = str(cand_id)

                def _find_v2_flight(ac_id: str, pos: Optional[IFAircraftPosition] = None, reg: str = "") -> Optional[Dict[str, Any]]:
                    return matched_v2_by_aircraft.get(ac_id)

                # Identify stopped/AP+ aircraft that require route breadcrumbs or flightId correlation
                candidate_aircraft: List[Tuple[str, Optional[str]]] = []  # (ac_id, pilot_user_id)
                for ac in fleet:
                    ac_id = str(ac.id)
                    reg = str(ac.registration or "Unknown").strip().upper()
                    pos = v3_positions.get(ac_id)
                    if not pos:
                        continue
                    is_ground = bool(pos.is_on_ground)
                    state_val = int(pos.state)
                    is_stopped = state_val == int(AircraftPersistenceState.STOPPED)
                    matched_v2 = _find_v2_flight(ac_id, pos, reg)
                    # Only resolve flightId / breadcrumbs when airborne & unlinked AND either explicitly STOPPED or stale >=5m
                    if (
                        not matched_v2
                        and flights_fetch_ok
                        and not is_ground
                        and self._is_position_confirmed_stopped(pos)
                    ):
                        pilot_user_id = str(pos.last_pilot_id) if pos.last_pilot_id else None
                        candidate_aircraft.append((ac_id, pilot_user_id))
                    elif not matched_v2 and flights_fetch_ok and is_stopped:
                        pilot_user_id = str(pos.last_pilot_id) if pos.last_pilot_id else None
                        candidate_aircraft.append((ac_id, pilot_user_id))

                route_last_points: Dict[str, Any] = {}
                if candidate_aircraft:
                    resolve_sem = asyncio.Semaphore(2)

                    async def _resolve_bounded(aid: str, pid: Optional[str]):
                        async with resolve_sem:
                            return await self._resolve_flight_id_for_aircraft(
                                client,
                                aid,
                                pilot_user_id=pid,
                                allow_v3_flight_history=False,
                                active_flights=v2_flights,
                            )

                    resolved_fids = await asyncio.gather(
                        *(_resolve_bounded(aid, pid) for aid, pid in candidate_aircraft[:6])
                    )
                    # If resolved AircraftFlight.id is actively flying in v2_flights, link it now!
                    remaining_targets = []
                    for (aid, _), fid in zip(candidate_aircraft[:6], resolved_fids):
                        if fid and isinstance(v2_flights, dict) and fid in v2_flights and fid not in claimed_v2_flight_ids:
                            matched_v2_by_aircraft[aid] = v2_flights[fid]
                            claimed_v2_flight_ids.add(fid)
                        elif fid and self.v2_api:
                            remaining_targets.append((aid, fid))

                    if remaining_targets and self.v2_api:
                        route_results = await asyncio.gather(
                            *(self._get_v2_last_route_point(fid, force=force_refresh) for _, fid in remaining_targets)
                        )
                        for (aid, _), pt in zip(remaining_targets, route_results):
                            if pt:
                                route_last_points[aid] = pt

                # Build consolidated LiveAircraftState for every aircraft
                snapshot_time = utcnow()
                aircraft_by_id: Dict[str, LiveAircraftState] = {}
                aircraft_by_reg: Dict[str, LiveAircraftState] = {}

                for ac in fleet:
                    ac_id = str(ac.id)
                    reg = str(ac.registration or "Unknown").strip().upper()
                    pos = v3_positions.get(ac_id)
                    v2_flight = _find_v2_flight(ac_id, pos, reg)
                    route_pt = route_last_points.get(ac_id)

                    state = LiveAircraftState(
                        aircraft_id=ac_id,
                        content_aircraft_id=str(ac.aircraft_id),
                        registration=reg,
                        organization_id=str(ac.organization_id),
                        status=int(ac.status),
                        visibility=int(ac.visibility),
                        fleet_rank=int(getattr(ac, "fleet_rank", 0) or 0),
                        is_fleet_active_slot=bool(getattr(ac, "is_fleet_active_slot", True)),
                    )

                    if pos:
                        state.last_pilot_id = str(pos.last_pilot_id) if pos.last_pilot_id else None
                        state.last_pilot_username = str(pos.last_pilot_username) if pos.last_pilot_username else None
                        state.v3_updated_at = parse_utc(pos.updated_at)
                        state.persistence_state = int(pos.state)

                    if v2_flight is not None:
                        # Case 1: Actively flying in live multiplayer
                        _classify_multiplayer_flight(state, v2_flight)
                        if state.v2_flight_id:
                            self._aircraft_flight_ids[ac_id] = state.v2_flight_id

                    elif _is_airborne_persistence(pos):
                        # Case 2: Airborne in persistence but not reporting in active multiplayer.
                        # Per IF v3 docs, /position state can be stale; confirm absent from multiplayer AND
                        # either explicitly STOPPED (4) or stale >= 5m before classifying as STOPPED.
                        confirmed_stopped = self._is_position_confirmed_stopped(
                            pos,
                            route_pt=route_pt,
                        )
                        if flights_fetch_ok:
                            state.is_stopped = confirmed_stopped
                            state.is_actively_flying = not confirmed_stopped
                            state.is_parked = False
                            state.is_on_ground = False
                        else:
                            prev_ac = prev_snapshot.aircraft_by_id.get(ac_id) if prev_snapshot else None
                            state.is_stopped = bool(prev_ac and prev_ac.is_stopped)
                            state.is_actively_flying = bool(prev_ac and prev_ac.is_actively_flying)
                            state.is_parked = bool(prev_ac and prev_ac.is_parked)
                            state.is_on_ground = bool(prev_ac and prev_ac.is_on_ground)

                        if route_pt is not None and state.is_stopped:
                            # True final position from v2 route breadcrumb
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
                            state.speed = 0.0 if state.is_stopped else float(getattr(pos, "speed", 0.0) or 0.0)
                            state.vertical_speed = 0.0 if state.is_stopped else float(getattr(pos, "vertical_speed", 0.0) or 0.0)
                            state.heading = float(pos.heading)
                            state.stopped_since = state.v3_updated_at if state.is_stopped else None

                    elif pos:
                        # Case 3: Parked on the ground
                        state.is_parked = True
                        state.is_on_ground = True
                        state.is_stopped = False
                        state.is_actively_flying = False
                        state.latitude = float(pos.latitude)
                        state.longitude = float(pos.longitude)
                        state.altitude = float(pos.altitude)
                        if not flights_fetch_ok:
                            prev_ac = prev_snapshot.aircraft_by_id.get(ac_id) if prev_snapshot else None
                            state.is_parked = bool(prev_ac and prev_ac.is_parked)
                            state.is_on_ground = state.is_parked
                            state.is_stopped = bool(prev_ac and prev_ac.is_stopped)
                            state.is_actively_flying = bool(prev_ac and prev_ac.is_actively_flying)
                        state.speed = float(pos.speed)
                        state.heading = float(pos.heading)

                    if not state.v2_flight_id:
                        cached_fid = self._aircraft_flight_ids.get(ac_id)
                        if cached_fid:
                            state.v2_flight_id = cached_fid

                    # Associate schedules and route availability
                    ac_schedules = schedules_by_aircraft.get(ac_id, [])
                    state.schedules = ac_schedules

                    terminal_statuses = {
                        int(ScheduledFlightStatus.CANCELLED),
                        int(ScheduledFlightStatus.ARRIVED),
                    }

                    def _sch_status(sch):
                        try:
                            return int(sch.get("status") if isinstance(sch, dict) else getattr(sch, "status"))
                        except (TypeError, ValueError):
                            return None

                    state.has_active_routes = any(
                        _sch_status(sch) not in terminal_statuses
                        for sch in ac_schedules
                    )

                    # Determine active schedule
                    if state.is_stopped:
                        # Prefer in-flight schedule
                        state.active_schedule = next(
                            (sch for sch in ac_schedules if _sch_status(sch) == int(ScheduledFlightStatus.IN_FLIGHT)),
                            None
                        )
                        if state.active_schedule is None:
                            # Prefer crewed active schedule in sequence order
                            state.active_schedule = next(
                                (
                                    sch for sch in ac_schedules
                                    if _sch_status(sch) not in terminal_statuses
                                    and (sch.get("crew") if isinstance(sch, dict) else getattr(sch, "crew", None))
                                ),
                                None
                            )
                        if state.active_schedule is None and ac_schedules:
                            state.active_schedule = ac_schedules[0]
                    elif state.is_actively_flying:
                        state.active_schedule = next(
                            (sch for sch in ac_schedules if _sch_status(sch) in {int(ScheduledFlightStatus.IN_FLIGHT), int(ScheduledFlightStatus.DIVERTED)}),
                            None
                        )
                        if state.active_schedule is None and v2_flight and v2_flight.get("callsign"):
                            cs_tokens = clean_callsign_tokens(v2_flight.get("callsign"))
                            state.active_schedule = next(
                                (
                                    sch for sch in ac_schedules
                                    if clean_callsign_tokens(sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "")).intersection(cs_tokens)
                                ),
                                None
                            )
                        if state.active_schedule is None:
                            # Prefer crewed active schedule in sequence order
                            state.active_schedule = next(
                                (
                                    sch for sch in ac_schedules
                                    if _sch_status(sch) not in terminal_statuses
                                    and (sch.get("crew") if isinstance(sch, dict) else getattr(sch, "crew", None))
                                ),
                                None
                            )
                        if state.active_schedule is None and ac_schedules:
                            state.active_schedule = ac_schedules[0]

                    aircraft_by_id[ac_id] = state
                    aircraft_by_reg[reg] = state

                self.refetch_count += 1
                self.last_refetch_time = snapshot_time
                self._snapshot_created_at = time.monotonic()

                snapshot = LiveFleetSnapshot(
                    aircraft_by_id=aircraft_by_id,
                    aircraft_by_reg=aircraft_by_reg,
                    fleet_list=list(self._fleet_list or []),
                    all_schedules=schedules_list,
                    schedules_by_aircraft=schedules_by_aircraft,
                    timestamp=snapshot_time,
                    refetch_count=self.refetch_count,
                    cache_age_seconds=0.0,
                    flights_fetch_ok=flights_fetch_ok,
                )
                self._cached_snapshot = snapshot
                return snapshot

    async def revalidate_aircraft(
        self,
        aircraft_id: str,
        organization_id: Optional[str] = None,
        pilot_id: int = 1,
    ) -> Tuple[Optional[LiveAircraftState], List[Any], bool]:
        """Lightweight single-aircraft revalidation without forcing a full-fleet refresh.

        Refreshes multiplayer flights (with >=15s TTL), fetches only this aircraft's
        v3 position (respecting cooldowns and >=15s TTL) and its schedules, and returns
        (fresh_state, fresh_schedules, flights_fetch_ok).
        """
        ac_id = str(aircraft_id or "").strip()
        if not ac_id:
            return None, [], False

        org_id = (organization_id or os.getenv("IF_ORGANIZATION_ID", "")).strip()
        v2_flights, flights_fetch_ok = await self._get_active_multiplayer_flights(
            force=False,
            pilot_id=pilot_id,
            min_ttl=15.0,
        )
        if not flights_fetch_ok:
            return None, [], False

        prev_ac = (
            self._cached_snapshot.aircraft_by_id.get(ac_id)
            if self._cached_snapshot
            else None
        )
        ac_meta = None
        if self._fleet_list:
            ac_meta = next((item for item in self._fleet_list if str(item.id) == ac_id), None)

        reg = str(
            (ac_meta.registration if ac_meta else None)
            or (prev_ac.registration if prev_ac else None)
            or "Unknown"
        ).strip().upper()

        async with await self.v3_manager.get_client(pilot_id) as client:
            fresh_schedules = await client.list_aircraft_schedules(ac_id) or []

            # Match against live multiplayer flights:
            # 1. Direct UUID or cached flightId
            v2_flight = None
            cand = v2_flights.get(ac_id) if isinstance(v2_flights, dict) else None
            if isinstance(cand, dict):
                v2_flight = cand
            elif isinstance(v2_flights, dict):
                known_fid = self._aircraft_flight_ids.get(ac_id)
                if known_fid and known_fid in v2_flights and isinstance(v2_flights[known_fid], dict):
                    v2_flight = v2_flights[known_fid]

            # 2. Match via assigned crew userId + registration/callsign/aircraft model
            if v2_flight is None and isinstance(v2_flights, dict):
                crew_uids: Set[str] = set()
                sch_tokens: Set[str] = set(clean_callsign_tokens(reg))
                for sch in fresh_schedules:
                    s_cs = sch.get("callsign") if isinstance(sch, dict) else getattr(sch, "callsign", "")
                    sch_tokens.update(clean_callsign_tokens(s_cs or ""))
                    crew_list = getattr(sch, "crew", []) or (sch.get("crew", []) if isinstance(sch, dict) else [])
                    for member in crew_list:
                        m_uid = str(member.get("userId") if isinstance(member, dict) else getattr(member, "userId", "") or "").strip()
                        if m_uid:
                            crew_uids.add(m_uid)

                ac_content_id = str(
                    (ac_meta.aircraft_id if ac_meta else None)
                    or (prev_ac.content_aircraft_id if prev_ac else "")
                ).strip()
                for f in v2_flights.values():
                    if not isinstance(f, dict):
                        continue
                    f_uid = str(f.get("userId") or "").strip()
                    f_tokens = clean_callsign_tokens(str(f.get("callsign") or ""))
                    if _content_id_matches(ac_content_id, f) is False:
                        continue
                    if crew_uids and f_uid in crew_uids:
                        v2_flight = f
                        break
                    if sch_tokens and f_tokens.intersection(sch_tokens) and (not crew_uids or f_uid in crew_uids):
                        v2_flight = f
                        break

            # 3. Correlate via cached/pilot recent FlightId without burning 20 req/min user-token flight history
            if v2_flight is None and isinstance(v2_flights, dict):
                prev_pilot_uid = str(prev_ac.last_pilot_id).strip() if (prev_ac and prev_ac.last_pilot_id) else None
                resolved_fid = await self._resolve_flight_id_for_aircraft(
                    client,
                    ac_id,
                    pilot_user_id=prev_pilot_uid,
                    allow_v3_flight_history=False,
                    active_flights=v2_flights,
                )
                if resolved_fid and resolved_fid in v2_flights and isinstance(v2_flights[resolved_fid], dict):
                    v2_flight = v2_flights[resolved_fid]

            now = time.monotonic()
            pos = self._v3_positions.get(ac_id)
            pos_age = now - self._v3_position_timestamps.get(ac_id, 0.0)
            if v2_flight is None and (pos is None or pos_age >= 15.0) and now >= self._v3_positions_cooldown_until:
                try:
                    self.api_call_counts["v3_positions"] += 1
                    pos = await client.get_aircraft_position(ac_id)
                    if pos is not None:
                        self._v3_positions[ac_id] = pos
                        self._v3_position_timestamps[ac_id] = time.monotonic()
                except IFLiveRateLimitError as e:
                    cooldown = self._parse_cooldown_seconds(e)
                    self._v3_positions_cooldown_until = max(
                        self._v3_positions_cooldown_until,
                        time.monotonic() + cooldown,
                    )
                    log.warning("Rate limited revalidating v3 position for %s (%s); cooling down %.0fs.", ac_id, e, cooldown)
                    raise

        state = LiveAircraftState(
            aircraft_id=ac_id,
            content_aircraft_id=str(
                (ac_meta.aircraft_id if ac_meta else None)
                or (prev_ac.content_aircraft_id if prev_ac else "")
            ),
            registration=reg,
            organization_id=str(
                (ac_meta.organization_id if ac_meta else None)
                or (prev_ac.organization_id if prev_ac else org_id)
            ),
            status=int(ac_meta.status) if ac_meta else (prev_ac.status if prev_ac else 0),
            visibility=int(ac_meta.visibility) if ac_meta else (prev_ac.visibility if prev_ac else 1),
            schedules=list(fresh_schedules),
        )
        if pos:
            state.last_pilot_id = str(pos.last_pilot_id) if pos.last_pilot_id else None
            state.last_pilot_username = str(pos.last_pilot_username) if pos.last_pilot_username else None
            state.v3_updated_at = parse_utc(pos.updated_at)
            state.persistence_state = int(pos.state)

        if v2_flight is not None:
            _classify_multiplayer_flight(state, v2_flight)
            if state.v2_flight_id:
                self._aircraft_flight_ids[ac_id] = state.v2_flight_id
        elif _is_airborne_persistence(pos):
            confirmed_stopped = self._is_position_confirmed_stopped(pos)
            state.is_stopped = confirmed_stopped
            state.is_actively_flying = not confirmed_stopped
            state.is_parked = False
            state.is_on_ground = False
            state.latitude = float(pos.latitude)
            state.longitude = float(pos.longitude)
            state.altitude = float(pos.altitude)
            state.speed = 0.0 if confirmed_stopped else float(getattr(pos, "speed", 0.0) or 0.0)
            state.heading = float(pos.heading)
        elif pos:
            state.is_parked = True
            state.is_on_ground = True
            state.is_stopped = False
            state.is_actively_flying = False
            state.latitude = float(pos.latitude)
            state.longitude = float(pos.longitude)
            state.altitude = float(pos.altitude)
            state.speed = float(pos.speed)
            state.heading = float(pos.heading)

        return state, list(fresh_schedules), True
