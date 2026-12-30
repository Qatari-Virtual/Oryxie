import asyncio
from dataclasses import replace
import logging
import hashlib
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Dict, Iterable, List, Optional

import discord

from api.google_sheets_events import GoogleSheetsEventsClient
from database.events_model import SCHEDULED_ANNOUNCEMENT
from services.events.config import EventsConfig
from services.events.formatting import (
    build_announcement_reminder,
    build_claim_cancellation_parts,
    build_claim_notification_embed,
    build_claim_notification_mentions,
    build_missing_time_request_parts,
    build_reminder_content,
    build_schedule_tip,
    build_unclaimed_event_ping,
    clean_claimant_name as _clean_claimant_name,
    event_from_record as _event_from_record,
    event_record_date as _event_record_date,
    hidden_message_marker as _hidden_message_marker,
    lead_name,
    hidden_text_marker as _hidden_text_marker,
    announcement_event_lead as _announcement_event_lead,
    is_announcement_reminder,
    is_unclaimed_event_ping,
    replace_announcement_event as _replace_announcement_event,
)
from services.events.parser import (
    Event,
    MissingMonthTabsError,
    active_week_start,
    build_announcement,
    display_event_time,
    event_departure_datetime,
    join_leads,
    keep_event_ids,
    monday_of_week,
    names_only_leads,
    normalize_zulu_time,
    parse_sheet_tabs,
    thread_title,
    time_for_claim,
    utc_now,
    week_identifier,
)
from services.events.hosts import EventHosts
from services.events.scheduled_announcements import (
    CANCELLED,
    CANCELLING,
    SCHEDULED,
)

logger = logging.getLogger(__name__)
_DELETED_REPLACEMENT_IN_PROGRESS = (
    "deleted_announcement_replacement_in_progress"
)
_THREAD_REFERENCE_PREFIX = "Weekly discussion: "
# The week_id column of these reminders holds 10 characters, and "2026-W53" takes 8.
_REMINDER_STAGE_KEYS = {"24h": "A", "12h": "B", "1h": "C"}
_UNCLAIMED_PING_BEFORE = timedelta(hours=30)
# For events without a departure time
_ASSUMED_DEPARTURE = time(18, 0)
# The weekly announcement pings the same roles, so give people time to claim first.
_UNCLAIMED_PING_AFTER_PUBLISHING = timedelta(hours=1)
_ANNOUNCE_BEFORE = timedelta(hours=24)


class SavedAnnouncementLookupError(RuntimeError):
    """Raised when a published announcement cannot be safely verified."""


class SavedAnnouncementNotFoundError(SavedAnnouncementLookupError):
    """Raised only when Discord confirms the saved announcement is deleted."""


class SavedMessageMismatchError(RuntimeError):
    """Raised when a saved message exists but isn't the one the bot expects."""


class ClaimNotificationResult(str, Enum):
    DELIVERED = "delivered"
    ALREADY_DELIVERED = "already_delivered"
    QUEUED_FOR_RETRY = "queued_for_retry"
    FAILED = "failed"
    STATE_CHANGED = "state_changed"


class EventsService:
    """Coordinates event snapshots, weekly Discord posts, and reminders."""

    def __init__(self, bot, events_model, config: Optional[EventsConfig] = None):
        self.bot = bot
        self.model = events_model
        self.config = config or EventsConfig.from_env()
        self.sheets = GoogleSheetsEventsClient(
            self.config.sheet_id,
            self.config.service_account_file,
        )
        self._thread_notification_locks: dict[str, asyncio.Lock] = {}
        self._claim_delivery_locks: dict[int, asyncio.Lock] = {}
        self._announcement_lead_locks: dict[str, asyncio.Lock] = {}
        self._last_sent_claim_notification_audit: Optional[datetime] = None
        self._sync_backoff: dict[tuple[str, str], tuple[int, datetime]] = {}
        self._cancellation_backoff: dict[int, tuple[int, datetime]] = {}
        self._active_claim_sends: set[int] = set()
        self._unverifiable_claims: set[int] = set()
        self._sending_claim_seen_at: dict[int, datetime] = {}
        self._sent_saturday_reminders: set[str] = set()
        self._announcement_reminders_sent: set[tuple[int, date]] = set()
        self._announcement_reminder_retry_at: dict[int, datetime] = {}
        self._unclaimed_events_done: set[tuple[str, str, date]] = set()
        self._unclaimed_ping_retry_at: dict[tuple[str, str, date], datetime] = {}

    async def initialize(self) -> None:
        self.config.validate()
        await self.model.ensure_tables()
        await self.model.recover_interrupted_blank_schedule_reminders()
        await self.model.recover_stale_publications()
        await self.model.recover_stale_threads()
        await self.model.recover_interrupted_reminders()
        await self.model.recover_interrupted_claim_notifications()
        for publication in await self.model.weeks_missing_threads():
            await self.ensure_week_thread(publication)
        await self.reconcile_claim_synchronization()

    async def close(self) -> None:
        await self.sheets.close()

    async def fetch_week_events(self, week_start: date) -> tuple[list[Event], datetime]:
        tabs = await self.sheets.fetch_week_tabs(week_start)
        events = parse_sheet_tabs(tabs, week_start, self.config.column_map)
        return events, utc_now()

    async def _fetch_events_to_save(
        self, week_start: date
    ) -> tuple[list[Event], datetime]:
        """Fetch the week from the sheet, with the IDs its events already have."""
        events, synced_at = await self.fetch_week_events(week_start)
        week_id = week_identifier(week_start)
        saved = await self.model.get_week_events(week_id, active_only=False)
        events = keep_event_ids(events, saved)
        kept = {event.event_id for event in events}
        for claim in await self.model.active_week_claims(week_id):
            if claim["event_id"] not in kept:
                logger.warning(
                    "Claim %s will be cancelled, because %s is no longer in the "
                    "sheet for %s.",
                    claim["id"],
                    claim["event_name"],
                    week_id,
                )
        return events, synced_at

    async def _fetch_week_events_for_reminder(
        self, week_start: date
    ) -> tuple[list[Event], Optional[str]]:
        """Fetch upcoming week events, treating missing month tabs as a reminder trigger."""
        try:
            events, _ = await self.fetch_week_events(week_start)
            return events, None
        except MissingMonthTabsError as exc:
            return [], str(exc)

    async def send_blank_schedule_reminder_if_due(
        self, now: Optional[datetime] = None
    ) -> bool:
        now = _as_utc(now or utc_now())
        week_start = monday_of_week(now.date()) + timedelta(days=7)
        check_at = datetime.combine(
            week_start - timedelta(days=2),
            time(11, 0),
            tzinfo=timezone.utc,
        )
        announcement_at = datetime.combine(
            week_start - timedelta(days=1),
            time(16, 0),
            tzinfo=timezone.utc,
        )
        if now < check_at or now >= announcement_at:
            return False

        role_ids = (
            self.config.cmo_role_id,
            self.config.marketing_manager_role_id,
        )
        if not all(role_ids):
            missing = []
            if not self.config.cmo_role_id:
                missing.append("CMO_ROLE_ID")
            if not self.config.marketing_manager_role_id:
                missing.append("MARKETING_MANAGER_ROLE_ID")
            if not missing:
                missing.append(
                    "distinct CMO and Marketing Manager notification role IDs"
                )
            logger.error(
                "Blank-schedule reminders require configured role IDs: %s.",
                ", ".join(missing),
            )
            return False

        week_id = week_identifier(week_start)
        lease_token = await self.model.try_begin_blank_schedule_reminder(
            week_id, week_start, now
        )
        if not lease_token:
            return False

        try:
            events, missing_tabs_error = await self._fetch_week_events_for_reminder(
                week_start
            )
        except Exception as exc:
            await self.model.mark_blank_schedule_reminder_pending(
                week_id, lease_token, str(exc)
            )
            logger.exception(
                "Could not check the Google Sheets schedule for %s; it will be retried.",
                week_id,
            )
            return False

        if events:
            await self.model.mark_blank_schedule_reminder_not_needed(
                week_id, lease_token
            )
            return False

        channel = await self._staff_reminder_channel()
        if channel is None:
            await self.model.mark_blank_schedule_reminder_pending(
                week_id, lease_token, "The configured activity/staff reminder channel is unavailable."
            )
            logger.error(
                "Cannot send the blank-schedule reminder for %s: "
                "the activity/staff reminder channel is unavailable.",
                week_id,
            )
            return False

        if not await self.model.try_start_blank_schedule_reminder_delivery(
            week_id, lease_token
        ):
            return False

        announcement_timestamp = int(announcement_at.timestamp())
        content = (
            "🚨 **WEEKLY EVENTS SCHEDULE REMINDER** 🚨\n\n"
            f"<@&{role_ids[0]}> <@&{role_ids[1]}>\n\n"
            "The event schedule for the upcoming week is currently blank!\n\n"
            "Could the CMO and Marketing Manager please fill in the Google "
            "Sheets before the weekly announcement?\n\n"
            f"📢 **Automatic announcement:** "
            f"<t:{announcement_timestamp}:F>\n\n"
            f"⏳ **Time remaining:** <t:{announcement_timestamp}:R>\n\n"
            "Thank you!"
        )
        if missing_tabs_error:
            content += f"\n\n⚠️ **Note:** {missing_tabs_error}"
        allowed_mentions = discord.AllowedMentions(
            roles=[discord.Object(id=role_id) for role_id in role_ids],
            users=False,
            everyone=False,
            replied_user=False,
        )
        try:
            message = await channel.send(
                content,
                allowed_mentions=allowed_mentions,
            )
            marked_sent = await self.model.mark_blank_schedule_reminder_sent(
                week_id, lease_token, message.id
            )
            if not marked_sent:
                raise RuntimeError(
                    "The blank-schedule reminder was sent but its state "
                    "could not be recorded."
                )
        except Exception as exc:
            await self.model.mark_blank_schedule_reminder_unknown(
                week_id, lease_token, str(exc)
            )
            logger.exception(
                "Delivery of the blank-schedule reminder for %s is uncertain; "
                "it will not be retried automatically.",
                week_id,
            )
            return False
        return True

    async def send_saturday_publication_reminder_if_due(
        self, now: Optional[datetime] = None
    ) -> bool:
        """Send 24h, 12h, and urgent 1h reminders only if the upcoming week's sheet is still blank."""
        now = _as_utc(now or utc_now())
        week_start = monday_of_week(now.date()) + timedelta(days=7)
        announcement_at = datetime.combine(
            week_start - timedelta(days=1),
            time(16, 0),
            tzinfo=timezone.utc,
        )
        t_24h = announcement_at - timedelta(hours=24)
        t_12h = announcement_at - timedelta(hours=12)
        t_1h = announcement_at - timedelta(hours=1)

        if now < t_24h or now >= announcement_at:
            return False

        if now < t_12h:
            stage = "24h"
        elif now < t_1h:
            stage = "12h"
        else:
            stage = "1h"

        week_id = week_identifier(week_start)
        stage_key = f"{week_id}:{_REMINDER_STAGE_KEYS[stage]}"
        if stage_key in self._sent_saturday_reminders:
            return False

        lease_token = await self.model.try_begin_blank_schedule_reminder(
            stage_key, week_start, now
        )
        if not lease_token:
            self._sent_saturday_reminders.add(stage_key)
            return False

        try:
            events, missing_tabs_error = await self._fetch_week_events_for_reminder(
                week_start
            )
        except Exception as exc:
            await self.model.mark_blank_schedule_reminder_pending(
                stage_key, lease_token, str(exc)
            )
            logger.exception(
                "Could not check the Google Sheets schedule for %s (%s reminder); it will be retried.",
                week_id,
                stage,
            )
            return False

        if events:
            await self.model.mark_blank_schedule_reminder_not_needed(
                stage_key, lease_token
            )
            self._sent_saturday_reminders.add(stage_key)
            return False

        role_ids = tuple(
            dict.fromkeys(
                role_id
                for role_id in (
                    self.config.cmo_role_id,
                    self.config.marketing_manager_role_id,
                )
                if role_id
            )
        )
        if not role_ids:
            await self.model.mark_blank_schedule_reminder_pending(
                stage_key,
                lease_token,
                "Weekly reminders require configured CMO/Marketing Manager role IDs.",
            )
            logger.error(
                "Weekly %s reminders require configured CMO/Marketing Manager role IDs.",
                stage,
            )
            return False

        channel = await self._staff_reminder_channel()
        if channel is None:
            await self.model.mark_blank_schedule_reminder_pending(
                stage_key,
                lease_token,
                "The configured activity/staff reminder channel is unavailable.",
            )
            logger.error(
                "Cannot send the %s reminder for %s: "
                "the activity/staff reminder channel is unavailable.",
                stage,
                week_id,
            )
            return False

        if not await self.model.try_start_blank_schedule_reminder_delivery(
            stage_key, lease_token
        ):
            return False

        announcement_timestamp = int(announcement_at.timestamp())
        mentions = " ".join(f"<@&{role_id}>" for role_id in role_ids)
        if stage == "24h":
            content = (
                "⏰ **WEEKLY EVENTS 24-HOUR REMINDER** ⏰\n\n"
                f"{mentions}\n\n"
                "This is a 24-hour reminder before the weekly events schedule is "
                "automatically published.\n\n"
                f"📢 **Automatic announcement:** "
                f"<t:{announcement_timestamp}:F>\n\n"
                f"⏳ **Time remaining:** <t:{announcement_timestamp}:R>\n\n"
                "Please ensure the Google Sheet is up to date."
            )
        elif stage == "12h":
            content = (
                "⏰ **WEEKLY EVENTS 12-HOUR REMINDER** ⏰\n\n"
                f"{mentions}\n\n"
                "The Google Sheet for the upcoming week's events is still not updated, "
                "and there are **12 hours** remaining before automatic publication.\n\n"
                f"📢 **Automatic announcement:** "
                f"<t:{announcement_timestamp}:F>\n\n"
                f"⏳ **Time remaining:** <t:{announcement_timestamp}:R>\n\n"
                "Please update the Google Sheet as soon as possible."
            )
        else:
            content = (
                "🚨 **URGENT: WEEKLY EVENTS 1-HOUR REMINDER** 🚨\n\n"
                f"{mentions}\n\n"
                "**Hurry!** Less than **1 hour** remains before the weekly events schedule "
                "is automatically published, and the Google Sheet is still empty!\n\n"
                f"📢 **Automatic announcement:** "
                f"<t:{announcement_timestamp}:F>\n\n"
                f"⏳ **Time remaining:** <t:{announcement_timestamp}:R>\n\n"
                "Please fill in the Google Sheet immediately!"
            )

        if missing_tabs_error:
            content += f"\n\n⚠️ **Note:** {missing_tabs_error}"

        allowed_mentions = discord.AllowedMentions(
            roles=[discord.Object(id=role_id) for role_id in role_ids],
            users=False,
            everyone=False,
            replied_user=False,
        )
        try:
            message = await channel.send(content, allowed_mentions=allowed_mentions)
            marked_sent = await self.model.mark_blank_schedule_reminder_sent(
                stage_key, lease_token, message.id
            )
            if not marked_sent:
                raise RuntimeError(
                    "The weekly publication reminder was sent but its state "
                    "could not be recorded."
                )
        except Exception as exc:
            await self.model.mark_blank_schedule_reminder_unknown(
                stage_key, lease_token, str(exc)
            )
            logger.exception(
                "Delivery of the %s reminder for %s is uncertain; "
                "it will not be retried automatically.",
                stage,
                week_id,
            )
            return False

        if len(self._sent_saturday_reminders) >= 48:
            self._sent_saturday_reminders.clear()
        self._sent_saturday_reminders.add(stage_key)
        return True

    async def publish_automatic(
        self, week_start: date, *, allow_cached_on_sheet_error: bool = True
    ) -> bool:
        week_id = week_identifier(week_start)
        existing = await self.model.get_week(week_id)
        if existing and existing.get("status") == "published":
            await self.ensure_week_thread(existing)
            return False

        channel = await self._announcement_channel()
        if channel is None:
            await self.model.ensure_week(
                week_id, week_start, self.config.announcement_channel_id
            )
            await self.model.mark_publication_failed(
                week_id, "Configured announcement channel could not be fetched."
            )
            raise RuntimeError("The configured event announcement channel was not found.")

        if existing and existing.get("status") == "publishing":
            recovered = await self._recover_existing_announcement(
                channel, week_start, week_id
            )
            if recovered:
                await self.ensure_week_thread(recovered)
                return False
            await self.model.recover_stale_publications()
            existing = await self.model.get_week(week_id)
            if existing and existing.get("status") == "publishing":
                return False

        if not await self.model.try_begin_publication(
            week_id, week_start, self.config.announcement_channel_id
        ):
            return False

        try:
            try:
                events, synced_at = await self._fetch_events_to_save(week_start)
            except Exception:
                if not allow_cached_on_sheet_error:
                    raise
                publication = await self.model.get_week(week_id)
                if not publication or not publication.get("google_sync_at"):
                    raise
                cached_rows = await self.model.get_week_events(week_id)
                events = [_event_from_record(row) for row in cached_rows]
                synced_at = _as_utc(publication["google_sync_at"])
                logger.warning(
                    "Using the last successful event snapshot for %s because "
                    "Google Sheets is unavailable.",
                    week_id,
                )
            await self.model.save_week_events(
                week_id, [event.to_record() for event in events], synced_at
            )
            recovered = await self._recover_existing_announcement(
                channel, week_start, week_id, synced_at, len(events)
            )
            if recovered:
                await self.ensure_week_thread(recovered)
                return True

            content = build_announcement(
                events,
                week_start,
                self.config.coordinator_role_id,
                self.config.leader_role_id,
            )
            allowed_mentions = self._announcement_mentions()
            message = await channel.send(
                content,
                allowed_mentions=allowed_mentions,
            )
            published_at = utc_now()
            await self.model.mark_published(
                week_id,
                self.config.announcement_channel_id,
                message.id,
                published_at,
                coordinator_pinged=bool(self.config.coordinator_role_id),
                leader_pinged=bool(self.config.leader_role_id),
                google_sync_at=synced_at,
                event_count=len(events),
            )
            publication = await self.model.get_week(week_id)
            await self.ensure_week_thread(publication, message=message)
            return True
        except Exception as exc:
            await self.model.mark_publication_failed(week_id, str(exc))
            logger.exception("Could not publish weekly events for %s.", week_id)
            raise

    async def force_send(
        self,
        week_start: date,
        actor_id: int,
        *,
        republish: bool = False,
        replace_deleted: bool = False,
    ) -> str:
        week_id = week_identifier(week_start)
        existing = await self.model.get_week(week_id)
        if (
            existing
            and existing.get("status") == "publishing"
            and replace_deleted
            and existing.get("last_error") == _DELETED_REPLACEMENT_IN_PROGRESS
        ):
            channel = await self._verified_announcement_channel(existing)
            try:
                await self._fetch_announcement_message(channel, existing)
            except SavedAnnouncementNotFoundError:
                recovered = await self._recover_existing_announcement(
                    channel,
                    week_start,
                    week_id,
                    existing.get("google_sync_at"),
                    existing.get("event_count", 0),
                )
                if recovered:
                    await self.ensure_week_thread(recovered)
                    return "replacement_recovered"
            return "publication_in_progress"

        if existing and existing.get("status") == "published":
            if not republish and not replace_deleted:
                return "already_published"
            await self.model.add_force_send_audit(
                week_id,
                actor_id,
                "replace_deleted_attempt"
                if replace_deleted and not republish
                else "republish",
                utc_now(),
            )
            channel = await self._verified_announcement_channel(existing)
            try:
                message = await self._fetch_announcement_message(
                    channel, existing
                )
            except SavedAnnouncementNotFoundError:
                if not replace_deleted:
                    raise
                events, synced_at = await self._fetch_events_to_save(week_start)
                active_claims = await self.model.active_week_claims(week_id)
                announcement_events, claimant_ids = (
                    self._events_with_claim_mentions(events, active_claims)
                )
                content = build_announcement(
                    announcement_events,
                    week_start,
                    self.config.coordinator_role_id,
                    self.config.leader_role_id,
                )
                if not await self.model.try_begin_deleted_announcement_replacement(
                    week_id,
                    self.config.announcement_channel_id,
                    int(existing["message_id"]),
                ):
                    return "publication_in_progress"
                recovered = await self._recover_existing_announcement(
                    channel, week_start, week_id, synced_at, len(events)
                )
                if recovered:
                    publication = recovered
                else:
                    message = await channel.send(
                        content,
                        allowed_mentions=self._announcement_mentions(
                            user_ids=claimant_ids
                        ),
                    )
                    await self.model.mark_published(
                        week_id,
                        self.config.announcement_channel_id,
                        message.id,
                        utc_now(),
                        coordinator_pinged=bool(
                            self.config.coordinator_role_id
                        ),
                        leader_pinged=bool(self.config.leader_role_id),
                        google_sync_at=synced_at,
                        event_count=len(events),
                    )
                    publication = await self.model.get_week(week_id)
                await self.model.save_week_events(
                    week_id, [event.to_record() for event in events], synced_at
                )
                await self.reconcile_claims_after_republish(week_id, events)
                await self.model.update_published_snapshot(
                    week_id, synced_at, len(events)
                )
                await self.ensure_week_thread(
                    publication,
                    message=message if not recovered else None,
                )
                return "replacement_recovered" if recovered else "replaced_deleted"

            if not republish:
                return "already_published"
            events, synced_at = await self._fetch_events_to_save(week_start)
            active_claims = await self.model.active_week_claims(week_id)
            announcement_events, claimant_ids = (
                self._events_with_claim_mentions(events, active_claims)
            )
            content = build_announcement(
                announcement_events,
                week_start,
                self.config.coordinator_role_id,
                self.config.leader_role_id,
            )
            edit_mentions = (
                discord.AllowedMentions(
                    users=[discord.Object(id=uid) for uid in claimant_ids],
                    roles=False,
                    everyone=False,
                    replied_user=False,
                )
                if claimant_ids
                else discord.AllowedMentions.none()
            )
            message = await message.edit(
                content=content,
                allowed_mentions=edit_mentions,
            )
            synced_at = utc_now()
            await self.model.save_week_events(
                week_id, [event.to_record() for event in events], synced_at
            )
            await self.reconcile_claims_after_republish(week_id, events)
            await self.model.update_published_snapshot(week_id, synced_at, len(events))
            await self.ensure_week_thread(existing, message=message)
            return "republished"

        if existing and existing.get("status") == "publishing":
            return "publication_in_progress"

        await self.model.add_force_send_audit(
            week_id, actor_id, "force_send", utc_now()
        )
        sent = await self.publish_automatic(
            week_start, allow_cached_on_sheet_error=False
        )
        return "published" if sent else "already_published"

    async def ensure_week_thread(
        self, publication: Optional[Dict], message=None
    ) -> Optional[discord.Thread]:
        if not publication or publication.get("status") != "published":
            return None
        saved_thread_id = publication.get("thread_id")
        if saved_thread_id:
            cached = self.bot.get_channel(int(saved_thread_id))
            if cached:
                await self._append_thread_reference(publication, cached, message)
                return cached
            try:
                thread = await self.bot.fetch_channel(int(saved_thread_id))
            except discord.NotFound:
                logger.warning(
                    "Saved weekly event thread %s no longer exists.",
                    saved_thread_id,
                )
                cleared = await self.model.clear_missing_thread(
                    publication["week_id"], int(saved_thread_id)
                )
                if not cleared:
                    refreshed = await self.model.get_week(publication["week_id"])
                    if refreshed and refreshed.get("thread_id"):
                        return await self.ensure_week_thread(
                            refreshed, message=message
                        )
                    if refreshed:
                        publication = refreshed
                publication = {
                    **publication,
                    "thread_id": None,
                    "thread_status": "failed",
                }
            else:
                await self._append_thread_reference(publication, thread, message)
                return thread

        if message is None:
            channel = await self._announcement_channel()
            if channel is None or not publication.get("message_id"):
                return None
            try:
                message = await channel.fetch_message(int(publication["message_id"]))
            except discord.NotFound:
                logger.error(
                    "Saved weekly event message %s no longer exists.",
                    publication.get("message_id"),
                )
                return None
        existing_thread = getattr(message, "thread", None)
        if existing_thread is not None:
            thread = existing_thread
        else:
            if not await self.model.try_begin_thread(publication["week_id"]):
                refreshed = await self.model.get_week(publication["week_id"])
                if refreshed and refreshed.get("thread_id"):
                    return await self.ensure_week_thread(
                        refreshed, message=message
                    )
                return None
            week_start = publication["week_start"]
            if isinstance(week_start, datetime):
                week_start = week_start.date()
            try:
                thread = await message.create_thread(name=thread_title(week_start))
            except (discord.Forbidden, discord.HTTPException) as exc:
                await self.model.set_thread_error(
                    publication["week_id"], str(exc)
                )
                logger.exception(
                    "Could not create weekly event thread for %s.",
                    publication["week_id"],
                )
                return None

            role_mentions = " ".join(
                f"<@&{role_id}>"
                for role_id in dict.fromkeys(
                    rid
                    for rid in (
                        self.config.coordinator_role_id,
                        self.config.leader_role_id,
                    )
                    if rid
                )
            )
            if role_mentions:
                try:
                    await thread.send(
                        f"{role_mentions} Weekly events thread is open for claims and coordination.",
                        allowed_mentions=self._announcement_mentions(),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    logger.warning(
                        "Could not ping Event Coordinator/Leader in thread %s for %s.",
                        thread.id,
                        publication["week_id"],
                    )
        await self.model.set_thread(publication["week_id"], thread.id)
        await self._append_thread_reference(publication, thread, message)
        return thread

    async def _append_thread_reference(
        self, publication: Dict, thread: discord.Thread, message=None
    ) -> None:
        if message is None:
            channel = await self._announcement_channel()
            if channel is None or not publication.get("message_id"):
                raise RuntimeError(
                    "The weekly announcement could not be retrieved to link its thread."
                )
            try:
                message = await channel.fetch_message(
                    int(publication["message_id"])
                )
            except discord.NotFound as exc:
                raise RuntimeError(
                    "The weekly announcement could not be found to link its thread."
                ) from exc

        reference = f"{_THREAD_REFERENCE_PREFIX}<#{thread.id}>"
        lines = (message.content or "").splitlines()
        reference_lines = [
            line for line in lines if line.startswith(_THREAD_REFERENCE_PREFIX)
        ]
        if reference_lines == [reference]:
            return

        content_lines = [
            line for line in lines if not line.startswith(_THREAD_REFERENCE_PREFIX)
        ]
        content = "\n".join(content_lines).rstrip()
        if content:
            content += "\n\n"
        content += reference
        await message.edit(
            content=content,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def repair_missing_threads(self) -> None:
        await self.model.recover_stale_threads()
        for publication in await self.model.weeks_missing_threads():
            await self.ensure_week_thread(publication)

    async def send_claim_notification(
        self, claim: Dict
    ) -> ClaimNotificationResult:
        claim_id = int(claim["id"])
        thread_id = str(claim.get("thread_id") or f"claim-{claim_id}")
        lock = self._thread_notification_locks.setdefault(
            thread_id, asyncio.Lock()
        )
        async with lock:
            self._active_claim_sends.add(claim_id)
            try:
                return await self._send_claim_notification_locked(claim)
            except SavedMessageMismatchError as exc:
                # Checking again gives the same answer, and posting again would
                # ping everyone twice. So report it once and leave it alone.
                if claim_id not in self._unverifiable_claims:
                    self._unverifiable_claims.add(claim_id)
                    logger.warning(
                        "Claim %s was announced, but its message can't be "
                        "verified and won't be checked again until a restart: %s",
                        claim_id,
                        exc,
                    )
                return ClaimNotificationResult.FAILED
            except Exception:
                logger.exception(
                    "Could not verify or deliver notification for claim %s.",
                    claim_id,
                )
                return ClaimNotificationResult.FAILED
            finally:
                self._active_claim_sends.discard(claim_id)
                self._sending_claim_seen_at.pop(claim_id, None)

    async def sync_claim_departure_time(self, claim_id: int) -> bool:
        """Show the saved time in the sheet, the announcement and every host's report."""
        claim = await self.model.get_claim_by_id(claim_id)
        if not self._claim_is_active(claim):
            return False
        synchronized = await self.sync_announcement_event_lead(
            claim["week_id"], str(claim["event_id"])
        )
        for host in await self.model.get_event_claims(
            claim["week_id"], str(claim["event_id"])
        ):
            if self._claim_is_active(host):
                updated = await self._update_claim_report(int(host["id"]))
                synchronized = synchronized and updated
        return synchronized

    async def _update_claim_report(self, claim_id: int) -> bool:
        claim = await self.model.get_claim_by_id(claim_id)
        if not self._claim_is_active(claim):
            return False
        if not claim.get("notification_message_id"):
            return claim.get("notification_status") != "sent"

        thread, thread_result = await self._current_claim_thread(claim)
        if thread_result is not None:
            return False
        embed = self._claim_notification_embed(claim)
        message = await self._fetch_saved_message(
            thread,
            claim["notification_message_id"],
            lambda saved: self._claim_embed_matches(saved, claim),
            "claim embed",
        )
        if message is None:
            message = await self._find_claim_notification(thread, claim)
        if message is None:
            return False
        if not await self.model.is_claim_active(claim_id):
            return False
        await message.edit(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    async def _send_claim_notification_locked(
        self, claim: Dict
    ) -> ClaimNotificationResult:
        claim_id = int(claim["id"])
        claim = await self.model.get_claim_by_id(claim_id)
        if not self._claim_is_active(claim):
            return ClaimNotificationResult.STATE_CHANGED

        thread, thread_result = await self._current_claim_thread(claim)
        if thread_result is not None:
            return thread_result

        status = claim.get("notification_status")
        if status == "sent":
            existing_parts = await self._find_existing_claim_notification_parts(
                thread, claim
            )
            if self._claim_notification_parts_complete(claim, existing_parts):
                return ClaimNotificationResult.ALREADY_DELIVERED

            expected_message_id = claim.get("notification_message_id")
            if not await self.model.try_requeue_missing_claim_notification(
                claim_id,
                str(expected_message_id) if expected_message_id else None,
            ):
                return await self._claim_notification_result_after_race(claim_id)

            claim = await self.model.get_claim_by_id(claim_id)
            if not self._claim_is_active(claim):
                return ClaimNotificationResult.STATE_CHANGED
            thread, thread_result = await self._current_claim_thread(claim)
            if thread_result is not None:
                return thread_result
            status = claim.get("notification_status")

        if status == "sending":
            return ClaimNotificationResult.STATE_CHANGED
        if status != "pending":
            return ClaimNotificationResult.FAILED
        if not await self.model.try_start_claim_notification(claim_id):
            return await self._claim_notification_result_after_race(claim_id)

        try:
            thread, thread_result = await self._current_claim_thread(claim)
            if thread_result is not None:
                if await self.model.mark_claim_notification_failed(
                    claim_id, "The publication thread changed before delivery."
                ):
                    return thread_result
                return await self._claim_notification_result_after_race(claim_id)

            mention_content, embed, allowed_mentions = (
                self._claim_notification_parts(claim)
            )
            (
                mention_message,
                embed_message,
                time_request_message_id,
            ) = await self._find_existing_claim_notification_parts(thread, claim)

            if mention_message is None and embed_message is None:
                if not await self.model.is_claim_active_for_notification(claim_id):
                    return ClaimNotificationResult.STATE_CHANGED
                combined_message = await thread.send(
                    content=mention_content,
                    embed=embed,
                    allowed_mentions=allowed_mentions,
                )
                mention_message = combined_message
                embed_message = combined_message
            elif mention_message is None:
                if not await self.model.is_claim_active_for_notification(claim_id):
                    return ClaimNotificationResult.STATE_CHANGED
                mention_message = await thread.send(
                    content=mention_content,
                    allowed_mentions=allowed_mentions,
                )
            elif embed_message is None:
                if not await self.model.is_claim_active_for_notification(claim_id):
                    return ClaimNotificationResult.STATE_CHANGED
                embed_message = await thread.send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

            await self.model.mark_claim_mention_sent(
                claim_id, mention_message.id
            )
            if not await self.model.is_claim_active_for_notification(claim_id):
                return ClaimNotificationResult.STATE_CHANGED

            if not claim.get("selected_time"):
                if time_request_message_id is None:
                    if not await self.model.is_claim_active_for_notification(
                        claim_id
                    ):
                        return ClaimNotificationResult.STATE_CHANGED
                    time_request, time_request_mentions = (
                        self._missing_time_request_parts(claim)
                    )
                    time_request_message = await thread.send(
                        content=time_request,
                        allowed_mentions=time_request_mentions,
                    )
                    time_request_message_id = time_request_message.id
                await self.model.mark_claim_time_request_sent(
                    claim_id, time_request_message_id
                )
            if await self.model.mark_claim_notified(
                claim_id, embed_message.id, time_request_message_id
            ):
                await self._send_tip_after_claim(claim_id)
                return ClaimNotificationResult.DELIVERED

            if await self.model.mark_claim_notification_failed(
                claim_id,
                "The claim changed before notification delivery was recorded.",
            ):
                return ClaimNotificationResult.QUEUED_FOR_RETRY
            return await self._claim_notification_result_after_race(claim_id)
        except Exception as exc:
            logger.exception(
                "Could not post claim notification for claim %s.", claim_id
            )
            try:
                queued = await self.model.mark_claim_notification_failed(
                    claim_id, str(exc)
                )
            except Exception:
                logger.exception(
                    "Could not queue claim notification retry for claim %s.",
                    claim_id,
                )
                return ClaimNotificationResult.FAILED
            if queued:
                return ClaimNotificationResult.QUEUED_FOR_RETRY
            return await self._claim_notification_result_after_race(claim_id)

    def _claim_is_active(self, claim: Optional[Dict]) -> bool:
        return bool(
            claim
            and claim.get("claim_status") == "claimed"
            and claim.get("active_claim")
        )

    async def _current_claim_thread(self, claim: Dict):
        publication = await self.model.get_week(str(claim["week_id"]))
        if not publication or publication.get("status") != "published":
            return None, ClaimNotificationResult.STATE_CHANGED
        current_thread_id = publication.get("thread_id")
        channel_id = publication.get("channel_id")
        if not current_thread_id or not channel_id:
            return None, ClaimNotificationResult.QUEUED_FOR_RETRY
        thread, thread_missing = await self._fetch_thread_with_status(
            str(current_thread_id)
        )
        if thread_missing:
            await self.model.clear_missing_thread(
                str(claim["week_id"]), int(current_thread_id)
            )
            return None, ClaimNotificationResult.QUEUED_FOR_RETRY
        if thread is None:
            return None, ClaimNotificationResult.QUEUED_FOR_RETRY
        if (
            not isinstance(thread, discord.Thread)
            or str(thread.id) != str(current_thread_id)
            or str(getattr(thread, "parent_id", "")) != str(channel_id)
        ):
            logger.error(
                "Publication %s points to unverified thread %s in parent %s.",
                claim["week_id"],
                current_thread_id,
                getattr(thread, "parent_id", None),
            )
            return None, ClaimNotificationResult.STATE_CHANGED

        try:
            announcement_channel = await self._verified_announcement_channel(
                publication
            )
            announcement = await self._fetch_announcement_message(
                announcement_channel, publication
            )
        except SavedAnnouncementLookupError as exc:
            logger.warning(
                "Could not verify the announcement that owns thread %s for "
                "week %s: %s",
                current_thread_id,
                claim["week_id"],
                exc,
            )
            return None, ClaimNotificationResult.QUEUED_FOR_RETRY
        announcement_thread = getattr(announcement, "thread", None)
        attached_matches = (
            isinstance(announcement_thread, discord.Thread)
            and str(announcement_thread.id) == str(current_thread_id)
        )
        bot_user = getattr(self.bot, "user", None)
        announcement_author_id = getattr(
            getattr(announcement, "author", None), "id", None
        )
        bot_authored = (
            bot_user is None
            or announcement_author_id == getattr(bot_user, "id", None)
        )
        expected_reference = f"{_THREAD_REFERENCE_PREFIX}<#{current_thread_id}>"
        referenced_in_announcement = (
            announcement_thread is None
            and bot_authored
            and any(
                line.strip() == expected_reference
                for line in (getattr(announcement, "content", None) or "").splitlines()
            )
        )
        if not attached_matches and not referenced_in_announcement:
            logger.warning(
                "Publication %s thread %s is not attached to its saved "
                "announcement %s; notifications remain pending.",
                claim["week_id"],
                current_thread_id,
                publication.get("message_id"),
            )
            return None, ClaimNotificationResult.QUEUED_FOR_RETRY

        previous_thread_id = claim.get("thread_id")
        if str(previous_thread_id or "") != str(current_thread_id):
            rebound = await self.model.rebind_claim_thread(
                int(claim["id"]),
                str(claim["week_id"]),
                str(previous_thread_id) if previous_thread_id else None,
                str(current_thread_id),
            )
            if not rebound:
                refreshed_claim = await self.model.get_claim_by_id(
                    int(claim["id"])
                )
                if (
                    not refreshed_claim
                    or str(refreshed_claim.get("thread_id") or "")
                    != str(current_thread_id)
                ):
                    return None, ClaimNotificationResult.STATE_CHANGED
            claim["thread_id"] = str(current_thread_id)

        latest_publication = await self.model.get_week(str(claim["week_id"]))
        if (
            not latest_publication
            or latest_publication.get("status") != "published"
            or str(latest_publication.get("thread_id") or "")
            != str(current_thread_id)
        ):
            return None, ClaimNotificationResult.STATE_CHANGED
        return thread, None

    async def _find_existing_claim_notification_parts(
        self, thread, claim: Dict
    ):
        mention_content, _, _ = self._claim_notification_parts(claim)
        saved_mention = await self._fetch_saved_message(
            thread,
            claim.get("notification_mention_message_id"),
            lambda message: self._claim_mention_matches(
                message, mention_content, claim
            ),
            "claim mention",
        )
        mention_message = (
            saved_mention
            if saved_mention is not None
            else await self._find_claim_mention(thread, mention_content, claim)
        )

        embed_message = None
        saved_embed_id = claim.get("notification_message_id")
        if saved_embed_id:
            if (
                mention_message is not None
                and str(mention_message.id) == str(saved_embed_id)
            ):
                if not self._claim_embed_matches(mention_message, claim):
                    raise RuntimeError(
                        f"Saved claim embed message {saved_embed_id} "
                        "does not match the expected bot message."
                    )
                embed_message = mention_message
            else:
                embed_message = await self._fetch_saved_message(
                    thread,
                    saved_embed_id,
                    lambda message: self._claim_embed_matches(message, claim),
                    "claim embed",
                )
        if (
            embed_message is None
            and mention_message is not None
            and self._claim_embed_matches(mention_message, claim)
        ):
            embed_message = mention_message
        if embed_message is None:
            embed_message = await self._find_claim_notification(thread, claim)
        if (
            mention_message is None
            and embed_message is not None
            and self._claim_mention_matches(
                embed_message, mention_content, claim
            )
        ):
            mention_message = embed_message

        time_request_message_id = None
        if not claim.get("selected_time"):
            time_request, _ = self._missing_time_request_parts(claim)
            saved_request = await self._fetch_saved_message(
                thread,
                claim.get("notification_time_request_message_id"),
                lambda message: self._time_request_matches(
                    message, time_request, claim
                ),
                "missing-time request",
            )
            time_request_message_id = (
                saved_request.id
                if saved_request is not None
                else await self._find_bot_message(thread, time_request)
            )
        return mention_message, embed_message, time_request_message_id

    def _claim_notification_parts_complete(self, claim: Dict, parts) -> bool:
        mention_message, embed_message, time_request_message_id = parts
        return bool(
            mention_message is not None
            and embed_message is not None
            and (claim.get("selected_time") or time_request_message_id is not None)
        )

    async def _claim_notification_result_after_race(
        self, claim_id: int
    ) -> ClaimNotificationResult:
        claim = await self.model.get_claim_by_id(claim_id)
        if not self._claim_is_active(claim):
            return ClaimNotificationResult.STATE_CHANGED
        status = claim.get("notification_status")
        if status == "pending":
            return ClaimNotificationResult.QUEUED_FOR_RETRY
        if status == "sending":
            return ClaimNotificationResult.STATE_CHANGED
        if status == "sent":
            thread, thread_result = await self._current_claim_thread(claim)
            if thread_result is not None:
                return thread_result
            parts = await self._find_existing_claim_notification_parts(
                thread, claim
            )
            if self._claim_notification_parts_complete(claim, parts):
                return ClaimNotificationResult.ALREADY_DELIVERED
            return ClaimNotificationResult.STATE_CHANGED
        return ClaimNotificationResult.FAILED

    async def deliver_pending_claim_notifications(self) -> None:
        now = utc_now()
        try:
            sending_claims = await self.model.sending_claim_notification_ids()
        except Exception:
            logger.exception(
                "Could not check in-progress claim notifications for recovery."
            )
            sending_claims = []
        active_sending_ids = set()
        for record in sending_claims:
            claim_id = int(record["id"])
            active_sending_ids.add(claim_id)
            if claim_id in self._active_claim_sends:
                self._sending_claim_seen_at.pop(claim_id, None)
                continue
            first_seen = self._sending_claim_seen_at.setdefault(claim_id, now)
            if now - first_seen >= timedelta(minutes=3):
                if await self.model.recover_stale_claim_notification(claim_id):
                    self._sending_claim_seen_at.pop(claim_id, None)
                    logger.warning(
                        "Recovered stale 'sending' claim notification %s "
                        "back to 'pending'.",
                        claim_id,
                    )
        for stale_id in list(self._sending_claim_seen_at):
            if stale_id not in active_sending_ids:
                self._sending_claim_seen_at.pop(stale_id, None)

        if (
            self._last_sent_claim_notification_audit is None
            or now - self._last_sent_claim_notification_audit
            >= timedelta(minutes=5)
        ):
            try:
                sent_claims = await self.model.sent_claim_notification_ids()
            except Exception:
                logger.exception(
                    "Could not load sent claim notifications for verification."
                )
                sent_claims = None
            if sent_claims is not None:
                self._last_sent_claim_notification_audit = now
            for record in sent_claims or []:
                claim_id = int(record["id"])
                if claim_id in self._unverifiable_claims:
                    continue
                try:
                    claim = await self.model.get_claim_by_id(claim_id)
                    if claim:
                        result = await self.send_claim_notification(claim)
                        if claim_id in self._unverifiable_claims:
                            continue
                        if result not in (
                            ClaimNotificationResult.ALREADY_DELIVERED,
                            ClaimNotificationResult.DELIVERED,
                        ):
                            logger.warning(
                                "Sent claim notification %s needs attention: %s.",
                                claim_id,
                                result.value,
                            )
                        elif claim.get("selected_time") and claim.get(
                            "notification_message_id"
                        ):
                            await self._reconcile_claim_embed_time_if_stale(
                                claim
                            )
                except Exception:
                    logger.exception(
                        "Could not verify sent claim notification %s.",
                        claim_id,
                    )

        for claim in await self.model.pending_claim_notifications():
            if not await self.sync_announcement_event_lead(
                claim["week_id"], str(claim["event_id"])
            ):
                logger.warning(
                    "Could not synchronize the announcement Lead field for "
                    "pending claim %s.",
                    claim["id"],
                )
            result = await self.send_claim_notification(claim)
            if result not in (
                ClaimNotificationResult.DELIVERED,
                ClaimNotificationResult.ALREADY_DELIVERED,
            ):
                logger.warning(
                    "Claim notification %s was not confirmed: %s.",
                    claim["id"],
                    result.value,
                )
        for claim in await self.model.pending_claim_cancellations():
            claim_id = int(claim["id"])
            backoff = self._cancellation_backoff.get(claim_id)
            if backoff is not None and now < backoff[1]:
                continue
            if not await self.sync_announcement_event_lead(
                claim["week_id"], str(claim["event_id"])
            ):
                logger.warning(
                    "Could not clear the announcement Lead field for "
                    "cancelled claim %s.",
                    claim_id,
                )
            try:
                delivered = await self.send_claim_cancellation_notification(
                    claim
                )
                if not delivered:
                    failures = (backoff[0] + 1) if backoff else 1
                    delay_seconds = min(900, 60 * (2 ** min(failures - 1, 4)))
                    self._cancellation_backoff[claim_id] = (
                        failures,
                        now + timedelta(seconds=delay_seconds),
                    )
                    logger.warning(
                        "Claim cancellation notice for claim %s remains pending "
                        "(next retry in %ss).",
                        claim_id,
                        delay_seconds,
                    )
                else:
                    self._cancellation_backoff.pop(claim_id, None)
            except Exception:
                failures = (backoff[0] + 1) if backoff else 1
                delay_seconds = min(900, 60 * (2 ** min(failures - 1, 4)))
                self._cancellation_backoff[claim_id] = (
                    failures,
                    now + timedelta(seconds=delay_seconds),
                )
                logger.exception(
                    "A pending claim cancellation notice will be retried for claim %s.",
                    claim_id,
                )

    async def send_claim_cancellation_notification(self, claim: Dict) -> bool:
        claim_id = int(claim["id"])
        thread, thread_result = await self._current_claim_thread(claim)
        if thread_result is not None:
            await self.model.record_claim_cancellation_thread_issue(
                claim_id,
                "The saved claim thread could not be reconciled with the "
                "published week's verified discussion thread.",
            )
            logger.warning(
                "Claim cancellation %s remains pending until its weekly thread "
                "is verified: %s.",
                claim_id,
                thread_result.value,
            )
            return False
        if not await self.model.try_start_claim_cancellation(claim_id):
            return False
        try:
            thread, thread_result = await self._current_claim_thread(claim)
            if thread_result is not None:
                await self.model.mark_claim_cancellation_failed(
                    claim_id,
                    "The publication thread changed before cancellation delivery.",
                )
                return False
            content, allowed_mentions = self._claim_cancellation_parts(claim)
            saved_message = await self._fetch_saved_message(
                thread,
                claim.get("cancellation_message_id"),
                lambda message: message.content == content,
                "claim cancellation",
            )
            message_id = (
                saved_message.id
                if saved_message is not None
                else await self._find_bot_message(thread, content)
            )
            if message_id is None:
                message = await thread.send(
                    content=content,
                    allowed_mentions=allowed_mentions,
                )
                message_id = message.id
            await self.model.mark_claim_cancellation_sent(claim_id, message_id)
            return True
        except Exception as exc:
            await self.model.mark_claim_cancellation_failed(claim_id, str(exc))
            logger.exception(
                "Could not post cancellation notice for claim %s.", claim_id
            )
            raise

    async def cancel_claim(
        self,
        claim_id: int,
        actor: discord.Member,
        cancelled_at: datetime,
    ) -> bool:
        actor_id = getattr(actor, "id", None)
        if actor_id is None:
            return False
        actor_role_ids = {
            getattr(role, "id", None)
            for role in getattr(actor, "roles", ())
        }
        allow_any_claim = bool(
            self.config.cancel_any_claim_role_ids & actor_role_ids
        )
        lock = self._claim_delivery_locks.setdefault(
            claim_id, asyncio.Lock()
        )
        async with lock:
            claim = await self.model.get_claim_by_id(claim_id)
            if not self._claim_is_active(claim):
                return False
            if str(claim.get("claimed_by")) != str(actor_id) and not allow_any_claim:
                return False
            return await self.model.cancel_claim(
                claim_id,
                actor_id,
                cancelled_at,
                allow_any_claim=allow_any_claim,
            )

    async def _reconcile_claim_embed_time_if_stale(self, claim: Dict) -> None:
        selected_time = claim.get("selected_time")
        if not selected_time:
            return
        thread, thread_result = await self._current_claim_thread(claim)
        if thread_result is not None or thread is None:
            return
        message = await self._fetch_saved_message(
            thread,
            claim.get("notification_message_id"),
            lambda saved: self._claim_embed_matches(saved, claim),
            "claim embed",
        )
        if message is None or not message.embeds:
            return
        expected_display = display_event_time(str(selected_time))[:1024]
        actual_fields = {
            field.name: field.value for field in message.embeds[0].fields
        }
        if actual_fields.get("Departure time") != expected_display:
            await self.sync_claim_departure_time(int(claim["id"]))

    async def sync_announcement_event_lead(
        self,
        week_id: str,
        event_id: str,
        *,
        claimant_name: Optional[str] = None,
        claimant_id: Optional[int] = None,
    ) -> bool:
        lock = self._announcement_lead_locks.setdefault(
            week_id, asyncio.Lock()
        )
        async with lock:
            try:
                if not await self.model.is_claim_sync_pending(
                    week_id, event_id
                ):
                    return True
                publication = await self.model.get_week(week_id)
                if (
                    not publication
                    or publication.get("status") != "published"
                    or str(publication.get("week_id")) != week_id
                ):
                    return False
                events = await self.model.get_week_events(
                    week_id, active_only=False
                )
                target_index = next(
                    (
                        index
                        for index, event in enumerate(events)
                        if str(event.get("event_id")) == str(event_id)
                    ),
                    None,
                )
                if target_index is None:
                    raise RuntimeError(
                        f"Event {event_id} is missing from published week "
                        f"{week_id}; synchronization remains pending."
                    )

                target_event = events[target_index]
                if int(target_event.get("is_active") or 0) != 1:
                    raise RuntimeError(
                        f"Event {event_id} in week {week_id} is inactive; "
                        "its pending synchronization is blocked for manual "
                        "reconciliation."
                    )
                event_date = target_event["event_date"]
                if isinstance(event_date, datetime):
                    event_date = event_date.date()
                baseline_event = dict(target_event)
                baseline_event["event_date"] = event_date
                desired_event = dict(target_event)
                desired_event["event_date"] = event_date
                day_events = [
                    event
                    for event in events
                    if int(event.get("is_active") or 0) == 1
                    and _event_record_date(event) == event_date
                ]
                day_index = next(
                    index
                    for index, event in enumerate(day_events)
                    if str(event.get("event_id")) == str(event_id)
                )
                claims = await self._claims_with_one_time(week_id, event_id)
                if not claims:
                    raise RuntimeError(
                        f"Event {event_id} in week {week_id} has pending "
                        "synchronization but no claim record; manual "
                        "reconciliation is required."
                    )
                hosts = [claim for claim in claims if self._claim_is_active(claim)]
                baseline_sheet_lead = str(
                    baseline_event.get("event_lead") or ""
                )
                names: Dict[str, str] = {}
                for claim in claims:
                    member_id = str(claim["claimed_by"])
                    if member_id in names:
                        continue
                    if claimant_name and str(claimant_id) == member_id:
                        name = claimant_name
                    else:
                        name = await self._find_claimant_name(claim)
                    names[member_id] = lead_name(name) or ""
                nameless_hosts = [
                    claim["claimed_by"]
                    for claim in hosts
                    if not names[str(claim["claimed_by"])]
                ]
                if nameless_hosts:
                    logger.error(
                        "Could not resolve a clean display name for claimants "
                        "%s on event %s.",
                        nameless_hosts,
                        event_id,
                    )
                    return False
                host_ids = [str(claim["claimed_by"]) for claim in hosts]
                sheet_lead = join_leads(names[host_id] for host_id in host_ids)
                announcement_lead = join_leads(
                    f"<@{host_id}>" for host_id in host_ids
                )
                desired_event["event_lead"] = sheet_lead or None
                desired_event["event_time"] = (
                    (hosts or claims)[-1].get("selected_time")
                    or baseline_event.get("event_time")
                )
                edit_allowed_mentions = discord.AllowedMentions(
                    users=[discord.Object(id=int(host_id)) for host_id in host_ids],
                    roles=False,
                    everyone=False,
                    replied_user=False,
                )
                # An earlier update may have stopped halfway. So any mix of people who
                # claimed this event, and any of their times, can still be in the sheet
                # or the announcement.
                known_names = {name for name in names.values() if name}
                known_leads = known_names | {f"<@{member_id}>" for member_id in names}
                baseline_time = str(baseline_event.get("event_time") or "")
                known_times = {
                    baseline_time,
                    *(claim["selected_time"] or baseline_time for claim in claims),
                }

                week_start = publication["week_start"]
                if isinstance(week_start, datetime):
                    week_start = week_start.date()

                def announcement_contents(current_content: str):
                    desired_content = _replace_announcement_event(
                        current_content,
                        week_start,
                        desired_event,
                        day_index,
                        announcement_lead,
                    )
                    if desired_content is None:
                        raise RuntimeError(
                            f"Could not validate event {event_id} in the "
                            f"announcement for week {week_id}."
                        )
                    current_lead = _announcement_event_lead(
                        current_content, week_start, baseline_event, day_index
                    )
                    is_known_lead = current_lead is not None and (
                        current_lead == baseline_sheet_lead
                        or names_only_leads(current_lead, known_leads)
                    )
                    is_unchanged = is_known_lead and any(
                        current_content
                        == _replace_announcement_event(
                            current_content,
                            week_start,
                            {**baseline_event, "event_time": known_time},
                            day_index,
                            current_lead,
                        )
                        for known_time in known_times
                    )
                    return desired_content, is_unchanged

                channel = await self._verified_announcement_channel(publication)
                message = await self._fetch_announcement_message(
                    channel, publication
                )
                desired_content, is_unchanged = announcement_contents(
                    message.content
                )
                if (
                    message.content != desired_content
                    and not is_unchanged
                ):
                    raise RuntimeError(
                        f"Discord announcement event {event_id} in week "
                        f"{week_id} changed since its saved snapshot; "
                        "the queued synchronization remains pending."
                    )

                expected_sheet_times = set(known_times)
                for known_time in known_times - {""}:
                    expected_sheet_times.add(display_event_time(known_time))
                    expected_sheet_times.add(
                        normalize_zulu_time(known_time) or known_time
                    )

                await self.sheets.update_event_cells(
                    target_event["row_reference"],
                    lead=sheet_lead,
                    event_time=display_event_time(
                        str(desired_event.get("event_time") or "")
                    ),
                    expected_lead=baseline_sheet_lead,
                    expected_event_time=tuple(expected_sheet_times),
                    column_map=self.config.column_map,
                    event_name=target_event["event_name"],
                    event_date=event_date,
                    known_leads=known_names,
                )
                message = await self._fetch_announcement_message(
                    channel, publication
                )
                desired_content, is_unchanged = announcement_contents(
                    message.content
                )
                if desired_content == message.content:
                    self._sync_backoff.pop((week_id, event_id), None)
                    return await self._mark_claim_sync_complete(
                        week_id,
                        event_id,
                        sheet_lead,
                        display_event_time(
                            str(desired_event.get("event_time") or "")
                        ),
                        baseline_event,
                        claims,
                    )
                if not is_unchanged:
                    raise RuntimeError(
                        f"Discord announcement event {event_id} in week "
                        f"{week_id} changed since its saved snapshot; "
                        "the queued synchronization remains pending."
                    )
                await message.edit(
                    content=desired_content,
                    allowed_mentions=edit_allowed_mentions,
                )
                self._sync_backoff.pop((week_id, event_id), None)
                return await self._mark_claim_sync_complete(
                    week_id,
                    event_id,
                    sheet_lead,
                    display_event_time(
                        str(desired_event.get("event_time") or "")
                    ),
                    baseline_event,
                    claims,
                )
            except Exception as exc:
                try:
                    await self.model.mark_claim_sync_failed(
                        week_id, event_id, str(exc)
                    )
                except Exception:
                    logger.exception(
                        "Could not record synchronization failure for event "
                        "%s in week %s.",
                        event_id,
                        week_id,
                    )
                logger.exception(
                    "Could not synchronize the announcement and Sheets for "
                    "event %s in week %s.",
                    event_id,
                    week_id,
                )
                return False

    async def _claims_with_one_time(self, week_id: str, event_id: str) -> List[Dict]:
        """All claims of an event, after giving its hosts the same departure time.

        The times can differ if two people claimed an event at the same moment.
        """
        claims = await self.model.get_event_claims(week_id, event_id)
        hosts = [claim for claim in claims if self._claim_is_active(claim)]
        if len({claim["selected_time"] for claim in hosts}) <= 1:
            return claims
        first = next(claim for claim in hosts if claim["selected_time"])
        await self.model.set_claim_departure_time(
            first["id"],
            first["selected_time"],
            reminder_time_for(first["event_date"], first["selected_time"]),
            replace_existing=True,
            expected_selected_time=None,
        )
        return await self.model.get_event_claims(week_id, event_id)

    async def _find_claimant_name(self, claim: Dict) -> Optional[str]:
        """The claimant's name, or None if Discord doesn't know them anymore."""
        try:
            return await self._resolve_claimant_name(claim)
        except discord.HTTPException:
            logger.warning(
                "Could not look up claimant %s.", claim["claimed_by"], exc_info=True
            )
            return None

    async def _mark_claim_sync_complete(
        self,
        week_id: str,
        event_id: str,
        lead: Optional[str],
        event_time: Optional[str],
        expected_event: Dict,
        expected_claims: List[Dict],
    ) -> bool:
        completed = await self.model.complete_claim_sync(
            week_id,
            event_id,
            lead,
            event_time,
            expected_event,
            expected_claims,
        )
        return completed or not await self.model.is_claim_sync_pending(
            week_id, event_id
        )

    async def reconcile_claim_synchronization(self) -> None:
        now = utc_now()
        for record in await self.model.claim_sync_records():
            key = (record["week_id"], str(record["event_id"]))
            backoff = self._sync_backoff.get(key)
            if backoff is not None and now < backoff[1]:
                continue
            try:
                synchronized = await self.sync_announcement_event_lead(
                    record["week_id"], str(record["event_id"])
                )
                if not synchronized:
                    failures = (backoff[0] + 1) if backoff else 1
                    delay_seconds = min(900, 60 * (2 ** min(failures - 1, 4)))
                    self._sync_backoff[key] = (
                        failures,
                        now + timedelta(seconds=delay_seconds),
                    )
                    logger.warning(
                        "External synchronization remains incomplete for event "
                        "%s in week %s; next retry in %ss.",
                        record["event_id"],
                        record["week_id"],
                        delay_seconds,
                    )
                else:
                    self._sync_backoff.pop(key, None)
            except Exception:
                failures = (backoff[0] + 1) if backoff else 1
                delay_seconds = min(900, 60 * (2 ** min(failures - 1, 4)))
                self._sync_backoff[key] = (
                    failures,
                    now + timedelta(seconds=delay_seconds),
                )
                logger.exception(
                    "Could not recover external synchronization for event %s "
                    "in week %s.",
                    record["event_id"],
                    record["week_id"],
                )

    async def _resolve_claimant_name(self, claim: Dict) -> Optional[str]:
        try:
            user_id = int(claim["claimed_by"])
        except (KeyError, TypeError, ValueError):
            return None

        guilds = list(getattr(self.bot, "guilds", ()))
        configured_guild_id = self.config.activity_check_guild_id
        if configured_guild_id:
            configured_guild = self.bot.get_guild(configured_guild_id)
            if configured_guild is not None:
                guilds.insert(0, configured_guild)
        for guild in guilds:
            member = guild.get_member(user_id)
            if member is not None:
                return _clean_claimant_name(
                    getattr(member, "display_name", None)
                    or getattr(member, "name", None)
                )

        user = self.bot.get_user(user_id)
        if user is None:
            user = await self.bot.fetch_user(user_id)
        return _clean_claimant_name(
            getattr(user, "global_name", None)
            or getattr(user, "name", None)
            or getattr(user, "display_name", None)
        )

    async def reconcile_claims_after_republish(
        self, week_id: str, events: Iterable[Event]
    ) -> None:
        events_by_id = {event.event_id: event for event in events}
        for claim in await self.model.active_week_claims(week_id):
            event = events_by_id.get(claim["event_id"])
            if event is None:
                continue
            selected_time = time_for_claim(
                event.event_time, claim.get("selected_time")
            )
            await self.model.update_claim_schedule(
                claim["id"],
                event.name,
                event.event_date,
                selected_time,
                reminder_time_for(event.event_date, selected_time),
            )
            await self.sync_announcement_event_lead(
                week_id, str(claim["event_id"])
            )

    async def deliver_due_reminders(self) -> None:
        now = utc_now()
        for reminder in await self.model.due_reminders(now):
            claim_id = reminder["id"]
            lock = self._claim_delivery_locks.setdefault(
                claim_id, asyncio.Lock()
            )
            async with lock:
                try:
                    _, thread_result = await self._current_claim_thread(
                        reminder
                    )
                except Exception:
                    logger.exception(
                        "Could not verify the weekly thread for reminder %s; "
                        "the reminder remains pending.",
                        claim_id,
                    )
                    continue
                if thread_result is not None:
                    await self.model.requeue_reminder_for_thread_reconciliation(
                        claim_id,
                        "The saved reminder thread could not be reconciled with "
                        "the published week's verified discussion thread.",
                    )
                    logger.warning(
                        "Reminder %s remains pending until its weekly thread "
                        "is verified: %s.",
                        claim_id,
                        thread_result.value,
                    )
                    continue
                if not await self.model.try_start_reminder(claim_id, now):
                    continue
                try:
                    thread, thread_result = await self._current_claim_thread(
                        reminder
                    )
                    if thread_result is not None:
                        requeued = (
                            await self.model
                            .requeue_reminder_for_thread_reconciliation(
                                claim_id,
                                "The publication thread changed before reminder "
                                "delivery; retrying after thread reconciliation.",
                            )
                        )
                        if not requeued:
                            logger.warning(
                                "Could not return reminder %s to pending after "
                                "thread verification failed.",
                                claim_id,
                            )
                        continue
                    content = self._reminder_content(reminder)
                    saved_message = await self._fetch_saved_message(
                        thread,
                        reminder.get("reminder_message_id"),
                        lambda message: message.content == content,
                        "event reminder",
                    )
                    existing_message_id = (
                        saved_message.id
                        if saved_message is not None
                        else await self._find_bot_message(thread, content)
                    )
                    if existing_message_id is not None:
                        await self.model.mark_reminder_sent(
                            claim_id, existing_message_id
                        )
                        continue
                    if not await self.model.is_claim_reminder_active(claim_id):
                        continue
                    message = await thread.send(
                        content,
                        allowed_mentions=discord.AllowedMentions(
                            users=[discord.Object(id=int(reminder["claimed_by"]))],
                            roles=False,
                            everyone=False,
                            replied_user=False,
                        ),
                    )
                    await self.model.mark_reminder_sent(claim_id, message.id)
                except Exception as exc:
                    await self.model.mark_reminder_failed(claim_id, str(exc))
                    logger.exception(
                        "Could not deliver event reminder for claim %s.", claim_id
                    )

    async def send_announcement_reminders(self) -> None:
        """Ask each lead to announce their event, 24 hours before it starts."""
        now = utc_now()
        until = now + timedelta(hours=24)
        for claim in await self.model.claims_departing_between(
            now.date(), until.date()
        ):
            claim_id = int(claim["id"])
            event_date = _event_record_date(claim)
            departure = event_departure_datetime(event_date, claim["selected_time"])
            # In the last hour, the one-hour reminder is enough.
            if departure is None or not (
                now + timedelta(hours=1) < departure <= until
            ):
                continue
            key = (claim_id, event_date)
            retry_at = self._announcement_reminder_retry_at.get(claim_id)
            if key in self._announcement_reminders_sent or (
                retry_at is not None and now < retry_at
            ):
                continue
            try:
                if await self._send_announcement_reminder(claim, departure):
                    self._announcement_reminders_sent.add(key)
                    self._announcement_reminder_retry_at.pop(claim_id, None)
                    continue
            except Exception:
                logger.exception(
                    "Could not send the 24-hour announcement reminder of claim %s; "
                    "it will be retried in 15 minutes.",
                    claim_id,
                )
            self._announcement_reminder_retry_at[claim_id] = now + timedelta(
                minutes=15
            )

    async def _send_announcement_reminder(
        self, claim: Dict, departure: datetime
    ) -> bool:
        if await self._has_scheduled_announcement(claim):
            return False
        thread, thread_result = await self._current_claim_thread(claim)
        if thread_result is not None:
            return False
        # The thread is the only record of it, so look there after a restart.
        async for message in thread.history(limit=500):
            if message.author.id == self.bot.user.id and is_announcement_reminder(
                message.content, claim
            ):
                return True
        if not await self.model.is_claim_active(int(claim["id"])):
            return False
        await thread.send(
            build_announcement_reminder(claim, departure),
            allowed_mentions=discord.AllowedMentions(
                users=[discord.Object(id=int(claim["claimed_by"]))],
                roles=False,
                everyone=False,
                replied_user=False,
            ),
        )
        return True

    async def ping_unclaimed_events(self) -> None:
        """Ping staff once about each event without a host, 30 hours before it starts."""
        now = utc_now()
        # Events of other weeks can't be claimed.
        week_id = week_identifier(active_week_start(now))
        publication, events = await self.active_schedule(week_id)
        if not events or now < (
            _as_utc(publication["published_at"]) + _UNCLAIMED_PING_AFTER_PUBLISHING
        ):
            return
        for event in events:
            event_date = _event_record_date(event)
            departure = event_departure_datetime(event_date, event["event_time"] or "")
            starts_at = departure or datetime.combine(
                event_date, _ASSUMED_DEPARTURE, tzinfo=timezone.utc
            )
            ping_at = starts_at - _UNCLAIMED_PING_BEFORE
            key = (week_id, str(event["event_id"]), event_date)
            retry_at = self._unclaimed_ping_retry_at.get(key)
            if (
                not ping_at <= now < starts_at
                or key in self._unclaimed_events_done
                or (retry_at is not None and now < retry_at)
            ):
                continue
            try:
                await self._ping_unclaimed_event(
                    publication, event, departure, ping_at
                )
            except Exception:
                logger.exception(
                    "Could not ping staff about the unclaimed event %s; it will be "
                    "retried in 15 minutes.",
                    event["event_id"],
                )
                self._unclaimed_ping_retry_at[key] = now + timedelta(minutes=15)
            else:
                self._unclaimed_events_done.add(key)
                self._unclaimed_ping_retry_at.pop(key, None)

    async def _ping_unclaimed_event(
        self,
        publication: Dict,
        event: Dict,
        departure: Optional[datetime],
        ping_at: datetime,
    ) -> None:
        """Post the ping, unless it isn't needed or was already posted."""
        role_ids = [
            role_id
            for role_id in (self.config.coordinator_role_id, self.config.leader_role_id)
            if role_id
        ]
        if not role_ids or await self._had_host_since(event, ping_at):
            return
        thread_id = publication["thread_id"]
        thread = await self._fetch_thread(thread_id) if thread_id else None
        if thread is None:
            raise RuntimeError("The weekly event thread is unavailable.")
        # The thread is the only record of it, so look there after a restart.
        async for message in thread.history(limit=500):
            if message.author.id == self.bot.user.id and is_unclaimed_event_ping(
                message.content, event
            ):
                return
        # Someone could have claimed it in the meantime.
        if await self._had_host_since(event, ping_at):
            return
        await thread.send(
            build_unclaimed_event_ping(role_ids, event, departure),
            allowed_mentions=self._announcement_mentions(),
        )

    async def _had_host_since(self, event: Dict, ping_at: datetime) -> bool:
        """Whether the event has a host, or lost one after the ping was due.

        A cancelled claim has its own message, which already asks for a new host.
        """
        # After a cancelled claim, the old name stays until the sheet is updated.
        if event["event_lead"] and not await self.model.is_claim_sync_pending(
            event["week_id"], str(event["event_id"])
        ):
            return True
        claims = await self.model.get_event_claims(
            event["week_id"], str(event["event_id"])
        )
        return any(
            self._claim_is_active(claim)
            or (claim["cancelled_at"] and _as_utc(claim["cancelled_at"]) > ping_at)
            for claim in claims
        )

    async def _send_tip_after_claim(self, claim_id: int) -> None:
        """If the event has a time already, its new host can schedule right away."""
        try:
            await self.send_schedule_tip(claim_id, only_this_host=True)
        except Exception:
            logger.exception("Could not send the schedule tip for claim %s.", claim_id)

    async def send_schedule_tip(
        self, claim_id: int, *, only_this_host: bool = False
    ) -> bool:
        """Tell the hosts of an event with a time how to schedule the announcement.

        Returns False if there is nothing left to schedule. Raises if it can't be sent.
        """
        claim = await self.model.get_claim_by_id(claim_id)
        if not self._claim_is_active(claim):
            return False
        departure = event_departure_datetime(
            _event_record_date(claim), claim["selected_time"] or ""
        )
        now = utc_now()
        if departure is None or departure <= now:
            return False
        hosts = [
            host
            for host in await self.model.get_event_claims(
                claim["week_id"], str(claim["event_id"])
            )
            if self._claim_is_active(host)
        ]
        for host in hosts:
            if await self._has_scheduled_announcement(host):
                return False
        thread, problem = await self._current_claim_thread(claim)
        if problem is not None:
            raise RuntimeError(f"The weekly event thread is unavailable: {problem}.")
        host_ids = [
            int(host["claimed_by"])
            for host in ([claim] if only_this_host else hosts)
        ]
        await thread.send(
            build_schedule_tip(host_ids, is_late=departure - now < _ANNOUNCE_BEFORE),
            allowed_mentions=discord.AllowedMentions(
                users=[discord.Object(id=host_id) for host_id in host_ids],
                roles=False,
                everyone=False,
                replied_user=False,
            ),
        )
        return True

    async def _has_scheduled_announcement(self, claim: Dict) -> bool:
        """Whether the bot posts the announcement itself, or already did."""
        saved = await self.model.get_saved_item(
            SCHEDULED_ANNOUNCEMENT, claim["week_id"], claim["event_id"]
        )
        if saved is None or saved.status in (CANCELLING, CANCELLED):
            return False
        return (
            saved.status != SCHEDULED
            or int(claim["claimed_by"]) in saved.data["hosts"]
        )

    async def event_hosts(self, week_id: str) -> Dict[str, EventHosts]:
        """The hosts of each claimed event, and of each event with a chosen limit."""
        claims: Dict[str, list[Dict]] = {}
        for claim in await self.model.active_week_claims(week_id):
            claims.setdefault(str(claim["event_id"]), []).append(claim)
        limits = await self.model.get_host_limits(week_id)
        return {
            event_id: EventHosts(
                tuple(claims.get(event_id, ())), limits.get(event_id, 1)
            )
            for event_id in claims.keys() | limits.keys()
        }

    async def active_schedule(self, week_id: str) -> tuple[Optional[Dict], list[Dict]]:
        publication = await self.model.get_week(week_id)
        if not publication or publication.get("status") != "published":
            return publication, []
        return publication, await self.model.get_week_events(week_id)

    def _events_with_claim_mentions(
        self, events: Iterable[Event], active_claims: Iterable[Dict]
    ) -> tuple[list[Event], list[int]]:
        hosts_by_event: Dict[str, list[int]] = {}
        for claim in active_claims:
            if claim.get("claimed_by"):
                hosts_by_event.setdefault(str(claim["event_id"]), []).append(
                    int(claim["claimed_by"])
                )
        updated_events: list[Event] = []
        claimant_ids: list[int] = []
        for event in events:
            hosts = hosts_by_event.get(event.event_id)
            if hosts:
                claimant_ids.extend(hosts)
                lead = join_leads(f"<@{host_id}>" for host_id in hosts)
                updated_events.append(replace(event, lead=lead))
            else:
                updated_events.append(event)
        return updated_events, list(dict.fromkeys(claimant_ids))

    def _announcement_mentions(
        self, *, user_ids: Iterable[int] = ()
    ) -> discord.AllowedMentions:
        role_ids = list(dict.fromkeys(
            role_id
            for role_id in (
                self.config.coordinator_role_id,
                self.config.leader_role_id,
            )
            if role_id
        ))
        unique_users = list(dict.fromkeys(int(uid) for uid in user_ids))
        return discord.AllowedMentions(
            everyone=False,
            users=[discord.Object(id=uid) for uid in unique_users] or False,
            roles=[discord.Object(id=role_id) for role_id in role_ids],
            replied_user=False,
        )

    def _claim_notification_parts(self, claim: Dict):
        content, allowed_mentions = self._claim_notification_mentions(claim)
        mention_content = content + _hidden_message_marker(claim["id"])
        embed = self._claim_notification_embed(claim)
        return mention_content, embed, allowed_mentions

    def _claim_notification_embed(self, claim: Dict):
        return build_claim_notification_embed(self.config, claim)

    def _missing_time_request_parts(self, claim: Dict):
        return build_missing_time_request_parts(self.config, claim)

    def _claim_notification_mentions(self, claim: Dict):
        return build_claim_notification_mentions(self.config, claim)

    def _claim_cancellation_parts(self, claim: Dict):
        return build_claim_cancellation_parts(self.config, claim)

    async def _announcement_channel(self):
        return await self._fetch_text_channel(
            self.config.announcement_channel_id, "announcement"
        )

    async def _staff_reminder_channel(self):
        channel_id = (
            self.config.activity_check_channel_id
            or self.config.announcement_channel_id
        )
        return await self._fetch_text_channel(channel_id, "staff reminder")

    async def _fetch_text_channel(self, channel_id: int, label: str):
        if not channel_id:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                logger.exception(
                    "Could not fetch event %s channel %s.", label, channel_id
                )
                return None
        if not hasattr(channel, "send") or not hasattr(channel, "fetch_message"):
            logger.error(
                "Configured events %s channel %s is not a text channel.",
                label,
                channel_id,
            )
            return None
        return channel

    async def _recover_existing_announcement(
        self,
        channel,
        week_start: date,
        week_id: str,
        synced_at: Optional[datetime] = None,
        event_count: int = 0,
    ) -> Optional[Dict]:
        expected_heading = build_announcement(
            [], week_start, 0, 0, include_role_pings=False
        ).splitlines()[0]
        async for message in channel.history(limit=100):
            if message.author.id == self.bot.user.id and message.content.startswith(expected_heading):
                if synced_at is None:
                    synced_at = utc_now()
                await self.model.mark_published(
                    week_id,
                    self.config.announcement_channel_id,
                    message.id,
                    message.created_at or utc_now(),
                    coordinator_pinged=any(
                        role.id == self.config.coordinator_role_id
                        for role in message.role_mentions
                    ),
                    leader_pinged=any(
                        role.id == self.config.leader_role_id
                        for role in message.role_mentions
                    ),
                    google_sync_at=synced_at,
                    event_count=event_count,
                )
                return await self.model.get_week(week_id)
        return None

    async def _verified_announcement_channel(self, publication):
        saved_channel_id = publication.get("channel_id")
        saved_message_id = publication.get("message_id")
        if not saved_channel_id or not saved_message_id:
            raise SavedAnnouncementLookupError(
                "The saved weekly announcement record is missing its channel or "
                "message ID; it was not republished to avoid creating a duplicate."
            )
        try:
            saved_channel_id = int(saved_channel_id)
            saved_message_id = int(saved_message_id)
            configured_channel_id = int(self.config.announcement_channel_id)
        except (TypeError, ValueError) as exc:
            raise SavedAnnouncementLookupError(
                "The saved weekly announcement record contains an invalid channel "
                "or message ID; it was not republished."
            ) from exc

        if saved_channel_id != configured_channel_id:
            raise SavedAnnouncementLookupError(
                "The saved weekly announcement channel "
                f"({saved_channel_id}) does not match the configured announcement "
                f"channel ({configured_channel_id}); no message was fetched or "
                "republished."
            )

        channel = self.bot.get_channel(saved_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(saved_channel_id)
            except discord.NotFound as exc:
                raise SavedAnnouncementLookupError(
                    f"The saved announcement channel {saved_channel_id} was not "
                    "found; no duplicate was published."
                ) from exc
            except discord.Forbidden as exc:
                raise SavedAnnouncementLookupError(
                    f"Missing permission to access saved announcement channel "
                    f"{saved_channel_id}; no duplicate was published."
                ) from exc
            except discord.HTTPException as exc:
                raise SavedAnnouncementLookupError(
                    f"Discord/API failure while fetching saved announcement "
                    f"channel {saved_channel_id}; no duplicate was published."
                ) from exc

        actual_channel_id = getattr(channel, "id", None)
        try:
            actual_channel_id = int(actual_channel_id)
        except (TypeError, ValueError):
            actual_channel_id = None
        if actual_channel_id != saved_channel_id:
            raise SavedAnnouncementLookupError(
                "Discord returned a channel that does not match the saved weekly "
                "announcement channel; no duplicate was published."
            )
        if not hasattr(channel, "fetch_message"):
            raise SavedAnnouncementLookupError(
                f"Saved announcement channel {saved_channel_id} is not a message "
                "channel; no duplicate was published."
            )
        return channel

    async def _fetch_announcement_message(self, channel, publication):
        try:
            saved_message_id = int(publication["message_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SavedAnnouncementLookupError(
                "The saved weekly announcement record has an invalid message ID; "
                "it was not republished."
            ) from exc

        try:
            return await channel.fetch_message(saved_message_id)
        except discord.NotFound as exc:
            raise SavedAnnouncementNotFoundError(
                f"The saved weekly announcement message {saved_message_id} was "
                f"not found in channel {publication.get('channel_id')}; it was not republished "
                "to avoid creating a duplicate."
            ) from exc
        except discord.Forbidden as exc:
            raise SavedAnnouncementLookupError(
                f"Missing permission to access saved weekly announcement message "
                f"{saved_message_id} in channel {publication.get('channel_id')}; it was not "
                "republished."
            ) from exc
        except discord.HTTPException as exc:
            raise SavedAnnouncementLookupError(
                f"Discord/API failure while fetching saved weekly announcement "
                f"message {saved_message_id} in channel {publication.get('channel_id')}; it was "
                "not republished."
            ) from exc

    async def _fetch_thread(self, thread_id: str):
        thread, _ = await self._fetch_thread_with_status(thread_id)
        return thread

    async def _fetch_thread_with_status(self, thread_id: str):
        try:
            return await self.bot.fetch_channel(int(thread_id)), False
        except discord.NotFound:
            logger.warning("Saved event thread %s was not found.", thread_id)
            return None, True
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("Could not fetch event thread %s.", thread_id)
            return None, False

    async def _find_bot_message(self, channel, content: str) -> Optional[int]:
        async for message in channel.history(limit=50):
            if message.author.id == self.bot.user.id and message.content == content:
                return message.id
        return None

    async def _fetch_saved_message(
        self,
        channel,
        message_id,
        matches,
        message_description: str,
    ):
        if not message_id:
            return None
        try:
            message = await channel.fetch_message(int(message_id))
        except discord.NotFound:
            return None
        if message.author.id != self.bot.user.id:
            reason = f"it was posted by another account ({message.author.id})"
        elif not matches(message):
            reason = "its text or embed is different"
        else:
            return message
        raise SavedMessageMismatchError(
            f"Saved {message_description} message {message_id} "
            f"does not match the expected bot message: {reason}."
        )

    def _claim_mention_matches(
        self, message, content: str, claim: Dict
    ) -> bool:
        if message.embeds:
            # The embed identifies the claim, so the text may have changed since.
            return bool(message.content) and self._claim_embed_matches(
                message, claim
            )
        return (
            message.content == content
            or _hidden_message_marker(claim["id"]) in message.content
        )

    @staticmethod
    def _time_request_matches(message, content: str, claim: Dict) -> bool:
        return (
            message.content == content
            or _hidden_message_marker(claim["id"], "missing-time")
            in message.content
        )

    async def _find_claim_mention(
        self, channel, content: str, claim: Dict
    ) -> Optional[discord.Message]:
        async for message in channel.history(limit=50):
            if (
                message.author.id == self.bot.user.id
                and self._claim_mention_matches(message, content, claim)
            ):
                return message
        return None

    async def _find_claim_notification(
        self, channel, claim: Dict
    ) -> Optional[discord.Message]:
        async for message in channel.history(limit=50):
            if self._claim_embed_matches(message, claim):
                return message
        return None

    def _claim_embed_matches(self, message, claim: Dict) -> bool:
        if (
            message.author.id != self.bot.user.id
            or not message.embeds
            or message.embeds[0].title != "Event claimed"
        ):
            return False
        embed = message.embeds[0]
        if (embed.footer.text or "") == f"Claim ID: {claim['id']}":
            return True

        event_date = claim["event_date"]
        if isinstance(event_date, datetime):
            event_date = event_date.date()
        selected_time = claim.get("selected_time")
        legacy_fields = {
            "Event claimed by": f"<@{claim['claimed_by']}>",
            "Time chosen": selected_time or "No departure time provided",
            "Event date": event_date.strftime("%d %B %Y"),
            "Event name": claim["event_name"],
        }
        actual_fields = {field.name: field.value for field in embed.fields}
        claimed_at = claim.get("claimed_at")
        created_at = getattr(message, "created_at", None)
        if not isinstance(claimed_at, datetime) or not isinstance(
            created_at, datetime
        ):
            return False
        return (
            _as_utc(created_at) >= _as_utc(claimed_at)
            and all(
                actual_fields.get(name) == value
                for name, value in legacy_fields.items()
            )
        )
    @staticmethod
    def _reminder_content(reminder: Dict) -> str:
        return build_reminder_content(reminder)


def reminder_time_for(event_date: date, selected_time: Optional[str]) -> Optional[datetime]:
    if not selected_time:
        return None
    departure = event_departure_datetime(event_date, selected_time)
    if departure is None:
        return None
    reminder_at = departure - timedelta(hours=1)
    return reminder_at if reminder_at > utc_now() else None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
