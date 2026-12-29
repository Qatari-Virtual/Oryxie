"""A fixed weekly time in UTC, read from the bot's settings."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Mapping

_WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
_WEEK = timedelta(days=7)


def utc_naive(value: datetime) -> datetime:
    """Convert an aware datetime to the naive UTC form stored in MySQL."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class WeeklySchedule:
    """All datetimes passed in and returned are naive UTC."""

    weekday: int
    time: time

    @classmethod
    def from_config(cls, settings: Mapping[str, str]) -> "WeeklySchedule":
        """Read `{"weekday": "sunday", "time": "18:00"}`. Raises ValueError if invalid."""
        return cls(
            _WEEKDAYS.index(settings["weekday"].strip().lower()),
            time.fromisoformat(settings["time"]),
        )

    def latest(self, now: datetime) -> datetime:
        """The most recent occurrence, including one happening right now."""
        day = now.date() - timedelta(days=(now.weekday() - self.weekday) % 7)
        occurrence = datetime.combine(day, self.time)
        return occurrence if occurrence <= now else occurrence - _WEEK

    def next(self, now: datetime) -> datetime:
        """The first occurrence after `now`."""
        return self.latest(now) + _WEEK
