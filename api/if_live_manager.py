import asyncio
import base64
import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from enum import IntEnum
from typing import Any, Callable, Dict, List, Optional

import aiohttp

log = logging.getLogger("oryxie.if_live_v3")


class RequestPriority(IntEnum):
    """Scheduling priority for IF Public API v3 requests."""

    HIGH = 1   # Interactive user commands, buttons, and crew/schedule writes
    LOW = 10   # Background telemetry, trickle position sync, and history scans


_CALLER_CTX: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("if_v3_caller", default=None)
_PRIORITY_CTX: contextvars.ContextVar[Optional[RequestPriority]] = contextvars.ContextVar("if_v3_priority", default=None)


@contextlib.contextmanager
def if_live_context(caller: Optional[str] = None, priority: Optional[RequestPriority] = None):
    """Temporarily bind a caller label and request priority for IF v3 attribution & pacing."""
    tok_c = _CALLER_CTX.set(caller) if caller is not None else None
    tok_p = _PRIORITY_CTX.set(RequestPriority(priority)) if priority is not None else None
    try:
        yield
    finally:
        if tok_p is not None:
            _PRIORITY_CTX.reset(tok_p)
        if tok_c is not None:
            _CALLER_CTX.reset(tok_c)


def _infer_caller_from_stack() -> str:
    """Fast frame inspection to attribute un-tagged callers in PM2 logs without disk I/O."""
    try:
        frame = sys._getframe(2)
        hops = 0
        fallback = None
        while frame is not None and hops < 16:
            code = frame.f_code
            filename = code.co_filename.replace("\\", "/")
            base = filename.rsplit("/", 1)[-1]
            if base not in ("if_live_manager.py", "contextlib.py"):
                tag = f"{base}:{frame.f_lineno}:{code.co_name}"
                if base != "live_fleet_state.py":
                    return tag
                if fallback is None:
                    fallback = tag
            frame = frame.f_back
            hops += 1
        return fallback or "unknown"
    except Exception:
        return "unknown"


class PersistentOrganizationType(IntEnum):
    AUTO_JOIN = 0
    MANUAL_JOIN = 1
    APPLY_TO_JOIN = 2
    INVITE_ONLY = 3
    SINGLE_MEMBER = 4


class OrganizationOperationType(IntEnum):
    UNDEFINED = 0
    AIRLINE = 1
    CHARTER = 2
    FREIGHT = 3
    MILITARY = 4
    FLIGHT_SCHOOL = 5
    PRIVATE = 6


class WorldType(IntEnum):
    SOLO = 0
    CASUAL = 1
    TRAINING = 2
    EXPERT = 3
    PRIVATE = 4


class PersistentOrganizationRecordStatus(IntEnum):
    ACTIVE = 0
    SUSPENDED = 1
    DELETED = 2


class PersistentAircraftRecordStatus(IntEnum):
    ACTIVE = 0
    DELETED = 1


class PersistentAircraftVisibility(IntEnum):
    UNKNOWN = 0
    VISIBLE = 1
    HANGARED = 2


class ScheduledFlightStatus(IntEnum):
    UNKNOWN = 0
    SCHEDULED = 1
    BOARDING = 2
    BOARDED = 3
    TAXIING_TO_RUNWAY = 4
    IN_FLIGHT = 6
    DIVERTED = 7
    DELAYED = 8
    CANCELLED = 9
    TAXIING_TO_PARKING = 10
    ARRIVED = 11


class PersistentFlightType(IntEnum):
    NONE = 0
    COMMERCIAL = 1
    CHARTER = 2
    CARGO = 3
    TRAINING = 4
    TEST_FLIGHT = 5
    MEDICAL_EMERGENCY = 6
    MILITARY = 7
    VIP_EXECUTIVE = 8
    HUMANITARIAN_RELIEF = 9
    GENERAL_AVIATION = 10
    AIRSHOW = 11
    OTHER = 12


class PersistentOrganizationMemberRole(IntEnum):
    MEMBER = 0
    ADMIN = 1
    OWNER = 2


class AircraftPersistenceState(IntEnum):
    UNKNOWN = 0
    ON_GROUND = 1
    IN_FLIGHT = 2
    CANCELLED = 3
    STOPPED = 4
    MAINTENANCE = 5


class AircraftFlightStatus(IntEnum):
    ACTIVE = 0
    COMPLETED = 1
    CANCELLED = 2


class PersistentFlightCrewMemberRole(IntEnum):
    CAPTAIN = 0
    FIRST_OFFICER = 1


@dataclass
class IFOrganization:
    id: str
    name: str
    type: int
    operation_type: int
    world_type: int
    status: int
    description: str | None = None
    role: int | None = None


@dataclass
class IFOrganizationMember:
    user_id: str
    username: str | None
    role: int
    joined_at: str
    active_lifts: int = 0


@dataclass
class IFAircraft:
    id: str
    aircraft_id: str
    organization_id: str
    registration: str
    status: int
    visibility: int
    fleet_priority: int | None = None
    fleet_rank: int = 0
    is_fleet_active_slot: bool = True
    created_at: str = ""


@dataclass
class IFAircraftPosition:
    id: str
    state: int
    is_on_ground: bool
    latitude: float
    longitude: float
    altitude: float
    heading: float
    speed: float
    vertical_speed: float
    last_pilot_id: str | None = None
    last_pilot_username: str | None = None
    updated_at: str = ""


@dataclass
class IFSchedule:
    id: str
    status: int
    callsign: str
    organization_id: str
    aircraft_id: str
    flight_type: int
    origin_icao: str
    destination_icao: str
    scheduled_departure_utc: str
    scheduled_arrival_utc: str
    is_timeless: bool = False
    actual_departure_utc: str | None = None
    actual_arrival_utc: str | None = None
    briefing: str | None = None
    debriefing: str | None = None
    flight_plan: str | None = None
    crew: list = field(default_factory=list)
    sequence: int = 0
    created_at: str = ""
    updated_at: str = ""


@dataclass
class IFScheduleRequest:
    callsign: str
    flight_type: PersistentFlightType
    origin_icao: str
    destination_icao: str
    scheduled_departure_utc: str | None = None
    scheduled_arrival_utc: str | None = None
    is_timeless: bool = False
    briefing: str | None = None
    flight_plan: str | None = None


@dataclass
class IFScheduleFlightPlanRequest:
    flight_plan: str | None = None


@dataclass
class IFScheduleReorderRequest:
    schedule_id: str
    after_id: str | None = None


@dataclass
class IFPage:
    items: list
    page: int
    page_size: int
    total_count: int
    total_pages: int


class IFLiveError(Exception):
    def __init__(self, status_code: int, error_code: int, detail: str = ""):
        self.status_code = status_code
        self.error_code = error_code
        self.detail = detail
        super().__init__(f"IF API error {error_code} (HTTP {status_code}): {detail}")


class IFLiveAuthError(IFLiveError):
    pass


class IFLiveForbiddenError(IFLiveError):
    pass


class IFLiveNotFoundError(IFLiveError):
    pass


class IFLiveRateLimitError(IFLiveError):
    pass


_STATUS_ERROR_MAP = {
    401: IFLiveAuthError,
    403: IFLiveForbiddenError,
    404: IFLiveNotFoundError,
    429: IFLiveRateLimitError,
}


def _parse_if_response(body: dict) -> Any:
    error_code = body.get("errorCode", -1)
    if error_code == 0:
        return body.get("result")
    raise IFLiveError(0, error_code, body.get("error", ""))


def _build_if_org(raw: dict) -> IFOrganization:
    return IFOrganization(
        id=raw["id"],
        name=raw["name"],
        type=raw["type"],
        operation_type=raw["operationType"],
        world_type=raw["worldType"],
        status=raw["status"],
        description=raw.get("description"),
        role=raw.get("role"),
    )


def _build_if_member(raw: dict) -> IFOrganizationMember:
    return IFOrganizationMember(
        user_id=raw["userId"],
        username=raw.get("username"),
        role=raw["role"],
        joined_at=raw["joinedAt"],
        active_lifts=raw.get("activeLifts", 0),
    )


def _build_if_aircraft(raw: dict) -> IFAircraft:
    return IFAircraft(
        id=raw["id"],
        aircraft_id=raw["aircraftId"],
        organization_id=raw["organizationId"],
        registration=raw["registration"],
        status=raw["status"],
        visibility=raw["visibility"],
        fleet_priority=raw.get("fleetPriority"),
        fleet_rank=raw.get("fleetRank", 0),
        is_fleet_active_slot=raw.get("isFleetActiveSlot", True),
        created_at=raw.get("createdAt", ""),
    )


def _build_if_position(raw: dict) -> IFAircraftPosition:
    return IFAircraftPosition(
        id=raw["id"],
        state=raw["state"],
        is_on_ground=raw["isOnGround"],
        latitude=raw["latitude"],
        longitude=raw["longitude"],
        altitude=raw["altitude"],
        heading=raw["heading"],
        speed=raw["speed"],
        vertical_speed=raw["verticalSpeed"],
        last_pilot_id=raw.get("lastPilotId"),
        last_pilot_username=raw.get("lastPilotUsername"),
        updated_at=raw.get("updatedAt", ""),
    )


def _build_if_schedule(raw: dict) -> IFSchedule:
    return IFSchedule(
        id=raw["id"],
        status=raw["status"],
        callsign=raw["callsign"],
        organization_id=raw["organizationId"],
        aircraft_id=raw["aircraftId"],
        flight_type=raw["flightType"],
        origin_icao=raw["originIcao"],
        destination_icao=raw["destinationIcao"],
        scheduled_departure_utc=raw.get("scheduledDepartureUtc") or "",
        scheduled_arrival_utc=raw.get("scheduledArrivalUtc") or "",
        is_timeless=raw.get("isTimeless", False),
        actual_departure_utc=raw.get("actualDepartureUtc"),
        actual_arrival_utc=raw.get("actualArrivalUtc"),
        briefing=raw.get("briefing"),
        debriefing=raw.get("debriefing"),
        flight_plan=raw.get("flightPlan"),
        crew=raw.get("crew", []),
        sequence=raw.get("sequence", 0),
        created_at=raw.get("createdAt", ""),
        updated_at=raw.get("updatedAt", ""),
    )


def _build_if_page(raw: dict, builder) -> IFPage:
    items = [builder(item) for item in raw.get("items", [])]
    return IFPage(
        items=items,
        page=raw.get("page", 1),
        page_size=raw.get("pageSize", 100),
        total_count=raw.get("totalCount", 0),
        total_pages=raw.get("totalPages", 0),
    )


def _schedule_request_body(data: IFScheduleRequest) -> dict:
    body: dict[str, Any] = {
        "callsign": data.callsign,
        "flightType": int(data.flight_type),
        "originIcao": data.origin_icao.upper(),
        "destinationIcao": data.destination_icao.upper(),
    }
    if data.is_timeless:
        body["isTimeless"] = True
    else:
        if data.scheduled_departure_utc is not None:
            body["scheduledDepartureUtc"] = data.scheduled_departure_utc
        if data.scheduled_arrival_utc is not None:
            body["scheduledArrivalUtc"] = data.scheduled_arrival_utc
    if data.briefing is not None:
        body["briefing"] = data.briefing
    if data.flight_plan is not None:
        body["flightPlan"] = data.flight_plan
    return body


def generate_code_verifier(length: int = 64) -> str:
    return secrets.token_urlsafe(length)[:128]


def generate_code_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


DEFAULT_SCOPES = "openid profile offline_access live:organizations.read live:members.read live:aircraft.read live:schedules.read live:schedules.write"


class IFLiveClient:
    """Async client for Infinite Flight Public API v3 backed by IFLiveManager's global rate pacer."""

    def __init__(
        self,
        access_token: str,
        base_url: str | None = None,
        timeout: float = 30.0,
        *,
        manager: "IFLiveManager | None" = None,
        default_caller: str = "unknown",
        default_priority: Optional[RequestPriority] = None,
    ):
        self.access_token = access_token
        self.base_url = (base_url or os.getenv("IF_API_BASE_URL", "https://api.infiniteflight.com/public/v3")).rstrip("/")
        self._manager = manager
        self._default_caller = default_caller
        self._default_priority = default_priority
        self._session: aiohttp.ClientSession | None = None
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    async def __aenter__(self):
        await self.open()
        return self

    async def __aexit__(self, *args):
        await self.close()

    async def open(self):
        if self._manager is not None:
            await self._manager._get_shared_api_session(timeout=self._timeout)
            return self
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={
                    "Authorization": f"Bearer {self.access_token}",
                    "Accept": "application/json",
                },
                timeout=self._timeout,
            )
        return self

    async def close(self):
        # Shared sessions are owned by IFLiveManager and closed cleanly in IFLiveManager.close()
        if self._manager is not None:
            return
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    @property
    def _http(self) -> aiohttp.ClientSession:
        if self._manager is not None:
            return self._manager._require_api_session()
        if self._session is None or self._session.closed:
            raise RuntimeError("Use 'async with IFLiveClient(...)' or call .open() first")
        return self._session

    @staticmethod
    def _parse_retry_after(response: aiohttp.ClientResponse, body: Any) -> float:
        """Determine delay in seconds from Retry-After header or error body."""
        header_val = response.headers.get("Retry-After")
        if header_val:
            raw_header = header_val.strip()
            try:
                return max(1.0, float(raw_header) + 0.5)
            except ValueError:
                try:
                    retry_dt = parsedate_to_datetime(raw_header)
                    if retry_dt.tzinfo is None:
                        retry_dt = retry_dt.replace(tzinfo=timezone.utc)
                    delta = (retry_dt - datetime.now(timezone.utc)).total_seconds()
                    return max(1.0, delta + 0.5)
                except (TypeError, ValueError, OverflowError):
                    pass

        if isinstance(body, dict):
            res_str = str(body.get("result", ""))
            m = re.search(r"(\d+)\s*second", res_str)
            if m:
                return max(1.0, float(m.group(1)) + 1.0)
        return 10.0

    def _resolve_caller_and_priority(
        self,
        method: str,
        caller: Optional[str],
        priority: Optional[RequestPriority],
    ) -> tuple[str, RequestPriority]:
        resolved_caller = caller or _CALLER_CTX.get()
        if not resolved_caller or resolved_caller == "unknown":
            if self._default_caller and self._default_caller != "unknown":
                resolved_caller = self._default_caller
            else:
                resolved_caller = _infer_caller_from_stack()

        if priority is not None:
            resolved_prio = RequestPriority(priority)
        elif _PRIORITY_CTX.get() is not None:
            resolved_prio = _PRIORITY_CTX.get()  # type: ignore[assignment]
        elif self._default_priority is not None:
            resolved_prio = self._default_priority
        elif method.upper() in ("POST", "PUT", "DELETE", "PATCH"):
            resolved_prio = RequestPriority.HIGH
        else:
            resolved_prio = RequestPriority.LOW

        return resolved_caller, resolved_prio

    async def _request(self, method: str, url: str, **kwargs) -> Any:
        explicit_caller = kwargs.pop("caller", None)
        explicit_priority = kwargs.pop("priority", None)
        caller, priority = self._resolve_caller_and_priority(method, explicit_caller, explicit_priority)

        if self._manager is not None:
            return await self._manager._paced_request(
                self,
                method,
                url,
                caller=caller,
                priority=priority,
                **kwargs,
            )

        # Standalone fallback without IFLiveManager (unit tests / isolated calls)
        full_url = f"{self.base_url}{url}"
        max_retries = 2
        for attempt in range(max_retries):
            async with self._http.request(method, full_url, **kwargs) as response:
                raw_text = await response.text()
                try:
                    body = json.loads(raw_text) if raw_text else None
                except (ValueError, TypeError):
                    body = None

                if response.status == 200:
                    if isinstance(body, dict):
                        return _parse_if_response(body)
                    raise IFLiveError(200, -1, raw_text[:300])

                if response.status == 429 and attempt < max_retries - 1:
                    retry_seconds = self._parse_retry_after(response, body)
                    await asyncio.sleep(retry_seconds)
                    continue

                exc_cls = _STATUS_ERROR_MAP.get(response.status, IFLiveError)
                error_code = body.get("errorCode", response.status) if isinstance(body, dict) else response.status
                detail = (
                    (body.get("error") or body.get("detail") or body.get("result") or str(body))
                    if isinstance(body, dict)
                    else (raw_text[:300] or response.reason or f"HTTP {response.status}")
                )
                raise exc_cls(response.status, error_code, str(detail))

    def _emit_mutation(self, action: str, **payload: Any) -> None:
        if self._manager is not None:
            self._manager._notify_schedule_mutation(action, **payload)

    async def list_organizations(self) -> list[IFOrganization]:
        result = await self._request("GET", "/live/organizations")
        return [_build_if_org(o) for o in result]

    async def get_organization(self, organization_id: str) -> IFOrganization:
        result = await self._request("GET", f"/live/organizations/{organization_id}")
        return _build_if_org(result)

    async def list_organization_members(self, organization_id: str) -> list[IFOrganizationMember]:
        result = await self._request("GET", f"/live/organizations/{organization_id}/members")
        return [_build_if_member(m) for m in result]

    async def list_organization_aircraft(self, organization_id: str) -> list[IFAircraft]:
        result = await self._request("GET", f"/live/organizations/{organization_id}/aircraft")
        return [_build_if_aircraft(a) for a in result]

    async def list_organization_schedules(
        self,
        organization_id: str,
        page: int = 1,
        page_size: int = 100,
        aircraft_ids: list[str] | None = None,
    ) -> IFPage:
        params: dict[str, Any] = {"page": page, "pageSize": page_size}
        if aircraft_ids:
            params["aircraftId"] = aircraft_ids
        result = await self._request("GET", f"/live/organizations/{organization_id}/schedules", params=params)
        return _build_if_page(result, _build_if_schedule)

    async def get_aircraft(self, aircraft_id: str) -> IFAircraft:
        result = await self._request("GET", f"/live/aircraft/{aircraft_id}")
        return _build_if_aircraft(result)

    async def get_aircraft_position(self, aircraft_id: str) -> IFAircraftPosition:
        result = await self._request("GET", f"/live/aircraft/{aircraft_id}/position")
        return _build_if_position(result)

    async def list_aircraft_flights(self, aircraft_id: str, page: int = 1, page_size: int = 25) -> IFPage:
        result = await self._request("GET", f"/live/aircraft/{aircraft_id}/flights", params={"page": page, "pageSize": page_size})
        return _build_if_page(result, lambda r: r)

    async def list_aircraft_schedules(self, aircraft_id: str) -> list[IFSchedule]:
        result = await self._request("GET", f"/live/aircraft/{aircraft_id}/schedules")
        return [_build_if_schedule(s) for s in result]

    async def create_schedule(self, aircraft_id: str, data: IFScheduleRequest) -> IFSchedule:
        result = await self._request(
            "POST",
            f"/live/aircraft/{aircraft_id}/schedules",
            json=_schedule_request_body(data),
            priority=RequestPriority.HIGH,
        )
        schedule = _build_if_schedule(result)
        self._emit_mutation("create_schedule", aircraft_id=aircraft_id, schedule=schedule)
        return schedule

    async def update_schedule(self, schedule_id: str, data: IFScheduleRequest) -> IFSchedule:
        result = await self._request(
            "PUT",
            f"/live/schedules/{schedule_id}",
            json=_schedule_request_body(data),
            priority=RequestPriority.HIGH,
        )
        schedule = _build_if_schedule(result)
        self._emit_mutation("update_schedule", schedule_id=schedule_id, schedule=schedule)
        return schedule

    async def update_flightplan(self, schedule_id: str, flight_plan: str | None) -> IFSchedule:
        result = await self._request(
            "PUT",
            f"/live/schedules/{schedule_id}/flightplan",
            json={"flightPlan": flight_plan},
            priority=RequestPriority.HIGH,
        )
        schedule = _build_if_schedule(result)
        self._emit_mutation("update_flightplan", schedule_id=schedule_id, schedule=schedule)
        return schedule

    async def assign_crew(self, schedule_id: str, user_id: str, role: int) -> IFSchedule:
        result = await self._request(
            "PUT",
            f"/live/schedules/{schedule_id}/crew/{user_id}",
            json={"role": role},
            priority=RequestPriority.HIGH,
        )
        schedule = _build_if_schedule(result)
        self._emit_mutation("assign_crew", schedule_id=schedule_id, schedule=schedule)
        return schedule

    async def remove_crew(self, schedule_id: str, user_id: str) -> IFSchedule:
        result = await self._request(
            "DELETE",
            f"/live/schedules/{schedule_id}/crew/{user_id}",
            priority=RequestPriority.HIGH,
        )
        schedule = _build_if_schedule(result)
        self._emit_mutation("remove_crew", schedule_id=schedule_id, schedule=schedule)
        return schedule

    async def reorder_schedules(self, aircraft_id: str, schedule_id: str, after_id: str | None = None) -> bool:
        result = await self._request(
            "PUT",
            f"/live/aircraft/{aircraft_id}/schedules/reorder",
            json={"scheduleId": schedule_id, "afterId": after_id},
            priority=RequestPriority.HIGH,
        )
        ok = result is True
        if ok:
            self._emit_mutation("reorder_schedules", aircraft_id=aircraft_id, schedule_id=schedule_id, after_id=after_id)
        return ok

    async def delete_schedule(self, schedule_id: str) -> bool:
        result = await self._request(
            "DELETE",
            f"/live/schedules/{schedule_id}",
            priority=RequestPriority.HIGH,
        )
        ok = result is True
        if ok:
            self._emit_mutation("delete_schedule", schedule_id=schedule_id)
        return ok


@dataclass
class _RequestTrace:
    ts: float
    priority: RequestPriority
    caller: str
    method: str
    url: str
    status: int


class IFLiveManager:
    """Manages OAuth2 tokens, shared persistent HTTP session, global 20 req/min rate pacing, and PM2 telemetry."""

    WINDOW_SECONDS = 60.0
    GLOBAL_MAX_PER_MIN = max(4, min(20, int(os.getenv("IF_V3_MAX_REQ_PER_MIN", "18") or 18)))
    LOW_MAX_PER_MIN = max(2, min(GLOBAL_MAX_PER_MIN - 2, int(os.getenv("IF_V3_LOW_MAX_REQ_PER_MIN", "12") or 12)))
    MIN_LOW_SPACING_SECONDS = max(0.0, float(os.getenv("IF_V3_LOW_SPACING_SECONDS", "1.2") or 1.2))
    HIGH_MAX_WAIT_SECONDS = max(2.0, float(os.getenv("IF_V3_HIGH_MAX_WAIT_SECONDS", "18.0") or 18.0))
    LOW_MAX_WAIT_SECONDS = max(1.0, float(os.getenv("IF_V3_LOW_MAX_WAIT_SECONDS", "8.0") or 8.0))

    def __init__(self, bot):
        self.bot = bot
        self.client_id = os.getenv("IF_CLIENT_ID")
        self.client_secret = os.getenv("IF_CLIENT_SECRET", "")
        self.redirect_uri = os.getenv("IF_REDIRECT_URI")
        self.auth_base_url = os.getenv("IF_AUTH_BASE_URL", "https://api.infiniteflight.com/auth/v2").rstrip("/")
        self.api_base_url = os.getenv("IF_API_BASE_URL", "https://api.infiniteflight.com/public/v3").rstrip("/")
        self.scopes = os.getenv("IF_SCOPES", DEFAULT_SCOPES)

        self._auth_session: aiohttp.ClientSession | None = None
        self._api_session: aiohttp.ClientSession | None = None
        self._token_lock = asyncio.Lock()

        # Global sliding-window pacer & circuit-breaker state
        self._pace_lock = asyncio.Lock()
        self._req_history: deque[_RequestTrace] = deque(maxlen=256)
        self._last_low_req_at: float = 0.0
        self._high_waiters: int = 0
        self._rate_limited_until_mono: float = 0.0
        self._rate_limited_until_utc: Optional[datetime] = None
        self._cooldown_hooks: list[Callable[[Optional[datetime]], Any]] = []
        self._stats_429_count: int = 0
        self._stats_total_count: int = 0

    async def _get_auth_session(self) -> aiohttp.ClientSession:
        if self._auth_session is None or self._auth_session.closed:
            self._auth_session = aiohttp.ClientSession(
                headers={"Content-Type": "application/x-www-form-urlencoded"}
            )
        return self._auth_session

    async def _get_shared_api_session(self, timeout: Optional[aiohttp.ClientTimeout] = None) -> aiohttp.ClientSession:
        if self._api_session is None or self._api_session.closed:
            self._api_session = aiohttp.ClientSession(
                headers={"Accept": "application/json"},
                timeout=timeout or aiohttp.ClientTimeout(total=30.0),
            )
        return self._api_session

    def _require_api_session(self) -> aiohttp.ClientSession:
        if self._api_session is None or self._api_session.closed:
            raise RuntimeError("IFLiveManager shared API session is not open")
        return self._api_session

    async def close(self):
        if getattr(self, "_fleet_service", None) is not None:
            try:
                await self._fleet_service.shutdown()
            except Exception:
                log.exception("[IF-V3] Failed saving LiveFleetService state during shutdown")
        if self._auth_session and not self._auth_session.closed:
            await self._auth_session.close()
            self._auth_session = None
        if self._api_session and not self._api_session.closed:
            await self._api_session.close()
            self._api_session = None

    def register_cooldown_hook(self, callback: Callable[[Optional[datetime]], Any]) -> None:
        if callback not in self._cooldown_hooks:
            self._cooldown_hooks.append(callback)

    def _prune_window_locked(self, now: float) -> None:
        cutoff = now - self.WINDOW_SECONDS
        while self._req_history and self._req_history[0].ts <= cutoff:
            self._req_history.popleft()

    def set_global_cooldown(self, retry_seconds: float, *, persist: bool = True, reason: str = "") -> datetime:
        """Activate a global rate-limit cooldown across all cogs and background workers."""
        now_mono = time.monotonic()
        delay = max(1.0, float(retry_seconds))
        target_mono = now_mono + delay
        if target_mono > self._rate_limited_until_mono:
            self._rate_limited_until_mono = target_mono
            self._rate_limited_until_utc = datetime.now(timezone.utc) + timedelta(seconds=delay)
        if persist:
            for hook in list(self._cooldown_hooks):
                try:
                    hook(self._rate_limited_until_utc)
                except Exception:
                    log.debug("[IF-V3] Cooldown persistence hook raised", exc_info=True)
        if reason:
            log.warning("[IF-V3-COOLDOWN] Global cooldown active for %.1fs (%s)", delay, reason)
        return self._rate_limited_until_utc or datetime.now(timezone.utc)

    def restore_persisted_cooldown(self, cooldown_until_utc: Optional[datetime]) -> float:
        """Restore an active cooldown after a crash/restart so boot never hammers a live 429 ban."""
        if not cooldown_until_utc:
            return 0.0
        dt = cooldown_until_utc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        remaining = (dt - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0.5:
            return 0.0
        # Cap restored cooldown defensively at 15 minutes in case of system clock skew
        remaining = min(remaining, 900.0)
        self.set_global_cooldown(remaining, persist=False, reason="restored from disk snapshot after restart")
        return remaining

    def cooldown_remaining_seconds(self) -> float:
        now = time.monotonic()
        return max(0.0, self._rate_limited_until_mono - now)

    def available_low_budget(self) -> int:
        """Return how many LOW-priority requests can fire right now without crossing LOW_MAX_PER_MIN."""
        now = time.monotonic()
        if now < self._rate_limited_until_mono:
            return 0
        if self._high_waiters > 0:
            return 0
        cutoff = now - self.WINDOW_SECONDS
        active_in_window = sum(1 for item in self._req_history if item.ts > cutoff)
        return max(0, self.LOW_MAX_PER_MIN - active_in_window)

    def caller_breakdown_60s(self) -> Dict[str, int]:
        now = time.monotonic()
        cutoff = now - self.WINDOW_SECONDS
        counts: Dict[str, int] = {}
        for item in self._req_history:
            if item.ts > cutoff:
                counts[item.caller] = counts.get(item.caller, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))

    def get_rate_limit_state(self) -> Dict[str, Any]:
        now = time.monotonic()
        cutoff = now - self.WINDOW_SECONDS
        active = [item for item in self._req_history if item.ts > cutoff]
        used = len(active)
        cd = max(0.0, self._rate_limited_until_mono - now)
        return {
            "used_60s": used,
            "global_max_per_min": self.GLOBAL_MAX_PER_MIN,
            "low_max_per_min": self.LOW_MAX_PER_MIN,
            "high_remaining": 0 if cd > 0 else max(0, self.GLOBAL_MAX_PER_MIN - used),
            "low_remaining": 0 if cd > 0 else max(0, self.LOW_MAX_PER_MIN - used),
            "cooldown_remaining_seconds": round(cd, 1),
            "cooldown_until_utc": self._rate_limited_until_utc.isoformat() if cd > 0 and self._rate_limited_until_utc else None,
            "high_waiters": self._high_waiters,
            "total_requests": self._stats_total_count,
            "total_429": self._stats_429_count,
            "callers_60s": self.caller_breakdown_60s(),
        }

    def log_window_summary(self, note: str = "") -> None:
        state = self.get_rate_limit_state()
        callers = ", ".join(f"{k}={v}" for k, v in list(state["callers_60s"].items())[:6]) or "none"
        suffix = f" | {note}" if note else ""
        log.info(
            "[IF-V3-BUDGET] used_60s=%d/%d (low_cap=%d, high_rem=%d, low_rem=%d) cooldown=%.1fs 429_total=%d callers=[%s]%s",
            state["used_60s"],
            state["global_max_per_min"],
            state["low_max_per_min"],
            state["high_remaining"],
            state["low_remaining"],
            state["cooldown_remaining_seconds"],
            state["total_429"],
            callers,
            suffix,
        )

    async def _acquire_slot(self, caller: str, priority: RequestPriority, method: str, url: str) -> tuple[float, int]:
        """Acquire a rate-limit slot in the rolling 60s window; returns (waited_seconds, used_after_acquire)."""
        start_wait = time.monotonic()
        is_high = priority == RequestPriority.HIGH
        if is_high:
            self._high_waiters += 1
        try:
            while True:
                sleep_for = 0.0
                async with self._pace_lock:
                    now = time.monotonic()
                    self._prune_window_locked(now)

                    # 1. Check active global 429 cooldown
                    if now < self._rate_limited_until_mono:
                        rem = self._rate_limited_until_mono - now
                        elapsed_wait = now - start_wait
                        if not is_high or (elapsed_wait + rem) > self.HIGH_MAX_WAIT_SECONDS:
                            raise IFLiveRateLimitError(
                                429,
                                429,
                                f"IF API global cooldown active ({rem:.1f}s remaining)",
                            )
                        sleep_for = min(rem + 0.15, 5.0)
                    # 2. Yield background LOW work when any HIGH user action is waiting
                    elif not is_high and self._high_waiters > 0:
                        elapsed_wait = now - start_wait
                        if elapsed_wait >= self.LOW_MAX_WAIT_SECONDS:
                            raise IFLiveRateLimitError(
                                429,
                                429,
                                "Background IF v3 request yielded to interactive traffic",
                            )
                        sleep_for = 0.15
                    else:
                        # 3. Check rolling 60s budget & minimum background spacing
                        used = len(self._req_history)
                        cap = self.GLOBAL_MAX_PER_MIN if is_high else self.LOW_MAX_PER_MIN
                        wait_budget = 0.0
                        if used >= cap and self._req_history:
                            oldest = self._req_history[0].ts
                            wait_budget = max(0.05, (oldest + self.WINDOW_SECONDS + 0.05) - now)
                        wait_spacing = 0.0
                        if not is_high and self._last_low_req_at > 0.0:
                            since_low = now - self._last_low_req_at
                            if since_low < self.MIN_LOW_SPACING_SECONDS:
                                wait_spacing = self.MIN_LOW_SPACING_SECONDS - since_low

                        need_wait = max(wait_budget, wait_spacing)
                        if need_wait <= 0.0:
                            trace = _RequestTrace(
                                ts=now,
                                priority=priority,
                                caller=caller,
                                method=method,
                                url=url,
                                status=0,
                            )
                            self._req_history.append(trace)
                            if not is_high:
                                self._last_low_req_at = now
                            self._stats_total_count += 1
                            return (now - start_wait), len(self._req_history)

                        elapsed_wait = now - start_wait
                        max_wait = self.HIGH_MAX_WAIT_SECONDS if is_high else self.LOW_MAX_WAIT_SECONDS
                        if (elapsed_wait + need_wait) > max_wait:
                            raise IFLiveRateLimitError(
                                429,
                                429,
                                f"IF v3 local budget saturated ({used}/{cap} in last 60s; next slot in {need_wait:.1f}s)",
                            )
                        sleep_for = min(need_wait, 2.0)

                await asyncio.sleep(sleep_for)
        finally:
            if is_high:
                self._high_waiters = max(0, self._high_waiters - 1)

    async def _paced_request(
        self,
        client: IFLiveClient,
        method: str,
        url: str,
        *,
        caller: str,
        priority: RequestPriority,
        **kwargs,
    ) -> Any:
        session = await self._get_shared_api_session(timeout=client._timeout)
        full_url = f"{client.base_url}{url}"
        max_attempts = 2 if priority == RequestPriority.HIGH else 1

        req_headers = dict(kwargs.pop("headers", {}) or {})
        req_headers["Authorization"] = f"Bearer {client.access_token}"
        req_headers.setdefault("Accept", "application/json")

        for attempt in range(max_attempts):
            waited_s, used_in_win = await self._acquire_slot(caller, priority, method, url)
            t0 = time.monotonic()
            async with session.request(method, full_url, headers=req_headers, **kwargs) as response:
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                raw_text = await response.text()
                try:
                    body = json.loads(raw_text) if raw_text else None
                except (ValueError, TypeError):
                    body = None

                prio_tag = "H" if priority == RequestPriority.HIGH else "L"
                if response.status == 200:
                    log.info(
                        "[IF-V3] caller=%s prio=%s %s %s -> 200 (%.0fms, wait=%.2fs, win=%d/%d)",
                        caller,
                        prio_tag,
                        method,
                        url,
                        elapsed_ms,
                        waited_s,
                        used_in_win,
                        self.GLOBAL_MAX_PER_MIN,
                    )
                    if isinstance(body, dict):
                        return _parse_if_response(body)
                    raise IFLiveError(200, -1, raw_text[:300])

                if response.status == 429:
                    self._stats_429_count += 1
                    retry_seconds = IFLiveClient._parse_retry_after(response, body)
                    self.set_global_cooldown(retry_seconds, persist=True, reason=f"HTTP 429 from {caller} on {url}")
                    rl_headers = {
                        k: v
                        for k, v in response.headers.items()
                        if "retry" in k.lower() or "rate" in k.lower()
                    }
                    breakdown = self.caller_breakdown_60s()
                    log.warning(
                        "[IF-V3-429] caller=%s prio=%s %s %s -> 429 retry_after=%.1fs headers=%s callers_60s=%s",
                        caller,
                        prio_tag,
                        method,
                        url,
                        retry_seconds,
                        rl_headers,
                        breakdown,
                    )
                    if priority == RequestPriority.HIGH and attempt < max_attempts - 1 and retry_seconds <= self.HIGH_MAX_WAIT_SECONDS:
                        await asyncio.sleep(retry_seconds)
                        continue
                    raise IFLiveRateLimitError(
                        429,
                        body.get("errorCode", 429) if isinstance(body, dict) else 429,
                        f"Rate limited on {url}; cooldown {retry_seconds:.1f}s",
                    )

                exc_cls = _STATUS_ERROR_MAP.get(response.status, IFLiveError)
                error_code = body.get("errorCode", response.status) if isinstance(body, dict) else response.status
                detail = (
                    (body.get("error") or body.get("detail") or body.get("result") or str(body))
                    if isinstance(body, dict)
                    else (raw_text[:300] or response.reason or f"HTTP {response.status}")
                )
                log.warning(
                    "[IF-V3] caller=%s prio=%s %s %s -> HTTP %d (%.0fms, err=%s)",
                    caller,
                    prio_tag,
                    method,
                    url,
                    response.status,
                    elapsed_ms,
                    str(detail)[:160],
                )
                raise exc_cls(response.status, error_code, str(detail))

    def _notify_schedule_mutation(self, action: str, **payload: Any) -> None:
        fleet_service = getattr(self, "_fleet_service", None)
        if fleet_service is not None and hasattr(fleet_service, "apply_schedule_mutation"):
            try:
                fleet_service.apply_schedule_mutation(action, **payload)
            except Exception:
                log.debug("[IF-V3] Optimistic schedule cache update failed for %s", action, exc_info=True)

    async def _token_request(self, body: dict) -> dict:
        session = await self._get_auth_session()
        url = f"{self.auth_base_url}/connect/token"
        async with session.post(url, data=body) as response:
            if response.status == 200:
                return await response.json()
            text = await response.text()
            try:
                err = await response.json()
                detail = err.get("error_description", text)
            except Exception:
                detail = text
            raise IFLiveAuthError(response.status, 0, detail)

    async def exchange_authorization_code(self, code: str, code_verifier: str) -> dict:
        body = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "code_verifier": code_verifier,
            "client_id": self.client_id,
        }
        if self.client_secret:
            body["client_secret"] = self.client_secret
        return await self._token_request(body)

    async def refresh_access_token(self, refresh_token: str) -> dict:
        body = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.client_id,
        }
        if self.client_secret:
            body["client_secret"] = self.client_secret
        return await self._token_request(body)

    def build_authorize_url(
        self,
        state: str | None = None,
        code_challenge: str | None = None,
        force_consent: bool = False,
    ) -> tuple[str, str, str]:
        code_verifier = generate_code_verifier()
        challenge = code_challenge or generate_code_challenge(code_verifier)
        state = state or secrets.token_urlsafe(32)
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": self.scopes,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if force_consent:
            params["prompt"] = "consent"
        url = f"{self.auth_base_url}/connect/authorize?{urllib.parse.urlencode(params)}"
        return url, state, code_verifier

    async def begin_authorization(self, pilot_id: int, force_consent: bool = False) -> str:
        url, state, verifier = self.build_authorize_url(force_consent=force_consent)
        await self.bot.if_live_tokens_model.set_pending(pilot_id, state, verifier)
        return url

    async def handle_callback(self, pilot_id: int, code: str, state: str) -> dict:
        token_row = await self.bot.if_live_tokens_model.get_pending_by_state(state)
        if token_row is None:
            token_row = await self.bot.if_live_tokens_model.get_by_pilot_id(pilot_id)
            if token_row is None or not token_row.get("access_token", "").startswith("pending:"):
                raise IFLiveAuthError(400, 0, "No pending authorization")

        parts = token_row["access_token"].split(":", 2)
        if len(parts) < 3:
            raise IFLiveAuthError(400, 0, "Corrupt pending authorization")
        saved_state = parts[1]
        code_verifier = parts[2]
        if saved_state != state:
            raise IFLiveAuthError(400, 0, "State mismatch")

        token_data = await self.exchange_authorization_code(code, code_verifier)
        expires_in = token_data.get("expires_in", 1800)
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

        await self.bot.if_live_tokens_model.save_token(
            pilot_id=pilot_id,
            access_token=token_data["access_token"],
            refresh_token=token_data.get("refresh_token", ""),
            expires_at=expires_at,
            scope=token_data.get("scope", ""),
        )
        return token_data

    @staticmethod
    def _is_token_expiring(expires_at: Any) -> bool:
        if not expires_at:
            return False
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        return expires_at < datetime.now(timezone.utc) + timedelta(seconds=60)

    async def get_client(
        self,
        pilot_id: int = 1,
        *,
        caller: str | None = None,
        priority: RequestPriority | None = None,
    ) -> IFLiveClient:
        token_row = await self.bot.if_live_tokens_model.get_by_pilot_id(1)

        if token_row is None or not token_row.get("refresh_token"):
            raise IFLiveAuthError(401, 0, "No stored token for this pilot")

        if self._is_token_expiring(token_row.get("expires_at")):
            async with self._token_lock:
                token_row = await self.bot.if_live_tokens_model.get_by_pilot_id(1)
                if token_row is None or not token_row.get("refresh_token"):
                    raise IFLiveAuthError(401, 0, "No stored token for this pilot")
                if self._is_token_expiring(token_row.get("expires_at")):
                    await self._refresh_token(token_row)
                    token_row = await self.bot.if_live_tokens_model.get_by_pilot_id(1)

                if token_row is None or not token_row.get("access_token"):
                    raise IFLiveAuthError(401, 0, "Token refresh failed")

        resolved_caller = caller or _CALLER_CTX.get() or "unknown"
        resolved_prio = priority if priority is not None else _PRIORITY_CTX.get()
        return IFLiveClient(
            token_row["access_token"],
            base_url=self.api_base_url,
            manager=self,
            default_caller=resolved_caller,
            default_priority=resolved_prio,
        )

    async def _refresh_token(self, token_row: dict) -> None:
        refresh_token = token_row.get("refresh_token", "")
        if not refresh_token:
            raise IFLiveAuthError(
                401, 0,
                "No refresh token; re-authorization is required."
            )

        try:
            token_data = await self.refresh_access_token(refresh_token)
        except IFLiveAuthError as exc:
            detail = str(exc).lower()
            if any(term in detail for term in (
                "invalid_grant",
                "refresh token",
                "no longer valid",
                "revoked",
            )):
                raise IFLiveAuthError(
                    401, 0,
                    "Refresh token was rejected. Re-authorization is required "
                    "unless Infinite Flight supports an access-token recovery flow."
                ) from exc
            raise

        expires_in = token_data.get("expires_in", 1800)
        expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=int(expires_in)
        )

        await self.bot.if_live_tokens_model.update_token(
            pilot_id=token_row["pilot_id"],
            access_token=token_data["access_token"],
            refresh_token=token_data.get("refresh_token") or refresh_token,
            expires_at=expires_at,
            scope=token_data.get("scope", token_row.get("scope", "")),
        )

    async def revoke(self, pilot_id: int) -> None:
        await self.bot.if_live_tokens_model.delete_token(pilot_id)

    @property
    def fleet_service(self):
        if getattr(self, "_fleet_service", None) is None:
            from api.live_fleet_state import LiveFleetService
            v2_api = getattr(self.bot, "if_api_manager", None)
            self._fleet_service = LiveFleetService(self, v2_api=v2_api)
        return self._fleet_service

    async def get_live_fleet(self, organization_id: str | None = None, force_refresh: bool = False, pilot_id: int = 1):
        """Fetch or return cached snapshot of the organization's fleet states."""
        return await self.fleet_service.get_live_fleet(organization_id, force_refresh=force_refresh, pilot_id=pilot_id)

    async def get_organization_members_lifts(self, organization_id: str | None = None, force_refresh: bool = False, pilot_id: int = 1):
        """Fetch or return 15-minute cached organization member lift counts."""
        return await self.fleet_service.get_organization_members_lifts(
            organization_id,
            force_refresh=force_refresh,
            pilot_id=pilot_id,
        )


# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] import asyncio
# [LEGACY] import json
# [LEGACY] import re
# [LEGACY] import base64
# [LEGACY] import hashlib
# [LEGACY] import os
# [LEGACY] import secrets
# [LEGACY] import urllib.parse
# [LEGACY] from dataclasses import dataclass, field
# [LEGACY] from datetime import datetime, timedelta, timezone
# [LEGACY] from email.utils import parsedate_to_datetime
# [LEGACY] from enum import IntEnum
# [LEGACY] from typing import Any, Optional, Dict, List
# [LEGACY] 
# [LEGACY] import aiohttp
# [LEGACY] import logging
# [LEGACY] 
# [LEGACY] log = logging.getLogger(__name__)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class PersistentOrganizationType(IntEnum):
# [LEGACY]     AUTO_JOIN = 0
# [LEGACY]     MANUAL_JOIN = 1
# [LEGACY]     APPLY_TO_JOIN = 2
# [LEGACY]     INVITE_ONLY = 3
# [LEGACY]     SINGLE_MEMBER = 4
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class OrganizationOperationType(IntEnum):
# [LEGACY]     UNDEFINED = 0
# [LEGACY]     AIRLINE = 1
# [LEGACY]     CHARTER = 2
# [LEGACY]     FREIGHT = 3
# [LEGACY]     MILITARY = 4
# [LEGACY]     FLIGHT_SCHOOL = 5
# [LEGACY]     PRIVATE = 6
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class WorldType(IntEnum):
# [LEGACY]     SOLO = 0
# [LEGACY]     CASUAL = 1
# [LEGACY]     TRAINING = 2
# [LEGACY]     EXPERT = 3
# [LEGACY]     PRIVATE = 4
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class PersistentOrganizationRecordStatus(IntEnum):
# [LEGACY]     ACTIVE = 0
# [LEGACY]     SUSPENDED = 1
# [LEGACY]     DELETED = 2
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class PersistentAircraftRecordStatus(IntEnum):
# [LEGACY]     ACTIVE = 0
# [LEGACY]     DELETED = 1
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class PersistentAircraftVisibility(IntEnum):
# [LEGACY]     UNKNOWN = 0
# [LEGACY]     VISIBLE = 1
# [LEGACY]     HANGARED = 2
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class ScheduledFlightStatus(IntEnum):
# [LEGACY]     UNKNOWN = 0
# [LEGACY]     SCHEDULED = 1
# [LEGACY]     BOARDING = 2
# [LEGACY]     BOARDED = 3
# [LEGACY]     TAXIING_TO_RUNWAY = 4
# [LEGACY]     IN_FLIGHT = 6
# [LEGACY]     DIVERTED = 7
# [LEGACY]     DELAYED = 8
# [LEGACY]     CANCELLED = 9
# [LEGACY]     TAXIING_TO_PARKING = 10
# [LEGACY]     ARRIVED = 11
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class PersistentFlightType(IntEnum):
# [LEGACY]     NONE = 0
# [LEGACY]     COMMERCIAL = 1
# [LEGACY]     CHARTER = 2
# [LEGACY]     CARGO = 3
# [LEGACY]     TRAINING = 4
# [LEGACY]     TEST_FLIGHT = 5
# [LEGACY]     MEDICAL_EMERGENCY = 6
# [LEGACY]     MILITARY = 7
# [LEGACY]     VIP_EXECUTIVE = 8
# [LEGACY]     HUMANITARIAN_RELIEF = 9
# [LEGACY]     GENERAL_AVIATION = 10
# [LEGACY]     AIRSHOW = 11
# [LEGACY]     OTHER = 12
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class PersistentOrganizationMemberRole(IntEnum):
# [LEGACY]     MEMBER = 0
# [LEGACY]     ADMIN = 1
# [LEGACY]     OWNER = 2
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class AircraftPersistenceState(IntEnum):
# [LEGACY]     UNKNOWN = 0
# [LEGACY]     ON_GROUND = 1
# [LEGACY]     IN_FLIGHT = 2
# [LEGACY]     CANCELLED = 3
# [LEGACY]     STOPPED = 4
# [LEGACY]     MAINTENANCE = 5
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class AircraftFlightStatus(IntEnum):
# [LEGACY]     ACTIVE = 0
# [LEGACY]     COMPLETED = 1
# [LEGACY]     CANCELLED = 2
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class PersistentFlightCrewMemberRole(IntEnum):
# [LEGACY]     CAPTAIN = 0
# [LEGACY]     FIRST_OFFICER = 1
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class IFOrganization:
# [LEGACY]     id: str
# [LEGACY]     name: str
# [LEGACY]     type: int
# [LEGACY]     operation_type: int
# [LEGACY]     world_type: int
# [LEGACY]     status: int
# [LEGACY]     description: str | None = None
# [LEGACY]     role: int | None = None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class IFOrganizationMember:
# [LEGACY]     user_id: str
# [LEGACY]     username: str | None
# [LEGACY]     role: int
# [LEGACY]     joined_at: str
# [LEGACY]     active_lifts: int = 0
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class IFAircraft:
# [LEGACY]     id: str
# [LEGACY]     aircraft_id: str
# [LEGACY]     organization_id: str
# [LEGACY]     registration: str
# [LEGACY]     status: int
# [LEGACY]     visibility: int
# [LEGACY]     fleet_priority: int | None = None
# [LEGACY]     fleet_rank: int = 0
# [LEGACY]     is_fleet_active_slot: bool = True
# [LEGACY]     created_at: str = ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class IFAircraftPosition:
# [LEGACY]     id: str
# [LEGACY]     state: int
# [LEGACY]     is_on_ground: bool
# [LEGACY]     latitude: float
# [LEGACY]     longitude: float
# [LEGACY]     altitude: float
# [LEGACY]     heading: float
# [LEGACY]     speed: float
# [LEGACY]     vertical_speed: float
# [LEGACY]     last_pilot_id: str | None = None
# [LEGACY]     last_pilot_username: str | None = None
# [LEGACY]     updated_at: str = ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class IFSchedule:
# [LEGACY]     id: str
# [LEGACY]     status: int
# [LEGACY]     callsign: str
# [LEGACY]     organization_id: str
# [LEGACY]     aircraft_id: str
# [LEGACY]     flight_type: int
# [LEGACY]     origin_icao: str
# [LEGACY]     destination_icao: str
# [LEGACY]     scheduled_departure_utc: str
# [LEGACY]     scheduled_arrival_utc: str
# [LEGACY]     is_timeless: bool = False
# [LEGACY]     actual_departure_utc: str | None = None
# [LEGACY]     actual_arrival_utc: str | None = None
# [LEGACY]     briefing: str | None = None
# [LEGACY]     debriefing: str | None = None
# [LEGACY]     flight_plan: str | None = None
# [LEGACY]     crew: list = field(default_factory=list)
# [LEGACY]     sequence: int = 0
# [LEGACY]     created_at: str = ""
# [LEGACY]     updated_at: str = ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class IFScheduleRequest:
# [LEGACY]     callsign: str
# [LEGACY]     flight_type: PersistentFlightType
# [LEGACY]     origin_icao: str
# [LEGACY]     destination_icao: str
# [LEGACY]     scheduled_departure_utc: str | None = None
# [LEGACY]     scheduled_arrival_utc: str | None = None
# [LEGACY]     is_timeless: bool = False
# [LEGACY]     briefing: str | None = None
# [LEGACY]     flight_plan: str | None = None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class IFScheduleFlightPlanRequest:
# [LEGACY]     flight_plan: str | None = None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class IFScheduleReorderRequest:
# [LEGACY]     schedule_id: str
# [LEGACY]     after_id: str | None = None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] @dataclass
# [LEGACY] class IFPage:
# [LEGACY]     items: list
# [LEGACY]     page: int
# [LEGACY]     page_size: int
# [LEGACY]     total_count: int
# [LEGACY]     total_pages: int
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class IFLiveError(Exception):
# [LEGACY]     def __init__(self, status_code: int, error_code: int, detail: str = ""):
# [LEGACY]         self.status_code = status_code
# [LEGACY]         self.error_code = error_code
# [LEGACY]         self.detail = detail
# [LEGACY]         super().__init__(f"IF API error {error_code} (HTTP {status_code}): {detail}")
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class IFLiveAuthError(IFLiveError):
# [LEGACY]     pass
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class IFLiveForbiddenError(IFLiveError):
# [LEGACY]     pass
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class IFLiveNotFoundError(IFLiveError):
# [LEGACY]     pass
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class IFLiveRateLimitError(IFLiveError):
# [LEGACY]     pass
# [LEGACY] 
# [LEGACY] 
# [LEGACY] _STATUS_ERROR_MAP = {
# [LEGACY]     401: IFLiveAuthError,
# [LEGACY]     403: IFLiveForbiddenError,
# [LEGACY]     404: IFLiveNotFoundError,
# [LEGACY]     429: IFLiveRateLimitError,
# [LEGACY] }
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _parse_if_response(body: dict) -> Any:
# [LEGACY]     error_code = body.get("errorCode", -1)
# [LEGACY]     if error_code == 0:
# [LEGACY]         return body.get("result")
# [LEGACY]     raise IFLiveError(0, error_code, body.get("error", ""))
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_if_org(raw: dict) -> IFOrganization:
# [LEGACY]     return IFOrganization(
# [LEGACY]         id=raw["id"],
# [LEGACY]         name=raw["name"],
# [LEGACY]         type=raw["type"],
# [LEGACY]         operation_type=raw["operationType"],
# [LEGACY]         world_type=raw["worldType"],
# [LEGACY]         status=raw["status"],
# [LEGACY]         description=raw.get("description"),
# [LEGACY]         role=raw.get("role"),
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_if_member(raw: dict) -> IFOrganizationMember:
# [LEGACY]     return IFOrganizationMember(
# [LEGACY]         user_id=raw["userId"],
# [LEGACY]         username=raw.get("username"),
# [LEGACY]         role=raw["role"],
# [LEGACY]         joined_at=raw["joinedAt"],
# [LEGACY]         active_lifts=raw.get("activeLifts", 0),
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_if_aircraft(raw: dict) -> IFAircraft:
# [LEGACY]     return IFAircraft(
# [LEGACY]         id=raw["id"],
# [LEGACY]         aircraft_id=raw["aircraftId"],
# [LEGACY]         organization_id=raw["organizationId"],
# [LEGACY]         registration=raw["registration"],
# [LEGACY]         status=raw["status"],
# [LEGACY]         visibility=raw["visibility"],
# [LEGACY]         fleet_priority=raw.get("fleetPriority"),
# [LEGACY]         fleet_rank=raw.get("fleetRank", 0),
# [LEGACY]         is_fleet_active_slot=raw.get("isFleetActiveSlot", True),
# [LEGACY]         created_at=raw.get("createdAt", ""),
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_if_position(raw: dict) -> IFAircraftPosition:
# [LEGACY]     return IFAircraftPosition(
# [LEGACY]         id=raw["id"],
# [LEGACY]         state=raw["state"],
# [LEGACY]         is_on_ground=raw["isOnGround"],
# [LEGACY]         latitude=raw["latitude"],
# [LEGACY]         longitude=raw["longitude"],
# [LEGACY]         altitude=raw["altitude"],
# [LEGACY]         heading=raw["heading"],
# [LEGACY]         speed=raw["speed"],
# [LEGACY]         vertical_speed=raw["verticalSpeed"],
# [LEGACY]         last_pilot_id=raw.get("lastPilotId"),
# [LEGACY]         last_pilot_username=raw.get("lastPilotUsername"),
# [LEGACY]         updated_at=raw.get("updatedAt", ""),
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_if_schedule(raw: dict) -> IFSchedule:
# [LEGACY]     return IFSchedule(
# [LEGACY]         id=raw["id"],
# [LEGACY]         status=raw["status"],
# [LEGACY]         callsign=raw["callsign"],
# [LEGACY]         organization_id=raw["organizationId"],
# [LEGACY]         aircraft_id=raw["aircraftId"],
# [LEGACY]         flight_type=raw["flightType"],
# [LEGACY]         origin_icao=raw["originIcao"],
# [LEGACY]         destination_icao=raw["destinationIcao"],
# [LEGACY]         scheduled_departure_utc=raw.get("scheduledDepartureUtc") or "",
# [LEGACY]         scheduled_arrival_utc=raw.get("scheduledArrivalUtc") or "",
# [LEGACY]         is_timeless=raw.get("isTimeless", False),
# [LEGACY]         actual_departure_utc=raw.get("actualDepartureUtc"),
# [LEGACY]         actual_arrival_utc=raw.get("actualArrivalUtc"),
# [LEGACY]         briefing=raw.get("briefing"),
# [LEGACY]         debriefing=raw.get("debriefing"),
# [LEGACY]         flight_plan=raw.get("flightPlan"),
# [LEGACY]         crew=raw.get("crew", []),
# [LEGACY]         sequence=raw.get("sequence", 0),
# [LEGACY]         created_at=raw.get("createdAt", ""),
# [LEGACY]         updated_at=raw.get("updatedAt", ""),
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_if_page(raw: dict, builder) -> IFPage:
# [LEGACY]     items = [builder(item) for item in raw.get("items", [])]
# [LEGACY]     return IFPage(
# [LEGACY]         items=items,
# [LEGACY]         page=raw.get("page", 1),
# [LEGACY]         page_size=raw.get("pageSize", 100),
# [LEGACY]         total_count=raw.get("totalCount", 0),
# [LEGACY]         total_pages=raw.get("totalPages", 0),
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _schedule_request_body(data: IFScheduleRequest) -> dict:
# [LEGACY]     body: dict[str, Any] = {
# [LEGACY]         "callsign": data.callsign,
# [LEGACY]         "flightType": int(data.flight_type),
# [LEGACY]         "originIcao": data.origin_icao.upper(),
# [LEGACY]         "destinationIcao": data.destination_icao.upper(),
# [LEGACY]     }
# [LEGACY]     if data.is_timeless:
# [LEGACY]         body["isTimeless"] = True
# [LEGACY]     else:
# [LEGACY]         if data.scheduled_departure_utc is not None:
# [LEGACY]             body["scheduledDepartureUtc"] = data.scheduled_departure_utc
# [LEGACY]         if data.scheduled_arrival_utc is not None:
# [LEGACY]             body["scheduledArrivalUtc"] = data.scheduled_arrival_utc
# [LEGACY]     if data.briefing is not None:
# [LEGACY]         body["briefing"] = data.briefing
# [LEGACY]     if data.flight_plan is not None:
# [LEGACY]         body["flightPlan"] = data.flight_plan
# [LEGACY]     return body
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def generate_code_verifier(length: int = 64) -> str:
# [LEGACY]     return secrets.token_urlsafe(length)[:128]
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def generate_code_challenge(code_verifier: str) -> str:
# [LEGACY]     digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
# [LEGACY]     return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
# [LEGACY] 
# [LEGACY] 
# [LEGACY] DEFAULT_SCOPES = "openid profile offline_access live:organizations.read live:members.read live:aircraft.read live:schedules.read live:schedules.write"
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class IFLiveClient:
# [LEGACY]     def __init__(self, access_token: str, base_url: str | None = None, timeout: float = 30.0):
# [LEGACY]         self.access_token = access_token
# [LEGACY]         self.base_url = (base_url or os.getenv("IF_API_BASE_URL", "https://api.infiniteflight.com/public/v3")).rstrip("/")
# [LEGACY]         self._session: aiohttp.ClientSession | None = None
# [LEGACY]         self._timeout = aiohttp.ClientTimeout(total=timeout)
# [LEGACY] 
# [LEGACY]     async def __aenter__(self):
# [LEGACY]         await self.open()
# [LEGACY]         return self
# [LEGACY] 
# [LEGACY]     async def __aexit__(self, *args):
# [LEGACY]         await self.close()
# [LEGACY] 
# [LEGACY]     async def open(self):
# [LEGACY]         if self._session is None or self._session.closed:
# [LEGACY]             self._session = aiohttp.ClientSession(
# [LEGACY]                 headers={
# [LEGACY]                     "Authorization": f"Bearer {self.access_token}",
# [LEGACY]                     "Accept": "application/json",
# [LEGACY]                 },
# [LEGACY]                 timeout=self._timeout,
# [LEGACY]             )
# [LEGACY]         return self
# [LEGACY] 
# [LEGACY]     async def close(self):
# [LEGACY]         if self._session and not self._session.closed:
# [LEGACY]             await self._session.close()
# [LEGACY]             self._session = None
# [LEGACY] 
# [LEGACY]     @property
# [LEGACY]     def _http(self) -> aiohttp.ClientSession:
# [LEGACY]         if self._session is None or self._session.closed:
# [LEGACY]             raise RuntimeError("Use 'async with IFLiveClient(...)' or call .open() first")
# [LEGACY]         return self._session
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def _parse_retry_after(response: aiohttp.ClientResponse, body: Any) -> float:
# [LEGACY]         """Determine delay in seconds from Retry-After header or error body."""
# [LEGACY]         header_val = response.headers.get("Retry-After")
# [LEGACY]         if header_val:
# [LEGACY]             raw_header = header_val.strip()
# [LEGACY]             try:
# [LEGACY]                 return max(1.0, float(raw_header) + 0.5)
# [LEGACY]             except ValueError:
# [LEGACY]                 try:
# [LEGACY]                     retry_dt = parsedate_to_datetime(raw_header)
# [LEGACY]                     if retry_dt.tzinfo is None:
# [LEGACY]                         retry_dt = retry_dt.replace(tzinfo=timezone.utc)
# [LEGACY]                     delta = (retry_dt - datetime.now(timezone.utc)).total_seconds()
# [LEGACY]                     return max(1.0, delta + 0.5)
# [LEGACY]                 except (TypeError, ValueError, OverflowError):
# [LEGACY]                     pass
# [LEGACY] 
# [LEGACY]         if isinstance(body, dict):
# [LEGACY]             res_str = str(body.get("result", ""))
# [LEGACY]             m = re.search(r"(\d+)\s*second", res_str)
# [LEGACY]             if m:
# [LEGACY]                 return max(1.0, float(m.group(1)) + 1.0)
# [LEGACY]         return 5.0
# [LEGACY] 
# [LEGACY]     async def _request(self, method: str, url: str, **kwargs) -> Any:
# [LEGACY]         full_url = f"{self.base_url}{url}"
# [LEGACY]         max_retries = 3
# [LEGACY]         for attempt in range(max_retries):
# [LEGACY]             async with self._http.request(method, full_url, **kwargs) as response:
# [LEGACY]                 raw_text = await response.text()
# [LEGACY]                 try:
# [LEGACY]                     body = json.loads(raw_text) if raw_text else None
# [LEGACY]                 except (ValueError, TypeError):
# [LEGACY]                     body = None
# [LEGACY] 
# [LEGACY]                 if response.status == 200:
# [LEGACY]                     if isinstance(body, dict):
# [LEGACY]                         return _parse_if_response(body)
# [LEGACY]                     raise IFLiveError(200, -1, raw_text[:300])
# [LEGACY] 
# [LEGACY]                 if response.status == 429 and attempt < max_retries - 1:
# [LEGACY]                     retry_seconds = self._parse_retry_after(response, body)
# [LEGACY]                     log.warning("IF API rate limited on %s, waiting %.1fs before retry...", url, retry_seconds)
# [LEGACY]                     await asyncio.sleep(retry_seconds)
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 exc_cls = _STATUS_ERROR_MAP.get(response.status, IFLiveError)
# [LEGACY]                 error_code = body.get("errorCode", response.status) if isinstance(body, dict) else response.status
# [LEGACY]                 if isinstance(body, dict):
# [LEGACY]                     detail = body.get("error") or body.get("detail") or body.get("result") or str(body)
# [LEGACY]                 else:
# [LEGACY]                     detail = raw_text[:300] or response.reason or f"HTTP {response.status}"
# [LEGACY]                 raise exc_cls(response.status, error_code, str(detail))
# [LEGACY] 
# [LEGACY]     async def list_organizations(self) -> list[IFOrganization]:
# [LEGACY]         result = await self._request("GET", "/live/organizations")
# [LEGACY]         return [_build_if_org(o) for o in result]
# [LEGACY] 
# [LEGACY]     async def get_organization(self, organization_id: str) -> IFOrganization:
# [LEGACY]         result = await self._request("GET", f"/live/organizations/{organization_id}")
# [LEGACY]         return _build_if_org(result)
# [LEGACY] 
# [LEGACY]     async def list_organization_members(self, organization_id: str) -> list[IFOrganizationMember]:
# [LEGACY]         result = await self._request("GET", f"/live/organizations/{organization_id}/members")
# [LEGACY]         return [_build_if_member(m) for m in result]
# [LEGACY] 
# [LEGACY]     async def list_organization_aircraft(self, organization_id: str) -> list[IFAircraft]:
# [LEGACY]         result = await self._request("GET", f"/live/organizations/{organization_id}/aircraft")
# [LEGACY]         return [_build_if_aircraft(a) for a in result]
# [LEGACY] 
# [LEGACY]     async def list_organization_schedules(self, organization_id: str, page: int = 1, page_size: int = 100, aircraft_ids: list[str] | None = None) -> IFPage:
# [LEGACY]         params = {"page": page, "pageSize": page_size}
# [LEGACY]         if aircraft_ids:
# [LEGACY]             params["aircraftId"] = aircraft_ids
# [LEGACY]         result = await self._request("GET", f"/live/organizations/{organization_id}/schedules", params=params)
# [LEGACY]         return _build_if_page(result, _build_if_schedule)
# [LEGACY] 
# [LEGACY]     async def get_aircraft(self, aircraft_id: str) -> IFAircraft:
# [LEGACY]         result = await self._request("GET", f"/live/aircraft/{aircraft_id}")
# [LEGACY]         return _build_if_aircraft(result)
# [LEGACY] 
# [LEGACY]     async def get_aircraft_position(self, aircraft_id: str) -> IFAircraftPosition:
# [LEGACY]         result = await self._request("GET", f"/live/aircraft/{aircraft_id}/position")
# [LEGACY]         return _build_if_position(result)
# [LEGACY] 
# [LEGACY]     async def list_aircraft_flights(self, aircraft_id: str, page: int = 1, page_size: int = 25) -> IFPage:
# [LEGACY]         result = await self._request("GET", f"/live/aircraft/{aircraft_id}/flights", params={"page": page, "pageSize": page_size})
# [LEGACY]         return _build_if_page(result, lambda r: r)
# [LEGACY] 
# [LEGACY]     async def list_aircraft_schedules(self, aircraft_id: str) -> list[IFSchedule]:
# [LEGACY]         result = await self._request("GET", f"/live/aircraft/{aircraft_id}/schedules")
# [LEGACY]         return [_build_if_schedule(s) for s in result]
# [LEGACY] 
# [LEGACY]     async def create_schedule(self, aircraft_id: str, data: IFScheduleRequest) -> IFSchedule:
# [LEGACY]         result = await self._request("POST", f"/live/aircraft/{aircraft_id}/schedules", json=_schedule_request_body(data))
# [LEGACY]         return _build_if_schedule(result)
# [LEGACY] 
# [LEGACY]     async def update_schedule(self, schedule_id: str, data: IFScheduleRequest) -> IFSchedule:
# [LEGACY]         result = await self._request("PUT", f"/live/schedules/{schedule_id}", json=_schedule_request_body(data))
# [LEGACY]         return _build_if_schedule(result)
# [LEGACY] 
# [LEGACY]     async def update_flightplan(self, schedule_id: str, flight_plan: str | None) -> IFSchedule:
# [LEGACY]         result = await self._request("PUT", f"/live/schedules/{schedule_id}/flightplan", json={"flightPlan": flight_plan})
# [LEGACY]         return _build_if_schedule(result)
# [LEGACY] 
# [LEGACY]     async def assign_crew(self, schedule_id: str, user_id: str, role: int) -> IFSchedule:
# [LEGACY]         result = await self._request("PUT", f"/live/schedules/{schedule_id}/crew/{user_id}", json={"role": role})
# [LEGACY]         return _build_if_schedule(result)
# [LEGACY] 
# [LEGACY]     async def remove_crew(self, schedule_id: str, user_id: str) -> IFSchedule:
# [LEGACY]         result = await self._request("DELETE", f"/live/schedules/{schedule_id}/crew/{user_id}")
# [LEGACY]         return _build_if_schedule(result)
# [LEGACY] 
# [LEGACY]     async def reorder_schedules(self, aircraft_id: str, schedule_id: str, after_id: str | None = None) -> bool:
# [LEGACY]         result = await self._request("PUT", f"/live/aircraft/{aircraft_id}/schedules/reorder", json={"scheduleId": schedule_id, "afterId": after_id})
# [LEGACY]         return result is True
# [LEGACY] 
# [LEGACY]     async def delete_schedule(self, schedule_id: str) -> bool:
# [LEGACY]         result = await self._request("DELETE", f"/live/schedules/{schedule_id}")
# [LEGACY]         return result is True
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class IFLiveManager:
# [LEGACY]     def __init__(self, bot):
# [LEGACY]         self.bot = bot
# [LEGACY]         self.client_id = os.getenv("IF_CLIENT_ID")
# [LEGACY]         self.client_secret = os.getenv("IF_CLIENT_SECRET", "")
# [LEGACY]         self.redirect_uri = os.getenv("IF_REDIRECT_URI")
# [LEGACY]         self.auth_base_url = os.getenv("IF_AUTH_BASE_URL", "https://api.infiniteflight.com/auth/v2").rstrip("/")
# [LEGACY]         self.api_base_url = os.getenv("IF_API_BASE_URL", "https://api.infiniteflight.com/public/v3").rstrip("/")
# [LEGACY]         self.scopes = os.getenv("IF_SCOPES", DEFAULT_SCOPES)
# [LEGACY]         self._auth_session: aiohttp.ClientSession | None = None
# [LEGACY]         self._token_lock = asyncio.Lock()
# [LEGACY] 
# [LEGACY]     async def _get_auth_session(self) -> aiohttp.ClientSession:
# [LEGACY]         if self._auth_session is None or self._auth_session.closed:
# [LEGACY]             self._auth_session = aiohttp.ClientSession(
# [LEGACY]                 headers={"Content-Type": "application/x-www-form-urlencoded"}
# [LEGACY]             )
# [LEGACY]         return self._auth_session
# [LEGACY] 
# [LEGACY]     async def close(self):
# [LEGACY]         if self._auth_session and not self._auth_session.closed:
# [LEGACY]             await self._auth_session.close()
# [LEGACY]             self._auth_session = None
# [LEGACY] 
# [LEGACY]     async def _token_request(self, body: dict) -> dict:
# [LEGACY]         session = await self._get_auth_session()
# [LEGACY]         url = f"{self.auth_base_url}/connect/token"
# [LEGACY]         async with session.post(url, data=body) as response:
# [LEGACY]             if response.status == 200:
# [LEGACY]                 return await response.json()
# [LEGACY]             text = await response.text()
# [LEGACY]             try:
# [LEGACY]                 err = await response.json()
# [LEGACY]                 detail = err.get("error_description", text)
# [LEGACY]             except Exception:
# [LEGACY]                 detail = text
# [LEGACY]             raise IFLiveAuthError(response.status, 0, detail)
# [LEGACY] 
# [LEGACY]     async def exchange_authorization_code(self, code: str, code_verifier: str) -> dict:
# [LEGACY]         body = {
# [LEGACY]             "grant_type": "authorization_code",
# [LEGACY]             "code": code,
# [LEGACY]             "redirect_uri": self.redirect_uri,
# [LEGACY]             "code_verifier": code_verifier,
# [LEGACY]             "client_id": self.client_id,
# [LEGACY]         }
# [LEGACY]         if self.client_secret:
# [LEGACY]             body["client_secret"] = self.client_secret
# [LEGACY]         return await self._token_request(body)
# [LEGACY] 
# [LEGACY]     async def refresh_access_token(self, refresh_token: str) -> dict:
# [LEGACY]         body = {
# [LEGACY]             "grant_type": "refresh_token",
# [LEGACY]             "refresh_token": refresh_token,
# [LEGACY]             "client_id": self.client_id,
# [LEGACY]         }
# [LEGACY]         if self.client_secret:
# [LEGACY]             body["client_secret"] = self.client_secret
# [LEGACY]         return await self._token_request(body)
# [LEGACY] 
# [LEGACY]     def build_authorize_url(
# [LEGACY]         self,
# [LEGACY]         state: str | None = None,
# [LEGACY]         code_challenge: str | None = None,
# [LEGACY]         force_consent: bool = False,
# [LEGACY]     ) -> tuple[str, str, str]:
# [LEGACY]         code_verifier = generate_code_verifier()
# [LEGACY]         challenge = code_challenge or generate_code_challenge(code_verifier)
# [LEGACY]         state = state or secrets.token_urlsafe(32)
# [LEGACY]         params = {
# [LEGACY]             "response_type": "code",
# [LEGACY]             "client_id": self.client_id,
# [LEGACY]             "redirect_uri": self.redirect_uri,
# [LEGACY]             "scope": self.scopes,
# [LEGACY]             "state": state,
# [LEGACY]             "code_challenge": challenge,
# [LEGACY]             "code_challenge_method": "S256",
# [LEGACY]         }
# [LEGACY]         if force_consent:
# [LEGACY]             params["prompt"] = "consent"
# [LEGACY]         url = f"{self.auth_base_url}/connect/authorize?{urllib.parse.urlencode(params)}"
# [LEGACY]         return url, state, code_verifier
# [LEGACY] 
# [LEGACY]     async def begin_authorization(self, pilot_id: int, force_consent: bool = False) -> str:
# [LEGACY]         url, state, verifier = self.build_authorize_url(force_consent=force_consent)
# [LEGACY]         await self.bot.if_live_tokens_model.set_pending(pilot_id, state, verifier)
# [LEGACY]         return url
# [LEGACY] 
# [LEGACY]     async def handle_callback(self, pilot_id: int, code: str, state: str) -> dict:
# [LEGACY]         token_row = await self.bot.if_live_tokens_model.get_pending_by_state(state)
# [LEGACY]         if token_row is None:
# [LEGACY]             token_row = await self.bot.if_live_tokens_model.get_by_pilot_id(pilot_id)
# [LEGACY]             if token_row is None or not token_row.get("access_token", "").startswith("pending:"):
# [LEGACY]                 raise IFLiveAuthError(400, 0, "No pending authorization")
# [LEGACY] 
# [LEGACY]         parts = token_row["access_token"].split(":", 2)
# [LEGACY]         if len(parts) < 3:
# [LEGACY]             raise IFLiveAuthError(400, 0, "Corrupt pending authorization")
# [LEGACY]         saved_state = parts[1]
# [LEGACY]         code_verifier = parts[2]
# [LEGACY]         if saved_state != state:
# [LEGACY]             raise IFLiveAuthError(400, 0, "State mismatch")
# [LEGACY] 
# [LEGACY]         token_data = await self.exchange_authorization_code(code, code_verifier)
# [LEGACY]         expires_in = token_data.get("expires_in", 1800)
# [LEGACY]         expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
# [LEGACY] 
# [LEGACY]         await self.bot.if_live_tokens_model.save_token(
# [LEGACY]             pilot_id=pilot_id,
# [LEGACY]             access_token=token_data["access_token"],
# [LEGACY]             refresh_token=token_data.get("refresh_token", ""),
# [LEGACY]             expires_at=expires_at,
# [LEGACY]             scope=token_data.get("scope", ""),
# [LEGACY]         )
# [LEGACY]         return token_data
# [LEGACY] 
# [LEGACY]         
# [LEGACY]     @staticmethod
# [LEGACY]     def _is_token_expiring(expires_at: Any) -> bool:
# [LEGACY]         if not expires_at:
# [LEGACY]             return False
# [LEGACY]         if isinstance(expires_at, str):
# [LEGACY]             expires_at = datetime.fromisoformat(expires_at)
# [LEGACY]         if expires_at.tzinfo is None:
# [LEGACY]             expires_at = expires_at.replace(tzinfo=timezone.utc)
# [LEGACY]         return expires_at < datetime.now(timezone.utc) + timedelta(seconds=60)
# [LEGACY] 
# [LEGACY]     async def get_client(self, pilot_id: int) -> IFLiveClient:
# [LEGACY]         token_row = await self.bot.if_live_tokens_model.get_by_pilot_id(1)
# [LEGACY] 
# [LEGACY]         if token_row is None or not token_row.get("refresh_token"):
# [LEGACY]             raise IFLiveAuthError(401, 0, "No stored token for this pilot")
# [LEGACY] 
# [LEGACY]         if self._is_token_expiring(token_row.get("expires_at")):
# [LEGACY]             async with self._token_lock:
# [LEGACY]                 token_row = await self.bot.if_live_tokens_model.get_by_pilot_id(1)
# [LEGACY]                 if token_row is None or not token_row.get("refresh_token"):
# [LEGACY]                     raise IFLiveAuthError(401, 0, "No stored token for this pilot")
# [LEGACY]                 if self._is_token_expiring(token_row.get("expires_at")):
# [LEGACY]                     await self._refresh_token(token_row)
# [LEGACY]                     token_row = await self.bot.if_live_tokens_model.get_by_pilot_id(1)
# [LEGACY] 
# [LEGACY]                 if token_row is None or not token_row.get("access_token"):
# [LEGACY]                     raise IFLiveAuthError(401, 0, "Token refresh failed")
# [LEGACY] 
# [LEGACY]         return IFLiveClient(
# [LEGACY]             token_row["access_token"],
# [LEGACY]             base_url=self.api_base_url,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY]     async def _refresh_token(self, token_row: dict) -> None:
# [LEGACY]         refresh_token = token_row.get("refresh_token", "")
# [LEGACY]         if not refresh_token:
# [LEGACY]             raise IFLiveAuthError(
# [LEGACY]                 401, 0,
# [LEGACY]                 "No refresh token; re-authorization is required."
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             token_data = await self.refresh_access_token(refresh_token)
# [LEGACY]         except IFLiveAuthError as exc:
# [LEGACY]             detail = str(exc).lower()
# [LEGACY]             if any(term in detail for term in (
# [LEGACY]                 "invalid_grant",
# [LEGACY]                 "refresh token",
# [LEGACY]                 "no longer valid",
# [LEGACY]                 "revoked",
# [LEGACY]             )):
# [LEGACY]                 raise IFLiveAuthError(
# [LEGACY]                     401, 0,
# [LEGACY]                     "Refresh token was rejected. Re-authorization is required "
# [LEGACY]                     "unless Infinite Flight supports an access-token recovery flow."
# [LEGACY]                 ) from exc
# [LEGACY]             raise
# [LEGACY] 
# [LEGACY]         expires_in = token_data.get("expires_in", 1800)
# [LEGACY]         expires_at = datetime.now(timezone.utc) + timedelta(
# [LEGACY]             seconds=int(expires_in)
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         await self.bot.if_live_tokens_model.update_token(
# [LEGACY]             pilot_id=token_row["pilot_id"],
# [LEGACY]             access_token=token_data["access_token"],
# [LEGACY]             refresh_token=token_data.get("refresh_token") or refresh_token,
# [LEGACY]             expires_at=expires_at,
# [LEGACY]             scope=token_data.get("scope", token_row.get("scope", "")),
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def revoke(self, pilot_id: int) -> None:
# [LEGACY]         await self.bot.if_live_tokens_model.delete_token(pilot_id)
# [LEGACY] 
# [LEGACY]     @property
# [LEGACY]     def fleet_service(self):
# [LEGACY]         if getattr(self, "_fleet_service", None) is None:
# [LEGACY]             from api.live_fleet_state import LiveFleetService
# [LEGACY]             v2_api = getattr(self.bot, "if_api_manager", None)
# [LEGACY]             self._fleet_service = LiveFleetService(self, v2_api=v2_api)
# [LEGACY]         return self._fleet_service
# [LEGACY] 
# [LEGACY]     async def get_live_fleet(self, organization_id: str | None = None, force_refresh: bool = False, pilot_id: int = 1):
# [LEGACY]         """Fetch or return cached snapshot of the organization's fleet states."""
# [LEGACY]         return await self.fleet_service.get_live_fleet(organization_id, force_refresh=force_refresh, pilot_id=pilot_id)
# [LEGACY] 
# [LEGACY]     async def get_organization_members_lifts(self, organization_id: str | None = None, force_refresh: bool = False, pilot_id: int = 1):
# [LEGACY]         """Fetch or return 15-minute cached organization member lift counts."""
# [LEGACY]         return await self.fleet_service.get_organization_members_lifts(
# [LEGACY]             organization_id,
# [LEGACY]             force_refresh=force_refresh,
# [LEGACY]             pilot_id=pilot_id,
# [LEGACY]         )
