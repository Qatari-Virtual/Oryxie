import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

import aiomysql

from .manager import DatabaseManager


class EventsSchemaValidationError(RuntimeError):
    """Raised when the Events subsystem's manually managed schema is incomplete."""


# The kinds of saved items. Each is the first letter of its key in week_id, while the
# keys of the empty-sheet reminders start with a year.
SCHEDULED_ANNOUNCEMENT = "A"
HOST_LIMIT = "H"
EXTRA_EVENT_REQUEST = "L"
COORDINATOR_REMINDER = "R"
_HOST_LIMIT_SET = "set"
# The most people who can host one event. active_claim is the host's spot, 1 to 5.
MAX_HOSTS = 5
# The most events someone can claim in a week by themself. Those use claim slot 1 or 2,
# and events that the CMO approved use the slots after them. The column is called
# coordinator_claim_slot because only Coordinators had a limit before.
MAX_OWN_EVENTS = 2
# MySQL error codes
_DUPLICATE_ENTRY = 1062
_DEADLOCK = 1213
_SAVED_ITEM_KINDS = (
    SCHEDULED_ANNOUNCEMENT,
    HOST_LIMIT,
    EXTRA_EVENT_REQUEST,
    COORDINATOR_REMINDER,
)


@dataclass(frozen=True)
class SavedItem:
    """Data of one event, or of one member and event, as it was last read."""

    key: str
    kind: str
    week_id: str
    event_id: str
    member_id: Optional[int]
    status: str
    data: Dict
    version: str
    has_lock: bool = False


class EventsModel:
    """Persistent weekly schedules, announcement records, claims, and reminders."""

    _REQUIRED_TABLES = (
        "events_weekly_publications",
        "events_weekly_events",
        "events_weekly_claims",
        "events_weekly_claim_sync",
        "events_force_send_audit",
        "events_coordinator_activity_checks",
        "events_blank_schedule_reminders",
    )
    _REQUIRED_CLAIM_COLUMNS = (
        "notification_mention_message_id",
        "notification_time_request_message_id",
        "cancellation_status",
        "cancellation_message_id",
        "cancellation_attempts",
        "cancellation_error",
        "cancelled_by",
        "cancelled_at",
        "coordinator_claim_slot",
    )
    _REQUIRED_BLANK_REMINDER_COLUMNS = (
        "week_id",
        "week_start",
        "status",
        "lease_token",
        "lease_until",
        "message_id",
        "last_error",
    )
    _REQUIRED_CLAIM_SYNC_COLUMNS = (
        "week_id",
        "event_id",
        "status",
        "last_error",
    )

    def __init__(self, db_manager: DatabaseManager):
        self.db = db_manager

    async def ensure_tables(self) -> None:
        missing_tables = []
        for table_name in self._REQUIRED_TABLES:
            row = await self.db.fetch_one_or_raise(
                """
                SELECT TABLE_NAME
                FROM INFORMATION_SCHEMA.TABLES
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
                """,
                (table_name,),
            )
            if not row:
                missing_tables.append(table_name)

        if missing_tables:
            raise EventsSchemaValidationError(
                "Required Events schema is missing table(s): "
                + ", ".join(missing_tables)
            )

        missing_columns = []
        for column_name in self._REQUIRED_CLAIM_COLUMNS:
            row = await self.db.fetch_one_or_raise(
                """
                SELECT COLUMN_NAME
                FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = %s
                  AND COLUMN_NAME = %s
                """,
                ("events_weekly_claims", column_name),
            )
            if not row:
                missing_columns.append(column_name)

        if missing_columns:
            raise EventsSchemaValidationError(
                "Required Events schema is missing column(s) in "
                "events_weekly_claims: "
                + ", ".join(missing_columns)
            )

        missing_reminder_columns = []
        for column_name in self._REQUIRED_BLANK_REMINDER_COLUMNS:
            row = await self.db.fetch_one_or_raise(
                """
                SELECT COLUMN_NAME
                FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = %s
                  AND COLUMN_NAME = %s
                """,
                ("events_blank_schedule_reminders", column_name),
            )
            if not row:
                missing_reminder_columns.append(column_name)

        if missing_reminder_columns:
            raise EventsSchemaValidationError(
                "Required Events schema is missing column(s) in "
                "events_blank_schedule_reminders: "
                + ", ".join(missing_reminder_columns)
            )

        missing_sync_columns = []
        for column_name in self._REQUIRED_CLAIM_SYNC_COLUMNS:
            row = await self.db.fetch_one_or_raise(
                """
                SELECT COLUMN_NAME
                FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = %s
                  AND COLUMN_NAME = %s
                """,
                ("events_weekly_claim_sync", column_name),
            )
            if not row:
                missing_sync_columns.append(column_name)

        if missing_sync_columns:
            raise EventsSchemaValidationError(
                "Required Events schema is missing column(s) in "
                "events_weekly_claim_sync: "
                + ", ".join(missing_sync_columns)
            )

    async def try_begin_blank_schedule_reminder(
        self, week_id: str, week_start: date, now: datetime
    ) -> Optional[str]:
        token = uuid.uuid4().hex
        lease_until = _db_datetime(now + timedelta(minutes=5))
        await self.db.execute_or_raise(
            """
            INSERT IGNORE INTO events_blank_schedule_reminders (
                week_id, week_start, status
            ) VALUES (%s, %s, 'pending')
            """,
            (week_id, week_start),
        )
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_blank_schedule_reminders
            SET status = 'checking', lease_token = %s, lease_until = %s,
                last_error = NULL
            WHERE week_id = %s
              AND (status = 'pending'
                   OR (status = 'checking' AND lease_until <= %s))
            """,
            (token, lease_until, week_id, _db_datetime(now)),
        )
        return token if changed == 1 else None

    async def mark_blank_schedule_reminder_pending(
        self, week_id: str, lease_token: str, error: str
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_blank_schedule_reminders
            SET status = 'pending', lease_token = NULL, lease_until = NULL,
                last_error = %s
            WHERE week_id = %s AND status = 'checking' AND lease_token = %s
            """,
            (error[:4000], week_id, lease_token),
        )
        return changed == 1

    async def mark_blank_schedule_reminder_not_needed(
        self, week_id: str, lease_token: str
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_blank_schedule_reminders
            SET status = 'not_needed', lease_token = NULL, lease_until = NULL,
                last_error = NULL
            WHERE week_id = %s AND status = 'checking' AND lease_token = %s
            """,
            (week_id, lease_token),
        )
        return changed == 1

    async def try_start_blank_schedule_reminder_delivery(
        self, week_id: str, lease_token: str
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_blank_schedule_reminders
            SET status = 'sending', lease_until = NULL
            WHERE week_id = %s AND status = 'checking' AND lease_token = %s
            """,
            (week_id, lease_token),
        )
        return changed == 1

    async def mark_blank_schedule_reminder_sent(
        self, week_id: str, lease_token: str, message_id: int
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_blank_schedule_reminders
            SET status = 'sent', message_id = %s, lease_token = NULL,
                last_error = NULL
            WHERE week_id = %s AND status = 'sending' AND lease_token = %s
            """,
            (str(message_id), week_id, lease_token),
        )
        return changed == 1

    async def mark_blank_schedule_reminder_unknown(
        self, week_id: str, lease_token: str, error: str
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_blank_schedule_reminders
            SET status = 'unknown', lease_token = NULL, lease_until = NULL,
                last_error = %s
            WHERE week_id = %s AND status = 'sending' AND lease_token = %s
            """,
            (error[:4000], week_id, lease_token),
        )
        return changed == 1

    async def recover_interrupted_blank_schedule_reminders(self) -> int:
        return await self.db.execute_or_raise(
            """
            UPDATE events_blank_schedule_reminders
            SET status = 'unknown', lease_token = NULL, lease_until = NULL,
                last_error = 'Interrupted during Discord delivery; acceptance '
                             'could not be verified. No automatic retry was made.'
            WHERE status = 'sending'
            """
        )

    # Saved items: scheduled announcements, host limits and extra-event requests.
    # They share the table of the empty-sheet reminders, so no new table is needed:
    #   week_id      the key: the kind and 9 characters of a hash
    #   last_error   the data as JSON, although the name of the column doesn't fit
    #   lease_token  the version, which is new after every change
    #   lease_until  until when the item is locked

    async def get_saved_item(
        self,
        kind: str,
        week_id: str,
        event_id: str,
        member_id: Optional[int] = None,
    ) -> Optional[SavedItem]:
        key = _saved_item_key(kind, week_id, event_id, member_id)
        item = await self._read_saved_item(key)
        if item and (item.week_id, item.event_id, item.member_id) != (
            week_id,
            event_id,
            member_id,
        ):
            raise RuntimeError(
                f"Saved item {key} belongs to another event or member."
            )
        return item

    async def get_saved_item_by_key(self, key: str) -> Optional[SavedItem]:
        """The item a button belongs to. Buttons only have room for the key."""
        return await self._read_saved_item(key)

    async def find_saved_items(
        self, kind: str, statuses: Iterable[str]
    ) -> List[SavedItem]:
        """All items of a kind with one of these statuses, the oldest first."""
        _check_saved_item_kind(kind)
        statuses = tuple(statuses)
        if not statuses:
            return []
        placeholders = ", ".join(["%s"] * len(statuses))
        rows = await self.db.fetch_all_or_raise(
            f"""
            SELECT week_id, status, lease_token, last_error
            FROM events_blank_schedule_reminders
            WHERE week_id LIKE %s AND status IN ({placeholders})
            ORDER BY created_at, week_id
            """,
            (f"{kind}%", *statuses),
        )
        return [_saved_item(row) for row in rows]

    async def create_saved_item(
        self,
        kind: str,
        week_id: str,
        week_start: date,
        event_id: str,
        status: str,
        data: Dict,
        member_id: Optional[int] = None,
    ) -> Optional[SavedItem]:
        """Save a new item. Returns None if there already is one."""
        key = _saved_item_key(kind, week_id, event_id, member_id)
        _check_saved_item_status(status)
        item = SavedItem(
            key, kind, week_id, event_id, member_id, status, data, uuid.uuid4().hex
        )
        # Not INSERT IGNORE, because that also hides values that don't fit.
        created = await self.db.execute_or_raise(
            """
            INSERT INTO events_blank_schedule_reminders (
                week_id, week_start, status, lease_token, last_error
            ) VALUES (%s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE week_id = VALUES(week_id)
            """,
            (key, week_start, status, item.version, _saved_item_json(item)),
        )
        if created == 1 or await self._saved_item_has_version(item):
            return item
        return None

    async def change_saved_item(
        self,
        item: SavedItem,
        status: str,
        data: Dict,
        now: datetime,
        *,
        lock_for: Optional[timedelta] = None,
    ) -> Optional[SavedItem]:
        """Change an item only if nobody else changed or locked it since it was read.

        Returns the new item, or None if someone else was first. With ``lock_for``,
        only the returned item can make changes until that time has passed. The next
        change without it also removes the lock.
        """
        _check_saved_item_status(status)
        changed_item = replace(
            item,
            status=status,
            data=data,
            version=uuid.uuid4().hex,
            has_lock=lock_for is not None,
        )
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_blank_schedule_reminders
            SET status = %s, last_error = %s, lease_token = %s, lease_until = %s
            WHERE week_id = %s AND status = %s AND lease_token = %s
              AND (%s = 1 OR lease_until IS NULL OR lease_until <= %s)
            """,
            (
                status,
                _saved_item_json(changed_item),
                changed_item.version,
                _db_datetime(now + lock_for) if lock_for is not None else None,
                item.key,
                item.status,
                item.version,
                int(item.has_lock),
                _db_datetime(now),
            ),
        )
        if changed == 1 or await self._saved_item_has_version(changed_item):
            return changed_item
        return None

    async def _read_saved_item(self, key: str) -> Optional[SavedItem]:
        row = await self.db.fetch_one_or_raise(
            """
            SELECT week_id, status, lease_token, last_error
            FROM events_blank_schedule_reminders
            WHERE week_id = %s
            """,
            (key,),
        )
        return _saved_item(row) if row else None

    async def _saved_item_has_version(self, item: SavedItem) -> bool:
        """Whether a write worked after all.

        After a lost connection the query runs twice, and the second run finds
        nothing left to change.
        """
        saved = await self._read_saved_item(item.key)
        return saved is not None and saved.version == item.version

    async def recover_interrupted_activity_notifications(self) -> int:
        unknown_dm_count = await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET dm_delivery_status = 'unknown',
                last_error = 'Interrupted during DM delivery; Discord acceptance '
                             'could not be verified. No automatic retry was made.'
            WHERE dm_delivery_status = 'sending'
              AND is_test = 0
            """
        )
        await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET staff_message_status = 'pending'
            WHERE dm_delivery_status = 'sent'
              AND staff_message_id IS NULL
              AND staff_message_status IN ('sending', 'failed')
              AND is_test = 0
            """
        )
        await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET response_notification_status = 'pending'
            WHERE dm_delivery_status = 'sent'
              AND response_text IS NOT NULL
              AND response_notification_status IN ('sending', 'failed')
              AND is_test = 0
            """
        )
        await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET timeout_notification_status = 'unknown'
            WHERE dm_delivery_status = 'sent'
              AND dm_sent_at IS NOT NULL
              AND timeout_notification_status IN ('sending', 'failed')
              AND is_test = 0
            """
        )
        await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET timeout_notification_status = 'pending'
            WHERE dm_delivery_status = 'sent'
              AND dm_sent_at IS NOT NULL
              AND timeout_notification_status = 'preparing'
              AND is_test = 0
            """
        )
        return unknown_dm_count

    async def unknown_activity_timeouts(self) -> List[Dict]:
        return await self.db.fetch_all_or_raise(
            """
            SELECT *
            FROM events_coordinator_activity_checks
            WHERE dm_delivery_status = 'sent' AND is_test = 0
              AND timeout_notification_status = 'unknown'
            ORDER BY dm_sent_at
            """
        )

    async def mark_activity_timeout_recovered(
        self, check_id: int, message_id: int
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET timeout_notification_status = 'sent',
                timeout_notification_message_id = %s,
                timeout_notification_sent_at = UTC_TIMESTAMP()
            WHERE id = %s AND timeout_notification_status = 'unknown'
            """,
            (str(message_id), check_id),
        )
        return changed == 1

    async def recover_stale_publications(self) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET status = 'failed',
                last_error = 'Recovered an interrupted publication attempt.'
            WHERE status = 'publishing'
              AND message_id IS NULL
              AND updated_at < UTC_TIMESTAMP() - INTERVAL 3 MINUTE
            """
        )

    async def weeks_missing_threads(self) -> List[Dict]:
        return await self.db.fetch_all(
            """
            SELECT * FROM events_weekly_publications
            WHERE status = 'published'
              AND thread_id IS NULL
              AND thread_status IN ('pending', 'failed')
            ORDER BY week_start DESC
            """
        )

    async def recover_stale_threads(self) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET thread_status = 'failed'
            WHERE status = 'published'
              AND thread_id IS NULL
              AND thread_status = 'creating'
              AND updated_at < UTC_TIMESTAMP() - INTERVAL 3 MINUTE
            """
        )

    async def try_begin_thread(self, week_id: str) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET thread_status = 'creating'
            WHERE week_id = %s
              AND status = 'published'
              AND thread_id IS NULL
              AND thread_status IN ('pending', 'failed')
            """,
            (week_id,),
        )
        return changed == 1

    async def clear_missing_thread(
        self, week_id: str, stale_thread_id: int
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET thread_id = NULL, thread_status = 'failed'
            WHERE week_id = %s
              AND status = 'published'
              AND thread_id = %s
            """,
            (week_id, str(stale_thread_id)),
        )
        return changed == 1

    async def ensure_week(
        self, week_id: str, week_start: date, channel_id: int
    ) -> None:
        week_end = date.fromordinal(week_start.toordinal() + 6)
        await self.db.execute_or_raise(
            """
            INSERT IGNORE INTO events_weekly_publications
                (week_id, week_start, week_end, channel_id, status)
            VALUES (%s, %s, %s, %s, 'pending')
            """,
            (week_id, week_start, week_end, str(channel_id)),
        )

    async def try_begin_publication(
        self, week_id: str, week_start: date, channel_id: int
    ) -> bool:
        await self.ensure_week(week_id, week_start, channel_id)
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET status = 'publishing', last_error = NULL
            WHERE week_id = %s
              AND status IN ('pending', 'failed')
              AND message_id IS NULL
            """,
            (week_id,),
        )
        return changed == 1

    async def mark_publication_failed(self, week_id: str, error: str) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET status = 'failed', last_error = %s
            WHERE week_id = %s AND message_id IS NULL
            """,
            (error[:4000], week_id),
        )

    async def try_begin_deleted_announcement_replacement(
        self, week_id: str, channel_id: int, message_id: int
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET status = 'publishing',
                last_error = 'deleted_announcement_replacement_in_progress'
            WHERE week_id = %s
              AND status = 'published'
              AND channel_id = %s
              AND message_id = %s
            """,
            (week_id, str(channel_id), str(message_id)),
        )
        return changed == 1

    async def mark_published(
        self,
        week_id: str,
        channel_id: int,
        message_id: int,
        published_at: datetime,
        *,
        coordinator_pinged: bool,
        leader_pinged: bool,
        google_sync_at: datetime,
        event_count: int,
    ) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET status = 'published',
                channel_id = %s,
                message_id = %s,
                published_at = %s,
                coordinator_pinged = %s,
                leader_pinged = %s,
                google_sync_at = %s,
                event_count = %s,
                last_error = NULL
            WHERE week_id = %s
            """,
            (
                str(channel_id),
                str(message_id),
                _db_datetime(published_at),
                int(coordinator_pinged),
                int(leader_pinged),
                _db_datetime(google_sync_at),
                event_count,
                week_id,
            ),
        )

    async def update_published_snapshot(
        self, week_id: str, synced_at: datetime, event_count: int
    ) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET google_sync_at = %s, event_count = %s, last_error = NULL
            WHERE week_id = %s AND status = 'published'
            """,
            (_db_datetime(synced_at), event_count, week_id),
        )

    async def set_thread(self, week_id: str, thread_id: int) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET thread_id = %s, thread_status = 'created', last_error = NULL
            WHERE week_id = %s AND status = 'published'
            """,
            (str(thread_id), week_id),
        )

    async def set_thread_error(self, week_id: str, error: str) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET thread_status = 'failed', last_error = %s
            WHERE week_id = %s AND status = 'published' AND thread_id IS NULL
            """,
            (error[:4000], week_id),
        )

    async def get_week(self, week_id: str) -> Optional[Dict]:
        return await self.db.fetch_one(
            "SELECT * FROM events_weekly_publications WHERE week_id = %s",
            (week_id,),
        )

    async def save_week_events(
        self, week_id: str, events: Iterable[Dict], synced_at: datetime
    ) -> None:
        events = list(events)
        await self.db.execute_or_raise(
            "UPDATE events_weekly_events SET is_active = 0 WHERE week_id = %s",
            (week_id,),
        )
        for event in events:
            await self.db.execute_or_raise(
                """
                INSERT INTO events_weekly_events (
                    week_id, event_id, row_reference, event_name, event_date,
                    route, aircraft, event_time, event_lead, description, is_active
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1)
                ON DUPLICATE KEY UPDATE
                    row_reference = VALUES(row_reference),
                    event_name = VALUES(event_name),
                    event_date = VALUES(event_date),
                    route = VALUES(route),
                    aircraft = VALUES(aircraft),
                    event_time = IF(
                        EXISTS(
                            SELECT 1
                            FROM events_weekly_claim_sync s
                            WHERE s.week_id = VALUES(week_id)
                              AND s.event_id = VALUES(event_id)
                              AND s.status = 'pending'
                        ),
                        event_time,
                        VALUES(event_time)
                    ),
                    event_lead = IF(
                        EXISTS(
                            SELECT 1
                            FROM events_weekly_claim_sync s
                            WHERE s.week_id = VALUES(week_id)
                              AND s.event_id = VALUES(event_id)
                              AND s.status = 'pending'
                        ),
                        event_lead,
                        VALUES(event_lead)
                    ),
                    description = VALUES(description),
                    is_active = 1
                """,
                (
                    week_id,
                    event["event_id"],
                    event["row_reference"],
                    event["name"],
                    event["event_date"],
                    event.get("route") or None,
                    event.get("aircraft") or None,
                    event.get("event_time") or None,
                    event.get("lead") or None,
                    event.get("description") or None,
                ),
            )
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_publications
            SET event_count = %s, google_sync_at = %s
            WHERE week_id = %s
            """,
            (len(events), _db_datetime(synced_at), week_id),
        )
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims c
            JOIN events_weekly_events e
              ON e.week_id = c.week_id AND e.event_id = c.event_id
            SET c.claim_status = 'cancelled',
                c.active_claim = NULL,
                c.coordinator_claim_slot = NULL,
                c.reminder_status = IF(
                    c.reminder_status IN ('pending', 'sending'),
                    'cancelled',
                    c.reminder_status
                ),
                c.notification_status = IF(
                    c.notification_status IN ('pending', 'sending'),
                    'cancelled',
                    c.notification_status
                )
            WHERE c.week_id = %s
              AND e.is_active = 0
              AND c.active_claim >= 1
            """,
            (week_id,),
        )

    async def get_week_events(self, week_id: str, active_only: bool = True) -> List[Dict]:
        active_filter = "AND is_active = 1" if active_only else ""
        return await self.db.fetch_all_or_raise(
            f"""
            SELECT * FROM events_weekly_events
            WHERE week_id = %s {active_filter}
            ORDER BY event_date, row_reference
            """,
            (week_id,),
        )

    async def claim_sync_records(self) -> List[Dict]:
        return await self.db.fetch_all_or_raise(
            """
            SELECT s.week_id, s.event_id
            FROM events_weekly_claim_sync s
            WHERE s.status = 'pending'
            ORDER BY s.week_id, s.event_id
            """
        )

    async def is_claim_sync_pending(self, week_id: str, event_id: str) -> bool:
        row = await self.db.fetch_one_or_raise(
            """
            SELECT event_id
            FROM events_weekly_claim_sync
            WHERE week_id = %s AND event_id = %s AND status = 'pending'
            """,
            (week_id, event_id),
        )
        return row is not None

    async def complete_claim_sync(
        self,
        week_id: str,
        event_id: str,
        lead: Optional[str],
        event_time: Optional[str],
        expected_event: Dict,
        expected_claims: List[Dict],
    ) -> bool:
        """Finish the update, but only if no claim changed in the meantime."""
        hosts = ",".join(
            f"{claim['id']}|{claim['claimed_by']}|{claim['selected_time'] or ''}"
            for claim in expected_claims
            if claim["active_claim"]
        )
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claim_sync s
            JOIN events_weekly_events e
              ON e.week_id = s.week_id AND e.event_id = s.event_id
            JOIN events_weekly_publications p
              ON p.week_id = e.week_id AND p.status = 'published'
            SET e.event_lead = %s,
                e.event_time = %s,
                s.status = 'complete',
                s.last_error = NULL
            WHERE s.week_id = %s
              AND s.event_id = %s
              AND s.status = 'pending'
              AND e.is_active = 1
              AND e.row_reference <=> %s
              AND e.event_name <=> %s
              AND e.event_date <=> %s
              AND e.route <=> %s
              AND e.aircraft <=> %s
              AND e.event_lead <=> %s
              AND e.event_time <=> %s
              AND (
                  SELECT MAX(latest.id)
                  FROM events_weekly_claims latest
                  WHERE latest.week_id = e.week_id
                    AND latest.event_id = e.event_id
              ) <=> %s
              AND (
                  SELECT GROUP_CONCAT(
                      CONCAT(
                          host.id, '|', host.claimed_by, '|',
                          COALESCE(host.selected_time, '')
                      )
                      ORDER BY host.id
                  )
                  FROM events_weekly_claims host
                  WHERE host.week_id = e.week_id
                    AND host.event_id = e.event_id
                    AND host.active_claim >= 1
              ) <=> %s
            """,
            (
                lead or None,
                event_time or None,
                week_id,
                event_id,
                expected_event.get("row_reference"),
                expected_event.get("event_name"),
                expected_event.get("event_date"),
                expected_event.get("route"),
                expected_event.get("aircraft"),
                expected_event.get("event_lead"),
                expected_event.get("event_time"),
                max((claim["id"] for claim in expected_claims), default=None),
                hosts or None,
            ),
        )
        return changed > 0

    async def mark_claim_sync_failed(
        self, week_id: str, event_id: str, error: str
    ) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claim_sync
            SET last_error = %s
            WHERE week_id = %s AND event_id = %s AND status = 'pending'
            """,
            (error[:4000], week_id, event_id),
        )

    async def activity_check_week_data(self, week_id: str) -> Dict:
        publication = await self.db.fetch_one_or_raise(
            """
            SELECT published_at
            FROM events_weekly_publications
            WHERE week_id = %s AND status = 'published'
            """,
            (week_id,),
        )
        events = await self.db.fetch_all_or_raise(
            """
            SELECT event_id, event_name, event_date, event_time, event_lead
            FROM events_weekly_events
            WHERE week_id = %s AND is_active = 1
            ORDER BY event_date, event_id
            """,
            (week_id,),
        )
        claims = await self.db.fetch_all_or_raise(
            """
            SELECT id, event_id, claimed_by, claim_status, active_claim,
                   claimed_at, cancelled_at
            FROM events_weekly_claims
            WHERE week_id = %s
            ORDER BY claimed_at, id
            """,
            (week_id,),
        )
        return {
            "publication": publication,
            "events": events,
            "claims": claims,
            "host_limits": {
                item.event_id: item.data
                for item in await self.find_saved_items(
                    HOST_LIMIT, (_HOST_LIMIT_SET,)
                )
                if item.week_id == week_id
            },
        }

    async def create_activity_check(
        self,
        coordinator_id: int,
        week_id: str,
        *,
        had_opportunity: bool,
        active_claim_count: int,
    ) -> bool:
        should_notify = had_opportunity and active_claim_count == 0
        dm_status = "pending" if should_notify else "no_action"
        changed = await self.db.execute_or_raise(
            """
            INSERT IGNORE INTO events_coordinator_activity_checks (
                coordinator_id, week_id, is_test, dm_delivery_status,
                staff_message_status, response_notification_status,
                timeout_notification_status, had_opportunity,
                active_claim_count
            ) VALUES (%s, %s, 0, %s, 'not_required', 'not_required',
                      'not_required', %s, %s)
            """,
            (
                str(coordinator_id),
                week_id,
                dm_status,
                int(had_opportunity),
                active_claim_count,
            ),
        )
        return changed == 1

    async def get_activity_check_by_id(self, check_id: int) -> Optional[Dict]:
        return await self.db.fetch_one_or_raise(
            """
            SELECT *
            FROM events_coordinator_activity_checks
            WHERE id = %s
            """,
            (check_id,),
        )

    async def try_start_activity_dm(self, check_id: int) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET dm_delivery_status = 'sending'
            WHERE id = %s AND dm_delivery_status = 'pending'
            """,
            (check_id,),
        )
        return changed == 1

    async def mark_activity_dm_sent(
        self, check_id: int, message_id: int, sent_at: datetime
    ) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET dm_delivery_status = 'sent', dm_message_id = %s,
                dm_sent_at = %s, staff_message_status = 'pending',
                response_notification_status = 'not_required',
                timeout_notification_status = 'pending'
            WHERE id = %s AND dm_delivery_status = 'sending'
            """,
            (str(message_id), _db_datetime(sent_at), check_id),
        )

    async def mark_activity_dm_failed(self, check_id: int, error: str) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET dm_delivery_status = 'failed', last_error = %s
            WHERE id = %s AND dm_delivery_status = 'sending'
            """,
            (error[:4000], check_id),
        )

    async def pending_activity_dms(self) -> List[Dict]:
        return await self.db.fetch_all_or_raise(
            """
            SELECT *
            FROM events_coordinator_activity_checks
            WHERE dm_delivery_status = 'pending' AND is_test = 0
            ORDER BY created_at
            """
        )

    async def pending_activity_notifications(self) -> List[Dict]:
        return await self.db.fetch_all_or_raise(
            """
            SELECT *
            FROM events_coordinator_activity_checks
            WHERE dm_delivery_status = 'sent'
              AND is_test = 0
              AND (staff_message_status IN ('pending', 'failed')
                   OR response_notification_status IN ('pending', 'failed')
                   OR timeout_notification_status = 'pending')
            ORDER BY dm_sent_at
            """
        )

    async def try_start_activity_notification(
        self, check_id: int, notification: str
    ) -> bool:
        status_columns = {
            "staff_message": "staff_message_status",
            "response": "response_notification_status",
            "timeout": "timeout_notification_status",
        }
        status_column = status_columns.get(notification)
        if status_column is None:
            raise ValueError("Unsupported activity notification.")
        allowed_statuses = (
            "('pending', 'failed')"
            if notification in ("staff_message", "response")
            else "('pending')"
        )
        changed = await self.db.execute_or_raise(
            f"""
            UPDATE events_coordinator_activity_checks
            SET {status_column} = 'sending'
            WHERE id = %s AND {status_column} IN {allowed_statuses}
            """,
            (check_id,),
        )
        return changed == 1

    async def mark_activity_notification_sent(
        self, check_id: int, notification: str, message_id: int
    ) -> bool:
        status_columns = {
            "staff_message": ("staff_message_status", "staff_message_id"),
            "response": (
                "response_notification_status",
                "response_notification_message_id",
            ),
            "timeout": (
                "timeout_notification_status",
                "timeout_notification_message_id",
            ),
        }
        columns = status_columns.get(notification)
        if columns is None:
            raise ValueError("Unsupported activity notification.")
        status_column, message_column = columns
        timestamp_update = (
            ", timeout_notification_sent_at = UTC_TIMESTAMP()"
            if notification == "timeout"
            else ""
        )
        changed = await self.db.execute_or_raise(
            f"""
            UPDATE events_coordinator_activity_checks
            SET {status_column} = 'sent',
                {message_column} = %s{timestamp_update}
            WHERE id = %s AND {status_column} = 'sending'
            """,
            (str(message_id), check_id),
        )
        return changed == 1

    async def mark_activity_notification_failed(
        self, check_id: int, notification: str, error: str
    ) -> None:
        status_columns = {
            "staff_message": "staff_message_status",
            "response": "response_notification_status",
            "timeout": "timeout_notification_status",
        }
        status_column = status_columns.get(notification)
        if status_column is None:
            raise ValueError("Unsupported activity notification.")
        if notification == "timeout":
            await self.db.execute_or_raise(
                """
                UPDATE events_coordinator_activity_checks
                SET timeout_notification_status = CASE
                        WHEN timeout_notification_status = 'sending'
                        THEN 'unknown' ELSE 'pending' END,
                    last_error = %s
                WHERE id = %s
                  AND timeout_notification_status IN ('preparing', 'sending')
                """,
                (error[:4000], check_id),
            )
            return
        await self.db.execute_or_raise(
            f"""
            UPDATE events_coordinator_activity_checks
            SET {status_column} = 'failed', last_error = %s
            WHERE id = %s AND {status_column} = 'sending'
            """,
            (error[:4000], check_id),
        )

    async def find_activity_check_for_reply(
        self, coordinator_id: int, dm_message_id: int
    ) -> Optional[Dict]:
        return await self.db.fetch_one_or_raise(
            """
            SELECT *
            FROM events_coordinator_activity_checks
            WHERE coordinator_id = %s AND dm_message_id = %s
              AND is_test = 0 AND dm_delivery_status = 'sent'
            """,
            (str(coordinator_id), str(dm_message_id)),
        )

    async def earlier_activity_checks(self, week_id: str) -> List[Dict]:
        """Results of the checks in the year before this week, the newest first."""
        return await self.db.fetch_all_or_raise(
            """
            SELECT coordinator_id, active_claim_count, had_opportunity
            FROM events_coordinator_activity_checks
            WHERE is_test = 0 AND week_id < %s AND week_id >= %s
            ORDER BY week_id DESC
            """,
            (week_id, f"{int(week_id[:4]) - 1}{week_id[4:]}"),
        )

    async def save_coordinator_reminder(
        self, week_id: str, week_start: date, member_id: int
    ) -> bool:
        """Returns False if they already got the reminder of this week."""
        return (
            await self.create_saved_item(
                COORDINATOR_REMINDER, week_id, week_start, "", "sent", {}, member_id
            )
            is not None
        )

    async def find_unanswered_activity_check(
        self, coordinator_id: int, sent_after: datetime
    ) -> Optional[Dict]:
        """The latest activity check they haven't answered yet."""
        return await self.db.fetch_one_or_raise(
            """
            SELECT *
            FROM events_coordinator_activity_checks
            WHERE coordinator_id = %s AND is_test = 0
              AND dm_delivery_status = 'sent' AND dm_sent_at > %s
              AND response_text IS NULL
            ORDER BY dm_sent_at DESC LIMIT 1
            """,
            (str(coordinator_id), _db_datetime(sent_after)),
        )

    async def record_activity_response(
        self, check_id: int, response: str, received_at: datetime
    ) -> bool:
        response_at = _db_datetime(received_at)
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET response_text = %s, response_received_at = %s,
                response_notification_status = CASE
                    WHEN %s < DATE_ADD(dm_sent_at, INTERVAL 7 DAY)
                     AND timeout_notification_status
                         IN ('pending', 'preparing', 'failed', 'sending')
                    THEN 'pending' ELSE 'not_required' END,
                timeout_notification_status = CASE
                    WHEN %s < DATE_ADD(dm_sent_at, INTERVAL 7 DAY)
                     AND timeout_notification_status
                         IN ('pending', 'preparing', 'failed', 'sending')
                    THEN 'cancelled' ELSE timeout_notification_status END
            WHERE id = %s AND dm_delivery_status = 'sent'
              AND response_text IS NULL
            """,
            (response, response_at, response_at, response_at, check_id),
        )
        return changed == 1

    async def is_activity_timeout_active(self, check_id: int) -> bool:
        row = await self.db.fetch_one_or_raise(
            """
            SELECT id
            FROM events_coordinator_activity_checks
            WHERE id = %s
              AND dm_delivery_status = 'sent'
              AND timeout_notification_status = 'sending'
              AND (response_received_at IS NULL
                   OR response_received_at >= DATE_ADD(
                       dm_sent_at, INTERVAL 7 DAY
                   ))
            """,
            (check_id,),
        )
        return row is not None

    async def try_start_activity_timeout(
        self, check_id: int, now: datetime
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET timeout_notification_status = 'preparing'
            WHERE id = %s AND dm_delivery_status = 'sent'
              AND timeout_notification_status = 'pending'
              AND dm_sent_at <= %s
              AND (response_received_at IS NULL
                   OR response_received_at >= DATE_ADD(
                       dm_sent_at, INTERVAL 7 DAY
                   ))
            """,
            (check_id, _db_datetime(now - timedelta(days=7))),
        )
        return changed == 1

    async def try_commit_activity_timeout(
        self, check_id: int, now: datetime
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_coordinator_activity_checks
            SET timeout_notification_status = 'sending'
            WHERE id = %s AND dm_delivery_status = 'sent'
              AND timeout_notification_status = 'preparing'
              AND dm_sent_at <= %s
              AND (response_received_at IS NULL
                   OR response_received_at >= DATE_ADD(
                       dm_sent_at, INTERVAL 7 DAY
                   ))
            """,
            (check_id, _db_datetime(now - timedelta(days=7))),
        )
        return changed == 1

    async def claim_event(
        self,
        week_id: str,
        event_id: str,
        claimed_by: int,
        selected_time: Optional[str],
        claimed_at: datetime,
        reminder_at: Optional[datetime],
        *,
        request: Optional[SavedItem] = None,
        answered_request: Optional[SavedItem] = None,
    ) -> bool:
        """Take a free host spot. The query itself checks the limits.

        For an event above the member's own limit, pass their open `request` and how
        it is saved once approved. Both are saved together or not at all.
        """
        for _ in range(MAX_HOSTS + MAX_OWN_EVENTS):
            try:
                return await self._claim_free_spot(
                    week_id,
                    event_id,
                    claimed_by,
                    selected_time,
                    claimed_at,
                    reminder_at,
                    request,
                    answered_request,
                )
            except (aiomysql.IntegrityError, aiomysql.OperationalError) as exc:
                # Someone took the same spot at the same moment, or the member claimed
                # two events at once. Try the next one.
                if getattr(exc, "args", [None])[0] not in (
                    _DUPLICATE_ENTRY,
                    _DEADLOCK,
                ):
                    raise
        return False

    async def _claim_free_spot(
        self,
        week_id: str,
        event_id: str,
        claimed_by: int,
        selected_time: Optional[str],
        claimed_at: datetime,
        reminder_at: Optional[datetime],
        request: Optional[SavedItem],
        answered_request: Optional[SavedItem],
    ) -> bool:
        reminder_status = "pending" if reminder_at is not None else "not_scheduled"
        save_answer = []
        if request is not None:
            save_answer.append(
                (
                    """
                    UPDATE events_blank_schedule_reminders
                    SET status = %s, last_error = %s, lease_token = %s
                    WHERE week_id = %s AND status = %s AND lease_token = %s
                    """,
                    (
                        answered_request.status,
                        _saved_item_json(answered_request),
                        answered_request.version,
                        request.key,
                        request.status,
                        request.version,
                    ),
                    True,
                )
            )
        row_counts = await self.db.execute_transaction_or_raise(
            [
                (
                    """
            INSERT INTO events_weekly_claims (
                week_id, event_id, event_name, event_date, claimed_by,
                selected_time, claimed_at, thread_id, reminder_at,
                reminder_status, claim_status, active_claim,
                coordinator_claim_slot
            )
            SELECT e.week_id, e.event_id, e.event_name, e.event_date,
                   %s, %s, %s, p.thread_id, %s, %s, 'claimed',
                   (
                       SELECT MIN(spot.number)
                       FROM (
                           SELECT 1 AS number UNION ALL SELECT 2
                           UNION ALL SELECT 3 UNION ALL SELECT 4
                           UNION ALL SELECT 5
                       ) spot
                       WHERE NOT EXISTS (
                           SELECT 1
                           FROM events_weekly_claims host
                           WHERE host.week_id = e.week_id
                             AND host.event_id = e.event_id
                             AND host.active_claim = spot.number
                       )
                   ),
                   CASE WHEN %s = 1 THEN (
                       SELECT GREATEST(
                           COALESCE(MAX(own.coordinator_claim_slot), 0), %s
                       ) + 1
                       FROM events_weekly_claims own
                       WHERE own.week_id = e.week_id
                         AND own.claimed_by = %s
                         AND own.active_claim >= 1
                   )
                   WHEN NOT EXISTS (
                       SELECT 1
                       FROM events_weekly_claims own
                       WHERE own.week_id = e.week_id
                         AND own.claimed_by = %s
                         AND own.active_claim >= 1
                         AND own.coordinator_claim_slot = 1
                   ) THEN 1 ELSE 2 END
            FROM events_weekly_events e
            JOIN events_weekly_publications p ON p.week_id = e.week_id
            WHERE e.week_id = %s
              AND e.event_id = %s
              AND e.is_active = 1
              AND p.status = 'published'
              AND p.thread_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1
                  FROM events_weekly_claims host
                  WHERE host.week_id = e.week_id
                    AND host.event_id = e.event_id
                    AND host.claimed_by = %s
                    AND host.active_claim >= 1
              )
              AND (
                  SELECT COUNT(*)
                  FROM events_weekly_claims host
                  WHERE host.week_id = e.week_id
                    AND host.event_id = e.event_id
                    AND host.active_claim >= 1
              ) < COALESCE((
                  SELECT CAST(
                      JSON_EXTRACT(saved.last_error, '$.data.hosts') AS UNSIGNED
                  )
                  FROM events_blank_schedule_reminders saved
                  WHERE saved.week_id = %s
                    AND JSON_EXTRACT(saved.last_error, '$.event_id') = %s
              ), 1)
              AND (
                  (%s = 0 AND (
                      SELECT COUNT(*)
                      FROM events_weekly_claims own
                      WHERE own.week_id = e.week_id
                        AND own.claimed_by = %s
                        AND own.active_claim >= 1
                        AND (
                            own.coordinator_claim_slot IS NULL
                            OR own.coordinator_claim_slot <= %s
                        )
                  ) < %s)
                  OR EXISTS (
                      SELECT 1
                      FROM events_blank_schedule_reminders request
                      WHERE request.week_id = %s
                        AND request.status = %s
                        AND request.lease_token = %s
                  )
              )
            """,
                    (
                        str(claimed_by),
                        selected_time,
                        _db_datetime(claimed_at),
                        _db_datetime(reminder_at) if reminder_at else None,
                        reminder_status,
                        int(request is not None),
                        MAX_OWN_EVENTS,
                        str(claimed_by),
                        str(claimed_by),
                        week_id,
                        event_id,
                        str(claimed_by),
                        _saved_item_key(HOST_LIMIT, week_id, event_id, None),
                        event_id,
                        int(request is not None),
                        str(claimed_by),
                        MAX_OWN_EVENTS,
                        MAX_OWN_EVENTS,
                        request.key if request else None,
                        request.status if request else None,
                        request.version if request else None,
                    ),
                ),
                *save_answer,
                (
                    """
                    INSERT INTO events_weekly_claim_sync (
                        week_id, event_id, status, last_error
                    )
                    SELECT week_id, event_id, 'pending', NULL
                    FROM events_weekly_claims
                    WHERE week_id = %s
                      AND event_id = %s
                      AND claim_status = 'claimed'
                      AND active_claim >= 1
                    ON DUPLICATE KEY UPDATE
                        status = 'pending', last_error = NULL
                    """,
                    (week_id, event_id),
                    True,
                ),
            ]
        )
        return row_counts[0] == 1 or (
            answered_request is not None
            and await self._saved_item_has_version(answered_request)
        )

    async def get_claim(
        self, week_id: str, event_id: str, claimed_by: int
    ) -> Optional[Dict]:
        return await self.db.fetch_one(
            """
            SELECT c.*, e.route, e.aircraft,
                   e.event_time AS original_event_time,
                   e.event_time AS current_event_time,
                   e.event_lead AS current_event_lead
            FROM events_weekly_claims c
            JOIN events_weekly_events e
              ON e.week_id = c.week_id
             AND e.event_id = c.event_id
             AND e.is_active = 1
            WHERE c.week_id = %s AND c.event_id = %s
              AND c.claimed_by = %s
              AND c.claim_status = 'claimed' AND c.active_claim >= 1
            ORDER BY c.id DESC LIMIT 1
            """,
            (week_id, event_id, str(claimed_by)),
        )

    async def get_event_claims(self, week_id: str, event_id: str) -> List[Dict]:
        """Every claim of an event, also cancelled ones, the oldest first."""
        return await self.db.fetch_all_or_raise(
            """
            SELECT *
            FROM events_weekly_claims
            WHERE week_id = %s AND event_id = %s
            ORDER BY id
            """,
            (week_id, event_id),
        )

    async def get_host_limits(self, week_id: str) -> Dict[str, int]:
        """The number of hosts of each event where the CMO chose one."""
        return {
            item.event_id: item.data["hosts"]
            for item in await self.find_saved_items(HOST_LIMIT, (_HOST_LIMIT_SET,))
            if item.week_id == week_id
        }

    async def set_host_limit(
        self,
        week_id: str,
        week_start: date,
        event_id: str,
        hosts: int,
        set_by: int,
        now: datetime,
    ) -> bool:
        """Save how many people can host an event.

        Returns False if more people already claimed it, or it isn't active anymore.
        """
        if not 1 <= hosts <= MAX_HOSTS:
            raise ValueError(f"An event can't have {hosts} hosts.")
        item = SavedItem(
            _saved_item_key(HOST_LIMIT, week_id, event_id, None),
            HOST_LIMIT,
            week_id,
            event_id,
            None,
            _HOST_LIMIT_SET,
            {"hosts": hosts, "set_by": set_by, "set_at": now.isoformat()},
            uuid.uuid4().hex,
        )
        await self.db.execute_or_raise(
            """
            INSERT INTO events_blank_schedule_reminders (
                week_id, week_start, status, lease_token, last_error
            )
            SELECT %s, %s, %s, %s, %s
            FROM events_weekly_events e
            WHERE e.week_id = %s AND e.event_id = %s AND e.is_active = 1
              AND (
                  SELECT COUNT(*)
                  FROM events_weekly_claims host
                  WHERE host.week_id = e.week_id
                    AND host.event_id = e.event_id
                    AND host.active_claim >= 1
              ) <= %s
            ON DUPLICATE KEY UPDATE
                status = VALUES(status),
                lease_token = VALUES(lease_token),
                last_error = VALUES(last_error)
            """,
            (
                item.key,
                week_start,
                item.status,
                item.version,
                _saved_item_json(item),
                week_id,
                event_id,
                hosts,
            ),
        )
        return await self._saved_item_has_version(item)

    async def get_week_claims(
        self, week_id: str, claimed_by: Optional[int] = None
    ) -> List[Dict]:
        owner_filter = "AND c.claimed_by = %s" if claimed_by is not None else ""
        args = (
            (week_id, str(claimed_by))
            if claimed_by is not None
            else (week_id,)
        )
        return await self.db.fetch_all(
            f"""
            SELECT c.*
            FROM events_weekly_claims c
            JOIN events_weekly_events e
              ON e.week_id = c.week_id
             AND e.event_id = c.event_id
             AND e.is_active = 1
            WHERE c.week_id = %s
              AND c.claim_status = 'claimed'
              AND c.active_claim >= 1
              {owner_filter}
            ORDER BY c.event_date, c.event_name
            """,
            args,
        )

    async def cancel_claim(
        self,
        claim_id: int,
        actor_id: int,
        cancelled_at: datetime,
        *,
        allow_any_claim: bool,
    ) -> bool:
        owner_filter = "" if allow_any_claim else "AND c.claimed_by = %s"
        args = (
            (str(actor_id), _db_datetime(cancelled_at), claim_id)
            if allow_any_claim
            else (str(actor_id), _db_datetime(cancelled_at), claim_id, str(actor_id))
        )
        statements = [
            (
                f"""
            UPDATE events_weekly_claims c
            JOIN events_weekly_events e
              ON e.week_id = c.week_id AND e.event_id = c.event_id
            SET c.claim_status = 'cancelled',
                c.active_claim = NULL,
                c.coordinator_claim_slot = NULL,
                c.reminder_status = IF(
                    c.reminder_status = 'sent', 'sent', 'cancelled'
                ),
                c.notification_status = IF(
                    c.notification_status IN ('pending', 'sending'),
                    'cancelled',
                    c.notification_status
                ),
                c.cancellation_status = 'pending',
                c.cancellation_message_id = NULL,
                c.cancellation_attempts = 0,
                c.cancellation_error = NULL,
                c.cancelled_by = %s,
                c.cancelled_at = %s
            WHERE c.id = %s
              AND e.is_active = 1
              AND c.claim_status = 'claimed'
              AND c.active_claim >= 1
              {owner_filter}
            """,
                  args,
              ),
              (
                  """
                  INSERT INTO events_weekly_claim_sync (
                      week_id, event_id, status, last_error
                  )
                  SELECT c.week_id, c.event_id, 'pending', NULL
                  FROM events_weekly_claims c
                  WHERE c.id = %s
                    AND c.claim_status = 'cancelled'
                    AND c.cancelled_by = %s
                    AND c.cancelled_at = %s
                  ON DUPLICATE KEY UPDATE
                      status = 'pending', last_error = NULL
                  """,
                  (
                      claim_id,
                      str(actor_id),
                      _db_datetime(cancelled_at),
                  ),
                  True,
              ),
        ]
        row_counts = await self.db.execute_transaction_or_raise(statements)
        changed = row_counts[0]
        return changed == 1

    async def mark_claim_notified(
        self,
        claim_id: int,
        embed_message_id: int,
        time_request_message_id: Optional[int],
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET notification_status = 'sent',
                notification_message_id = %s,
                notification_time_request_message_id = %s,
                notification_error = NULL
            WHERE id = %s
              AND notification_status = 'sending'
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """,
            (
                str(embed_message_id),
                str(time_request_message_id) if time_request_message_id else None,
                claim_id,
            ),
        )
        return changed == 1

    async def mark_claim_mention_sent(self, claim_id: int, message_id: int) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET notification_mention_message_id = %s
            WHERE id = %s AND notification_status = 'sending'
            """,
            (str(message_id), claim_id),
        )

    async def mark_claim_time_request_sent(
        self, claim_id: int, message_id: int
    ) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET notification_time_request_message_id = %s
            WHERE id = %s
              AND notification_status = 'sending'
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """,
            (str(message_id), claim_id),
        )

    async def is_claim_active(self, claim_id: int) -> bool:
        row = await self.db.fetch_one(
            """
            SELECT id FROM events_weekly_claims
            WHERE id = %s
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """,
            (claim_id,),
        )
        return row is not None

    async def is_claim_active_for_notification(self, claim_id: int) -> bool:
        row = await self.db.fetch_one(
            """
            SELECT id FROM events_weekly_claims
            WHERE id = %s
              AND notification_status = 'sending'
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """,
            (claim_id,),
        )
        return row is not None

    async def rebind_claim_thread(
        self,
        claim_id: int,
        week_id: str,
        previous_thread_id: Optional[str],
        current_thread_id: str,
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET thread_id = %s
            WHERE id = %s
              AND week_id = %s
              AND thread_id <=> %s
              AND (
                  (claim_status = 'claimed' AND active_claim >= 1)
                  OR (
                      claim_status = 'cancelled'
                      AND cancellation_status IN ('pending', 'sending')
                  )
              )
            """,
            (current_thread_id, claim_id, week_id, previous_thread_id),
        )
        return changed == 1

    async def pending_claim_notifications(self) -> List[Dict]:
        return await self.db.fetch_all(
            """
            SELECT c.*, e.route, e.aircraft
            FROM events_weekly_claims c
            LEFT JOIN events_weekly_events e
              ON e.week_id = c.week_id AND e.event_id = c.event_id
            WHERE c.notification_status = 'pending'
              AND c.claim_status = 'claimed'
              AND c.active_claim >= 1
            ORDER BY c.claimed_at
            """
        )

    async def sent_claim_notification_ids(self) -> List[Dict]:
        return await self.db.fetch_all_or_raise(
            """
            SELECT id
            FROM events_weekly_claims
            WHERE notification_status = 'sent'
              AND claim_status = 'claimed'
              AND active_claim >= 1
              AND event_date >= UTC_DATE()
            ORDER BY claimed_at
            """
        )

    async def sending_claim_notification_ids(self) -> List[Dict]:
        return await self.db.fetch_all_or_raise(
            """
            SELECT id
            FROM events_weekly_claims
            WHERE notification_status = 'sending'
              AND claim_status = 'claimed'
              AND active_claim >= 1
            ORDER BY claimed_at
            """
        )

    async def recover_stale_claim_notification(self, claim_id: int) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET notification_status = 'pending'
            WHERE id = %s
              AND notification_status = 'sending'
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """,
            (claim_id,),
        )
        return changed == 1

    async def get_claim_by_id(self, claim_id: int) -> Optional[Dict]:
        return await self.db.fetch_one(
            """
            SELECT c.*, e.route, e.aircraft,
                   e.event_time AS current_event_time,
                   e.event_lead AS current_event_lead
            FROM events_weekly_claims c
            LEFT JOIN events_weekly_events e
              ON e.week_id = c.week_id AND e.event_id = c.event_id
            WHERE c.id = %s
            """,
            (claim_id,),
        )

    async def set_claim_departure_time(
        self,
        claim_id: int,
        selected_time: str,
        reminder_at: Optional[datetime],
        *,
        replace_existing: bool,
        expected_selected_time: Optional[str],
    ) -> bool:
        """Set the time for every host of the event, because they fly together."""
        existing_time_guard = (
            "" if replace_existing else "AND chosen.selected_time <=> %s"
        )
        reminder_status = "pending" if reminder_at is not None else "not_scheduled"
        args = [
            selected_time,
            _db_datetime(reminder_at),
            reminder_status,
            claim_id,
        ]
        if not replace_existing:
            args.append(expected_selected_time)
        statements = [
            (
                f"""
            UPDATE events_weekly_claims c
            JOIN events_weekly_claims chosen
              ON chosen.week_id = c.week_id AND chosen.event_id = c.event_id
            JOIN events_weekly_events e
              ON e.week_id = c.week_id AND e.event_id = c.event_id
            SET c.selected_time = %s,
                c.reminder_at = IF(
                    c.reminder_status IN ('sent', 'sending'), c.reminder_at, %s
                ),
                c.reminder_status = IF(
                    c.reminder_status IN ('sent', 'sending'), c.reminder_status, %s
                ),
                c.reminder_attempts = IF(
                    c.reminder_status IN ('sent', 'sending'), c.reminder_attempts, 0
                ),
                c.reminder_error = IF(
                    c.reminder_status IN ('sent', 'sending'), c.reminder_error, NULL
                )
            WHERE chosen.id = %s
              AND e.is_active = 1
              AND c.claim_status = 'claimed'
              AND c.active_claim >= 1
              AND chosen.claim_status = 'claimed'
              AND chosen.active_claim >= 1
              AND chosen.reminder_status != 'sending'
              {existing_time_guard}
            """,
                tuple(args),
            ),
            (
                """
                INSERT INTO events_weekly_claim_sync (
                    week_id, event_id, status, last_error
                )
                SELECT c.week_id, c.event_id, 'pending', NULL
                FROM events_weekly_claims c
                WHERE c.id = %s
                  AND c.selected_time = %s
                  AND c.claim_status = 'claimed'
                  AND c.active_claim >= 1
                ON DUPLICATE KEY UPDATE
                    status = 'pending', last_error = NULL
                """,
                (claim_id, selected_time),
            ),
        ]
        row_counts = await self.db.execute_transaction_or_raise(statements)
        changed = row_counts[0]
        if changed == 0:
            row = await self.db.fetch_one_or_raise(
                """
                SELECT id
                FROM events_weekly_claims
                WHERE id = %s AND selected_time = %s
                  AND claim_status = 'claimed' AND active_claim >= 1
                """,
                (claim_id, selected_time),
            )
            return row is not None
        return changed >= 1

    async def try_start_claim_notification(self, claim_id: int) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET notification_status = 'sending',
                notification_attempts = notification_attempts + 1
            WHERE id = %s
              AND notification_status = 'pending'
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """,
            (claim_id,),
        )
        return changed == 1

    async def mark_claim_notification_failed(
        self, claim_id: int, error: str
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET notification_status = 'pending', notification_error = %s
            WHERE id = %s AND notification_status = 'sending'
            """,
            (error[:4000], claim_id),
        )
        return changed == 1

    async def record_claim_cancellation_thread_issue(
        self, claim_id: int, error: str
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET cancellation_error = %s
            WHERE id = %s
              AND cancellation_status = 'pending'
              AND claim_status = 'cancelled'
            """,
            (error[:4000], claim_id),
        )
        return changed == 1

    async def requeue_reminder_for_thread_reconciliation(
        self, claim_id: int, error: str
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET reminder_attempts = IF(
                    reminder_status = 'sending',
                    GREATEST(reminder_attempts - 1, 0),
                    reminder_attempts
                ),
                reminder_status = 'pending',
                reminder_error = %s
            WHERE id = %s
              AND reminder_status IN ('pending', 'sending')
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """,
            (error[:4000], claim_id),
        )
        return changed == 1

    async def try_requeue_missing_claim_notification(
        self, claim_id: int, expected_message_id: Optional[str]
    ) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET notification_status = 'pending',
                notification_error = 'Saved Discord notification was not found.'
            WHERE id = %s
              AND notification_status = 'sent'
              AND claim_status = 'claimed'
              AND active_claim >= 1
              AND notification_message_id <=> %s
            """,
            (claim_id, expected_message_id),
        )
        return changed == 1

    async def pending_claim_cancellations(self) -> List[Dict]:
        return await self.db.fetch_all(
            """
            SELECT c.*, e.event_time AS original_event_time
            FROM events_weekly_claims c
            LEFT JOIN events_weekly_events e
              ON e.week_id = c.week_id AND e.event_id = c.event_id
            WHERE c.cancellation_status = 'pending'
              AND c.claim_status = 'cancelled'
              AND c.cancelled_by IS NOT NULL
            ORDER BY c.cancelled_at
            """
        )

    async def try_start_claim_cancellation(self, claim_id: int) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET cancellation_status = 'sending',
                cancellation_attempts = cancellation_attempts + 1
            WHERE id = %s
              AND cancellation_status = 'pending'
              AND claim_status = 'cancelled'
            """,
            (claim_id,),
        )
        return changed == 1

    async def mark_claim_cancellation_sent(
        self, claim_id: int, message_id: int
    ) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET cancellation_status = 'sent',
                cancellation_message_id = %s,
                cancellation_error = NULL
            WHERE id = %s AND cancellation_status = 'sending'
            """,
            (str(message_id), claim_id),
        )

    async def mark_claim_cancellation_failed(
        self, claim_id: int, error: str
    ) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET cancellation_status = 'pending',
                cancellation_error = %s
            WHERE id = %s AND cancellation_status = 'sending'
            """,
            (error[:4000], claim_id),
        )

    async def recover_interrupted_claim_notifications(self) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET notification_status = 'pending'
            WHERE notification_status = 'sending'
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """
        )
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET cancellation_status = 'pending'
            WHERE cancellation_status = 'sending'
              AND claim_status = 'cancelled'
            """
        )

    async def active_week_claims(self, week_id: str) -> List[Dict]:
        # Without the claims, the announcement would lose every lead, so raise.
        return await self.db.fetch_all_or_raise(
            """
            SELECT c.*, e.event_name AS current_event_name,
                   e.event_date AS current_event_date,
                   e.event_time AS current_event_time
            FROM events_weekly_claims c
            JOIN events_weekly_events e
              ON e.week_id = c.week_id AND e.event_id = c.event_id
            WHERE c.week_id = %s AND e.is_active = 1
              AND c.claim_status = 'claimed'
              AND c.active_claim >= 1
            ORDER BY c.id
            """,
            (week_id,),
        )

    async def claims_departing_between(self, first: date, last: date) -> List[Dict]:
        """Active claims with a departure time whose event is on one of these dates."""
        return await self.db.fetch_all_or_raise(
            """
            SELECT c.*
            FROM events_weekly_claims c
            JOIN events_weekly_events e
              ON e.week_id = c.week_id AND e.event_id = c.event_id
            WHERE e.is_active = 1
              AND c.claim_status = 'claimed'
              AND c.active_claim >= 1
              AND c.selected_time IS NOT NULL
              AND c.event_date BETWEEN %s AND %s
            ORDER BY c.event_date, c.id
            """,
            (first, last),
        )

    async def upcoming_claims(self, first: date) -> List[Dict]:
        """Active claims for events on or after this date, in any week."""
        return await self.db.fetch_all_or_raise(
            """
            SELECT c.week_id, c.event_id, c.event_name, c.event_date,
                   c.selected_time, c.claimed_by, e.route
            FROM events_weekly_claims c
            JOIN events_weekly_events e
              ON e.week_id = c.week_id AND e.event_id = c.event_id
            WHERE e.is_active = 1
              AND c.claim_status = 'claimed'
              AND c.active_claim >= 1
              AND c.event_date >= %s
            ORDER BY c.event_date, c.id
            """,
            (first,),
        )

    async def update_claim_schedule(
        self,
        claim_id: int,
        event_name: str,
        event_date: date,
        selected_time: Optional[str],
        reminder_at: Optional[datetime],
    ) -> None:
        reminder_status = "pending" if reminder_at is not None else "not_scheduled"
        await self.db.execute_transaction_or_raise(
            [
                (
                    """
            UPDATE events_weekly_claims
            SET event_name = %s,
                event_date = %s,
                selected_time = %s,
                reminder_at = IF(reminder_status = 'sent', reminder_at, %s),
                reminder_status = IF(
                    reminder_status IN ('sent', 'sending'),
                    reminder_status,
                    %s
                )
            WHERE id = %s AND claim_status = 'claimed' AND active_claim >= 1
            """,
                    (
                        event_name,
                        event_date,
                        selected_time,
                        _db_datetime(reminder_at),
                        reminder_status,
                        claim_id,
                    ),
                ),
                (
                    """
                    INSERT INTO events_weekly_claim_sync (
                        week_id, event_id, status, last_error
                    )
                    SELECT week_id, event_id, 'pending', NULL
                    FROM events_weekly_claims
                    WHERE id = %s AND claim_status = 'claimed'
                      AND active_claim >= 1
                    ON DUPLICATE KEY UPDATE
                        status = 'pending', last_error = NULL
                    """,
                    (claim_id,),
                ),
            ]
        )

    async def due_reminders(self, now: datetime) -> List[Dict]:
        return await self.db.fetch_all(
            """
            SELECT * FROM events_weekly_claims
            WHERE reminder_status = 'pending' AND reminder_at <= %s
              AND claim_status = 'claimed' AND active_claim >= 1
            ORDER BY reminder_at
            """,
            (_db_datetime(now),),
        )

    async def try_start_reminder(self, claim_id: int, now: datetime) -> bool:
        changed = await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET reminder_status = 'sending',
                reminder_attempts = reminder_attempts + 1,
                reminder_error = NULL
            WHERE id = %s
              AND reminder_status = 'pending'
              AND reminder_at <= %s
              AND reminder_attempts < 3
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """,
            (claim_id, _db_datetime(now)),
        )
        return changed == 1

    async def mark_reminder_sent(self, claim_id: int, message_id: int) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET reminder_status = 'sent', reminder_message_id = %s,
                reminder_error = NULL
            WHERE id = %s
              AND reminder_status = 'sending'
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """,
            (str(message_id), claim_id),
        )

    async def is_claim_reminder_active(self, claim_id: int) -> bool:
        row = await self.db.fetch_one(
            """
            SELECT id FROM events_weekly_claims
            WHERE id = %s
              AND reminder_status = 'sending'
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """,
            (claim_id,),
        )
        return row is not None

    async def mark_reminder_failed(self, claim_id: int, error: str) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET reminder_status = IF(reminder_attempts >= 3, 'failed', 'pending'),
                reminder_error = %s
            WHERE id = %s AND reminder_status = 'sending'
            """,
            (error[:4000], claim_id),
        )

    async def recover_interrupted_reminders(self) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET reminder_status = 'pending'
            WHERE reminder_status = 'sending'
              AND reminder_attempts < 3
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """
        )
        await self.db.execute_or_raise(
            """
            UPDATE events_weekly_claims
            SET reminder_status = 'failed'
            WHERE reminder_status = 'sending'
              AND reminder_attempts >= 3
              AND claim_status = 'claimed'
              AND active_claim >= 1
            """
        )

    async def count_reminders(self, week_id: Optional[str] = None) -> Dict[str, int]:
        where = "WHERE week_id = %s" if week_id else ""
        row = await self.db.fetch_one(
            f"""
            SELECT
                SUM(reminder_status = 'pending') AS pending,
                SUM(reminder_status = 'sent') AS completed
            FROM events_weekly_claims
            {where}
            """,
            (week_id,) if week_id else None,
        )
        return {
            "pending": int((row or {}).get("pending") or 0),
            "completed": int((row or {}).get("completed") or 0),
        }

    async def add_force_send_audit(
        self, week_id: str, user_id: int, action: str, initiated_at: datetime
    ) -> None:
        await self.db.execute_or_raise(
            """
            INSERT INTO events_force_send_audit
                (week_id, initiated_by, action, initiated_at)
            VALUES (%s, %s, %s, %s)
            """,
            (week_id, str(user_id), action, _db_datetime(initiated_at)),
        )

    async def count_claims(self, week_id: str) -> int:
        row = await self.db.fetch_one(
            """
            SELECT COUNT(*) AS count
            FROM events_weekly_claims c
            JOIN events_weekly_events e
              ON e.week_id = c.week_id AND e.event_id = c.event_id
            WHERE c.week_id = %s AND e.is_active = 1
              AND c.claim_status = 'claimed'
              AND c.active_claim >= 1
            """,
            (week_id,),
        )
        return int((row or {}).get("count") or 0)


def _check_saved_item_kind(kind: str) -> None:
    if kind not in _SAVED_ITEM_KINDS:
        raise ValueError(f"Unknown kind of saved item: {kind!r}.")


def _check_saved_item_status(status: str) -> None:
    # recover_interrupted_blank_schedule_reminders changes "sending" on every start.
    if not status or len(status) > 16 or status == "sending":
        raise ValueError(f"A saved item can't have the status {status!r}.")


def _saved_item_key(
    kind: str, week_id: str, event_id: str, member_id: Optional[int]
) -> str:
    """A key that fits in the 10 characters of week_id."""
    _check_saved_item_kind(kind)
    identity = f"{week_id}|{event_id}|{member_id or ''}"
    return kind + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:9]


def _saved_item_json(item: SavedItem) -> str:
    return json.dumps(
        {
            "week_id": item.week_id,
            "event_id": item.event_id,
            "member_id": item.member_id,
            "data": item.data,
        },
        ensure_ascii=False,
    )


def _saved_item(row: Dict) -> SavedItem:
    saved = json.loads(row["last_error"])
    return SavedItem(
        key=row["week_id"],
        kind=row["week_id"][0],
        week_id=saved["week_id"],
        event_id=saved["event_id"],
        member_id=saved["member_id"],
        status=row["status"],
        data=saved["data"],
        version=row["lease_token"],
    )


def _db_datetime(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value
