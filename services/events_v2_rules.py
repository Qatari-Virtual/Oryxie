"""Rules of Events v2 that the bot applies itself. They are the same as in Oryxspace."""

from datetime import datetime, timedelta
from enum import Enum
from typing import Optional

from database.events_v2_model import Event

CREATE_BEFORE = timedelta(hours=30)
# A leader may claim again, so a Discord event is only cancelled after this long.
GONE_AFTER = timedelta(minutes=15)
CRUISE_SPEED_KNOTS = 460
TAXI_AND_CLIMB = timedelta(minutes=30)
DEFAULT_FLIGHT_TIME = timedelta(hours=4)


class Answer(str, Enum):
    """How a request to lead one more event ended."""

    APPROVED = "approved"
    DENIED = "denied"
    WITHDRAWN = "withdrawn"
    FULL = "full"
    DEPARTED = "departed"
    REMOVED = "removed"
    # They stopped leading another event, and then claimed this one without an approval.
    CLAIMED = "claimed"


def reason_to_close(
    event: Optional[Event], pilot_id: int, now: datetime
) -> Optional[Answer]:
    """Why a request can't be approved anymore, or None if it still can."""
    if event is None or not event.is_published:
        return Answer.REMOVED
    if event.closes_at <= now:
        return Answer.DEPARTED
    if any(leader.pilot_id == pilot_id for leader in event.leaders):
        return Answer.CLAIMED
    if not event.open_spots:
        return Answer.FULL
    return None


def should_have_discord_event(event: Event) -> bool:
    return event.is_published and event.start is not None and bool(event.leaders)


def flight_time(distance_nm: Optional[float]) -> timedelta:
    """An estimate for events without a duration. The distance may be unknown."""
    if not distance_nm:
        return DEFAULT_FLIGHT_TIME
    return TAXI_AND_CLIMB + timedelta(
        minutes=round(distance_nm / CRUISE_SPEED_KNOTS * 60)
    )
