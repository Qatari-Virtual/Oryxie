import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, Iterable, List, Optional

import discord

from services.events.formatting import clean_claimant_name, lead_name
from services.events.activity_messages import (
    REPLY_RECEIVED,
    REPLY_TOO_LATE,
    CoordinatorWeek,
    build_check_embed,
    build_reminder_embed,
    build_report_embed,
    count_streak,
    report_marker,
)
from services.events.parser import (
    is_event_past,
    monday_of_week,
    utc_now,
    week_identifier,
    week_start_of,
)

logger = logging.getLogger(__name__)

ACTIVITY_WARNING_DM = """Hello,

This is a formal warning regarding the weekly Event Coordinator activity check. You did not host or claim an event during the previous week and did not reply to the activity check within the 7-day response window.

Please ensure you meet the minimum weekly requirement of **1 event per week** or communicate with the Events / Marketing leadership in advance.

Thank you,
{cmo_signoff}"""

_SEVEN_DAYS = timedelta(days=7)
_MONDAY, _THURSDAY = 0, 3
# Both the Monday check and the Thursday reminder start at this time, in UTC.
_START_TIME = time(11, 0)
MAX_REASON_LENGTH = 1000
_DM_HISTORY_LIMIT = 20


class ActivityTimeoutButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"activity_timeout_(?P<action>snooze|warn):(?P<check_id>\d+):(?P<coordinator_id>\d+)",
):
    def __init__(self, action: str, check_id: int, coordinator_id: int):
        label = "Snooze" if action == "snooze" else "Send Warning"
        style = (
            discord.ButtonStyle.secondary
            if action == "snooze"
            else discord.ButtonStyle.danger
        )
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"activity_timeout_{action}:{check_id}:{coordinator_id}",
            )
        )
        self.action = action
        self.check_id = check_id
        self.coordinator_id = coordinator_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> "ActivityTimeoutButton":
        return cls(
            match.group("action"),
            int(match.group("check_id")),
            int(match.group("coordinator_id")),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("EventCoordinatorActivityCog")
        if cog is None:
            await interaction.response.send_message(
                "The activity-check service is currently unavailable.",
                ephemeral=True,
            )
            return
        await cog.service.handle_timeout_action(
            interaction, self.action, self.check_id, self.coordinator_id
        )


class ActivityTimeoutActionView(discord.ui.View):
    def __init__(self, check_id: int, coordinator_id: int, *, disabled: bool = False):
        super().__init__(timeout=None)
        snooze_btn = ActivityTimeoutButton("snooze", check_id, coordinator_id)
        warn_btn = ActivityTimeoutButton("warn", check_id, coordinator_id)
        snooze_btn.item.disabled = disabled
        warn_btn.item.disabled = disabled
        self.add_item(snooze_btn)
        self.add_item(warn_btn)


class ReasonButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"activity_reason:(?P<check_id>\d+)",
):
    """Its ID contains the check, so it keeps working after a restart."""

    def __init__(self, check_id: int):
        super().__init__(
            discord.ui.Button(
                label="Send My Reason",
                emoji="💬",
                style=discord.ButtonStyle.primary,
                custom_id=f"activity_reason:{check_id}",
            )
        )
        self.check_id = check_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> "ReasonButton":
        return cls(int(match["check_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("EventCoordinatorActivityCog")
        if cog is None:
            await interaction.response.send_message(
                "This isn't available right now. Please try again later.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(ReasonModal(cog.service, self.check_id))


class ReasonModal(discord.ui.Modal, title="Weekly Event Check"):
    reason = discord.ui.TextInput(
        label="Why couldn't you host an event?",
        style=discord.TextStyle.paragraph,
        placeholder="For example: exams, holiday, or no event fit my schedule",
        max_length=MAX_REASON_LENGTH,
    )

    def __init__(self, service: "CoordinatorActivityService", check_id: int):
        super().__init__()
        self.service = service
        self.check_id = check_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.service.handle_reason_form(
            interaction, self.check_id, self.reason.value
        )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return _as_utc(value).date()
    return value


def _event_had_claim_opportunity(
    event: Dict,
    claims: Iterable[Dict],
    published_at: datetime,
    week_start: date,
    host_limit: Optional[Dict] = None,
) -> bool:
    """Whether the event had a free host spot at any moment of its week.

    `host_limit` is what the CMO chose for the event. Before that, it had one spot.
    """
    event_date = _as_date(event["event_date"])
    if not week_start <= event_date <= week_start + timedelta(days=6):
        return False

    start = max(
        _as_utc(published_at),
        datetime.combine(week_start, time.min, tzinfo=timezone.utc),
    )
    end = datetime.combine(
        event_date + timedelta(days=1), time.min, tzinfo=timezone.utc
    )
    if start >= end:
        return False

    claimed_times = [
        (
            _as_utc(claim["claimed_at"]),
            _as_utc(claim["cancelled_at"]) if claim.get("cancelled_at") else end,
        )
        for claim in claims
        if claim.get("claimed_at")
    ]
    changes = {moment for times in claimed_times for moment in times}
    limit_set_at = None
    if host_limit:
        limit_set_at = datetime.fromisoformat(host_limit["set_at"])
        changes.add(limit_set_at)
    # The number of hosts only changes at these moments, so checking them is enough.
    for moment in {start, *(change for change in changes if start < change < end)}:
        hosts = sum(claimed <= moment < ended for claimed, ended in claimed_times)
        has_new_limit = limit_set_at is not None and moment >= limit_set_at
        if hosts < (host_limit["hosts"] if has_new_limit else 1):
            return True
    return False


def _is_listed_as_lead(event: Dict, member) -> bool:
    """Whether the sheet lists them as lead, also if someone else typed it there."""
    names = {f"<@{member.id}>"}
    for attribute in ("display_name", "global_name", "name"):
        name = lead_name(getattr(member, attribute, None))
        if name:
            names.add(name.casefold())
    return any(
        lead.strip().casefold() in names
        for lead in (event.get("event_lead") or "").split(",")
    )


def _led_event_ids(week: Dict, member) -> set[str]:
    """Events of the week that they claimed, or lead according to the sheet."""
    return {
        str(claim["event_id"])
        for claim in week["claims"]
        if str(claim["claimed_by"]) == str(member.id) and _is_active_claim(claim)
    } | {
        str(event["event_id"])
        for event in week["events"]
        if _is_listed_as_lead(event, member)
    }


def _is_active_claim(claim: Dict) -> bool:
    return claim["claim_status"] == "claimed" and bool(claim["active_claim"])


def _has_host(week: Dict, event: Dict) -> bool:
    return bool(event.get("event_lead")) or any(
        str(claim["event_id"]) == str(event["event_id"]) and _is_active_claim(claim)
        for claim in week["claims"]
    )


def _open_events(week: Dict, now: datetime) -> List[Dict]:
    """Upcoming events of the week with a free host spot."""
    if not week["publication"]:
        return []
    open_events = []
    for event in week["events"]:
        host_count = sum(
            str(claim["event_id"]) == str(event["event_id"])
            and _is_active_claim(claim)
            for claim in week["claims"]
        )
        limit = week["host_limits"].get(str(event["event_id"]), {"hosts": 1})
        # Without a claim, someone can still be listed as lead in the sheet.
        host_count = max(host_count, int(_has_host(week, event)))
        if host_count < limit["hosts"] and not is_event_past(
            _as_date(event["event_date"]), event["event_time"] or "", now
        ):
            open_events.append(event)
    return open_events


class CoordinatorActivityService:
    def __init__(self, bot, model, config):
        self.bot = bot
        self.model = model
        self.config = config
        self._notification_backoff: dict[tuple[int, str], tuple[int, datetime]] = {}
        # The last week that was checked, so the check doesn't run again all Monday.
        self._checked_week_id: Optional[str] = None
        self._reminded_week_id: Optional[str] = None

    def _notification_backoff_ready(
        self, check_id: int, kind: str, now: datetime
    ) -> bool:
        entry = self._notification_backoff.get((check_id, kind))
        if entry is None:
            return True
        _, next_retry_at = entry
        return now >= next_retry_at

    def _record_notification_failure(
        self, check_id: int, kind: str, now: datetime
    ) -> None:
        failures, _ = self._notification_backoff.get((check_id, kind), (0, now))
        failures += 1
        delay_seconds = min(900, 60 * (2 ** min(failures - 1, 4)))
        self._notification_backoff[(check_id, kind)] = (
            failures,
            now + timedelta(seconds=delay_seconds),
        )

    def _clear_notification_backoff(self, check_id: int, kind: str) -> None:
        self._notification_backoff.pop((check_id, kind), None)

    async def initialize(self) -> None:
        await self.model.ensure_tables()
        unknown_dm_count = (
            await self.model.recover_interrupted_activity_notifications()
        )
        if unknown_dm_count:
            logger.error(
                "%s Coordinator activity DM(s) were interrupted before Discord "
                "delivery could be verified; they were not retried.",
                unknown_dm_count,
            )
        await self.recover_unknown_timeout_notifications()

    async def recover_unknown_timeout_notifications(self) -> None:
        for check in await self.model.unknown_activity_timeouts():
            check_id = check["id"]
            try:
                message = await self._staff_message(check)
                channel = await self._staff_channel()
                marker = f"Activity check ID: {check_id} — no reply"
                existing = await self._find_existing_staff_notification(
                    channel, marker, reply_to_id=message.id
                )
                if existing is not None:
                    await self.model.mark_activity_timeout_recovered(
                        check_id, existing.id
                    )
            except Exception:
                logger.exception(
                    "Could not verify the uncertain timeout notification for "
                    "activity check %s; it will not be resent.",
                    check_id,
                )

    def _guild(self):
        guild_id = self.config.activity_check_guild_id
        if guild_id:
            guild = self.bot.get_guild(guild_id)
            if (
                guild is not None
                and guild.get_role(self.config.coordinator_role_id) is not None
            ):
                return guild
        for guild in getattr(self.bot, "guilds", ()):
            if guild.get_role(self.config.coordinator_role_id):
                return guild
        return self.bot.get_guild(guild_id) if guild_id else None

    def _coordinators(self):
        guild = self._guild()
        if guild is None:
            logger.error("Could not find the configured guild for activity checks.")
            return []
        coordinator_role = guild.get_role(self.config.coordinator_role_id)
        if coordinator_role is None:
            logger.error(
                "Could not find Event Coordinator role %s in guild %s.",
                self.config.coordinator_role_id,
                guild.id,
            )
            return []
        excluded_role_ids = self.config.manager_role_ids
        return [
            member
            for member in coordinator_role.members
            if any(
                role.id == self.config.staff_role_id
                for role in getattr(member, "roles", ())
            )
            and not any(
                role.id in excluded_role_ids
                for role in getattr(member, "roles", ())
            )
        ]

    async def run_due_weekly_check(
        self,
        now: Optional[datetime] = None,
        *,
        respect_monday_window: bool = True,
    ) -> Dict:
        now = _as_utc(now or utc_now())
        if respect_monday_window and (
            now.weekday() != _MONDAY or now.time() < _START_TIME
        ):
            return {"status": "before_window"}
        current_monday = monday_of_week(now.date())
        week_start = current_monday - timedelta(days=7)
        week_id = week_identifier(week_start)
        if respect_monday_window and week_id == self._checked_week_id:
            return {"status": "already_checked", "week_id": week_id}
        if respect_monday_window and not self._notification_backoff_ready(
            0, "report", now
        ):
            return {"status": "waiting", "week_id": week_id}

        if not self._configuration_ready():
            return {"status": "not_configured", "week_id": week_id}
        history = await self.model.activity_check_week_data(week_id)
        publication = history.get("publication")
        if not publication:
            logger.info(
                "Skipping Coordinator activity check for %s: no published schedule.",
                week_id,
            )
            return {"status": "no_publication", "week_id": week_id}

        events, claims = history["events"], history["claims"]
        published_at = _as_utc(publication["published_at"])
        claims_by_event: Dict[str, list[Dict]] = {}
        for claim in claims:
            claims_by_event.setdefault(str(claim["event_id"]), []).append(claim)

        coordinators = self._coordinators()
        if not coordinators:
            logger.warning(
                "Coordinator activity check for %s found 0 eligible "
                "coordinators (need both coordinator role %s and staff role %s).",
                week_id,
                self.config.coordinator_role_id,
                self.config.staff_role_id,
            )
            return {"status": "no_coordinators", "week_id": week_id}

        had_opportunity = any(
            _event_had_claim_opportunity(
                event,
                claims_by_event.get(str(event["event_id"]), ()),
                published_at,
                week_start,
                history["host_limits"].get(str(event["event_id"])),
            )
            for event in events
        )
        queued_count = 0
        created_count = 0
        hosted_counts: Dict[int, int] = {}
        for coordinator in coordinators:
            hosted = len(_led_event_ids(history, coordinator))
            hosted_counts[coordinator.id] = hosted
            created = await self.model.create_activity_check(
                coordinator.id,
                week_id,
                had_opportunity=had_opportunity,
                active_claim_count=hosted,
            )
            if created:
                created_count += 1
                if had_opportunity and not hosted:
                    queued_count += 1

        if created_count:
            logger.info(
                "Coordinator activity check for %s evaluated %s coordinator(s) "
                "and queued %s DM(s).",
                week_id,
                len(coordinators),
                queued_count,
            )

        try:
            await self._post_weekly_report(
                week_id, week_start, history, hosted_counts, had_opportunity
            )
        except Exception:
            self._record_notification_failure(0, "report", now)
            logger.exception("Could not post the activity report of %s yet.", week_id)
        else:
            self._clear_notification_backoff(0, "report")
            self._checked_week_id = week_id

        await self.deliver_pending_dms()
        await self.process_pending_notifications(now=now)
        return {
            "status": "completed",
            "week_id": week_id,
            "coordinators": len(coordinators),
            "created": created_count,
            "queued_dms": queued_count,
        }

    async def _post_weekly_report(
        self,
        week_id: str,
        week_start: date,
        week: Dict,
        hosted_counts: Dict[int, int],
        had_opportunity: bool,
    ) -> None:
        """Post the overview of the week in the staff channel, once."""
        channel = await self._staff_channel()
        if await self._find_existing_staff_notification(
            channel, report_marker(week_id)
        ):
            return
        earlier_weeks: Dict[int, List[Dict]] = {}
        for check in await self.model.earlier_activity_checks(week_id):
            earlier_weeks.setdefault(int(check["coordinator_id"]), []).append(check)
        rows = [
            CoordinatorWeek(
                member_id,
                hosted,
                had_opportunity,
                count_streak(hosted, earlier_weeks.get(member_id, ())),
            )
            for member_id, hosted in hosted_counts.items()
        ]
        await channel.send(
            embed=build_report_embed(
                week_id,
                week_start,
                rows,
                len(week["events"]),
                [event for event in week["events"] if not _has_host(week, event)],
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def remind_idle_coordinators(self, now: Optional[datetime] = None) -> int:
        """On Thursday, tell Coordinators without an event what is still free.

        Returns how many of them got the message. Everyone gets it at most once a week.
        """
        now = _as_utc(now or utc_now())
        week_start = monday_of_week(now.date())
        week_id = week_identifier(week_start)
        if (
            now.weekday() != _THURSDAY
            or now.time() < _START_TIME
            or week_id == self._reminded_week_id
            or not self._configuration_ready()
        ):
            return 0
        week = await self.model.activity_check_week_data(week_id)
        coordinators = self._coordinators()
        if not week["publication"] or not coordinators:
            return 0
        open_events = _open_events(week, now)
        reminded_count = 0
        for coordinator in coordinators if open_events else ():
            if _led_event_ids(week, coordinator):
                continue
            # Saved before sending, so a crash never causes a second message.
            if not await self.model.save_coordinator_reminder(
                week_id, week_start, coordinator.id
            ):
                continue
            try:
                await coordinator.send(
                    embed=build_reminder_embed(self._name(coordinator), open_events)
                )
                reminded_count += 1
            except discord.HTTPException as error:
                logger.warning(
                    "Could not remind Coordinator %s of the free events: %s",
                    coordinator.id,
                    error,
                )
        self._reminded_week_id = week_id
        logger.info(
            "Reminded %s Coordinator(s) of %s free event(s) in %s.",
            reminded_count,
            len(open_events),
            week_id,
        )
        return reminded_count

    @staticmethod
    def _name(user) -> Optional[str]:
        return clean_claimant_name(getattr(user, "display_name", None))

    async def _events_to_offer(self) -> List[Dict]:
        """Free events of this week. A problem with them doesn't stop the check."""
        now = _as_utc(utc_now())
        try:
            week_id = week_identifier(monday_of_week(now.date()))
            return _open_events(
                await self.model.activity_check_week_data(week_id), now
            )
        except Exception:
            logger.exception("Could not list the free events for the activity check.")
            return []

    def _configuration_ready(self) -> bool:
        missing = [
            name
            for name, value in (
                ("EVENT_ACTIVITY_CHECK_CHANNEL_ID", self.config.activity_check_channel_id),
                ("EVENT_COORDINATOR_ROLE_ID", self.config.coordinator_role_id),
                ("EVENT_STAFF_ROLE_ID", self.config.staff_role_id),
            )
            if not value
        ]
        if missing:
            logger.error(
                "Coordinator activity checks are disabled until configured: %s.",
                ", ".join(missing),
            )
            return False
        return True

    async def deliver_pending_dms(self) -> None:
        checks = await self.model.pending_activity_dms()
        if not checks:
            return
        open_events = await self._events_to_offer()
        guild = self._guild()
        for check in checks:
            check_id = check["id"]
            if not await self.model.try_start_activity_dm(check_id):
                continue
            try:
                user = self.bot.get_user(int(check["coordinator_id"]))
                if user is None:
                    user = await self.bot.fetch_user(int(check["coordinator_id"]))
                member = guild.get_member(user.id) if guild else None
                view = discord.ui.View(timeout=None)
                view.add_item(ReasonButton(check_id))
                message = await user.send(
                    embed=build_check_embed(
                        self._name(member or user),
                        week_start_of(check["week_id"]),
                        open_events,
                    ),
                    view=view,
                )
            except Exception as exc:
                await self.model.mark_activity_dm_failed(check_id, str(exc))
                logger.exception(
                    "Could not deliver Coordinator activity DM to user %s.",
                    check["coordinator_id"],
                )
                await self._log_dm_status_embed(
                    check,
                    title="Event Coordinator Activity Check — DM Failed",
                    color=discord.Color.red(),
                    status="Failed to send DM",
                    detail=str(exc),
                    footer=f"Activity check ID: {check_id} — DM failed",
                )
                continue

            sent_at = _as_utc(getattr(message, "created_at", None) or utc_now())
            try:
                await self.model.mark_activity_dm_sent(
                    check_id, message.id, sent_at
                )
            except Exception:
                logger.exception(
                    "DM %s was sent, but its activity check could not be persisted.",
                    getattr(message, "id", "unknown"),
                )
                continue

    async def _log_dm_status_embed(
        self,
        check: Dict,
        *,
        title: str,
        color: discord.Color,
        status: str,
        footer: str,
        detail: Optional[str] = None,
    ) -> None:
        try:
            channel = await self._staff_channel()
            embed = discord.Embed(title=title, color=color)
            embed.add_field(
                name="Coordinator",
                value=f"<@{check['coordinator_id']}>",
                inline=False,
            )
            embed.add_field(name="Status", value=status, inline=False)
            if detail:
                embed.add_field(
                    name="Error",
                    value=detail[:1024],
                    inline=False,
                )
            embed.set_footer(text=footer)
            await channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            logger.exception(
                "Could not post DM status log embed for activity check %s.",
                check.get("id"),
            )

    async def process_pending_notifications(
        self, *, now: Optional[datetime] = None
    ) -> None:
        now = _as_utc(now or utc_now())
        for check in await self.model.pending_activity_notifications():
            check_id = check["id"]
            staff_status = check.get("staff_message_status")
            if staff_status == "pending" or (
                staff_status == "failed"
                and self._notification_backoff_ready(
                    check_id, "staff_message", now
                )
            ):
                await self._send_initial_staff_embed(check, now=now)
                check = await self.model.get_activity_check_by_id(check_id) or check

            response_status = check.get("response_notification_status")
            if response_status == "pending" or (
                response_status == "failed"
                and self._notification_backoff_ready(check_id, "response", now)
            ):
                await self._send_response_embed(check, now=now)

            sent_at = check.get("dm_sent_at")
            if (
                sent_at
                and check.get("staff_message_id")
                and check.get("timeout_notification_status") == "pending"
                and now >= _as_utc(sent_at) + _SEVEN_DAYS
            ):
                if await self.model.try_start_activity_timeout(check_id, now):
                    await self._send_timeout_embed(check, now)

    async def _staff_channel(self):
        channel_id = self.config.activity_check_channel_id
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            channel = await self.bot.fetch_channel(channel_id)
        if not hasattr(channel, "fetch_message") or not hasattr(channel, "send"):
            raise RuntimeError("Activity-check channel is not a text channel.")
        return channel

    async def _find_existing_staff_notification(
        self, channel, marker: str, *, reply_to_id: Optional[int] = None
    ):
        history = getattr(channel, "history", None)
        bot_user = getattr(self.bot, "user", None)
        if history is None or bot_user is None:
            return None
        async for message in history(limit=500):
            if getattr(getattr(message, "author", None), "id", None) != bot_user.id:
                continue
            if reply_to_id is not None:
                reference_id = getattr(
                    getattr(message, "reference", None), "message_id", None
                )
                if reference_id != reply_to_id:
                    continue
            if any(
                marker in (getattr(embed.footer, "text", "") or "")
                for embed in getattr(message, "embeds", ())
            ):
                return message
        return None

    async def _send_initial_staff_embed(
        self, check: Dict, *, now: Optional[datetime] = None
    ) -> None:
        now = _as_utc(now or utc_now())
        check_id = check["id"]
        if not await self.model.try_start_activity_notification(
            check_id, "staff_message"
        ):
            return
        try:
            channel = await self._staff_channel()
            marker = f"Activity check ID: {check_id}"
            existing = await self._find_existing_staff_notification(
                channel, marker
            )
            if existing is not None:
                await self.model.mark_activity_notification_sent(
                    check_id, "staff_message", existing.id
                )
                self._clear_notification_backoff(check_id, "staff_message")
                return
            sent_at = _as_utc(check["dm_sent_at"])
            title = "Event Coordinator Activity Check"
            embed = discord.Embed(title=title, color=discord.Color.gold())
            embed.add_field(
                name="Sent to",
                value=f"<@{check['coordinator_id']}>",
                inline=False,
            )
            embed.add_field(
                name="At",
                value=f"<t:{int(sent_at.timestamp())}:F>",
                inline=False,
            )
            embed.add_field(
                name="Due to",
                value="Weekly minimum activity requirement not met",
                inline=False,
            )
            embed.add_field(
                name="Status",
                value="Waiting for their reply",
                inline=False,
            )
            embed.set_footer(text=f"Activity check ID: {check_id}")
            message = await channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self.model.mark_activity_notification_sent(
                check_id, "staff_message", message.id
            )
            self._clear_notification_backoff(check_id, "staff_message")
        except Exception as exc:
            await self.model.mark_activity_notification_failed(
                check_id, "staff_message", str(exc)
            )
            self._record_notification_failure(check_id, "staff_message", now)
            logger.exception(
                "Could not post initial staff embed for activity check %s.",
                check_id,
            )

    async def handle_dm_reply(self, message) -> bool:
        """Save the reason a Coordinator sends, as a Discord reply or a normal DM."""
        if (
            getattr(message, "guild", None) is not None
            or getattr(message.author, "bot", False)
        ):
            return False
        received_at = _as_utc(getattr(message, "created_at", None) or utc_now())
        reference_id = getattr(
            getattr(message, "reference", None), "message_id", None
        )
        if reference_id:
            check = await self.model.find_activity_check_for_reply(
                message.author.id, reference_id
            )
        elif message.content.strip() and not message.content.startswith("!"):
            check = await self.model.find_unanswered_activity_check(
                message.author.id, received_at - _SEVEN_DAYS
            )
            if check and not await self._is_latest_dm(message, check):
                check = None
        else:
            check = None
        if not check:
            return False
        confirmation = await self._save_reason(check, message.content, received_at)
        if confirmation is None:
            return False
        try:
            await message.channel.send(confirmation)
        except discord.HTTPException:
            logger.warning(
                "Could not confirm the reply for activity check %s.", check["id"]
            )
        await self._after_reason(
            check, received_at, message.channel.get_partial_message
        )
        return True

    async def handle_reason_form(
        self, interaction: discord.Interaction, check_id: int, reason: str
    ) -> None:
        """Save the reason from the form behind the button in the DM."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = _as_utc(utc_now())
        check = None
        try:
            check = await self.model.get_activity_check_by_id(check_id)
            if not check or str(check["coordinator_id"]) != str(interaction.user.id):
                check, confirmation = None, "This check isn't for you."
            else:
                confirmation = await self._save_reason(check, reason, now)
        except Exception:
            logger.exception("Could not save the reason for check %s.", check_id)
            check, confirmation = None, "Something went wrong. Please try again."
        await interaction.followup.send(
            confirmation or "You already sent a reason.", ephemeral=True
        )
        if check:
            await self._after_reason(
                check, now, interaction.channel.get_partial_message
            )

    async def _save_reason(
        self, check: Dict, reason: str, received_at: datetime
    ) -> Optional[str]:
        """Save a reason. Returns the text for them, or None if they already sent one."""
        if not await self.model.record_activity_response(
            check["id"], reason, received_at
        ):
            return None
        if received_at >= _as_utc(check["dm_sent_at"]) + _SEVEN_DAYS:
            return REPLY_TOO_LATE
        return REPLY_RECEIVED

    async def _after_reason(self, check: Dict, now: datetime, get_message) -> None:
        """Remove the button from the DM, and tell staff."""
        try:
            await get_message(int(check["dm_message_id"])).edit(view=None)
        except Exception:
            logger.warning(
                "Could not remove the button of activity check %s.", check["id"]
            )
        await self.process_pending_notifications(now=now)

    async def _is_latest_dm(self, message, check: Dict) -> bool:
        """Whether the check is the last thing the bot sent them before this DM.

        Otherwise they are probably answering something else.
        """
        async for earlier in message.channel.history(
            limit=_DM_HISTORY_LIMIT, before=message
        ):
            if earlier.author.id == self.bot.user.id:
                return str(earlier.id) == str(check["dm_message_id"])
        return False

    def _staff_mentions(self) -> tuple[str, discord.AllowedMentions]:
        role_ids = [
            role_id
            for role_id in (
                self.config.cmo_role_id,
                self.config.marketing_manager_role_id,
            )
            if role_id
        ]
        content = " ".join(f"<@&{role_id}>" for role_id in role_ids)
        allowed = discord.AllowedMentions(
            roles=[discord.Object(id=role_id) for role_id in role_ids],
            users=False,
            everyone=False,
            replied_user=False,
        )
        return content, allowed

    def _cmo_mentions(self) -> tuple[str, discord.AllowedMentions]:
        role_id = self.config.cmo_role_id
        if not role_id:
            return "", discord.AllowedMentions.none()
        return f"<@&{role_id}>", discord.AllowedMentions(
            roles=[discord.Object(id=role_id)],
            users=False,
            everyone=False,
            replied_user=False,
        )

    async def _staff_message(self, check: Dict):
        channel = await self._staff_channel()
        return await channel.fetch_message(int(check["staff_message_id"]))

    async def _send_response_embed(
        self, check: Dict, *, now: Optional[datetime] = None
    ) -> None:
        now = _as_utc(now or utc_now())
        check_id = check["id"]
        if not check.get("staff_message_id"):
            await self._send_initial_staff_embed(check, now=now)
            check = await self.model.get_activity_check_by_id(check_id) or check
            if not check.get("staff_message_id"):
                return
        if not await self.model.try_start_activity_notification(
            check_id, "response"
        ):
            return
        try:
            message = await self._staff_message(check)
            channel = await self._staff_channel()
            marker = f"Activity check ID: {check_id} — response received"
            existing = await self._find_existing_staff_notification(
                channel, marker, reply_to_id=message.id
            )
            if existing is not None:
                await self.model.mark_activity_notification_sent(
                    check_id, "response", existing.id
                )
                self._clear_notification_backoff(check_id, "response")
                return
            title = "Event Coordinator Activity Check — Response Received"
            received_at = _as_utc(check["response_received_at"])
            embed = discord.Embed(title=title, color=discord.Color.blue())
            embed.add_field(
                name="Reason given by",
                value=f"<@{check['coordinator_id']}>",
                inline=False,
            )
            embed.add_field(
                name="Explanation",
                value=(check.get("response_text") or "(No text provided)")[:1024],
                inline=False,
            )
            embed.add_field(
                name="Received at",
                value=f"<t:{int(received_at.timestamp())}:F>",
                inline=False,
            )
            embed.add_field(name="Status", value="Response received", inline=False)
            embed.set_footer(text=marker)
            content, allowed_mentions = self._staff_mentions()
            reply = await message.reply(
                content=content or None,
                embed=embed,
                allowed_mentions=allowed_mentions,
            )
            await self.model.mark_activity_notification_sent(
                check_id, "response", reply.id
            )
            self._clear_notification_backoff(check_id, "response")
        except Exception as exc:
            await self.model.mark_activity_notification_failed(
                check_id, "response", str(exc)
            )
            self._record_notification_failure(check_id, "response", now)
            logger.exception(
                "Could not post response for activity check %s.", check_id
            )

    async def _send_timeout_embed(self, check: Dict, now: datetime) -> None:
        check_id = check["id"]
        try:
            message = await self._staff_message(check)
            channel = await self._staff_channel()
            marker = f"Activity check ID: {check_id} — no reply"
            existing = await self._find_existing_staff_notification(
                channel, marker, reply_to_id=message.id
            )
            if existing is not None:
                await self.model.mark_activity_notification_sent(
                    check_id, "timeout", existing.id
                )
                return
            if not await self.model.try_commit_activity_timeout(check_id, now):
                return
            if not await self.model.is_activity_timeout_active(check_id):
                return
            sent_at = _as_utc(check["dm_sent_at"])
            deadline = sent_at + _SEVEN_DAYS
            title = "Event Coordinator Activity Check — No Reply"
            embed = discord.Embed(
                title=title,
                description=(
                    "No reply was received within 7 days. "
                    "Would you like to **Snooze** this check or **Send Warning**?"
                ),
                color=discord.Color.red(),
            )
            embed.add_field(
                name="Coordinator",
                value=f"<@{check['coordinator_id']}>",
                inline=False,
            )
            embed.add_field(
                name="Status",
                value="No reply for 7 days after the DM was sent",
                inline=False,
            )
            embed.add_field(
                name="DM sent at",
                value=f"<t:{int(sent_at.timestamp())}:F>",
                inline=False,
            )
            embed.add_field(
                name="Seven-day deadline",
                value=f"<t:{int(deadline.timestamp())}:F>",
                inline=False,
            )
            embed.set_footer(text=marker)
            content, allowed_mentions = self._cmo_mentions()
            view = ActivityTimeoutActionView(
                check_id, int(check["coordinator_id"])
            )
            reply = await message.reply(
                content=content or None,
                embed=embed,
                view=view,
                allowed_mentions=allowed_mentions,
            )
            recorded = await self.model.mark_activity_notification_sent(
                check_id, "timeout", reply.id
            )
            if not recorded:
                try:
                    await reply.delete()
                except discord.HTTPException:
                    logger.warning(
                        "Activity check %s received a timely reply during "
                        "timeout send, but the timeout message %s could not "
                        "be deleted.",
                        check_id,
                        reply.id,
                    )
        except Exception as exc:
            await self.model.mark_activity_notification_failed(
                check_id, "timeout", str(exc)
            )
            logger.exception(
                "Could not post timeout for activity check %s.", check_id
            )

    def _cmo_signoff(self) -> str:
        guild = self._guild()
        cmo_role = (
            guild.get_role(self.config.cmo_role_id)
            if guild is not None and self.config.cmo_role_id
            else None
        )
        members = getattr(cmo_role, "members", ()) if cmo_role is not None else ()
        for member in members:
            name = clean_claimant_name(
                getattr(member, "display_name", None)
                or getattr(member, "global_name", None)
                or getattr(member, "name", None)
            )
            if name:
                return f"{name}\nChief Marketing Officer"
        return "Chief Marketing Officer"

    def _can_action_timeout(self, member) -> bool:
        allowed = {self.config.cmo_role_id, *self.config.manager_role_ids} - {0}
        return bool(
            allowed
            and getattr(member, "roles", None)
            and any(role.id in allowed for role in member.roles)
        )

    async def handle_timeout_action(
        self,
        interaction: discord.Interaction,
        action: str,
        check_id: int,
        coordinator_id: int,
    ) -> None:
        if not self._can_action_timeout(interaction.user):
            await interaction.response.send_message(
                "Only CMO, Executive, or Manager roles can action an activity timeout.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        disabled_view = ActivityTimeoutActionView(
            check_id, coordinator_id, disabled=True
        )
        message = interaction.message
        embed = (
            message.embeds[0].copy()
            if message and getattr(message, "embeds", None)
            else discord.Embed(
                title="Event Coordinator Activity Check — No Reply",
                color=discord.Color.red(),
            )
        )

        if action == "snooze":
            embed.add_field(
                name="Resolution",
                value=f"Snoozed by <@{interaction.user.id}>",
                inline=False,
            )
            if message is not None:
                await message.edit(embed=embed, view=disabled_view)
            await interaction.followup.send(
                f"Activity check `{check_id}` snoozed for <@{coordinator_id}>.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        dm_sent = False
        dm_error = None
        try:
            user = self.bot.get_user(coordinator_id)
            if user is None:
                user = await self.bot.fetch_user(coordinator_id)
            await user.send(
                ACTIVITY_WARNING_DM.format(cmo_signoff=self._cmo_signoff())
            )
            dm_sent = True
        except Exception as exc:
            dm_error = str(exc)
            logger.exception(
                "Could not send formal activity warning DM to user %s "
                "(check %s, actor %s).",
                coordinator_id,
                check_id,
                interaction.user.id,
            )

        resolution = (
            f"Warning sent to <@{coordinator_id}> by <@{interaction.user.id}>"
            if dm_sent
            else (
                f"Warning requested by <@{interaction.user.id}>, "
                f"but DM failed: {dm_error[:200]}"
            )
        )
        embed.add_field(name="Resolution", value=resolution, inline=False)
        if message is not None:
            await message.edit(embed=embed, view=disabled_view)
        await interaction.followup.send(
            (
                f"Formal warning DM sent to <@{coordinator_id}>."
                if dm_sent
                else f"Could not DM <@{coordinator_id}> ({dm_error})."
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
