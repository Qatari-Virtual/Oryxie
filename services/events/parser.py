import calendar
import hashlib
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Collection, Iterable, Mapping, Optional, Sequence


UTC = timezone.utc


class MissingMonthTabsError(ValueError):
    """Raised when the Google Sheet is missing one or more required month tabs."""


def format_missing_months(missing: Iterable[tuple[int, int]]) -> str:
    """Format `(year, month)` tuples into readable month-year labels."""
    return ", ".join(
        f"{calendar.month_name[month]} {year}" for year, month in sorted(missing)
    )
_TIME_PATTERN = re.compile(
    r"(?<!\d)([01]\d|2[0-3]):?([0-5]\d)\s*[zZ](?![A-Za-z])"
)
_MONTH_PATTERN = re.compile(
    r"\b(" + "|".join(calendar.month_name[1:]) + r"|" +
    "|".join(calendar.month_abbr[1:]) + r")\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Event:
    event_id: str
    row_reference: str
    name: str
    event_date: date
    route: str = ""
    aircraft: str = ""
    event_time: str = ""
    lead: str = ""
    description: str = ""

    def to_record(self) -> dict:
        return {
            "event_id": self.event_id,
            "row_reference": self.row_reference,
            "name": self.name,
            "event_date": self.event_date,
            "route": self.route,
            "aircraft": self.aircraft,
            "event_time": self.event_time,
            "lead": self.lead,
            "description": self.description,
        }


def utc_now() -> datetime:
    return datetime.now(UTC)


def week_identifier(week_start: date) -> str:
    iso_year, iso_week, _ = week_start.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def monday_of_week(value: date) -> date:
    return value - timedelta(days=value.weekday())


def active_week_start(now: datetime) -> date:
    now_utc = now.astimezone(UTC)
    monday = monday_of_week(now_utc.date())
    if now_utc.weekday() == 6 and now_utc.time() >= time(16, 0):
        return monday + timedelta(days=7)
    return monday


def most_recent_due_week_start(now: datetime) -> Optional[date]:
    now_utc = now.astimezone(UTC)
    days_since_sunday = (now_utc.weekday() + 1) % 7
    sunday = now_utc.date() - timedelta(days=days_since_sunday)
    slot = datetime.combine(sunday, time(16, 0), tzinfo=UTC)
    if now_utc < slot:
        slot -= timedelta(days=7)
    if now_utc - slot >= timedelta(days=7):
        return None
    return slot.date() + timedelta(days=1)


def ordinal(day: int) -> str:
    suffix = "th" if 10 <= day % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def week_title(week_start: date) -> str:
    week_end = week_start + timedelta(days=6)
    return (
        f"**EVENTS {week_start.strftime('%B')} {ordinal(week_start.day)} - "
        f"{week_end.strftime('%B')} {ordinal(week_end.day)}**"
    )


def thread_title(week_start: date) -> str:
    week_end = week_start + timedelta(days=6)
    return (
        f"Events from {ordinal(week_start.day)} of {week_start.strftime('%B')} "
        f"to {ordinal(week_end.day)} of {week_end.strftime('%B')}"
    )


def event_time_options(value: str) -> tuple[str, ...]:
    text = (value or "").strip()
    if not text:
        return ()

    first_segment = re.split(r"\s*[-\u2013\u2014]\s*", text, maxsplit=1)[0]
    matches = [f"{hour}{minute}Z" for hour, minute in _TIME_PATTERN.findall(first_segment)]
    if not matches:
        return ()

    if re.search(r"[,/;|]|\bor\b", text, re.IGNORECASE):
        return tuple(dict.fromkeys(matches))
    return (matches[0],)


def week_start_of(week_id: str) -> date:
    """The Monday of a week ID like 2026-W53."""
    year, week = week_id.split("-W")
    return date.fromisocalendar(int(year), int(week), 1)


def time_for_claim(event_time: str, selected_time: Optional[str]) -> Optional[str]:
    """The chosen time, or the event's first one if the sheet doesn't offer it anymore.

    An empty time cell doesn't remove the chosen time.
    """
    available_times = event_time_options(event_time)
    if available_times and selected_time not in available_times:
        return available_times[0]
    return selected_time


def normalize_zulu_time(value: str) -> Optional[str]:
    match = re.fullmatch(
        r"\s*([01]\d|2[0-3]):?([0-5]\d)\s*[zZ]\s*",
        value or "",
    )
    if match is None:
        return None
    return f"{match.group(1)}{match.group(2)}Z"


def display_event_time(value: str) -> str:
    if not event_time_options(value):
        return ""
    return _TIME_PATTERN.sub(
        lambda match: f"{match.group(1)}:{match.group(2)}Z",
        (value or "").strip(),
    )


def event_departure_datetime(event_date: date, selected_time: str) -> Optional[datetime]:
    options = event_time_options(selected_time)
    if not options:
        return None
    match = _TIME_PATTERN.search(options[0])
    if match is None:
        return None
    hour, minute = map(int, match.groups())
    return datetime.combine(event_date, time(hour, minute), tzinfo=UTC)


def is_event_past(event_date: date, event_time: str, now: datetime) -> bool:
    now_utc = now.astimezone(UTC)
    if event_date < now_utc.date():
        return True
    if event_date > now_utc.date():
        return False
    departure = event_departure_datetime(event_date, event_time)
    return departure is not None and departure <= now_utc


def parse_tab_month(tab_name: str) -> Optional[tuple[int, int]]:
    month_match = _MONTH_PATTERN.search(tab_name or "")
    year_match = re.search(r"\b(20\d{2})\b", tab_name or "")
    if not month_match or not year_match:
        return None
    month_text = month_match.group(1).title()
    month = next(
        (index for index in range(1, 13)
         if calendar.month_name[index] == month_text or calendar.month_abbr[index] == month_text),
        None,
    )
    if month is None:
        return None
    return int(year_match.group(1)), month


def required_months(week_start: date) -> tuple[tuple[int, int], ...]:
    week_end = week_start + timedelta(days=6)
    start = (week_start.year, week_start.month)
    end = (week_end.year, week_end.month)
    return (start,) if start == end else (start, end)


def parse_sheet_tabs(
    tabs: Mapping[str, Sequence[Sequence[object]]],
    week_start: date,
    column_map: Optional[Mapping[str, int]] = None,
) -> list[Event]:
    needed = set(required_months(week_start))
    selected_tabs = [
        (name, values)
        for name, values in tabs.items()
        if parse_tab_month(name) in needed
    ]
    found = {parse_tab_month(name) for name, _ in selected_tabs}
    missing = needed - found
    if missing:
        raise MissingMonthTabsError(
            f"Google Sheet is missing month tab(s): {format_missing_months(missing)}."
        )

    events: list[Event] = []
    week_end = week_start + timedelta(days=6)
    for tab_name, values in selected_tabs:
        events.extend(
            _parse_month_tab(
                tab_name,
                values,
                week_start,
                week_end,
                column_map or {},
            )
        )
    return sorted(events, key=lambda event: (event.event_date, event.row_reference))


def _parse_month_tab(
    tab_name: str,
    values: Sequence[Sequence[object]],
    week_start: date,
    week_end: date,
    column_map: Mapping[str, int],
) -> list[Event]:
    tab_month = parse_tab_month(tab_name)
    if tab_month is None:
        return []
    year, month = tab_month
    header_index, columns = _find_columns(values, column_map)
    parsed: list[Event] = []

    for index in range(header_index + 1, len(values)):
        row = values[index]
        event_name = _cell(row, columns["name"])
        if not event_name:
            continue
        event_date = _parse_event_date(_cell(row, columns["date"]), year, month)
        if event_date is None or not week_start <= event_date <= week_end:
            continue
        row_number = index + 1
        row_reference = f"{tab_name}!{row_number}"
        event_id = hashlib.sha256(row_reference.casefold().encode("utf-8")).hexdigest()
        parsed.append(
            Event(
                event_id=event_id,
                row_reference=row_reference,
                name=event_name,
                event_date=event_date,
                route=_cell(row, columns["route"]),
                aircraft=_cell(row, columns["aircraft"]),
                lead=_cell(row, columns["lead"]),
                event_time=_cell(row, columns["time"]),
                description=_cell(row, columns["description"]),
            )
        )
    return parsed


def keep_event_ids(
    events: Iterable[Event], saved_events: Iterable[Mapping]
) -> list[Event]:
    """Give events the IDs they were saved with, so claims stay on their event.

    A new ID comes from the sheet row. That row changes when rows are added or
    removed, or when an event moves to another day, so the saved events are matched
    by name, date and row instead. Only clear matches count.
    """

    def clean(value: object) -> str:
        return " ".join(str(value or "").casefold().split())

    new = list(events)
    new_keys = [
        {
            "row": clean(event.row_reference),
            "name": clean(event.name),
            "date": event.event_date,
        }
        for event in new
    ]
    saved = {}
    for row in saved_events:
        saved_date = row["event_date"]
        if isinstance(saved_date, datetime):
            saved_date = saved_date.date()
        saved[str(row["event_id"])] = {
            "row": clean(row["row_reference"]),
            "name": clean(row["event_name"]),
            "date": saved_date,
            "active": int(row.get("is_active", 1) or 0) == 1,
        }

    ids: dict[int, str] = {}
    for fields, active_only in (
        (("row", "name", "date"), False),
        (("name", "date"), False),
        (("name",), True),  # Moved to another day.
        (("row", "date"), True),  # Renamed.
        (("date",), True),  # Renamed, and its row moved.
    ):
        old_by_key: dict[tuple, list[str]] = {}
        for event_id, values in saved.items():
            if event_id in ids.values() or (active_only and not values["active"]):
                continue
            key = tuple(values[field] for field in fields)
            old_by_key.setdefault(key, []).append(event_id)
        new_by_key: dict[tuple, list[int]] = {}
        for index, values in enumerate(new_keys):
            if index not in ids:
                key = tuple(values[field] for field in fields)
                new_by_key.setdefault(key, []).append(index)
        for key, indexes in new_by_key.items():
            matches = old_by_key.get(key, [])
            if len(indexes) == 1 and len(matches) == 1:
                ids[indexes[0]] = matches[0]

    result = []
    for index, event in enumerate(new):
        event_id = ids.get(index, event.event_id)
        if index not in ids and event_id in saved:
            # Another event had this row before, so this one needs its own ID.
            identity = "|".join(str(value) for value in new_keys[index].values())
            event_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        result.append(replace(event, event_id=event_id))
    return result


def _find_columns(
    values: Sequence[Sequence[object]],
    column_map: Mapping[str, int],
) -> tuple[int, dict[str, int]]:
    aliases = {
        "date": {"date"},
        "name": {"event name", "name"},
        "route": {"route"},
        "aircraft": {
            "aircraft",
            "aircraft/livery",
            "aircraft / livery",
            "aircraft & livery",
            "aircraft and livery",
        },
        "lead": {"leader", "lead", "event lead"},
        "time": {"event time", "time"},
        "description": {"event description", "description"},
    }
    for row_index, row in enumerate(values):
        normalized = [_normalise_header(cell) for cell in row]
        columns: dict[str, int] = {}
        for field, names in aliases.items():
            column_index = next(
                (index for index, value in enumerate(normalized) if value in names),
                None,
            )
            if column_index is not None:
                columns[field] = column_index
        if "date" in columns and "name" in columns:
            for field in ("route", "aircraft", "lead", "time", "description"):
                columns.setdefault(field, -1)
            columns.update(
                {field: index for field, index in column_map.items() if index >= 0}
            )
            return row_index, columns
        if "name" in columns:
            configured_date = column_map.get("date", -1)
            day_column = next(
                (index for index, value in enumerate(normalized) if value == "day"),
                None,
            )
            has_expected_layout = (
                columns["name"] == 2
                and columns.get("route") == 3
                and columns.get("aircraft") == 4
            )
            if configured_date >= 0:
                columns["date"] = configured_date
            elif day_column is not None or has_expected_layout:
                # The month sheets store the day-of-month in column B; its
                # header may be blank in the current template.
                columns["date"] = 1
            if "date" in columns:
                for field in ("route", "aircraft", "lead", "time", "description"):
                    columns.setdefault(field, -1)
                columns.update(
                    {field: index for field, index in column_map.items() if index >= 0}
                )
                return row_index, columns
        if "name" in columns and normalized and normalized[0] == "day":
            columns["date"] = 1
            for field in ("route", "aircraft", "lead", "time", "description"):
                columns.setdefault(field, -1)
            columns.update(
                {field: index for field, index in column_map.items() if index >= 0}
            )
            return row_index, columns

    raise ValueError("Google Sheet is missing a recognizable Date/Event Name header row.")


def _normalise_header(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().casefold())


def _cell(row: Sequence[object], index: int) -> str:
    if index < 0 or index >= len(row) or row[index] is None:
        return ""
    value = str(row[index]).strip()
    return "" if value.casefold() in {"null", "undefined"} else value


def _parse_event_date(value: str, year: int, month: int) -> Optional[date]:
    if not value:
        return None
    for pattern in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            pass
    try:
        day = int(float(value))
    except (ValueError, OverflowError):
        return None
    if day > 31:
        sheet_epoch = date(1899, 12, 30)
        try:
            return sheet_epoch + timedelta(days=day)
        except OverflowError:
            return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def join_leads(leads: Iterable[str]) -> str:
    """The Lead text of an event with one or more hosts."""
    return ", ".join(leads)


def names_only_leads(text: str, known_leads: Collection[str]) -> bool:
    """Whether a Lead text is empty or lists only these leads."""
    return not text or all(lead in known_leads for lead in text.split(", "))


HOSTING_NOTE = """\
If you would like to lead one of the vacant events, please let us know in the thread below.

If you would like to host an event on an empty day, also let us know in the thread with:

* Event Name
* Route
* Timings

Event timings may be adjusted by ±30 minutes to accommodate the event coordinator or lead.

Thanks all."""


def build_announcement(
    events: Iterable[Event],
    week_start: date,
    coordinator_role_id: int,
    leader_role_id: int,
    *,
    include_role_pings: bool = True,
) -> str:
    event_by_day: dict[date, list[Event]] = {}
    for event in events:
        event_by_day.setdefault(event.event_date, []).append(event)

    sections = [week_title(week_start)]
    for offset in range(7):
        current_date = week_start + timedelta(days=offset)
        sections.extend(
            [
                "",
                f"**{current_date.strftime('%A')} {current_date.day:02d}/{current_date.month:02d}**",
                "",
            ]
        )
        days_events = event_by_day.get(current_date, [])
        if not days_events:
            sections.extend(["> Time:", "Lead:"])
            continue
        for event_index, event in enumerate(days_events):
            if event_index:
                sections.append("")
            if event.name:
                sections.append(f"> **{event.name}**")
            if event.route:
                sections.append(f"> {event.route}")
            if event.aircraft:
                sections.append(f"> Aircraft/Livery: {event.aircraft}")
            sections.append(f"> Time: {display_event_time(event.event_time)}")
            sections.append(f"Lead: {event.lead}")

    sections.extend(["", HOSTING_NOTE])
    if include_role_pings:
        role_mentions = list(dict.fromkeys(
            f"<@&{role_id}>" for role_id in (coordinator_role_id, leader_role_id) if role_id
        ))
        if role_mentions:
            sections.extend(["", " ".join(role_mentions)])
    return "\n".join(sections)
