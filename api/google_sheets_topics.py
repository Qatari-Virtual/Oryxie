from __future__ import annotations

import asyncio
import calendar
from pathlib import Path
from typing import List, Optional, Sequence, Tuple
from urllib.parse import quote

from google.auth.transport.requests import Request

from api.google_sheets_events import _SHEETS_API, GoogleSheetsEventsClient
from services.events.parser import parse_tab_month


class GoogleSheetsTopicsClient(GoogleSheetsEventsClient):
    """Read and tick the monthly photo topic tabs, with the events sign-in."""

    @property
    def is_configured(self) -> bool:
        return bool(
            self.spreadsheet_id
            and self.credentials_file
            and Path(self.credentials_file).is_file()
        )

    @property
    def url(self) -> str:
        return f"https://docs.google.com/spreadsheets/d/{self.spreadsheet_id}"

    async def _get_headers(self) -> dict:
        credentials = self._get_credentials()
        if not credentials.valid:
            await asyncio.to_thread(credentials.refresh, Request())
        return {"Authorization": f"Bearer {credentials.token}"}

    async def fetch_month(
        self, year: int, month: int
    ) -> Optional[Tuple[str, List[Sequence[object]]]]:
        """Return the month's tab name and rows, or None if it has no tab.

        Values are unformatted, so dates are day numbers however they are shown.
        """
        headers = await self._get_headers()
        session = self._get_session()
        names = [
            name
            for name in await self._get_sheet_titles(session, headers)
            if parse_tab_month(name) == (year, month)
        ]
        if not names:
            return None
        # "Copy of March 2027" also counts as March, so prefer the exact name.
        exact = f"{calendar.month_name[month]} {year}"
        name = exact if exact in names else names[0]
        return name, await self._get_tab_values(
            session, headers, name, value_render_option="UNFORMATTED_VALUE"
        )

    async def tick(self, tab_name: str, cell: str) -> None:
        """Tick a checkbox, for example in cell `D7`."""
        cell_range = quote(f"'{tab_name}'!{cell}", safe="")
        async with self._get_session().put(
            f"{_SHEETS_API}/{self.spreadsheet_id}/values/{cell_range}",
            headers=await self._get_headers(),
            params={"valueInputOption": "RAW"},
            json={"values": [[True]]},
        ) as response:
            await self._raise_for_google_error(response)
