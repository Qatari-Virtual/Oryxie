import asyncio
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List, Sequence
from urllib.parse import quote

import aiohttp
from google.auth.transport.requests import Request
from google.oauth2 import service_account

from services.events.parser import (
    _cell,
    _find_columns,
    _parse_event_date,
    parse_tab_month,
    required_months,
)

logger = logging.getLogger(__name__)
_SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
_SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"


class GoogleSheetsEventsClient:
    """Read and update monthly event tabs using a service account."""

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

    async def update_event_cells(
        self,
        row_reference: str,
        *,
        lead: str,
        event_time: str,
        column_map: dict[str, int],
        event_name: str,
        event_date: date,
    ) -> bool:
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
            tab_name, row_text = row_reference.rsplit("!", 1)
            row_number = int(row_text)
            if not tab_name or row_number < 1:
                raise ValueError
        except (ValueError, AttributeError) as exc:
            raise ValueError(
                f"Invalid Google Sheets event row reference: {row_reference!r}."
            ) from exc

        credentials = self._get_credentials()
        if not credentials.valid:
            await asyncio.to_thread(credentials.refresh, Request())
        session = self._get_session()
        headers = {"Authorization": f"Bearer {credentials.token}"}
        rows = await self._get_tab_values(session, headers, tab_name)
        _, columns = _find_columns(rows, column_map)
        target_row = rows[row_number - 1] if row_number <= len(rows) else ()
        month = parse_tab_month(tab_name)
        if month is None or columns["name"] < 0 or columns["date"] < 0:
            raise ValueError(
                f"Could not validate event identity for Sheets row {row_reference!r}."
            )
        sheet_event_name = _cell(target_row, columns["name"])
        sheet_event_date = _parse_event_date(
            _cell(target_row, columns["date"]), month[0], month[1]
        )
        if (
            sheet_event_name.casefold() != event_name.strip().casefold()
            or sheet_event_date != event_date
        ):
            raise RuntimeError(
                f"Google Sheets row {row_reference!r} no longer matches the "
                "saved event; no cells were changed."
            )
        updates = []
        for field, value in (("lead", lead), ("time", event_time)):
            column_index = columns[field]
            if column_index < 0:
                raise ValueError(
                    f"Google Sheets is missing a configured {field} column."
                )
            if _cell(target_row, column_index) == value:
                continue
            column_name = _column_name(column_index)
            escaped_tab = tab_name.replace("'", "''")
            updates.append(
                {
                    "range": f"'{escaped_tab}'!{column_name}{row_number}",
                    "values": [[value]],
                }
            )

        if not updates:
            return False
        url = f"{_SHEETS_API}/{self.spreadsheet_id}/values:batchUpdate"
        async with session.post(
            url,
            headers=headers,
            params={"valueInputOption": "RAW"},
            json={"data": updates},
        ) as response:
            await self._raise_for_google_error(response)
            await response.json()
        self.last_success_at = datetime.now(timezone.utc)
        self.last_error = None
        return True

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
        sheet_range = quote(f"'{tab_name}'!A:Z", safe="")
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


def _column_name(index: int) -> str:
    if index < 0:
        raise ValueError("Google Sheets column indexes cannot be negative.")
    value = index + 1
    letters = ""
    while value:
        value, remainder = divmod(value - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters
