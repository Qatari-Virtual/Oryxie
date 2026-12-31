"""Async client manager for the OryxGate API Gateway."""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

import aiohttp

log = logging.getLogger(__name__)


class OryxGateError(Exception):
    """Base exception for OryxGate API errors."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        code: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.request_id = request_id


class OryxGateAuthError(OryxGateError):
    """Raised on 401 Unauthorized or 403 Forbidden responses."""


class OryxGateNotFoundError(OryxGateError):
    """Raised on 404 Not Found responses."""


class OryxGateConflictError(OryxGateError):
    """Raised on 409 Conflict responses."""


class OryxGateRateLimitError(OryxGateError):
    """Raised on 429 Too Many Requests responses."""


class OryxGateUnavailableError(OryxGateError):
    """Raised when OryxGate is unreachable or returns a 5xx response."""


class OryxGateManager:
    """Persistent aiohttp client for OryxGate REST endpoints."""

    DEFAULT_BASE_URL = "http://127.0.0.1:8003/api/v1"
    DEFAULT_TIMEOUT_SECONDS = 10.0

    def __init__(
        self,
        bot: Any = None,
        *,
        base_url: Optional[str] = None,
        api_token: Optional[str] = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.bot = bot
        raw_url = base_url if base_url is not None else os.getenv("ORYXGATE_BASE_URL", self.DEFAULT_BASE_URL)
        self.base_url = str(raw_url or self.DEFAULT_BASE_URL).strip().rstrip("/")
        raw_token = api_token if api_token is not None else os.getenv("ORYXGATE_API_TOKEN", "")
        self.api_token = str(raw_token or "").strip()
        self.timeout_seconds = float(timeout_seconds)
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def is_configured(self) -> bool:
        """Return True if a base URL and gateway Bearer token are configured."""
        return bool(self.base_url and self.api_token)

    async def connect(self) -> None:
        """Create the persistent aiohttp.ClientSession if not already open."""
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
            self._session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        """Close the persistent aiohttp.ClientSession."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            await self.connect()
        assert self._session is not None
        return self._session

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        authenticated: bool = True,
        timeout_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        if authenticated and not self.api_token:
            raise OryxGateAuthError("ORYXGATE_API_TOKEN is not configured.")

        session = await self._ensure_session()
        url = f"{self.base_url}{path}"
        headers: Dict[str, str] = {"Accept": "application/json"}
        if authenticated:
            headers["Authorization"] = f"Bearer {self.api_token}"

        extra: Dict[str, Any] = {}
        if timeout_seconds is not None:
            extra["timeout"] = aiohttp.ClientTimeout(total=timeout_seconds)

        try:
            async with session.request(method, url, params=params, json=json_body, headers=headers, **extra) as resp:
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    text = await resp.text()
                    payload = {"success": False, "error": {"code": "INVALID_JSON", "message": text[:300]}}

                if not isinstance(payload, dict):
                    payload = {"success": False, "error": {"code": "INVALID_PAYLOAD", "message": str(payload)[:300]}}

                meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
                request_id = meta.get("request_id")

                if resp.status >= 400 or payload.get("success") is False:
                    err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                    err_code = err.get("code") or f"HTTP_{resp.status}"
                    err_msg = err.get("message") or f"OryxGate request failed with status {resp.status}"
                    log.warning(
                        "OryxGate %s %s failed: status=%s code=%s request_id=%s message=%s",
                        method,
                        path,
                        resp.status,
                        err_code,
                        request_id,
                        err_msg,
                    )
                    if resp.status in (401, 403):
                        raise OryxGateAuthError(err_msg, status_code=resp.status, code=err_code, request_id=request_id)
                    if resp.status == 404:
                        raise OryxGateNotFoundError(err_msg, status_code=resp.status, code=err_code, request_id=request_id)
                    if resp.status == 409:
                        raise OryxGateConflictError(err_msg, status_code=resp.status, code=err_code, request_id=request_id)
                    if resp.status == 429:
                        raise OryxGateRateLimitError(err_msg, status_code=resp.status, code=err_code, request_id=request_id)
                    if resp.status >= 500:
                        raise OryxGateUnavailableError(err_msg, status_code=resp.status, code=err_code, request_id=request_id)
                    raise OryxGateError(err_msg, status_code=resp.status, code=err_code, request_id=request_id)

                return payload
        except OryxGateError:
            raise
        except (aiohttp.ClientError, TimeoutError) as exc:
            log.warning("OryxGate connection error on %s %s: %s", method, path, exc)
            raise OryxGateUnavailableError(f"OryxGate unreachable: {exc}") from exc

    async def get_health(self) -> Dict[str, Any]:
        """Fetch unauthenticated health status from GET /api/v1/health."""
        return await self._request("GET", "/health", authenticated=False)

    async def get_if_login_status(self) -> Dict[str, Any]:
        """Which admin logins work, from GET /api/v1/auth/if/status (no tokens in it)."""
        payload = await self._request("GET", "/auth/if/status", authenticated=True)
        return payload.get("data") or {}

    async def get_live_fleet(self, status: Optional[str] = None) -> Dict[str, Any]:
        """Fetch consolidated live fleet snapshot from GET /api/v1/fleet/live."""
        params: Optional[Dict[str, str]] = None
        if status:
            params = {"status": str(status).strip().upper()}
        return await self._request("GET", "/fleet/live", params=params, authenticated=True)

    async def get_stopped_fleet(self) -> Dict[str, Any]:
        """Fetch airborne stopped aircraft from GET /api/v1/fleet/stopped."""
        return await self._request("GET", "/fleet/stopped", authenticated=True)

    async def get_fleet_schedules(
        self,
        registration_or_id: Optional[str] = None,
        *,
        unassigned_only: bool = False,
        include_inactive: bool = False,
    ) -> Dict[str, Any]:
        """Fetch organization schedules from GET /api/v1/fleet/schedules."""
        params: Dict[str, str] = {}
        if registration_or_id:
            params["registration_or_id"] = str(registration_or_id).strip()
        if unassigned_only:
            params["unassigned_only"] = "true"
        if include_inactive:
            params["include_inactive"] = "true"
        return await self._request("GET", "/fleet/schedules", params=params or None, authenticated=True)

    async def get_aircraft(self, registration_or_id: str) -> Dict[str, Any]:
        """Fetch live state for a single airframe from GET /api/v1/fleet/aircraft/{registration_or_id}."""
        target = str(registration_or_id).strip()
        return await self._request("GET", f"/fleet/aircraft/{target}", authenticated=True)

    async def get_aircraft_schedules(
        self,
        registration_or_id: str,
        *,
        unassigned_only: bool = False,
        include_inactive: bool = False,
    ) -> Dict[str, Any]:
        """Fetch schedules for a single airframe from GET /api/v1/fleet/aircraft/{registration_or_id}/schedules."""
        target = str(registration_or_id).strip()
        params: Dict[str, str] = {}
        if unassigned_only:
            params["unassigned_only"] = "true"
        if include_inactive:
            params["include_inactive"] = "true"
        return await self._request(
            "GET",
            f"/fleet/aircraft/{target}/schedules",
            params=params or None,
            authenticated=True,
        )

    async def claim_aircraft(
        self,
        registration_or_id: str,
        pilot_if_user_id: str,
        *,
        schedule_id: Optional[str] = None,
        callsign: Optional[str] = None,
        origin_icao: Optional[str] = None,
        destination_icao: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Claim an organization aircraft schedule via POST /api/v1/fleet/aircraft/{registration_or_id}/claim."""
        target = str(registration_or_id).strip()
        body: Dict[str, Any] = {"pilot_if_user_id": str(pilot_if_user_id).strip()}
        if schedule_id:
            body["schedule_id"] = str(schedule_id).strip()
        if callsign:
            body["callsign"] = str(callsign).strip()
        if origin_icao:
            body["origin_icao"] = str(origin_icao).strip().upper()
        if destination_icao:
            body["destination_icao"] = str(destination_icao).strip().upper()
        return await self._request("POST", f"/fleet/aircraft/{target}/claim", json_body=body, authenticated=True)

    async def reorder_aircraft_schedules(
        self,
        registration_or_id: str,
        schedule_ids: List[str],
    ) -> Dict[str, Any]:
        """Move open schedules directly below the assigned block via POST .../schedules/reorder."""
        target = str(registration_or_id).strip()
        body = {"schedule_ids": [str(schedule_id).strip() for schedule_id in schedule_ids]}
        # The gateway moves one schedule per Infinite Flight call and reads back the result.
        return await self._request(
            "POST",
            f"/fleet/aircraft/{target}/schedules/reorder",
            json_body=body,
            timeout_seconds=60.0,
        )

    async def release_aircraft(
        self,
        registration_or_id: str,
        *,
        pilot_if_user_id: Optional[str] = None,
        schedule_id: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Release crew from an organization aircraft via POST /api/v1/fleet/aircraft/{registration_or_id}/release."""
        target = str(registration_or_id).strip()
        body: Dict[str, Any] = {}
        if pilot_if_user_id:
            body["pilot_if_user_id"] = str(pilot_if_user_id).strip()
        if schedule_id:
            body["schedule_id"] = str(schedule_id).strip()
        if reason:
            body["reason"] = str(reason).strip()
        return await self._request("POST", f"/fleet/aircraft/{target}/release", json_body=body, authenticated=True)

    async def get_flight_route(self, flight_id: str, *, session_id: Optional[str] = None) -> Dict[str, Any]:
        """Fetch route breadcrumbs from GET /api/v1/flights/{flight_id}/route."""
        fid = str(flight_id).strip()
        params = {"session_id": str(session_id).strip()} if session_id else None
        return await self._request("GET", f"/flights/{fid}/route", params=params, authenticated=True)

    async def get_flight_plan(self, flight_id: str, *, session_id: Optional[str] = None) -> Dict[str, Any]:
        """Fetch filed flight plan from GET /api/v1/flights/{flight_id}/flightplan."""
        fid = str(flight_id).strip()
        params = {"session_id": str(session_id).strip()} if session_id else None
        return await self._request("GET", f"/flights/{fid}/flightplan", params=params, authenticated=True)

    async def get_pilot(self, identifier: str) -> Dict[str, Any]:
        """Resolve a VA pilot by pilot_id, discord_id, if_user_id, or callsign via GET /api/v1/pilots/{identifier}."""
        ident = str(identifier).strip()
        return await self._request("GET", f"/pilots/{ident}", authenticated=True)

    async def get_pilot_flights(
        self,
        if_user_id: str,
        *,
        since: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Fetch cached IF flight history via GET /api/v1/pilots/{if_user_id}/flights."""
        uid = str(if_user_id).strip()
        params: Dict[str, Any] = {}
        if since:
            params["since"] = str(since).strip()
        if limit is not None:
            params["limit"] = int(limit)
        return await self._request("GET", f"/pilots/{uid}/flights", params=params or None, authenticated=True)

    async def identify_pilot(
        self,
        *,
        ifc_username: Optional[str] = None,
        if_user_id: Optional[str] = None,
        discord_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Identify/link a pilot via POST /api/v1/pilots/identify."""
        body: Dict[str, Any] = {}
        if ifc_username:
            body["ifc_username"] = str(ifc_username).strip()
        if if_user_id:
            body["if_user_id"] = str(if_user_id).strip()
        if discord_id:
            body["discord_id"] = str(discord_id).strip()
        return await self._request("POST", "/pilots/identify", json_body=body, authenticated=True)

    async def get_aircraft_catalog(self) -> Dict[str, Any]:
        """Fetch CrewCenter aircraft catalog mapping via GET /api/v1/aircraft/catalog."""
        return await self._request("GET", "/aircraft/catalog", authenticated=True)

    async def submit_pirep(
        self,
        *,
        pilot_id: int,
        flight_num: str,
        departure: str,
        arrival: str,
        flight_time: str,
        date: str,
        aircraft_id: int,
        fuel_used: float,
        multiplier: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Submit a validated PIREP via POST /api/v1/pireps."""
        body: Dict[str, Any] = {
            "pilot_id": int(pilot_id),
            "flight_num": str(flight_num).strip(),
            "departure": str(departure).strip().upper(),
            "arrival": str(arrival).strip().upper(),
            "flight_time": str(flight_time).strip(),
            "date": str(date).strip(),
            "aircraft_id": int(aircraft_id),
            "fuel_used": float(fuel_used),
        }
        if multiplier is not None:
            body["multiplier"] = multiplier
        return await self._request("POST", "/pireps", json_body=body, authenticated=True)

    async def get_fleet_events(
        self,
        *,
        since: Optional[str] = None,
        event_type: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """Fetch fleet state-transition events from GET /api/v1/fleet/events."""
        params: Dict[str, Any] = {"limit": int(limit)}
        if since:
            params["since"] = str(since).strip()
        if event_type:
            params["event_type"] = str(event_type).strip().upper()
        return await self._request("GET", "/fleet/events", params=params, authenticated=True)

    async def get_aircraft_flights(
        self,
        registration_or_id: str,
        *,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Fetch completed/recent flights for an aircraft via GET /api/v1/fleet/aircraft/{id}/flights."""
        target = str(registration_or_id).strip()
        params: Dict[str, Any] = {}
        if page is not None:
            params["page"] = int(page)
        if page_size is not None:
            params["page_size"] = int(page_size)
        return await self._request(
            "GET",
            f"/fleet/aircraft/{target}/flights",
            params=params or None,
            authenticated=True,
        )

    async def get_monitors(
        self,
        *,
        monitor_type: Optional[str] = None,
        lifecycle: Optional[str] = None,
        registration_or_id: Optional[str] = None,
        needs_notification: Optional[bool] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """List takeoff timers and stopped-flight monitors via GET /api/v1/monitors."""
        params: Dict[str, Any] = {"limit": int(limit)}
        if monitor_type:
            params["monitor_type"] = str(monitor_type).strip().lower()
        if lifecycle:
            params["lifecycle"] = str(lifecycle).strip().lower()
        if registration_or_id:
            params["registration_or_id"] = str(registration_or_id).strip()
        if needs_notification is not None:
            params["needs_notification"] = "true" if needs_notification else "false"
        return await self._request("GET", "/monitors", params=params, authenticated=True)

    async def get_monitor(self, schedule_id: str) -> Dict[str, Any]:
        """Fetch a single monitor by schedule UUID via GET /api/v1/monitors/{schedule_id}."""
        sid = str(schedule_id).strip()
        return await self._request("GET", f"/monitors/{sid}", authenticated=True)

    async def ack_monitor(
        self,
        schedule_id: str,
        *,
        warning_sent_at: Optional[str] = None,
        warning_attempts: Optional[int] = None,
        alert_channel_id: Optional[str] = None,
        alert_message_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record a sent Discord reminder/alert via POST /api/v1/monitors/{schedule_id}/ack."""
        body: Dict[str, Any] = {}
        if warning_sent_at is not None:
            body["warning_sent_at"] = str(warning_sent_at).strip()
        if warning_attempts is not None:
            body["warning_attempts"] = int(warning_attempts)
        if alert_channel_id is not None:
            body["alert_channel_id"] = str(alert_channel_id).strip()
        if alert_message_id is not None:
            body["alert_message_id"] = str(alert_message_id).strip()
        if not body:
            raise ValueError("ack_monitor requires at least one field.")
        sid = str(schedule_id).strip()
        return await self._request("POST", f"/monitors/{sid}/ack", json_body=body, authenticated=True)

    async def claim_monitor(self, schedule_id: str, pilot_if_user_id: str) -> Dict[str, Any]:
        """Claim a stopped flight atomically via POST /api/v1/monitors/{schedule_id}/claim."""
        sid = str(schedule_id).strip()
        body = {"pilot_if_user_id": str(pilot_if_user_id).strip()}
        return await self._request("POST", f"/monitors/{sid}/claim", json_body=body, authenticated=True)

    async def release_monitor(self, schedule_id: str, *, reason: Optional[str] = None) -> Dict[str, Any]:
        """Release a monitored flight via POST /api/v1/monitors/{schedule_id}/release."""
        sid = str(schedule_id).strip()
        body: Dict[str, Any] = {}
        if reason is not None:
            body["reason"] = str(reason).strip()[:200]
        return await self._request("POST", f"/monitors/{sid}/release", json_body=body, authenticated=True)

    async def get_alerts(self, *, needs_route_alert: Optional[bool] = None) -> Dict[str, Any]:
        """List aircraft status & route availability alerts via GET /api/v1/alerts."""
        params: Optional[Dict[str, str]] = None
        if needs_route_alert is not None:
            params = {"needs_route_alert": "true" if needs_route_alert else "false"}
        return await self._request("GET", "/alerts", params=params, authenticated=True)

    async def ack_alert(self, aircraft_id: str) -> Dict[str, Any]:
        """Record that a route-exhaustion alert was sent via POST /api/v1/alerts/{aircraft_id}/ack."""
        aid = str(aircraft_id).strip()
        return await self._request("POST", f"/alerts/{aid}/ack", authenticated=True)
