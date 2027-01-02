"""Database model for Events v2, which staff manage on the Oryxspace website.

The website writes one row in `events_v2_discord_outbox` for every Discord message. The
bot claims a row, sends the message and saves the result. The bot adds rows itself too,
for example to send the link of a Discord event once.

Two things have no column of their own. They are rows with the status `sent`, which the
bot reads but never posts: `event_leader_limit` and `event_card_details`.

The tables are created manually by the CEO; this module never runs DDL. All times in them
are naive UTC.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import aiomysql

from .manager import DatabaseManager

MAX_ATTEMPTS = 5
RETRY_DELAYS_SECONDS = (60, 120, 240, 480, 900)
# If the bot stops while it sends a message, the job is free again after this time.
LEASE = timedelta(minutes=2)
MAX_ERROR_LENGTH = 1000
DEFAULT_LEADERS = 1
WEEKLY_LIMIT = 2  # claim_slot 1-2. Events that the CMO approved get slot 3 or higher.
# Requests are always closed when the event departs, so older ones don't matter.
REQUEST_AGE = timedelta(days=60)


@dataclass(frozen=True)
class OutboxJob:
    id: int
    kind: str
    payload: Dict[str, Any]
    # Counts this attempt too. It also proves that the job is still ours.
    attempts: int


@dataclass(frozen=True)
class EventLeader:
    name: str
    callsign: str
    discord_id: Optional[int]
    gate: Optional[str] = None
    pilot_id: Optional[int] = None
    claim_id: Optional[int] = None
    spot: Optional[int] = None


@dataclass(frozen=True)
class CardDetails:
    """What a leader filled in on the website for the Discord event."""

    aircraft: str = ""
    server: str = ""
    notes: str = ""


@dataclass(frozen=True)
class Event:
    id: int
    week_id: str
    event_date: date
    title: str
    dep_icao: str
    arr_icao: str
    status: str
    start: Optional[datetime]
    end: Optional[datetime]
    discord_event_id: Optional[int]
    aircraft: Tuple[str, ...]
    leaders: Tuple[EventLeader, ...]
    max_leaders: int = DEFAULT_LEADERS
    card_details: CardDetails = CardDetails()

    @property
    def is_published(self) -> bool:
        return self.status == "published"

    @property
    def open_spots(self) -> int:
        return max(0, self.max_leaders - len(self.leaders))

    @property
    def closes_at(self) -> datetime:
        """Departure time. Without one, the event stays open until its day is over."""
        return self.start or datetime.combine(
            self.event_date, time.min, tzinfo=timezone.utc
        ) + timedelta(days=1)


@dataclass(frozen=True)
class EventWeek:
    is_published: bool
    message_id: Optional[int]
    thread_id: Optional[int]


@dataclass(frozen=True)
class ExtraRequest:
    """A pilot who asks the CMO to lead more events than the weekly limit."""

    id: int
    payload: Dict[str, Any] = field(repr=False)

    @property
    def event_id(self) -> int:
        return self.payload["event"]["event_id"]

    @property
    def pilot_id(self) -> int:
        return self.payload["leader"]["pilot_id"]

    @property
    def messages(self) -> List[Dict[str, int]]:
        """The messages with the buttons, as `channel_id` and `message_id`."""
        return self.payload.get("messages", [])


class EventsV2Model:
    """Claims Discord jobs, reads events and saves the Discord IDs of what was posted."""

    def __init__(self, db_manager: DatabaseManager):
        self.db = db_manager

    # ==================== JOBS ====================

    async def claim_next_job(self) -> Optional[OutboxJob]:
        """Take the oldest job that is due, so no other bot process can take it too."""
        while True:
            now = _now()
            row = await self.db.fetch_one_or_raise(
                """
                SELECT id, kind, payload, status, attempts
                FROM events_v2_discord_outbox
                WHERE (status = 'pending' AND run_after_utc <= %s)
                   OR (status = 'processing' AND locked_until <= %s)
                ORDER BY id
                LIMIT 1
                """,
                (now, now),
            )
            if row is None:
                return None
            if row["attempts"] >= MAX_ATTEMPTS:
                # Every attempt ended with the bot stopping, so no error was saved.
                await self._close_job(
                    row["id"],
                    row["status"],
                    row["attempts"],
                    "failed",
                    "The bot stopped during every attempt.",
                )
                continue
            claimed = await self.db.execute_or_raise(
                """
                UPDATE events_v2_discord_outbox
                SET status = 'processing', attempts = attempts + 1, locked_until = %s
                WHERE id = %s AND status = %s AND attempts = %s
                """,
                (now + LEASE, row["id"], row["status"], row["attempts"]),
            )
            if claimed:
                return OutboxJob(
                    row["id"],
                    row["kind"],
                    _from_json(row["payload"]) or {},
                    row["attempts"] + 1,
                )

    async def add_job(self, kind: str, key: str, payload: Dict[str, Any]) -> bool:
        """Add a job for the bot itself. Returns False if it was added before."""
        return bool(
            await self.db.execute_or_raise(
                f"INSERT IGNORE {_NEW_JOB}", _new_job(kind, key, payload)
            )
        )

    async def finish_job(self, job: OutboxJob, skipped: Optional[str] = None) -> None:
        """Mark a job as sent, or as cancelled with the reason why it was skipped."""
        await self._close_job(
            job.id,
            "processing",
            job.attempts,
            "cancelled" if skipped else "sent",
            skipped,
        )

    async def retry_job(self, job: OutboxJob, error: str) -> None:
        """Try a job again later, or give up after the last attempt."""
        if job.attempts >= MAX_ATTEMPTS:
            await self._close_job(
                job.id, "processing", job.attempts, "failed", error
            )
            return
        delay = timedelta(seconds=RETRY_DELAYS_SECONDS[job.attempts - 1])
        await self.db.execute_or_raise(
            """
            UPDATE events_v2_discord_outbox
            SET status = 'pending', run_after_utc = %s, locked_until = NULL,
                last_error = %s
            WHERE id = %s AND status = 'processing' AND attempts = %s
            """,
            (_now() + delay, error[:MAX_ERROR_LENGTH], job.id, job.attempts),
        )

    async def _close_job(
        self,
        job_id: int,
        old_status: str,
        attempts: int,
        status: str,
        error: Optional[str],
    ) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_v2_discord_outbox
            SET status = %s, sent_at = %s, last_error = %s, locked_until = NULL
            WHERE id = %s AND status = %s AND attempts = %s
            """,
            (
                status,
                _now() if status == "sent" else None,
                error[:MAX_ERROR_LENGTH] if error else None,
                job_id,
                old_status,
                attempts,
            ),
        )

    # ==================== SETTINGS ====================

    async def get_discord_settings(self) -> Dict[str, int]:
        """The Discord IDs from the settings page. IDs that aren't filled in are left out."""
        rows = await self.db.fetch_all_or_raise(
            "SELECT setting_key, setting_value FROM discord_settings"
        )
        return {
            row["setting_key"]: int(row["setting_value"])
            for row in rows
            if str(row["setting_value"] or "").isdecimal()
        }

    # ==================== EVENTS ====================

    async def get_event(self, event_id: int) -> Optional[Event]:
        events = await self._load_events("id = %s", event_id)
        return events[0] if events else None

    async def get_week_events(self, week_id: str) -> List[Event]:
        """The published events of a week, in the order they depart."""
        return await self._load_events("status = 'published' AND week_id = %s", week_id)

    async def get_discord_events(self, now: datetime, ahead: timedelta) -> List[Event]:
        """Events that have a Discord event, or depart soon enough to get one."""
        return await self._load_events(
            """
            event_date >= %s AND (
                discord_event_id IS NOT NULL
                OR (status = 'published' AND start_time_utc IS NOT NULL
                    AND event_date <= %s)
            )
            """,
            now.date(),
            (now + ahead).date(),
        )

    async def _load_events(self, condition: str, *values: Any) -> List[Event]:
        # `condition` is always one of the fixed texts above, never input.
        rows = await self.db.fetch_all_or_raise(
            f"""
            SELECT id, week_id, event_date, title, dep_icao, arr_icao, status,
                   start_time_utc, end_datetime_utc, discord_event_id
            FROM events_v2_events
            WHERE {condition}
            ORDER BY event_date, start_time_utc IS NULL, start_time_utc, id
            """,
            values,
        )
        if not rows:
            return []
        event_ids = tuple(row["id"] for row in rows)
        placeholders = ", ".join(["%s"] * len(event_ids))
        aircraft = _by_event(
            await self.db.fetch_all_or_raise(
                f"""
                SELECT event_id, aircraft_name, livery_name
                FROM events_v2_event_aircraft
                WHERE event_id IN ({placeholders})
                ORDER BY id
                """,
                event_ids,
            )
        )
        leaders = _by_event(
            await self.db.fetch_all_or_raise(
                f"""
                SELECT l.id, l.event_id, l.pilot_id, l.spot_number, l.gate,
                       p.name, p.callsign, p.discordid
                FROM events_v2_event_leaders AS l
                JOIN pilots AS p ON p.id = l.pilot_id
                WHERE l.event_id IN ({placeholders}) AND l.status = 'active'
                ORDER BY l.spot_number
                """,
                event_ids,
            )
        )
        limits = await self._saved_items("event_leader_limit", event_ids)
        details = await self._saved_items("event_card_details", event_ids)
        return [
            Event(
                id=row["id"],
                week_id=row["week_id"],
                event_date=row["event_date"],
                title=row["title"],
                dep_icao=row["dep_icao"],
                arr_icao=row["arr_icao"],
                status=row["status"],
                start=_departure(row["event_date"], row["start_time_utc"]),
                end=_as_utc(row["end_datetime_utc"]),
                discord_event_id=_discord_id(row["discord_event_id"]),
                aircraft=tuple(
                    " ".join(filter(None, (item["aircraft_name"], item["livery_name"])))
                    for item in aircraft.get(row["id"], ())
                ),
                leaders=tuple(
                    EventLeader(
                        name=leader["name"],
                        callsign=leader["callsign"],
                        discord_id=_discord_id(leader["discordid"]),
                        gate=leader["gate"] or None,
                        pilot_id=leader["pilot_id"],
                        claim_id=leader["id"],
                        spot=leader["spot_number"],
                    )
                    for leader in leaders.get(row["id"], ())
                ),
                max_leaders=limits.get(row["id"], {}).get(
                    "max_leaders", DEFAULT_LEADERS
                ),
                card_details=CardDetails(**details.get(row["id"], {})),
            )
            for row in rows
        ]

    async def _saved_items(
        self, kind: str, event_ids: Iterable[int]
    ) -> Dict[int, Dict[str, Any]]:
        keys = {f"{kind}:{event_id}": event_id for event_id in event_ids}
        rows = await self._find_jobs(keys)
        return {keys[row["event_key"]]: _from_json(row["payload"]) for row in rows}

    async def _find_jobs(self, keys: Iterable[str]) -> List[Dict[str, Any]]:
        keys = tuple(keys)
        if not keys:
            return []
        placeholders = ", ".join(["%s"] * len(keys))
        return await self.db.fetch_all_or_raise(
            f"""
            SELECT event_key, payload
            FROM events_v2_discord_outbox
            WHERE event_key IN ({placeholders})
            """,
            keys,
        )

    async def save_discord_event(
        self, event_id: int, discord_event_id: Optional[int]
    ) -> None:
        # Without `updated_at`, MySQL would show this as an edit by staff.
        await self.db.execute_or_raise(
            """
            UPDATE events_v2_events
            SET discord_event_id = %s, updated_at = updated_at
            WHERE id = %s
            """,
            (_as_text(discord_event_id), event_id),
        )

    # ==================== WEEKS ====================

    async def get_week(self, week_id: str) -> Optional[EventWeek]:
        row = await self.db.fetch_one_or_raise(
            """
            SELECT published_at, discord_message_id, discord_thread_id
            FROM events_v2_weeks
            WHERE week_id = %s
            """,
            (week_id,),
        )
        if row is None:
            return None
        return EventWeek(
            is_published=row["published_at"] is not None,
            message_id=_discord_id(row["discord_message_id"]),
            thread_id=_discord_id(row["discord_thread_id"]),
        )

    async def save_week_post(
        self, week_id: str, message_id: int, thread_id: Optional[int]
    ) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_v2_weeks
            SET discord_message_id = %s, discord_thread_id = %s
            WHERE week_id = %s
            """,
            (_as_text(message_id), _as_text(thread_id), week_id),
        )

    # ==================== EXTRA EVENTS ====================

    async def get_request(self, request_id: int) -> Optional[ExtraRequest]:
        row = await self.db.fetch_one_or_raise(
            """
            SELECT id, payload FROM events_v2_discord_outbox
            WHERE id = %s AND kind = 'extra_event_request'
            """,
            (request_id,),
        )
        return ExtraRequest(row["id"], _from_json(row["payload"])) if row else None

    async def open_requests(self) -> List[ExtraRequest]:
        rows = await self.db.fetch_all_or_raise(
            """
            SELECT id, payload FROM events_v2_discord_outbox
            WHERE kind = 'extra_event_request' AND run_after_utc >= %s
            ORDER BY id
            """,
            (_now() - REQUEST_AGE,),
        )
        answers = {
            row["event_key"]
            for row in await self._find_jobs(_answer_key(row["id"]) for row in rows)
        }
        return [
            ExtraRequest(row["id"], _from_json(row["payload"]))
            for row in rows
            if _answer_key(row["id"]) not in answers
        ]

    async def get_answer(self, request: ExtraRequest) -> Optional[Dict[str, Any]]:
        """How the request ended, or None while it is open."""
        rows = await self._find_jobs([_answer_key(request.id)])
        return _from_json(rows[0]["payload"]) if rows else None

    async def save_request_messages(
        self, request: ExtraRequest, messages: List[Dict[str, int]]
    ) -> None:
        # Only the bot changes a request, so nothing else can be overwritten.
        await self.db.execute_or_raise(
            "UPDATE events_v2_discord_outbox SET payload = %s WHERE id = %s",
            (json.dumps({**request.payload, "messages": messages}), request.id),
        )

    async def answer_request(
        self, request: ExtraRequest, answer: str, answered_by: Optional[int] = None
    ) -> bool:
        """Close a request without a claim. Returns False if it was answered before."""
        return await self.add_job(
            "extra_event_answer",
            _answer_key(request.id),
            _answer_payload(request, answer, answered_by),
        )

    async def approve_request(
        self, request: ExtraRequest, event: Event, approved_by: int
    ) -> bool:
        """Save the answer, the claim and its message together, or nothing at all.

        Returns False if someone answered the request or took the spot at the same moment.
        """
        taken_spots = {leader.spot for leader in event.leaders}
        spot = next(
            number
            for number in range(1, event.max_leaders + 1)
            if number not in taken_spots
        )
        slots = await self.db.fetch_all_or_raise(
            """
            SELECT claim_slot FROM events_v2_event_leaders
            WHERE week_id = %s AND pilot_id = %s AND claim_slot IS NOT NULL
            """,
            (event.week_id, request.pilot_id),
        )
        slot = max([WEEKLY_LIMIT, *(row["claim_slot"] for row in slots)]) + 1
        approver = await self.db.fetch_one_or_raise(
            "SELECT id FROM pilots WHERE discordid = %s ORDER BY id LIMIT 1",
            (str(approved_by),),
        )
        leader = request.payload["leader"]
        try:
            await self.db.execute_transaction_or_raise(
                [
                    (
                        f"INSERT {_NEW_JOB}",
                        _new_job(
                            "extra_event_answer",
                            _answer_key(request.id),
                            _answer_payload(request, "approved", approved_by),
                        ),
                    ),
                    (
                        """
                        INSERT INTO events_v2_event_leaders (
                            event_id, week_id, pilot_id, spot_number, claim_slot,
                            original_spot_number, original_claim_slot, gate, status,
                            claimed_at, claimed_by_pilot_id, claim_reason
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'active', %s, %s, %s)
                        """,
                        (
                            event.id,
                            event.week_id,
                            request.pilot_id,
                            spot,
                            slot,
                            spot,
                            slot,
                            leader["gate"],
                            _now(),
                            approver["id"] if approver else request.pilot_id,
                            request.payload["reason"],
                        ),
                    ),
                    (
                        f"INSERT {_NEW_JOB}",
                        _new_job(
                            "claim_posted",
                            f"claim_posted:request:{request.id}",
                            {"event": {"event_id": event.id}, "leader": leader},
                        ),
                    ),
                ]
            )
        except aiomysql.IntegrityError:
            return False
        return True


_NEW_JOB = """
    INTO events_v2_discord_outbox
        (event_key, kind, payload, status, attempts, run_after_utc)
    VALUES (%s, %s, %s, 'pending', 0, %s)
"""


def _new_job(kind: str, key: str, payload: Dict[str, Any]) -> Tuple[Any, ...]:
    return key, kind, json.dumps(payload), _now()


def _answer_key(request_id: int) -> str:
    return f"extra_event_answer:{request_id}"


def _answer_payload(
    request: ExtraRequest, answer: str, answered_by: Optional[int]
) -> Dict[str, Any]:
    return {
        "request_id": request.id,
        "answer": answer,
        "answered_by": _as_text(answered_by),
        "answered_at": datetime.now(timezone.utc).isoformat(),
    }


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    return value.replace(tzinfo=timezone.utc) if value else None


def _departure(
    event_date: date, start_time: Optional[timedelta]
) -> Optional[datetime]:
    # aiomysql returns a TIME column as a timedelta.
    if start_time is None:
        return None
    return datetime.combine(event_date, time.min, tzinfo=timezone.utc) + start_time


def _discord_id(value: Any) -> Optional[int]:
    return int(value) if str(value or "").isdecimal() else None


def _as_text(discord_id: Optional[int]) -> Optional[str]:
    return str(discord_id) if discord_id is not None else None


def _from_json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def _by_event(rows: Sequence[Dict[str, Any]]) -> Dict[int, List[Dict[str, Any]]]:
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["event_id"], []).append(row)
    return grouped
