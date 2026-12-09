"""Async client manager for the OryxGate API Gateway."""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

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
        authenticated: bool = True,
    ) -> Dict[str, Any]:
        if authenticated and not self.api_token:
            raise OryxGateAuthError("ORYXGATE_API_TOKEN is not configured.")

        session = await self._ensure_session()
        url = f"{self.base_url}{path}"
        headers: Dict[str, str] = {"Accept": "application/json"}
        if authenticated:
            headers["Authorization"] = f"Bearer {self.api_token}"

        try:
            async with session.request(method, url, params=params, headers=headers) as resp:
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

    async def get_live_fleet(self, status: Optional[str] = None) -> Dict[str, Any]:
        """Fetch consolidated live fleet snapshot from GET /api/v1/fleet/live."""
        params: Optional[Dict[str, str]] = None
        if status:
            params = {"status": str(status).strip().upper()}
        return await self._request("GET", "/fleet/live", params=params, authenticated=True)

    async def get_stopped_fleet(self) -> Dict[str, Any]:
        """Fetch airborne stopped aircraft from GET /api/v1/fleet/stopped."""
        return await self._request("GET", "/fleet/stopped", authenticated=True)
