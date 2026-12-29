"""Rules for the limit of events per week, and for asking the CMO to lead more.

An approval counts for one event. It is saved together with the claim, so one approval
can never give two events.

    open -> answered -> closed

"Answered" means that the person still has to be told.
"""

import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Dict, Optional, Tuple

from database.events_model import (
    EXTRA_EVENT_REQUEST,
    MAX_OWN_EVENTS,
    EventsModel,
    SavedItem,
)
from services.events.event_service import reminder_time_for
from services.events.parser import is_event_past, time_for_claim

# A sheet refresh hides all events for a moment. So an event counts as removed only
# after this long.
GONE_AFTER = timedelta(minutes=15)

OPEN = "open"
ANSWERED = "answered"
CLOSED = "closed"


class Answer(str, Enum):
    """How a request ended."""

    APPROVED = "approved"
    DENIED = "denied"
    WITHDRAWN = "withdrawn"
    FULL = "full"
    DEPARTED = "departed"
    REMOVED = "removed"
    # They cancelled another event, and then claimed this one without an approval.
    CLAIMED = "claimed"


class ClaimProblem(Enum):
    """Why someone can't claim an event by themself."""

    REMOVED = "removed"
    DEPARTED = "departed"
    ALREADY_HOST = "already_host"
    FULL = "full"
    LIMIT = "limit"


@dataclass(frozen=True)
class ClaimCheck:
    problem: Optional[ClaimProblem]
    # The saved event, or None if it isn't in the schedule
    event: Optional[Dict] = None
    # Names of all events the member leads this week
    led_events: Tuple[str, ...] = ()


_ENDS_REQUEST = {
    ClaimProblem.DEPARTED: Answer.DEPARTED,
    ClaimProblem.ALREADY_HOST: Answer.CLAIMED,
    ClaimProblem.FULL: Answer.FULL,
}


class ExtraEventService:
    def __init__(self, model: EventsModel):
        self.model = model
        self._gone_since: Dict[str, datetime] = {}

    async def check_claim(
        self, member_id: int, week_id: str, event_id: str, now: datetime
    ) -> ClaimCheck:
        event = next(
            (
                event
                for event in await self.model.get_week_events(week_id)
                if event["event_id"] == event_id
            ),
            None,
        )
        claims = await self.model.active_week_claims(week_id)
        own_claims = [
            claim for claim in claims if int(claim["claimed_by"]) == member_id
        ]
        led_events = tuple(claim["event_name"][:100] for claim in own_claims)
        hosts = [claim for claim in claims if claim["event_id"] == event_id]
        limits = await self.model.get_host_limits(week_id)

        problem = None
        if event is None:
            problem = ClaimProblem.REMOVED
        elif is_event_past(
            _as_date(event["event_date"]), event["event_time"] or "", now
        ):
            problem = ClaimProblem.DEPARTED
        elif any(claim["event_id"] == event_id for claim in own_claims):
            problem = ClaimProblem.ALREADY_HOST
        elif len(hosts) >= limits.get(event_id, 1):
            problem = ClaimProblem.FULL
        elif (
            sum(
                (claim["coordinator_claim_slot"] or 0) <= MAX_OWN_EVENTS
                for claim in own_claims
            )
            >= MAX_OWN_EVENTS
        ):
            problem = ClaimProblem.LIMIT
        return ClaimCheck(problem, event, led_events)

    async def ask(
        self,
        member_id: int,
        week_id: str,
        week_start: date,
        event: Dict,
        selected_time: Optional[str],
        led_events: Tuple[str, ...],
        now: datetime,
    ) -> Tuple[Optional[SavedItem], bool]:
        """Save a request. Returns it, and whether it is new.

        There can be one open request per person and event. Returns None if the last
        one was answered a moment ago and still has to be closed.
        """
        data = {
            "event_name": event["event_name"][:100],
            "event_date": _as_date(event["event_date"]).isoformat(),
            "selected_time": selected_time,
            "led_events": list(led_events),
        }
        for _ in range(2):
            saved = await self._get(week_id, event["event_id"], member_id)
            if saved is None:
                created = await self.model.create_saved_item(
                    EXTRA_EVENT_REQUEST,
                    week_id,
                    week_start,
                    event["event_id"],
                    OPEN,
                    data,
                    member_id,
                )
            elif saved.status == OPEN:
                return saved, False
            elif saved.status == CLOSED:
                created = await self.model.change_saved_item(
                    saved, OPEN, data, now
                )
            else:
                return None, False
            if created:
                return created, True
        return None, False

    async def unfinished(self) -> list[SavedItem]:
        return await self.model.find_saved_items(
            EXTRA_EVENT_REQUEST, (OPEN, ANSWERED)
        )

    async def reason_to_end(
        self, item: SavedItem, now: datetime
    ) -> Optional[Answer]:
        """Why an open request can't be approved anymore, or None if it still can."""
        check = await self.check_claim(
            item.member_id, item.week_id, item.event_id, now
        )
        if check.problem is not ClaimProblem.REMOVED:
            self._gone_since.pop(item.key, None)
            return _ENDS_REQUEST.get(check.problem)
        if is_event_past(_event_date(item), item.data["selected_time"] or "", now):
            return Answer.DEPARTED
        gone_since = self._gone_since.setdefault(item.key, now)
        return Answer.REMOVED if now - gone_since >= GONE_AFTER else None

    async def approve(
        self, item: SavedItem, approved_by: int, now: datetime
    ) -> Optional[SavedItem]:
        """Claim the event for them. Returns None if that isn't possible now."""
        check = await self.check_claim(
            item.member_id, item.week_id, item.event_id, now
        )
        if check.event is None:
            return None
        event_date = _as_date(check.event["event_date"])
        selected_time = time_for_claim(
            check.event["event_time"] or "", item.data["selected_time"]
        )
        answered = replace(
            item,
            status=ANSWERED,
            data=_with_answer(item, Answer.APPROVED, approved_by, now),
            version=uuid.uuid4().hex,
        )
        claimed = await self.model.claim_event(
            item.week_id,
            item.event_id,
            item.member_id,
            selected_time,
            now,
            reminder_time_for(event_date, selected_time),
            request=item,
            answered_request=answered,
        )
        return answered if claimed else None

    async def end(
        self,
        item: SavedItem,
        answer: Answer,
        now: datetime,
        answered_by: Optional[int] = None,
    ) -> Optional[SavedItem]:
        """End a request without a claim. Returns None if it was changed first."""
        self._gone_since.pop(item.key, None)
        return await self.model.change_saved_item(
            item, ANSWERED, _with_answer(item, answer, answered_by, now), now
        )

    async def save(
        self, item: SavedItem, status: str, now: datetime, **changes
    ) -> Optional[SavedItem]:
        return await self.model.change_saved_item(
            item, status, {**item.data, **changes}, now
        )

    async def _get(
        self, week_id: str, event_id: str, member_id: int
    ) -> Optional[SavedItem]:
        return await self.model.get_saved_item(
            EXTRA_EVENT_REQUEST, week_id, event_id, member_id
        )


def is_long_over(item: SavedItem, now: datetime) -> bool:
    """Whether the event is so long ago that nobody needs to be told anymore."""
    return now.date() - _event_date(item) > timedelta(days=2)


def _with_answer(
    item: SavedItem, answer: Answer, answered_by: Optional[int], now: datetime
) -> Dict:
    return {
        **item.data,
        "answer": answer.value,
        "answered_by": answered_by,
        "answered_at": now.isoformat(),
    }


def _event_date(item: SavedItem) -> date:
    return date.fromisoformat(item.data["event_date"])


def _as_date(value) -> date:
    return value.date() if isinstance(value, datetime) else value
