import asyncio
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Collection, Dict, List, Sequence, Union
from urllib.parse import quote

import aiohttp
from google.auth.transport.requests import Request
from google.oauth2 import service_account

from services.events.parser import (
    MissingMonthTabsError,
    _cell,
    _find_columns,
    _parse_event_date,
    format_missing_months,
    names_only_leads,
    parse_tab_month,
    required_months,
)

logger = logging.getLogger(__name__)
_SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
_SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"


class GoogleSheetsSyncConflictError(RuntimeError):
    """Raised when a queued sync no longer matches the saved Sheets snapshot."""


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
                raise MissingMonthTabsError(
                    "Google Sheet is missing month tab(s): "
                    f"{format_missing_months(missing)}."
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
        expected_lead: Union[str, Sequence[str]],
        expected_event_time: Union[str, Sequence[str]],
        column_map: dict[str, int],
        event_name: str,
        event_date: date,
        known_leads: Collection[str] = (),
    ) -> bool:
        """Change the lead and time of an event, if nobody else changed them.

        With ``known_leads``, a lead cell that lists only those names is also accepted.
        """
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
        desired_values = {"lead": lead, "time": event_time}
        expected_values = {
            "lead": (
                (expected_lead,)
                if isinstance(expected_lead, str)
                else tuple(dict.fromkeys(expected_lead))
            ),
            "time": (
                (expected_event_time,)
                if isinstance(expected_event_time, str)
                else tuple(dict.fromkeys(expected_event_time))
            ),
        }
        updates = []
        for field, value in desired_values.items():
            column_index = columns[field]
            if column_index < 0:
                raise ValueError(
                    f"Google Sheets is missing a configured {field} column."
                )
            current_value = _cell(target_row, column_index)
            if current_value == value:
                continue
            accepted_values = expected_values[field]
            is_known_lead = (
                field == "lead"
                and bool(known_leads)
                and names_only_leads(current_value, known_leads)
            )
            if current_value not in accepted_values and not is_known_lead:
                raise GoogleSheetsSyncConflictError(
                    f"Google Sheets {field} cell for {row_reference!r} changed "
                    "since the saved event snapshot; no cells were changed."
                )
            updates.append(
                {
                    "field": field,
                    "column_index": column_index,
                    "expected": current_value,
                    "desired": value,
                }
            )

        if updates:
            sheet_id = await self._get_sheet_id(session, headers, tab_name)
            requests = []
            for update in updates:
                expected_is_blank = update["expected"] == ""
                requests.append(
                    {
                        "findReplace": {
                            "find": (
                                "^$"
                                if expected_is_blank
                                else update["expected"]
                            ),
                            "replacement": update["desired"],
                            "matchCase": True,
                            "matchEntireCell": True,
                            "searchByRegex": expected_is_blank,
                            "includeFormulas": False,
                            "range": {
                                "sheetId": sheet_id,
                                "startRowIndex": row_number - 1,
                                "endRowIndex": row_number,
                                "startColumnIndex": update["column_index"],
                                "endColumnIndex": update["column_index"] + 1,
                            },
                        },
                    }
                )
            url = f"{_SHEETS_API}/{self.spreadsheet_id}:batchUpdate"
            async with session.post(
                url,
                headers=headers,
                json={"requests": requests},
            ) as response:
                await self._raise_for_google_error(response)
                payload = await response.json()

            replies = payload.get("replies", [])
            if len(replies) != len(updates):
                raise RuntimeError(
                    "Google Sheets did not return results for every conditional "
                    "event-cell update."
                )
        latest_rows = await self._get_tab_values(session, headers, tab_name)
        latest_row = (
            latest_rows[row_number - 1]
            if row_number <= len(latest_rows)
            else ()
        )
        latest_name = _cell(latest_row, columns["name"])
        latest_date = _parse_event_date(
            _cell(latest_row, columns["date"]), month[0], month[1]
        )
        if (
            latest_name.casefold() != event_name.strip().casefold()
            or latest_date != event_date
        ):
            raise GoogleSheetsSyncConflictError(
                f"Google Sheets row {row_reference!r} changed identity during "
                "synchronization; the queued update remains pending."
            )
        for field, desired_value in desired_values.items():
            if _cell(latest_row, columns[field]) != desired_value:
                raise GoogleSheetsSyncConflictError(
                    f"Google Sheets {field} cell for {row_reference!r} changed "
                    "during synchronization; the queued update remains pending."
                )
        self.last_success_at = datetime.now(timezone.utc)
        self.last_error = None
        return bool(updates)

    async def _get_sheet_id(
        self,
        session: aiohttp.ClientSession,
        headers: dict,
        tab_name: str,
    ) -> int:
        url = f"{_SHEETS_API}/{self.spreadsheet_id}"
        async with session.get(
            url,
            headers=headers,
            params={"fields": "sheets.properties(sheetId,title)"},
        ) as response:
            await self._raise_for_google_error(response)
            payload = await response.json()
        for sheet in payload.get("sheets", []):
            properties = sheet.get("properties", {})
            if properties.get("title") == tab_name:
                return int(properties["sheetId"])
        raise ValueError(
            f"Google Sheets worksheet {tab_name!r} no longer exists."
        )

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
        self,
        session: aiohttp.ClientSession,
        headers: dict,
        tab_name: str,
        value_render_option: str = "FORMATTED_VALUE",
    ) -> List[Sequence[object]]:
        sheet_range = quote(f"'{tab_name}'!A:Z", safe="")
        url = f"{_SHEETS_API}/{self.spreadsheet_id}/values/{sheet_range}"
        async with session.get(
            url,
            headers=headers,
            params={
                "majorDimension": "ROWS",
                "valueRenderOption": value_render_option,
            },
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
