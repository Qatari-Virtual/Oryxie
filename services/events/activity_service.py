import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, Iterable, Optional

import discord

from services.events.formatting import clean_claimant_name
from services.events.parser import monday_of_week, utc_now, week_identifier

logger = logging.getLogger(__name__)

ACTIVITY_CHECK_DM = """Hello!

Our weekly Event Coordinator activity check shows that you did not host or claim an event during the previous week.

As an Event Coordinator, you are required to host at least **1 event per week**, with a maximum of **2 events per week**.

If there was a reason you couldn't meet this requirement, please explain below.

**Reply to this message with your reason.**

Thank you,
Qatari Virtual Events Team"""

ACTIVITY_WARNING_DM = """Hello,

This is a formal warning regarding the weekly Event Coordinator activity check. You did not host or claim an event during the previous week and did not reply to the activity check within the 7-day response window.

Please ensure you meet the minimum weekly requirement of **1 event per week** or communicate with the Events / Marketing leadership in advance.

Thank you,
{cmo_signoff}"""

_SEVEN_DAYS = timedelta(days=7)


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


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return _as_utc(value).date()
    return value


def _event_had_claim_opportunity(
    event: Dict, claims: Iterable[Dict], published_at: datetime, week_start: date
) -> bool:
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

    history = []
    for claim in claims:
        claimed_at = claim.get("claimed_at")
        cancelled_at = claim.get("cancelled_at")
        if claimed_at is not None:
            history.append(
                (_as_utc(claimed_at), int(claim.get("id") or 0), 0, "claimed")
            )
        if cancelled_at is not None:
            history.append(
                (_as_utc(cancelled_at), int(claim.get("id") or 0), 1, "cancelled")
            )
    history.sort()

    available = True
    available_since = start
    for event_time, _, _, action in history:
        if event_time <= start:
            available = action == "cancelled"
            available_since = start
            continue
        if event_time >= end:
            break
        if action == "claimed":
            if available and event_time > available_since:
                return True
            available = False
        else:
            if not available:
                available = True
                available_since = event_time
    return available and end > available_since


class CoordinatorActivityService:
    def __init__(self, bot, model, config):
        self.bot = bot
        self.model = model
        self.config = config
        self._notification_backoff: dict[tuple[int, str], tuple[int, datetime]] = {}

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
        excluded_role_ids = {
            self.config.executive_role_id,
            self.config.manager_role_id,
        } - {0}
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
            now.weekday() != 0 or now.time() < time(11, 0)
        ):
            return {"status": "before_window"}
        current_monday = monday_of_week(now.date())
        week_start = current_monday - timedelta(days=7)
        week_id = week_identifier(week_start)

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

        events = history.get("events") or []
        claims = history.get("claims") or []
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

        queued_count = 0
        created_count = 0
        for coordinator in coordinators:
            coordinator_claims = [
                claim
                for claim in claims
                if str(claim.get("claimed_by")) == str(coordinator.id)
                and claim.get("claim_status") == "claimed"
                and claim.get("active_claim") == 1
            ]
            had_opportunity = any(
                _event_had_claim_opportunity(
                    event,
                    claims_by_event.get(str(event["event_id"]), ()),
                    published_at,
                    week_start,
                )
                for event in events
            )
            created = await self.model.create_activity_check(
                coordinator.id,
                week_id,
                had_opportunity=had_opportunity,
                active_claim_count=len(coordinator_claims),
            )
            if created:
                created_count += 1
                if had_opportunity and len(coordinator_claims) == 0:
                    queued_count += 1

        if created_count:
            logger.info(
                "Coordinator activity check for %s evaluated %s coordinator(s) "
                "and queued %s DM(s).",
                week_id,
                len(coordinators),
                queued_count,
            )

        await self.deliver_pending_dms()
        await self.process_pending_notifications(now=now)
        return {
            "status": "completed",
            "week_id": week_id,
            "coordinators": len(coordinators),
            "created": created_count,
            "queued_dms": queued_count,
        }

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
        for check in await self.model.pending_activity_dms():
            check_id = check["id"]
            if not await self.model.try_start_activity_dm(check_id):
                continue
            try:
                user = self.bot.get_user(int(check["coordinator_id"]))
                if user is None:
                    user = await self.bot.fetch_user(int(check["coordinator_id"]))
                message = await user.send(ACTIVITY_CHECK_DM)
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
            await self._log_dm_status_embed(
                check,
                title="Event Coordinator Activity Check — DM Sent",
                color=discord.Color.green(),
                status="DM sent successfully",
                sent_at=sent_at,
                footer=f"Activity check ID: {check_id} — DM sent",
            )

    async def _log_dm_status_embed(
        self,
        check: Dict,
        *,
        title: str,
        color: discord.Color,
        status: str,
        footer: str,
        sent_at: Optional[datetime] = None,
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
            if sent_at is not None:
                embed.add_field(
                    name="At",
                    value=f"<t:{int(sent_at.timestamp())}:F>",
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
        if (
            getattr(message, "guild", None) is not None
            or getattr(message.author, "bot", False)
            or not getattr(message, "reference", None)
            or not getattr(message.reference, "message_id", None)
        ):
            return False
        check = await self.model.find_activity_check_for_reply(
            message.author.id, message.reference.message_id
        )
        if not check:
            return False
        received_at = _as_utc(getattr(message, "created_at", None) or utc_now())
        if not await self.model.record_activity_response(
            check["id"], message.content, received_at
        ):
            return False
        check["response_text"] = message.content
        check["response_received_at"] = received_at
        await self.process_pending_notifications(
            now=received_at,
        )
        return True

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
        allowed = {
            self.config.cmo_role_id,
            self.config.executive_role_id,
            self.config.manager_role_id,
        } - {0}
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
