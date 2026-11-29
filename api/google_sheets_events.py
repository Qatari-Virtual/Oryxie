import asyncio
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List, Sequence
from urllib.parse import quote

import aiohttp
from google.auth.transport.requests import Request
from google.oauth2 import service_account

from services.events.parser import parse_tab_month, required_months

logger = logging.getLogger(__name__)
_SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
_SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"


class GoogleSheetsEventsClient:
    """Read monthly event tabs from Google Sheets using a service account."""

    def __init__(self, spreadsheet_id: str, credentials_file: str):
        self.spreadsheet_id = spreadsheet_id.strip()
        self.credentials_file = credentials_file.strip()
        self._credentials = None
        self._session = None
        self.last_success_at = None
        self.last_error = None

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def fetch_week_tabs(
        self, week_start: date
    ) -> Dict[str, List[Sequence[object]]]:
        if not self.spreadsheet_id:
            raise RuntimeError("EVENTS_GOOGLE_SHEET_ID is not configured.")
        if not self.credentials_file:
            raise RuntimeError(
                "EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE is not configured."
            )
        if not Path(self.credentials_file).is_file():
            raise RuntimeError(
                "The configured Google service-account file does not exist."
            )

        try:
            credentials = self._get_credentials()
            if not credentials.valid:
                await asyncio.to_thread(credentials.refresh, Request())
            session = self._get_session()
            headers = {"Authorization": f"Bearer {credentials.token}"}
            sheet_titles = await self._get_sheet_titles(session, headers)
            wanted_months = set(required_months(week_start))
            matching_tabs = {
                name: month
                for name in sheet_titles
                if (month := parse_tab_month(name)) in wanted_months
            }
            found = set(matching_tabs.values())
            missing = wanted_months - found
            if missing:
                raise ValueError(
                    "Google Sheet is missing month tab(s) for the requested week."
                )
            tabs: Dict[str, List[Sequence[object]]] = {}
            for name in matching_tabs:
                tabs[name] = await self._get_tab_values(session, headers, name)
            self.last_success_at = datetime.now(timezone.utc)
            self.last_error = None
            return tabs
        except Exception as exc:
            self.last_error = str(exc)
            logger.exception("Could not retrieve weekly events from Google Sheets.")
            raise

    def _get_credentials(self):
        if self._credentials is None:
            self._credentials = service_account.Credentials.from_service_account_file(
                self.credentials_file,
                scopes=[_SHEETS_SCOPE],
            )
        return self._credentials

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30)
            )
        return self._session

    async def _get_sheet_titles(
        self, session: aiohttp.ClientSession, headers: dict
    ) -> list[str]:
        url = f"{_SHEETS_API}/{self.spreadsheet_id}"
        async with session.get(
            url,
            headers=headers,
            params={"fields": "sheets.properties.title"},
        ) as response:
            await self._raise_for_google_error(response)
            payload = await response.json()
        return [
            sheet["properties"]["title"]
            for sheet in payload.get("sheets", [])
            if sheet.get("properties", {}).get("title")
        ]

    async def _get_tab_values(
        self, session: aiohttp.ClientSession, headers: dict, tab_name: str
    ) -> List[Sequence[object]]:
        sheet_range = quote(f"'{tab_name}'!A:I", safe="")
        url = f"{_SHEETS_API}/{self.spreadsheet_id}/values/{sheet_range}"
        async with session.get(
            url,
            headers=headers,
            params={"majorDimension": "ROWS", "valueRenderOption": "FORMATTED_VALUE"},
        ) as response:
            await self._raise_for_google_error(response)
            payload = await response.json()
        return payload.get("values", [])

    @staticmethod
    async def _raise_for_google_error(response: aiohttp.ClientResponse) -> None:
        if response.status < 400:
            return
        try:
            payload = await response.json()
            message = payload.get("error", {}).get("message", "Google Sheets request failed.")
        except (aiohttp.ContentTypeError, ValueError):
            message = "Google Sheets request failed."
        raise RuntimeError(f"Google Sheets API error ({response.status}): {message}")
