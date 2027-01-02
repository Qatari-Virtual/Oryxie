"""Database model for Events v2, which staff manage on the Oryxspace website.

The website writes one row in `events_v2_discord_outbox` for every Discord message. The
bot claims a row, sends the message and saves the result. The tables are created
manually by the CEO; this module never runs DDL. All times in them are naive UTC.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .manager import DatabaseManager

MAX_ATTEMPTS = 5
RETRY_DELAYS_SECONDS = (60, 120, 240, 480, 900)
# If the bot stops while it sends a message, the job is free again after this time.
LEASE = timedelta(minutes=2)
MAX_ERROR_LENGTH = 1000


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
    ifc_link: Optional[str]
    discord_event_id: Optional[int]
    image_id: Optional[int]
    aircraft: Tuple[str, ...]
    leaders: Tuple[EventLeader, ...]

    @property
    def is_published(self) -> bool:
        return self.status == "published"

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
class Announcement:
    text: str
    mention_ids: Tuple[int, ...]
    is_scheduled: bool
    is_posted: bool
    image_name: Optional[str]
    image: Optional[bytes]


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

    async def _load_events(self, condition: str, value: Any) -> List[Event]:
        # `condition` is always one of the fixed texts above, never input.
        rows = await self.db.fetch_all_or_raise(
            f"""
            SELECT id, week_id, event_date, title, dep_icao, arr_icao, status,
                   start_time_utc, end_datetime_utc, ifc_link, discord_event_id,
                   image_id
            FROM events_v2_events
            WHERE {condition}
            ORDER BY event_date, start_time_utc IS NULL, start_time_utc, id
            """,
            (value,),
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
                SELECT l.event_id, l.gate, p.name, p.callsign, p.discordid
                FROM events_v2_event_leaders AS l
                JOIN pilots AS p ON p.id = l.pilot_id
                WHERE l.event_id IN ({placeholders}) AND l.status = 'active'
                ORDER BY l.spot_number
                """,
                event_ids,
            )
        )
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
                ifc_link=row["ifc_link"] or None,
                discord_event_id=_discord_id(row["discord_event_id"]),
                image_id=row["image_id"],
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
                    )
                    for leader in leaders.get(row["id"], ())
                ),
            )
            for row in rows
        ]

    async def save_discord_event(
        self, event_id: int, discord_event_id: Optional[int]
    ) -> None:
        await self.db.execute_or_raise(
            "UPDATE events_v2_events SET discord_event_id = %s WHERE id = %s",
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

    # ==================== ANNOUNCEMENTS ====================

    async def get_announcement(self, event_id: int) -> Optional[Announcement]:
        """The announcement of an event, with its image."""
        row = await self.db.fetch_one_or_raise(
            """
            SELECT a.body_markdown, a.mention_discord_ids, a.post_at_utc, a.posted_at,
                   i.filename, i.data
            FROM events_v2_announcements AS a
            JOIN events_v2_events AS e ON e.id = a.event_id
            LEFT JOIN events_v2_announcement_images AS i ON i.id = e.image_id
            WHERE a.event_id = %s
            """,
            (event_id,),
        )
        if row is None:
            return None
        return Announcement(
            text=row["body_markdown"],
            mention_ids=tuple(
                int(value) for value in _from_json(row["mention_discord_ids"]) or ()
            ),
            is_scheduled=row["post_at_utc"] is not None,
            is_posted=row["posted_at"] is not None,
            image_name=row["filename"],
            image=row["data"],
        )

    async def finish_announcement(self, event: Event, message_id: int) -> None:
        """Save what was posted, and delete the image because Discord has it now."""
        await self.db.execute_transaction_or_raise(
            [
                (
                    """
                    UPDATE events_v2_announcements
                    SET discord_message_id = %s, posted_at = %s
                    WHERE event_id = %s
                    """,
                    (_as_text(message_id), _now(), event.id),
                ),
                *_delete_image_statements(event),
            ]
        )

    async def delete_announcement_image(self, event: Event) -> None:
        """Delete the image of an event that was cancelled."""
        if event.image_id is not None:
            await self.db.execute_transaction_or_raise(_delete_image_statements(event))


def _delete_image_statements(event: Event) -> List[Tuple[str, Tuple[int, ...]]]:
    if event.image_id is None:
        return []
    return [
        (
            "UPDATE events_v2_events SET image_id = NULL WHERE id = %s AND image_id = %s",
            (event.id, event.image_id),
        ),
        (
            "DELETE FROM events_v2_announcement_images WHERE id = %s",
            (event.image_id,),
        ),
    ]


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
