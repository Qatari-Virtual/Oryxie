"""Rules for the announcement that a lead writes for their event.

It is posted 24 hours before departure. That time is always worked out from the
claim, so it moves along if the departure time changes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional

from database.events_model import SCHEDULED_ANNOUNCEMENT, EventsModel, SavedItem
from services.events.parser import event_departure_datetime

CONFIG_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "assets"
    / "live_dispatch_center_config.json"
)
POST_BEFORE = timedelta(hours=24)
EVERYONE = "@everyone"
# Discord allows 2,000 characters. The rest is for @everyone and the event link.
MAX_TEXT_LENGTH = 1800

SCHEDULED = "scheduled"
CANCELLED = "cancelled"
POSTING = "posting"
POSTED = "posted"


def load_post_channel_id(path: Path = CONFIG_PATH) -> Optional[int]:
    """The channel for the announcements, or None while it isn't set up."""
    with path.open("r", encoding="utf-8") as config_file:
        return json.load(config_file)["events"]["announcement_channel_id"]


def with_one_everyone(text: str) -> str:
    """The announcement with exactly one @everyone, added at the top if missing."""
    before, found, after = text.strip().partition(EVERYONE)
    if not found:
        return f"{EVERYONE}\n\n{before}"
    return f"{before}{EVERYONE}{after.replace(EVERYONE, '')}".strip()


def text_to_edit(text: str) -> str:
    """The saved text for the form, without an added @everyone if it doesn't fit."""
    if len(text) > MAX_TEXT_LENGTH:
        return text.removeprefix(EVERYONE).lstrip()
    return text


class Result(Enum):
    DONE = "done"
    NOT_LEAD = "not_lead"
    NO_TIME = "no_time"
    DEPARTED = "departed"
    ALREADY_POSTED = "already_posted"
    CHANGED = "changed"


@dataclass(frozen=True)
class LedEvent:
    """An event of a lead, with its saved announcement if there is one."""

    week_id: str
    event_id: str
    name: str
    event_date: date
    departure: Optional[datetime]
    saved: Optional[SavedItem] = None
    # Whether a current lead wrote the saved announcement, not someone who cancelled.
    is_current: bool = False

    @property
    def post_at(self) -> Optional[datetime]:
        return self.departure - POST_BEFORE if self.departure else None

    @property
    def text(self) -> str:
        return self.saved.data["text"] if self.saved and self.is_current else ""

    @property
    def is_scheduled(self) -> bool:
        return self.is_current and self.saved.status == SCHEDULED

    @property
    def is_posted(self) -> bool:
        return self.saved is not None and self.saved.status in (POSTING, POSTED)

    @property
    def version(self) -> Optional[str]:
        return self.saved.version if self.saved else None


class ScheduledAnnouncementService:
    def __init__(self, model: EventsModel):
        self.model = model

    async def events_led_by(self, member_id: int, now: datetime) -> List[LedEvent]:
        """Claimed events that haven't departed yet, without their announcements."""
        events = [
            _led_event(claim)
            for claim in await self.model.upcoming_claims(now.date())
            if int(claim["claimed_by"]) == member_id
        ]
        return [
            event
            for event in events
            if event.departure is None or event.departure > now
        ]

    async def get_event(
        self, member_id: int, week_id: str, event_id: str, now: datetime
    ) -> Optional[LedEvent]:
        """The event with its announcement, or None if the member doesn't lead it."""
        claims = [
            claim
            for claim in await self.model.upcoming_claims(now.date())
            if (claim["week_id"], claim["event_id"]) == (week_id, event_id)
        ]
        leads = {int(claim["claimed_by"]) for claim in claims}
        if member_id not in leads:
            return None
        saved = await self.model.get_saved_item(
            SCHEDULED_ANNOUNCEMENT, week_id, event_id
        )
        return _led_event(
            claims[0], saved, saved is not None and saved.data["written_by"] in leads
        )

    async def schedule(
        self,
        member_id: int,
        week_id: str,
        event_id: str,
        text: str,
        seen_version: Optional[str],
        now: datetime,
    ) -> tuple[Result, Optional[LedEvent]]:
        """Save a new or edited announcement.

        `seen_version` is the version the member was looking at, so they can't
        overwrite a change they haven't seen.
        """
        result, event = await self._event_to_change(
            member_id, week_id, event_id, seen_version, now
        )
        if result is not Result.DONE:
            return result, event
        if event.departure is None:
            return Result.NO_TIME, event
        data = {
            "text": with_one_everyone(text),
            "written_by": member_id,
            "event_name": event.name,
            # The departure the lead was told, to notice later changes.
            "departure": event.departure.isoformat(),
        }
        if event.saved is None:
            saved = await self.model.create_saved_item(
                SCHEDULED_ANNOUNCEMENT,
                week_id,
                _week_start(week_id),
                event_id,
                SCHEDULED,
                data,
            )
        else:
            saved = await self.model.change_saved_item(
                event.saved, SCHEDULED, data, now
            )
        return (Result.DONE if saved else Result.CHANGED), event

    async def cancel(
        self,
        member_id: int,
        week_id: str,
        event_id: str,
        seen_version: Optional[str],
        now: datetime,
    ) -> Result:
        """Cancel the announcement. Its text is kept in case it is scheduled again."""
        result, event = await self._event_to_change(
            member_id, week_id, event_id, seen_version, now
        )
        if result is not Result.DONE:
            return result
        if not event.is_scheduled:
            return Result.CHANGED
        saved = await self.model.change_saved_item(
            event.saved, CANCELLED, event.saved.data, now
        )
        return Result.DONE if saved else Result.CHANGED

    async def _event_to_change(
        self,
        member_id: int,
        week_id: str,
        event_id: str,
        seen_version: Optional[str],
        now: datetime,
    ) -> tuple[Result, Optional[LedEvent]]:
        event = await self.get_event(member_id, week_id, event_id, now)
        if event is None:
            return Result.NOT_LEAD, None
        if event.is_posted:
            return Result.ALREADY_POSTED, event
        if event.departure is not None and event.departure <= now:
            return Result.DEPARTED, event
        if event.version != seen_version:
            return Result.CHANGED, event
        return Result.DONE, event


def _led_event(
    claim: Dict, saved: Optional[SavedItem] = None, is_current: bool = False
) -> LedEvent:
    event_date = claim["event_date"]
    if isinstance(event_date, datetime):
        event_date = event_date.date()
    return LedEvent(
        week_id=claim["week_id"],
        event_id=claim["event_id"],
        name=claim["event_name"],
        event_date=event_date,
        departure=event_departure_datetime(event_date, claim["selected_time"] or ""),
        saved=saved,
        is_current=is_current,
    )


def _week_start(week_id: str) -> date:
    year, week = week_id.split("-W")
    return date.fromisocalendar(int(year), int(week), 1)
