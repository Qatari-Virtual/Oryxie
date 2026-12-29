"""Rules for the announcement that a lead writes for their event.

The bot creates the Discord event as soon as the announcement is scheduled, and posts
the announcement 24 hours before departure. That time is always worked out from the
claim, so it moves along if the departure time changes.

    scheduled -> posting -> posted -> finished
        \-> cancelling -> cancelled

"Cancelling" means that the Discord event still has to be cancelled.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from database.events_model import SCHEDULED_ANNOUNCEMENT, EventsModel, SavedItem
from services.events.parser import event_departure_datetime, week_start_of

CONFIG_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "assets"
    / "live_dispatch_center_config.json"
)
POST_BEFORE = timedelta(hours=24)
# A sheet refresh hides all events for a moment, and a lead may claim again. So an
# event counts as gone only after this long.
GONE_AFTER = timedelta(minutes=15)
# After a crash, the bot goes on with a half-finished post when this has passed.
POST_LOCK = timedelta(minutes=5)
EVERYONE = "@everyone"
# Also finds "@ everyone" and "@Everyone", which don't ping anyone.
_EVERYONE = re.compile(r"@ ?everyone\b", re.IGNORECASE)
# An @ that starts a name. Not in an email address, a link or a finished mention.
_NAME_START = re.compile(r"(?<![\w<@./])@(?=\S)")
# Discord allows 2,000 characters. The rest is for @everyone, mentions, which can be
# longer than the name in the form, and the event link.
MAX_TEXT_LENGTH = 1800
MAX_POST_TEXT_LENGTH = 1900

SCHEDULED = "scheduled"
CANCELLING = "cancelling"
CANCELLED = "cancelled"
POSTING = "posting"
POSTED = "posted"
FINISHED = "finished"


def load_post_channel_id(path: Path = CONFIG_PATH) -> Optional[int]:
    """The channel for the announcements, or None while it isn't set up."""
    with path.open("r", encoding="utf-8") as config_file:
        return json.load(config_file)["events"]["announcement_channel_id"]


def with_one_everyone(text: str) -> str:
    """The announcement with exactly one @everyone.

    It stays where the lead wrote it. If it's missing, it goes under the heading, or
    at the top if the text is a single line.
    """
    text = text.strip()
    found = _EVERYONE.search(text)
    if found:
        after = re.sub(rf" ?{_EVERYONE.pattern}", "", text[found.end() :], flags=re.I)
        return f"{text[: found.start()]}{EVERYONE}{after}".strip()
    heading, _, rest = text.partition("\n")
    if not rest:
        return f"{EVERYONE}\n\n{text}"
    return f"{heading}\n{EVERYONE}\n{rest}"


def without_everyone(text: str) -> str:
    text = re.sub(rf"{_EVERYONE.pattern} ?", "", text, flags=re.IGNORECASE)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


@dataclass(frozen=True)
class Mentionable:
    """A member, or a role if there is no username."""

    mention: str
    names: Tuple[str, ...]
    username: str = ""


def with_mentions(
    text: str, people: Sequence[Mentionable], chosen: Dict[str, str]
) -> Tuple[str, List[str]]:
    """Turn each @name into a mention, because a form can't do that itself.

    `chosen` has the mentions for names that the lead chose a person for. Also returns
    the names that fit nobody, or more than one person. They stay text.
    """
    names = _Names(
        [
            *people,
            *(Mentionable(mention, (name,), name) for name, mention in chosen.items()),
        ]
    )
    pieces, done = [], 0
    unknown: Dict[str, str] = {}
    for at in _NAME_START.finditer(text):
        rest = text[at.end() :]
        if at.start() < done or re.match(r"(everyone|here)\b", rest, re.IGNORECASE):
            continue
        mention, length = names.find(rest)
        if mention:
            pieces += [text[done : at.start()], mention]
            done = at.end() + length
        elif length:
            unknown.setdefault(rest[:length].casefold(), rest[:length])
    return "".join(pieces) + text[done:], list(unknown.values())


class _Names:
    """Finds people by name. Prepared once, because a server has many members."""

    def __init__(self, people: Sequence[Mentionable]):
        self._names_by_letter: Dict[str, List[Tuple[str, int, Mentionable]]] = {}
        for person in people:
            for name in filter(None, {person.username, *person.names}):
                folded = name.casefold()
                self._names_by_letter.setdefault(folded[0], []).append(
                    (folded, len(name), person)
                )
        self._words: Dict[str, List[Mentionable]] = {}
        for person in people:
            if person.username:
                words = re.findall(r"\w+", " ".join(person.names).casefold())
                for word in set(words):
                    self._words.setdefault(word, []).append(person)

    def find(self, rest: str) -> Tuple[Optional[str], int]:
        """Who the text after an @ starts with, and the length of that name."""
        folded = rest.casefold()
        best: List[Mentionable] = []
        length = 0
        for name, name_length, person in self._names_by_letter.get(folded[0], ()):
            if (
                name_length >= length
                and folded.startswith(name)
                and rest[:name_length].casefold() == name
                and not re.match(r"\w", rest[name_length:])
            ):
                if name_length > length:
                    best, length = [], name_length
                if person not in best:
                    best.append(person)
        if not best:
            # Many members have more in their name, for example "Hamza | QRV123".
            word = re.match(r"[\w.]*", rest).group().rstrip(".")
            length = len(word)
            best = self._words.get(word.casefold(), [])
        if len(best) > 1:
            # Only a username belongs to a single person.
            name = rest[:length].casefold()
            best = [person for person in best if person.username.casefold() == name]
        return (best[0].mention if len(best) == 1 else None), length


def route_airports(route: str) -> Tuple[str, ...]:
    return tuple(re.findall(r"\b[A-Z]{4}\b", route.upper()))


class Step(Enum):
    """What the bot has to do for a saved announcement."""

    NOTHING = "nothing"
    UPDATE_DISCORD_EVENT = "update_discord_event"
    CANCEL_DISCORD_EVENT = "cancel_discord_event"
    POST = "post"
    TELL_NEW_TIME = "tell_new_time"
    MOVE_DISCORD_EVENT = "move_discord_event"
    LEAD_GONE = "lead_gone"
    TOO_LATE = "too_late"
    FINISH = "finish"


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
    route: str = ""
    leads: Tuple[int, ...] = ()
    # Whether a host who shares the saved announcement still leads the event. Not if
    # they all cancelled and someone else claimed it.
    is_current: bool = False

    @property
    def post_at(self) -> Optional[datetime]:
        return self.departure - POST_BEFORE if self.departure else None

    @property
    def text(self) -> str:
        return self.saved.data["text"] if self.saved and self.is_current else ""

    @property
    def written(self) -> str:
        """The text as the lead wrote it, so with @names instead of mentions."""
        if not self.text:
            return ""
        return self.saved.data.get("written", self.text)

    @property
    def chosen(self) -> Dict[str, str]:
        """The mentions for the names that a lead chose a person for."""
        return self.saved.data.get("chosen", {}) if self.text else {}

    @property
    def image(self) -> Optional[Dict[str, int]]:
        """The channel and message where the bot keeps the image, if there is one."""
        return self.saved.data.get("image") if self.saved and self.is_current else None

    @property
    def is_scheduled(self) -> bool:
        return self.is_current and self.saved.status == SCHEDULED

    @property
    def is_posted(self) -> bool:
        return self.saved is not None and self.saved.status in (
            POSTING,
            POSTED,
            FINISHED,
        )

    @property
    def discord_event_version(self) -> str:
        """Changes when something changes that the Discord event shows."""
        shown = json.dumps([self.name, str(self.departure), self.route, self.written])
        return hashlib.sha256(shown.encode("utf-8")).hexdigest()[:16]

    @property
    def version(self) -> Optional[str]:
        return self.saved.version if self.saved else None


class ScheduledAnnouncementService:
    def __init__(self, model: EventsModel):
        self.model = model
        self._gone_since: Dict[str, datetime] = {}

    async def events_led_by(self, member_id: int, now: datetime) -> List[LedEvent]:
        """Claimed events that haven't departed yet, without their announcements."""
        events = [
            _led_event([claim])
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
        if member_id not in {int(claim["claimed_by"]) for claim in claims}:
            return None
        saved = await self.model.get_saved_item(
            SCHEDULED_ANNOUNCEMENT, week_id, event_id
        )
        return _led_event(claims, saved)

    async def schedule(
        self,
        member_id: int,
        week_id: str,
        event_id: str,
        text: str,
        seen_version: Optional[str],
        now: datetime,
        *,
        written: Optional[str] = None,
        chosen: Optional[Dict[str, str]] = None,
        image: Optional[Dict[str, int]] = None,
    ) -> tuple[Result, Optional[LedEvent]]:
        """Save a new or edited announcement. Returns the event as it was before.

        `seen_version` is the version the member was looking at, so they can't
        overwrite a change they haven't seen. `written` is the text before its names
        became mentions, and `chosen` who the lead chose for them.
        """
        result, event = await self._event_to_change(
            member_id, week_id, event_id, seen_version, now
        )
        if result is not Result.DONE:
            return result, event
        if event.departure is None:
            return Result.NO_TIME, event
        data = {
            **_kept_discord_event(event.saved),
            "text": with_one_everyone(text),
            "written": text if written is None else written,
            "chosen": chosen or {},
            "image": image,
            "written_by": member_id,
            "hosts": list(event.leads),
            "event_name": event.name,
            # The departure the lead was told, to notice later changes.
            "departure": event.departure.isoformat(),
        }
        if event.saved is None:
            saved = await self.model.create_saved_item(
                SCHEDULED_ANNOUNCEMENT,
                week_id,
                week_start_of(week_id),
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
            event.saved, cancelled_status(event.saved), event.saved.data, now
        )
        return Result.DONE if saved else Result.CHANGED

    # ==================== POSTING ====================

    async def saved_events(
        self, now: datetime
    ) -> List[Tuple[SavedItem, Optional[LedEvent]]]:
        """Unfinished announcements, with their event if someone leads it."""
        items = await self.model.find_saved_items(
            SCHEDULED_ANNOUNCEMENT, (SCHEDULED, CANCELLING, POSTING, POSTED)
        )
        if not items:
            return []
        claims: Dict[Tuple[str, str], List[Dict]] = {}
        for claim in await self.model.upcoming_claims(now.date()):
            claims.setdefault((claim["week_id"], claim["event_id"]), []).append(claim)
        saved_events = []
        for item in items:
            event_claims = claims.get((item.week_id, item.event_id))
            saved_events.append(
                (item, _led_event(event_claims, item) if event_claims else None)
            )
        return saved_events

    def next_step(
        self, item: SavedItem, event: Optional[LedEvent], now: datetime
    ) -> Step:
        told_departure = datetime.fromisoformat(item.data["departure"])
        departure = event.departure if event else told_departure
        is_posted = item.status == POSTED
        if item.status == CANCELLING:
            return Step.CANCEL_DISCORD_EVENT
        if departure is not None and departure <= now:
            return Step.FINISH if is_posted else Step.TOO_LATE

        if event is not None and event.is_current:
            self._gone_since.pop(item.key, None)
        elif not item.data.get("lead_gone"):
            gone_since = self._gone_since.setdefault(item.key, now)
            return Step.LEAD_GONE if now - gone_since >= GONE_AFTER else Step.NOTHING

        if event is None or departure is None:
            return Step.NOTHING
        if item.status == POSTING:
            return Step.POST
        if departure != told_departure:
            return Step.MOVE_DISCORD_EVENT if is_posted else Step.TELL_NEW_TIME
        if not is_posted and event.post_at <= now:
            return Step.POST
        if (
            not is_posted
            and item.data.get("discord_event_version") != event.discord_event_version
        ):
            return Step.UPDATE_DISCORD_EVENT
        return Step.NOTHING

    async def with_current_hosts(
        self, item: SavedItem, event: Optional[LedEvent], now: datetime
    ) -> Optional[SavedItem]:
        """Keep the hosts who share the announcement up to date.

        So it stays as long as one of them leads the event, also if the person who
        wrote it cancels. Returns None if someone else changed the item first.
        """
        if (
            event is None
            or not event.is_current
            or set(event.leads) == set(item.data["hosts"])
        ):
            return item
        return await self.save(item, item.status, now, hosts=list(event.leads))

    async def save(
        self,
        item: SavedItem,
        status: str,
        now: datetime,
        *,
        lock_for: Optional[timedelta] = None,
        **changes,
    ) -> Optional[SavedItem]:
        """Save progress. Returns None if someone else changed the item first."""
        return await self.model.change_saved_item(
            item, status, {**item.data, **changes}, now, lock_for=lock_for
        )

    async def is_removed_from_sheet(self, item: SavedItem) -> bool:
        return all(
            event["event_id"] != item.event_id
            for event in await self.model.get_week_events(item.week_id)
        )

    # ==================== HELPERS ====================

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


def cancelled_status(item: SavedItem) -> str:
    return CANCELLING if item.data.get("discord_event_id") else CANCELLED


def _kept_discord_event(saved: Optional[SavedItem]) -> Dict:
    """What a new version of an announcement keeps, so its Discord event is reused."""
    if saved is None or saved.status == CANCELLED:
        return {}
    keys = ("discord_event_id", "discord_event_version", "guild_id")
    return {key: saved.data[key] for key in keys if key in saved.data}


def _led_event(
    claims: Sequence[Dict], saved: Optional[SavedItem] = None
) -> LedEvent:
    """Combine all active claims of one event."""
    claim = claims[0]
    leads = tuple(int(claim["claimed_by"]) for claim in claims)
    event_date = claim["event_date"]
    if isinstance(event_date, datetime):
        event_date = event_date.date()
    return LedEvent(
        week_id=claim["week_id"],
        event_id=claim["event_id"],
        name=claim["event_name"],
        event_date=event_date,
        departure=event_departure_datetime(event_date, claim["selected_time"] or ""),
        route=claim["route"] or "",
        leads=leads,
        saved=saved,
        is_current=saved is not None and not set(leads).isdisjoint(saved.data["hosts"]),
    )
