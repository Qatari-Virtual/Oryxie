"""Weekly POTW/LOTW topics that staff plan ahead in a Google Sheet.

The sheet has one tab per month, named like `March 2027`, with a row for each Monday.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Dict, Optional, Sequence

from api.google_sheets_topics import GoogleSheetsTopicsClient
from services.potw_lotw_service import CATEGORIES, PotwLotwConfig
from services.weekly_schedule import WeeklySchedule, utc_naive

# Staff are reminded this long before the announcement if a topic is missing.
REMIND_BEFORE = timedelta(days=1)
# A late topic is still announced for this long, so members have time to enter.
ANNOUNCE_WITHIN = timedelta(days=3)

DATE_HEADING = "week starting"
TOPIC_HEADINGS = {category: f"{category} topic" for category in CATEGORIES}
ANNOUNCED_HEADING = "announced"
# Google Sheets counts days from here.
SHEET_EPOCH = date(1899, 12, 30)
# Used only if a date was typed as text.
TEXT_DATE_FORMATS = ("%d/%m/%y", "%d/%m/%Y", "%Y-%m-%d")


class Stage(Enum):
    REMIND = "remind"  # Check that the topics are ready.
    ANNOUNCE = "announce"


@dataclass(frozen=True)
class TopicWeek:
    """What the schedule is working on. `starts_at` is naive UTC."""

    stage: Stage
    monday: date
    starts_at: datetime
    ends_at: datetime


@dataclass(frozen=True)
class TopicRow:
    """A week's row. Topics that aren't filled in are empty."""

    tab_name: str
    topics: Dict[str, str]
    is_ticked: bool
    tick_cell: Optional[str]


def tab_name(monday: date) -> str:
    return f"{calendar.month_name[monday.month]} {monday.year}"


def _text(row: Sequence[object], index: Optional[int]) -> str:
    """Cell text on one line. A tick box counts as empty."""
    if index is None or index >= len(row) or isinstance(row[index], bool):
        return ""
    return " ".join(str(row[index]).split())


def _date(row: Sequence[object], index: int) -> Optional[date]:
    value = row[index] if index < len(row) else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return SHEET_EPOCH + timedelta(days=int(value))
    text = _text(row, index).split(" ")[-1]
    for text_format in TEXT_DATE_FORMATS:
        try:
            return datetime.strptime(text, text_format).date()
        except ValueError:
            continue
    return None


def find_row(
    name: str, rows: Sequence[Sequence[object]], monday: date
) -> Optional[TopicRow]:
    """Find a week by its date. Raises ValueError if the headings are missing."""
    needed = {DATE_HEADING, *TOPIC_HEADINGS.values()}
    columns: Dict[str, int] = {}
    for number, row in enumerate(rows, start=1):
        if not columns:
            headings = {
                _text(row, index).casefold(): index for index in range(len(row))
            }
            if needed <= headings.keys():
                columns = headings
            continue
        if _date(row, columns[DATE_HEADING]) != monday:
            continue
        tick_column = columns.get(ANNOUNCED_HEADING)
        return TopicRow(
            tab_name=name,
            topics={
                category: _text(row, columns[heading])
                for category, heading in TOPIC_HEADINGS.items()
            },
            is_ticked=(
                tick_column is not None
                and tick_column < len(row)
                and row[tick_column] is True
            ),
            # Only columns A to Z are read.
            tick_cell=(
                None if tick_column is None else f"{chr(65 + tick_column)}{number}"
            ),
        )
    if not columns:
        raise ValueError(f"The tab {name!r} doesn't have the expected headings.")
    return None


class PhotoTopicsService:
    """Finds what is due and reads or ticks the sheet. No Discord code."""

    def __init__(self, sheets: GoogleSheetsTopicsClient, config: PotwLotwConfig):
        self.sheets = sheets
        self._announce = WeeklySchedule.from_config(config.announce_utc)

    def current_week(self, now: datetime) -> Optional[TopicWeek]:
        """The week to announce or remind about now, if any."""
        now = utc_naive(now)
        latest = self._announce.latest(now)
        if now < latest + ANNOUNCE_WITHIN:
            return TopicWeek(
                Stage.ANNOUNCE, self._monday(latest), latest, latest + ANNOUNCE_WITHIN
            )
        upcoming = self._announce.next(now)
        if now >= upcoming - REMIND_BEFORE:
            return TopicWeek(
                Stage.REMIND,
                self._monday(upcoming),
                upcoming - REMIND_BEFORE,
                upcoming,
            )
        return None

    @staticmethod
    def _monday(moment: datetime) -> date:
        return moment.date() - timedelta(days=moment.weekday())

    async def get_row(self, monday: date) -> Optional[TopicRow]:
        """Read a week's row. Returns None if the sheet has no row for it."""
        tab = await self.sheets.fetch_month(monday.year, monday.month)
        return find_row(*tab, monday) if tab else None

    async def tick(self, monday: date) -> None:
        """Mark a week as announced. The database decides what is announced, not this."""
        # Read again, because staff may have moved the row.
        row = await self.get_row(monday)
        if row and row.tick_cell and not row.is_ticked:
            await self.sheets.tick(row.tab_name, row.tick_cell)
