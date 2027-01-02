"""Rules for the Discord event of every claimed event.

The bot creates the Discord event 30 hours before departure and sends its link to the
hosts, who announce the event themselves. They can add details for its description.
If nobody hosts the event anymore, its Discord event is cancelled.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from database.events_model import DISCORD_EVENT, EventsModel, SavedItem
from services.events.parser import event_departure_datetime, week_start_of

CONFIG_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "assets"
    / "live_dispatch_center_config.json"
)
CREATE_BEFORE = timedelta(hours=30)
# A sheet refresh hides all events for a moment, and a host may claim again. So an
# event has no host only after this long.
GONE_AFTER = timedelta(minutes=15)
# Set by Discord
MAX_DESCRIPTION = 1000
SAVE_ATTEMPTS = 3

ACTIVE = "active"
CANCELLED = "cancelled"
FINISHED = "finished"
# From when hosts scheduled an announcement and the bot posted it. Their Discord events
# already exist, so the bot goes on with those.
_OLD_STATUSES = ("scheduled", "cancelling", "posting", "posted")


def load_events_channel_id(path: Path = CONFIG_PATH) -> Optional[int]:
    """The events channel, in the server that gets the Discord events."""
    with path.open("r", encoding="utf-8") as config_file:
        return json.load(config_file)["events"]["announcement_channel_id"]


def route_airports(route: str) -> Tuple[str, ...]:
    return tuple(re.findall(r"\b[A-Z]{4}\b", route.upper()))


@dataclass(frozen=True)
class EventDetails:
    """What a host filled in for the description of the Discord event."""

    aircraft: str = ""
    server: str = ""
    notes: str = ""


@dataclass(frozen=True)
class HostedEvent:
    """A claimed event that is still in the sheet."""

    week_id: str
    event_id: str
    name: str
    event_date: date
    departure: Optional[datetime]
    route: str
    aircraft: str
    hosts: Tuple[int, ...]

    @property
    def create_at(self) -> Optional[datetime]:
        return self.departure - CREATE_BEFORE if self.departure else None


class Step(Enum):
    NOTHING = "nothing"
    UPDATE = "update"  # Create or change the Discord event, then tell the hosts.
    TELL_HOSTS = "tell_hosts"
    CANCEL = "cancel"
    FINISH = "finish"


class Result(Enum):
    DONE = "done"
    NOT_HOST = "not_host"
    DEPARTED = "departed"


def saved_details(item: Optional[SavedItem]) -> EventDetails:
    if item is None:
        return EventDetails()
    if "details" in item.data:
        return EventDetails(**item.data["details"])
    # A scheduled announcement was the description before.
    notes = re.sub(r"@ ?everyone\b ?", "", item.data.get("written", ""), flags=re.I)
    return EventDetails(notes=notes.strip())


def description(event: HostedEvent, details: EventDetails) -> str:
    lines = [
        f"**{label}:** {' '.join(value.split())}"
        for label, value in (
            ("Route", event.route),
            ("Aircraft", details.aircraft or event.aircraft),
            ("Server", details.server),
        )
        if value.strip()
    ]
    return "\n\n".join(filter(None, ("\n".join(lines), details.notes)))[
        :MAX_DESCRIPTION
    ].strip()


def discord_event_version(event: HostedEvent, details: EventDetails) -> str:
    """Changes when something changes that the Discord event shows."""
    shown = json.dumps([event.name, str(event.departure), description(event, details)])
    return hashlib.sha256(shown.encode("utf-8")).hexdigest()[:16]


def untold_hosts(item: SavedItem, event: HostedEvent) -> List[int]:
    """Hosts who haven't received the link of the Discord event yet."""
    return [host for host in event.hosts if host not in item.data.get("told", ())]


class DiscordEventService:
    def __init__(self, model: EventsModel):
        self.model = model
        self._gone_since: Dict[str, datetime] = {}

    # ==================== DETAILS ====================

    async def get_event(
        self, member_id: int, week_id: str, event_id: str, now: datetime
    ) -> Tuple[Result, Optional[HostedEvent], Optional[SavedItem]]:
        """An event that the member hosts, with what is saved for it."""
        event = (await self._hosted_events(now)).get((week_id, event_id))
        if event is None or member_id not in event.hosts:
            return Result.NOT_HOST, None, None
        if event.departure is not None and event.departure <= now:
            return Result.DEPARTED, None, None
        item = await self.model.get_saved_item(DISCORD_EVENT, week_id, event_id)
        return Result.DONE, event, item

    async def save_details(
        self,
        member_id: int,
        week_id: str,
        event_id: str,
        details: EventDetails,
        now: datetime,
    ) -> Tuple[Result, Optional[HostedEvent], bool]:
        """Save the details. Also returns whether the Discord event exists already."""
        # The bot may be changing the item at the same moment.
        for _ in range(SAVE_ATTEMPTS):
            result, event, item = await self.get_event(
                member_id, week_id, event_id, now
            )
            if result is not Result.DONE:
                return result, None, False
            if item is None:
                saved = await self.start(event, details)
            else:
                saved = await self.save(item, now, details=asdict(details))
            if saved is not None:
                return result, event, bool(saved.data.get("discord_event_id"))
        raise RuntimeError(f"Could not save the details of event {event_id}.")

    # ==================== SCHEDULE ====================

    async def tracked_events(
        self, now: datetime
    ) -> List[Tuple[Optional[SavedItem], Optional[HostedEvent]]]:
        """Everything that may need a step: saved items, and events that are due."""
        events = await self._hosted_events(now)
        tracked: List[Tuple[Optional[SavedItem], Optional[HostedEvent]]] = []
        for item in await self.model.find_saved_items(
            DISCORD_EVENT, (ACTIVE, *_OLD_STATUSES)
        ):
            tracked.append((item, events.pop((item.week_id, item.event_id), None)))
        for event in events.values():
            if event.departure and event.create_at <= now < event.departure:
                # It may have been cancelled before someone claimed it again.
                item = await self.model.get_saved_item(
                    DISCORD_EVENT, event.week_id, event.event_id
                )
                tracked.append((item, event))
        return tracked

    def next_step(
        self, item: Optional[SavedItem], event: Optional[HostedEvent], now: datetime
    ) -> Step:
        if event is None:
            return self._step_without_host(item, now)
        if item is not None:
            self._gone_since.pop(item.key, None)
        if event.departure is None:
            return Step.NOTHING
        if event.departure <= now:
            return Step.FINISH if item else Step.NOTHING
        exists = item is not None and item.data.get("discord_event_id")
        if not exists:
            return Step.UPDATE if event.create_at <= now else Step.NOTHING
        if item.data.get("discord_event_version") != discord_event_version(
            event, saved_details(item)
        ):
            return Step.UPDATE
        return Step.TELL_HOSTS if untold_hosts(item, event) else Step.NOTHING

    def _step_without_host(self, item: SavedItem, now: datetime) -> Step:
        departure = item.data.get("departure")
        ends_at = (
            datetime.fromisoformat(departure)
            if departure
            else datetime.combine(
                week_start_of(item.week_id) + timedelta(days=7),
                datetime.min.time(),
                tzinfo=timezone.utc,
            )
        )
        if ends_at <= now:
            self._gone_since.pop(item.key, None)
            return Step.FINISH
        if not item.data.get("discord_event_id"):
            return Step.NOTHING
        gone_since = self._gone_since.setdefault(item.key, now)
        return Step.CANCEL if now - gone_since >= GONE_AFTER else Step.NOTHING

    async def start(
        self, event: HostedEvent, details: EventDetails = EventDetails()
    ) -> Optional[SavedItem]:
        """Save a new item. Returns None if there already is one."""
        return await self.model.create_saved_item(
            DISCORD_EVENT,
            event.week_id,
            week_start_of(event.week_id),
            event.event_id,
            ACTIVE,
            {"event_name": event.name, "details": asdict(details)},
        )

    async def save(
        self, item: SavedItem, now: datetime, status: str = ACTIVE, **changes
    ) -> Optional[SavedItem]:
        """Save progress. Returns None if someone else changed the item first."""
        return await self.model.change_saved_item(
            item, status, {**item.data, **changes}, now
        )

    async def close(
        self, item: SavedItem, now: datetime, status: str
    ) -> Optional[SavedItem]:
        """Stop following a Discord event. The details are kept for a new host."""
        return await self.save(
            item,
            now,
            status,
            discord_event_id=None,
            discord_event_version=None,
            departure=None,
            told=[],
        )

    async def _hosted_events(
        self, now: datetime
    ) -> Dict[Tuple[str, str], HostedEvent]:
        claims: Dict[Tuple[str, str], List[Dict]] = {}
        for claim in await self.model.upcoming_claims(now.date()):
            claims.setdefault((claim["week_id"], claim["event_id"]), []).append(claim)
        return {key: _hosted_event(rows) for key, rows in claims.items()}


def _hosted_event(claims: Sequence[Dict]) -> HostedEvent:
    """Combine all active claims of one event."""
    claim = claims[0]
    event_date = claim["event_date"]
    if isinstance(event_date, datetime):
        event_date = event_date.date()
    return HostedEvent(
        week_id=claim["week_id"],
        event_id=claim["event_id"],
        name=claim["event_name"],
        event_date=event_date,
        departure=event_departure_datetime(event_date, claim["selected_time"] or ""),
        route=claim["route"] or "",
        aircraft=claim["aircraft"] or "",
        hosts=tuple(int(row["claimed_by"]) for row in claims),
    )
