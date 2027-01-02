import logging
import os
from datetime import date, datetime, time, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from services.events.hosts import EventHosts
from services.events.parser import (
    MissingMonthTabsError,
    active_week_start,
    event_departure_datetime,
    event_time_options,
    normalize_zulu_time,
    utc_now,
    week_identifier,
)
from services.events.event_service import (
    SavedAnnouncementLookupError,
    reminder_time_for,
)

logger = logging.getLogger(__name__)


def _is_manager(member, config) -> bool:
    return any(
        role.id in config.manager_role_ids
        for role in getattr(member, "roles", None) or ()
    )


def _has_role(member, role_id: int) -> bool:
    return bool(
        role_id
        and getattr(member, "roles", None)
        and any(role.id == role_id for role in member.roles)
    )


def _date_range(week_start: date) -> str:
    week_end = date.fromordinal(week_start.toordinal() + 6)
    return (
        f"{week_start.strftime('%d %B %Y')} - "
        f"{week_end.strftime('%d %B %Y')}"
    )


class ForceSendConfirmation(discord.ui.View):
    def __init__(
        self,
        cog,
        actor_id: int,
        week_start: date,
        republish: bool,
        replace_deleted: bool = False,
        expected_status: str | None = None,
        expected_message_id: str | None = None,
    ):
        super().__init__(timeout=120)
        self.cog = cog
        self.actor_id = actor_id
        self.week_start = week_start
        self.republish = republish
        self.replace_deleted = replace_deleted
        self.expected_status = expected_status
        self.expected_message_id = expected_message_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.actor_id or not _is_manager(
            interaction.user, self.cog.config
        ):
            await interaction.response.send_message(
                "Only the authorised manager who requested this action can confirm it.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if week_identifier(active_week_start(utc_now())) != week_identifier(
            self.week_start
        ):
            await interaction.followup.send(
                "The weekly schedule changed while you were confirming. "
                "Please reopen `/force_send_events`.",
                ephemeral=True,
            )
            self.stop()
            return
        try:
            current_pub = await self.cog.model.get_week(
                week_identifier(self.week_start)
            )
            current_status = current_pub.get("status") if current_pub else None
            current_message_id = (
                str(current_pub["message_id"])
                if current_pub and current_pub.get("message_id")
                else None
            )
            if (current_status, current_message_id) != (
                self.expected_status,
                self.expected_message_id,
            ):
                await interaction.followup.send(
                    "The publication state changed while you were confirming. "
                    "Please reopen `/force_send_events`.",
                    ephemeral=True,
                )
                self.stop()
                return
            result = await self.cog.service.force_send(
                self.week_start,
                self.actor_id,
                republish=self.republish,
                replace_deleted=self.replace_deleted,
            )
        except SavedAnnouncementLookupError as exc:
            logger.exception(
                "Could not safely verify the saved announcement for week %s, "
                "initiated by %s.",
                week_identifier(self.week_start),
                self.actor_id,
            )
            await interaction.followup.send(str(exc), ephemeral=True)
            self.stop()
            return
        except Exception:
            logger.exception(
                "Force-send failed for week %s, initiated by %s.",
                week_identifier(self.week_start),
                self.actor_id,
            )
            await interaction.followup.send(
                "The force-send failed. Check the bot logs; no success was recorded.",
                ephemeral=True,
            )
            self.stop()
            return
        responses = {
            "published": "The weekly event announcement and thread were published.",
            "republished": (
                "The existing weekly announcement was updated. Its thread was reused "
                "and the role pings were not repeated."
            ),
            "replaced_deleted": (
                "The deleted weekly announcement was replaced and its existing "
                "thread was reused where available."
            ),
            "replacement_recovered": (
                "The replacement announcement was already published and has been "
                "recovered without creating a duplicate."
            ),
            "already_published": (
                "This week's announcement already exists. No duplicate was sent."
            ),
            "publication_in_progress": (
                "A publication for this week is already in progress."
            ),
        }
        await interaction.followup.send(
            responses.get(result, "The force-send completed."),
            ephemeral=True,
        )
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.edit_message(
            content="Force-send cancelled.", view=None
        )
        self.stop()


class EventManagementCog(commands.Cog):
    """Executive/Manager commands for event publication and status."""

    def __init__(self, bot):
        self.bot = bot
        self.service = bot.events_service
        self.model = bot.events_model
        self.config = self.service.config

    @app_commands.command(
        name="set_event_time",
        description="Set or explicitly update the UTC departure time for an active claim.",
    )
    @app_commands.describe(
        claim_id="Claim ID shown in the claim report embed",
        departure_time="UTC/Zulu time, for example 1800Z or 18:00Z",
        replace="Explicitly replace an existing departure time",
    )
    async def set_event_time(
        self,
        interaction: discord.Interaction,
        claim_id: app_commands.Range[int, 1],
        departure_time: str,
        replace: bool = False,
    ):
        if not (
            _is_manager(interaction.user, self.config)
            or _has_role(interaction.user, self.config.coordinator_role_id)
        ):
            await interaction.response.send_message(
                "Only the Event Coordinator, Executive, or Manager can set an event time.",
                ephemeral=True,
            )
            return
        normalized_time = normalize_zulu_time(departure_time)
        if normalized_time is None:
            await interaction.response.send_message(
                "Enter a valid UTC/Zulu time in `HHMMZ` or `HH:MMZ` format.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            claim = await self.model.get_claim_by_id(claim_id)
            if (
                not claim
                or claim.get("claim_status") != "claimed"
                or not claim.get("active_claim")
            ):
                await interaction.followup.send(
                    "That claim is no longer active.",
                    ephemeral=True,
                )
                return
            existing_time = event_time_options(
                str(claim.get("selected_time") or "")
            )
            if existing_time and not replace:
                await interaction.followup.send(
                    "This claim already has a departure time. Set `replace: True` "
                    "to explicitly update it.",
                    ephemeral=True,
                )
                return
            event_date = claim["event_date"]
            if isinstance(event_date, datetime):
                event_date = event_date.date()
            reminder_at = reminder_time_for(event_date, normalized_time)
            updated = await self.model.set_claim_departure_time(
                claim_id,
                normalized_time,
                reminder_at,
                replace_existing=replace,
                expected_selected_time=claim.get("selected_time"),
            )
        except Exception:
            logger.exception(
                "Could not set event time for claim %s; initiated by %s.",
                claim_id,
                interaction.user.id,
            )
            await interaction.followup.send(
                "The event time could not be saved. Please try again later.",
                ephemeral=True,
            )
            return
        if not updated:
            await interaction.followup.send(
                "The claim changed before the time could be saved. Verify it is still "
                "active and use `replace: True` only when intentionally changing an "
                "existing time.",
                ephemeral=True,
            )
            return
        logger.info(
            "User %s set event time for claim %s to %s (replace=%s).",
            interaction.user.id,
            claim_id,
            normalized_time,
            replace,
        )
        try:
            report_updated = await self.service.sync_claim_departure_time(
                claim_id
            )
        except Exception:
            logger.exception(
                "Could not update the claim report for claim %s after its "
                "departure time was saved.",
                claim_id,
            )
            report_updated = False
        tip_status = ""
        # Setting the same time again isn't news for the lead.
        if existing_time != (normalized_time,):
            try:
                if await self.service.send_discord_event_tip(claim_id):
                    tip_status = " The lead was told when I'll create the Discord event."
            except Exception:
                logger.exception(
                    "Could not send the Discord event tip for claim %s.", claim_id
                )
                tip_status = (
                    " I couldn't tell the lead in the weekly thread that I'll create "
                    "the Discord event 30 hours before departure."
                )
        reminder_status = (
            "The one-hour reminder is scheduled."
            if reminder_at
            else "The one-hour reminder time has passed, so no reminder was scheduled."
        )
        report_status = (
            ""
            if report_updated
            else (
                " The time was saved, but the Google Sheets schedule, weekly "
                "announcement, or claim report could not be updated. The bot "
                "will retry synchronization after a restart."
            )
        )
        await interaction.followup.send(
            f"Saved departure time **{normalized_time}** for claim `{claim_id}`. "
            f"{reminder_status}{tip_status}{report_status}",
            ephemeral=True,
        )

    @app_commands.command(
        name="force_send_events",
        description="Fetch the latest sheet data and publish this week's schedule.",
    )
    @app_commands.describe(
        republish=(
            "Explicitly confirm updating an existing announcement without role pings"
        ),
        replace_deleted=(
            "Allow a replacement only if Discord confirms the saved announcement "
            "was deleted"
        ),
    )
    async def force_send_events(
        self,
        interaction: discord.Interaction,
        republish: bool = False,
        replace_deleted: bool = False,
    ):
        if not _is_manager(interaction.user, self.config):
            await interaction.response.send_message(
                "Only users with the Executive or Manager role can use this command.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        week_start = active_week_start(utc_now())
        week_id = week_identifier(week_start)
        try:
            publication = await self.model.get_week(week_id)
        except Exception:
            logger.exception("Could not look up the event publication.")
            await interaction.followup.send(
                "The publication status could not be checked. Please try again later.",
                ephemeral=True,
            )
            return
        if (
            publication
            and publication.get("status") == "published"
            and not republish
            and not replace_deleted
        ):
            await interaction.followup.send(
                "This week's announcement already exists. No duplicate was sent. "
                "To update it, use `republish: True`; to replace it only if it was "
                "deleted, use `replace_deleted: True`.",
                ephemeral=True,
            )
            return
        replacement_recovery = bool(
            replace_deleted
            and publication
            and publication.get("status") == "publishing"
            and publication.get("message_id")
        )
        if (
            publication
            and publication.get("status") == "publishing"
            and not replacement_recovery
        ):
            await interaction.followup.send(
                "A publication for this week is already in progress.",
                ephemeral=True,
            )
            return
        if publication and publication.get("status") == "published":
            if republish and replace_deleted:
                action = (
                    "update the existing announcement or replace it only if Discord "
                    "confirms it was deleted"
                )
            elif republish:
                action = "update the existing announcement without re-pinging either role"
            else:
                action = "replace the announcement only if Discord confirms it was deleted"
        elif replacement_recovery:
            action = (
                "recover the deleted announcement replacement without sending a "
                "duplicate"
            )
        else:
            action = "publish the weekly announcement and create its thread"
        view = ForceSendConfirmation(
            self,
            interaction.user.id,
            week_start,
            republish,
            replace_deleted,
            expected_status=publication.get("status") if publication else None,
            expected_message_id=(
                str(publication["message_id"])
                if publication and publication.get("message_id")
                else None
            ),
        )
        await interaction.followup.send(
            f"Confirm that you want to {action} for **{_date_range(week_start)}**. "
            "The bot will retrieve the latest Google Sheets data.",
            view=view,
            ephemeral=True,
        )

    @app_commands.command(
        name="event_status",
        description="View this week's events, the next event and next week's plan.",
    )
    async def event_status(self, interaction: discord.Interaction):
        if not _is_manager(interaction.user, self.config):
            await interaction.response.send_message(
                "Only users with the Executive or Manager role can use this command.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        week_start = active_week_start(utc_now())
        week_id = week_identifier(week_start)
        try:
            publication, events = await self.service.active_schedule(week_id)
            event_hosts = await self.service.event_hosts(week_id)
            reminders = await self.model.count_reminders(week_id)
        except Exception:
            logger.exception("Could not load event status from the database.")
            await interaction.followup.send(
                "Event status could not be loaded. Please try again later.",
                ephemeral=True,
            )
            return
        claimed_count = sum(bool(hosts.claims) for hosts in event_hosts.values())
        channel = self.bot.get_channel(self.config.announcement_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(
                    self.config.announcement_channel_id
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                logger.exception("Could not verify the events announcement channel.")
        channel_status = (
            f"<#{self.config.announcement_channel_id}> "
            f"({'available' if channel else 'unavailable'})"
        )

        if publication and publication.get("status") == "published":
            publication_status = "Published"
            message_id = publication.get("message_id") or "Not recorded"
            thread_id = publication.get("thread_id") or "Not created"
            last_sync = publication.get("google_sync_at")
            if last_sync:
                last_sync = _format_utc(last_sync)
        else:
            publication_status = (
                publication.get("status", "Not published")
                if publication
                else "Not published"
            )
            message_id = "Not published"
            thread_id = "Not created"
            last_sync = "Not yet retrieved"

        if not self.config.service_account_file or not os.path.isfile(
            self.config.service_account_file
        ):
            sheets_status = "Not configured (service-account file missing)"
        elif self.service.sheets.last_error:
            sheets_status = "Last retrieval failed; check logs"
        elif publication and publication.get("google_sync_at"):
            sheets_status = "Last retrieval succeeded"
        else:
            sheets_status = "Configured; not yet retrieved"

        next_event = _describe_next_event(events, event_hosts, utc_now())
        next_week_name, next_week = await self._describe_next_week(week_start)

        claim_status_lines = []
        for event in events:
            hosts = event_hosts.get(str(event["event_id"]), EventHosts())
            status = f"Claimed by {hosts.mentions}" if hosts.claims else "Unclaimed"
            if hosts.limit > 1:
                status += f" ({hosts.spots_text})"
            claim_status_lines.append(
                f"- {event['event_name'][:120]} - {status}"
            )
        pages = _paginate_lines(claim_status_lines)

        def build_embed(page_index: int) -> discord.Embed:
            embed = discord.Embed(
                title="Weekly Events Status",
                description=f"**Week:** {_date_range(week_start)}",
                color=self.config.embed_colour,
            )
            embed.add_field(name="Events", value=str(len(events)), inline=True)
            embed.add_field(name="Claimed", value=str(claimed_count), inline=True)
            embed.add_field(
                name="Unclaimed",
                value=str(max(0, len(events) - claimed_count)),
                inline=True,
            )
            field_name = (
                f"Claim status (Page {page_index + 1}/{len(pages)})"
                if len(pages) > 1
                else "Claim status"
            )
            embed.add_field(
                name=field_name,
                value=pages[page_index],
                inline=False,
            )
            embed.add_field(name="Next event", value=next_event, inline=False)
            embed.add_field(name=next_week_name, value=next_week, inline=False)
            embed.add_field(name="Publication", value=publication_status, inline=True)
            embed.add_field(name="Announcement channel", value=channel_status, inline=False)
            embed.add_field(name="Announcement message ID", value=str(message_id), inline=True)
            embed.add_field(name="Weekly thread ID", value=str(thread_id), inline=True)
            embed.add_field(name="Google Sheets", value=sheets_status, inline=False)
            embed.add_field(name="Last successful sheet retrieval", value=str(last_sync), inline=False)
            embed.add_field(
                name="Reminders",
                value=(
                    f"Pending: {reminders['pending']} | "
                    f"Completed: {reminders['completed']}"
                ),
                inline=False,
            )
            return embed

        view = (
            EventStatusView(interaction.user.id, build_embed, len(pages))
            if len(pages) > 1
            else discord.utils.MISSING
        )
        await interaction.followup.send(
            embed=build_embed(0),
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


    async def _describe_next_week(self, week_start: date) -> tuple[str, str]:
        """When next week's post goes out, and which events the sheet has so far."""
        next_start = week_start + timedelta(days=7)
        post_at = datetime.combine(
            next_start - timedelta(days=1), time(16, 0), tzinfo=timezone.utc
        )
        name = f"Next week ({_date_range(next_start)})"
        text = f"Weekly post: {_timestamp(post_at)}\n"
        try:
            events, _ = await self.service.fetch_week_events(next_start)
        except MissingMonthTabsError as exc:
            return name, f"{text}⚠️ {exc}"
        except Exception:
            logger.exception("Could not read next week's events for the status.")
            return name, f"{text}⚠️ The Google Sheet could not be read."
        if not events:
            return name, (
                f"{text}No events in the sheet yet. The CMO and Marketing Manager "
                "are reminded 24, 12 and 1 hour before the post."
            )
        lines = [
            f"- {event.event_date.strftime('%a %d %b')}, "
            f"{event.event_time or 'no time yet'}: {event.name[:80]}"
            + (f" (lead: {event.lead[:80]})" if event.lead else "")
            for event in events
        ]
        text += f"Events in the sheet: {len(events)}\n"
        for shown in range(len(lines), -1, -1):
            hidden = len(lines) - shown
            more = [f"- and {hidden} more"] if hidden else []
            value = text + "\n".join(lines[:shown] + more)
            if len(value) <= 1024:
                break
        return name, value


def _timestamp(moment: datetime) -> str:
    seconds = int(moment.timestamp())
    return f"<t:{seconds}:F> (<t:{seconds}:R>)"


def _describe_next_event(
    events: list[dict], event_hosts: dict[str, EventHosts], now: datetime
) -> str:
    """The next event of the published week, and when its lead should announce it."""
    upcoming = []
    for event in events:
        event_date = event["event_date"]
        if isinstance(event_date, datetime):
            event_date = event_date.date()
        hosts = event_hosts.get(str(event["event_id"]), EventHosts())
        claimed_time = hosts.claims[0].get("selected_time") if hosts.claims else None
        selected_time = claimed_time or event.get("event_time")
        departure = event_departure_datetime(event_date, selected_time or "")
        if departure > now if departure else event_date >= now.date():
            end_of_day = datetime.combine(event_date, time.max, tzinfo=timezone.utc)
            upcoming.append((departure or end_of_day, departure, event, hosts))
    if not upcoming:
        return "No more events in the published week."
    _, departure, event, hosts = min(upcoming, key=lambda item: item[0])
    lead = hosts.mentions or "Unclaimed"
    text = f"**{event['event_name'][:200]}**\nLead: {lead}\n"
    if departure is None:
        event_date = event["event_date"]
        return f"{text}Date: {event_date.strftime('%d %B %Y')}, no departure time yet"
    return (
        f"{text}Departure: {_timestamp(departure)}\n"
        f"Announce it: {_timestamp(departure - timedelta(hours=24))}"
    )


def _paginate_lines(lines: list[str], max_length: int = 1024) -> list[str]:
    if not lines:
        return ["No events scheduled."]
    pages: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in lines:
        addition = len(line) + (1 if current else 0)
        if current and current_len + addition > max_length:
            pages.append("\n".join(current))
            current = [line[:max_length]]
            current_len = len(current[0])
        else:
            current.append(line[:max_length])
            current_len += addition
    if current:
        pages.append("\n".join(current))
    return pages


class EventStatusView(discord.ui.View):
    def __init__(self, actor_id: int, build_embed, page_count: int):
        super().__init__(timeout=300)
        self.actor_id = actor_id
        self.build_embed = build_embed
        self.page_count = page_count
        self.page = 0
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.previous_button.disabled = self.page == 0
        self.next_button.disabled = self.page >= self.page_count - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.actor_id:
            await interaction.response.send_message(
                "Only the user who ran `/event_status` can change pages.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        self.page = max(0, self.page - 1)
        self._sync_buttons()
        await interaction.response.edit_message(
            embed=self.build_embed(self.page),
            view=self,
        )

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        self.page = min(self.page_count - 1, self.page + 1)
        self._sync_buttons()
        await interaction.response.edit_message(
            embed=self.build_embed(self.page),
            view=self,
        )


def _format_utc(value) -> str:
    if hasattr(value, "astimezone"):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return str(value)


async def setup(bot):
    await bot.add_cog(EventManagementCog(bot))
