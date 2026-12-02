import logging
from datetime import date, datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from services.events.parser import (
    active_week_start,
    event_time_options,
    is_event_past,
    utc_now,
    week_identifier,
)
from services.events.event_service import (
    ClaimNotificationResult,
    reminder_time_for,
)

logger = logging.getLogger(__name__)
_PAGE_SIZE = 25


def _has_role(member, role_id: int) -> bool:
    return bool(
        role_id
        and getattr(member, "roles", None)
        and any(role.id == role_id for role in member.roles)
    )


def _has_manager_role(member, config) -> bool:
    allowed = {config.executive_role_id, config.manager_role_id} - {0}
    return bool(
        allowed
        and getattr(member, "roles", None)
        and any(role.id in allowed for role in member.roles)
    )


def _event_date(value) -> date:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.date()
    return value


class EventSelect(discord.ui.Select):
    def __init__(self, parent: "EventSelectView"):
        self.view_ref = parent
        start = parent.page * _PAGE_SIZE
        events = parent.events[start : start + _PAGE_SIZE]
        options = [
            discord.SelectOption(
                label=event["event_name"][:100],
                description=(
                    f"{_event_date(event['event_date']).strftime('%d %b')} "
                    f"• {event.get('route') or 'Route not listed'}"
                )[:100],
                value=event["event_id"],
            )
            for event in events
        ]
        super().__init__(
            placeholder="Choose an available event",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="event_claim_select",
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view_ref.select_event(interaction, self.values[0])


class EventSelectView(discord.ui.View):
    def __init__(
        self,
        cog,
        week_id: str,
        events: list[dict],
        claimed: set[str],
        now: datetime | None = None,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.week_id = week_id
        now = now or utc_now()
        self.events = [
            event
            for event in events
            if event["event_id"] not in claimed
            and not is_event_past(
                _event_date(event["event_date"]),
                event.get("event_time") or "",
                now,
            )
        ]
        self.page = 0
        self._add_select()
        self.previous_button.disabled = True
        self.next_button.disabled = len(self.events) <= _PAGE_SIZE

    def _add_select(self):
        self.clear_items()
        self.add_item(EventSelect(self))
        if len(self.events) > _PAGE_SIZE:
            self.add_item(self.previous_button)
            self.add_item(self.next_button)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        self.page = max(0, self.page - 1)
        self._add_select()
        self.previous_button.disabled = self.page == 0
        self.next_button.disabled = (self.page + 1) * _PAGE_SIZE >= len(self.events)
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        self.page = min(
            (len(self.events) - 1) // _PAGE_SIZE,
            self.page + 1,
        )
        self._add_select()
        self.previous_button.disabled = self.page == 0
        self.next_button.disabled = (self.page + 1) * _PAGE_SIZE >= len(self.events)
        await interaction.response.edit_message(view=self)

    async def select_event(self, interaction: discord.Interaction, event_id: str):
        if not _has_role(interaction.user, self.cog.config.staff_role_id):
            await interaction.response.send_message(
                "You need the configured Staff role to claim an event.",
                ephemeral=True,
            )
            return
        event = next(
            (item for item in self.events if item["event_id"] == event_id),
            None,
        )
        if event is None:
            await interaction.response.send_message(
                "That event is no longer available.", ephemeral=True
            )
            return
        options = event_time_options(event.get("event_time") or "")
        if len(options) > 1:
            await interaction.response.send_message(
                f"Choose a departure time for **{event['event_name']}**:",
                view=EventTimeSelectView(self.cog, self.week_id, event, options),
                ephemeral=True,
            )
            return
        selected_time = options[0] if options else None
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.claim_selected_event(
            interaction,
            self.week_id,
            event,
            selected_time,
        )


class EventTimeSelect(discord.ui.Select):
    def __init__(self, parent: "EventTimeSelectView"):
        self.view_ref = parent
        super().__init__(
            placeholder="Choose a time",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label=value, value=value)
                for value in parent.time_options
            ],
            custom_id="event_time_select",
        )

    async def callback(self, interaction: discord.Interaction):
        if not _has_role(interaction.user, self.view_ref.cog.config.staff_role_id):
            await interaction.response.send_message(
                "You need the configured Staff role to claim an event.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.view_ref.cog.claim_selected_event(
            interaction,
            self.view_ref.week_id,
            self.view_ref.event,
            self.values[0],
        )


class EventTimeSelectView(discord.ui.View):
    def __init__(self, cog, week_id: str, event: dict, time_options: tuple[str, ...]):
        super().__init__(timeout=300)
        self.cog = cog
        self.week_id = week_id
        self.event = event
        self.time_options = time_options
        self.add_item(EventTimeSelect(self))


class ClaimCancelSelect(discord.ui.Select):
    def __init__(self, view_ref: "ClaimCancelView"):
        self.view_ref = view_ref
        start = view_ref.page * _PAGE_SIZE
        claims = view_ref.claims[start : start + _PAGE_SIZE]
        super().__init__(
            placeholder="Choose a claim to cancel",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=claim["event_name"][:100],
                    description=(
                        f"{_event_date(claim['event_date']).strftime('%d %b')} "
                        f"claimed by {claim['claimed_by']}"
                    )[:100],
                    value=str(claim["id"]),
                )
                for claim in claims
            ],
            custom_id="event_claim_cancel_select",
        )

    async def callback(self, interaction: discord.Interaction):
        await self.view_ref.cancel_claim(interaction, int(self.values[0]))


class ClaimCancelView(discord.ui.View):
    def __init__(self, cog, claims: list[dict]):
        super().__init__(timeout=300)
        self.cog = cog
        self.claims = claims
        self.page = 0
        self._refresh_items()

    def _refresh_items(self):
        self.clear_items()
        self.add_item(ClaimCancelSelect(self))
        if len(self.claims) > _PAGE_SIZE:
            self.add_item(self.previous_button)
            self.add_item(self.next_button)
        self.previous_button.disabled = self.page == 0
        self.next_button.disabled = (self.page + 1) * _PAGE_SIZE >= len(self.claims)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        self.page = max(0, self.page - 1)
        self._refresh_items()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        self.page = min(
            (len(self.claims) - 1) // _PAGE_SIZE,
            self.page + 1,
        )
        self._refresh_items()
        await interaction.response.edit_message(view=self)

    async def cancel_claim(self, interaction: discord.Interaction, claim_id: int):
        manager = _has_manager_role(interaction.user, self.cog.config)
        claim = next(
            (item for item in self.claims if item["id"] == claim_id),
            None,
        )
        if not claim:
            await interaction.response.send_message(
                "That claim is no longer available.",
                ephemeral=True,
            )
            return
        if (
            not manager
            and str(claim.get("claimed_by")) != str(interaction.user.id)
        ):
            await interaction.response.send_message(
                "You can only cancel your own claim unless you are an Executive "
                "or Manager.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            cancelled = await self.cog.service.cancel_claim(
                claim_id,
                interaction.user,
                utc_now(),
            )
        except Exception:
            logger.exception(
                "Could not cancel event claim %s (week=%s, event=%s, actor=%s).",
                claim_id,
                claim["week_id"],
                claim["event_id"],
                interaction.user.id,
            )
            await interaction.followup.send(
                "The claim could not be cancelled. Please try again later.",
                ephemeral=True,
            )
            self.stop()
            return
        if not cancelled:
            await interaction.followup.send(
                "That claim is no longer active or does not belong to you.",
                ephemeral=True,
            )
            self.stop()
            return
        lead_updated = await self.cog.service.sync_announcement_event_lead(
            claim["week_id"], str(claim["event_id"])
        )
        claim = next(
            item for item in self.claims if item["id"] == claim_id
        )
        try:
            saved_claim = await self.cog.model.get_claim_by_id(claim_id)
            if not saved_claim:
                raise RuntimeError("The cancelled claim record could not be retrieved.")
            delivered = await self.cog.service.send_claim_cancellation_notification(
                saved_claim
            )
        except Exception:
            logger.exception(
                "Claim %s was cancelled (week=%s, event=%s, actor=%s, "
                "lead_updated=%s); public notice will be retried.",
                claim_id,
                claim["week_id"],
                claim["event_id"],
                interaction.user.id,
                lead_updated,
            )
            delivered = False

        logger.info(
            "Event claim %s cancelled (week=%s, event=%s, actor=%s, "
            "lead_updated=%s, thread_notified=%s).",
            claim_id,
            claim["week_id"],
            claim["event_id"],
            interaction.user.id,
            lead_updated,
            delivered,
        )
        if not delivered:
            await interaction.followup.send(
                f"Claim cancelled for **{claim['event_name']}**. The public thread "
                "notice is queued for automatic retry."
                + (
                    ""
                    if lead_updated
                    else " The Google Sheets/announcement Lead field is also queued "
                    "for retry; please notify a manager if it does not update."
                ),
                ephemeral=True,
            )
            self.stop()
            return
        confirmation = (
            f"Claim cancelled for **{claim['event_name']}**. The event is available "
            "for another staff member to claim."
        )
        if not lead_updated:
            confirmation += (
                " The Google Sheets/announcement Lead field is queued for retry; "
                "please notify a manager if it does not update."
            )
        await interaction.followup.send(confirmation, ephemeral=True)
        self.stop()


class EventClaimsCog(commands.Cog):
    """Staff-only event claim command and public claim notifications."""

    def __init__(self, bot):
        self.bot = bot
        self.service = bot.events_service
        self.model = bot.events_model
        self.config = self.service.config

    @app_commands.command(
        name="claim_event",
        description="Claim an available event from the published weekly schedule.",
    )
    async def claim_event(self, interaction: discord.Interaction):
        if not _has_role(interaction.user, self.config.staff_role_id):
            await interaction.response.send_message(
                "You need the configured Staff role to claim an event.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = utc_now()
        week_start = active_week_start(now)
        week_id = week_identifier(week_start)
        try:
            publication, events = await self.service.active_schedule(week_id)
        except Exception:
            logger.exception("Could not retrieve the published event schedule.")
            await interaction.followup.send(
                "The event schedule could not be loaded. Please try again later.",
                ephemeral=True,
            )
            return
        if not publication or publication.get("status") != "published":
            await interaction.followup.send(
                "There is no published event schedule for this week yet.",
                ephemeral=True,
            )
            return
        if not publication.get("thread_id"):
            await interaction.followup.send(
                "The weekly event thread is not available yet. Please try again later.",
                ephemeral=True,
            )
            return
        try:
            claimed = await self.model.get_claimed_event_ids(week_id)
        except Exception:
            logger.exception("Could not check event claim availability.")
            await interaction.followup.send(
                "Event availability could not be checked. Please try again later.",
                ephemeral=True,
            )
            return
        available = [
            event
            for event in events
            if event["event_id"] not in claimed
            and not is_event_past(
                _event_date(event["event_date"]),
                event.get("event_time") or "",
                now,
            )
        ]
        if not available:
            await interaction.followup.send(
                "There are no unclaimed upcoming events available in this week's schedule.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            "Select an event to claim:",
            view=EventSelectView(self, week_id, events, claimed, now),
            ephemeral=True,
        )

    @app_commands.command(
        name="cancel_event_claim",
        description=(
            "Cancel your own claim; Executives and Managers may cancel any claim."
        ),
    )
    async def cancel_event_claim(self, interaction: discord.Interaction):
        manager = _has_manager_role(interaction.user, self.config)
        await interaction.response.defer(ephemeral=True, thinking=True)
        week_id = week_identifier(active_week_start(utc_now()))
        try:
            claims = await self.model.get_week_claims(
                week_id,
                None if manager else interaction.user.id,
            )
        except Exception:
            logger.exception("Could not retrieve event claims for cancellation.")
            await interaction.followup.send(
                "Your active claims could not be loaded. Please try again later.",
                ephemeral=True,
            )
            return
        if not claims:
            await interaction.followup.send(
                "There are no active claims available to cancel for this week.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            "Select the event claim to cancel:",
            view=ClaimCancelView(self, claims),
            ephemeral=True,
        )

    async def claim_selected_event(
        self,
        interaction: discord.Interaction,
        week_id: str,
        event: dict,
        selected_time: str | None,
    ):
        if not _has_role(interaction.user, self.config.staff_role_id):
            await interaction.followup.send(
                "You need the configured Staff role to claim an event.",
                ephemeral=True,
            )
            return
        now = utc_now()
        if week_id != week_identifier(active_week_start(now)):
            await interaction.followup.send(
                "The weekly schedule changed while you were selecting an event. "
                "Please reopen `/claim_event`.",
                ephemeral=True,
            )
            return
        event_date = _event_date(event["event_date"])
        if is_event_past(event_date, event.get("event_time") or "", now):
            await interaction.followup.send(
                "This event has already passed and can no longer be claimed. "
                "Please select an upcoming event.",
                ephemeral=True,
            )
            return
        reminder_at = reminder_time_for(event_date, selected_time)
        is_coordinator = _has_role(
            interaction.user, self.config.coordinator_role_id
        )
        try:
            claimed = await self.model.claim_event(
                week_id,
                event["event_id"],
                interaction.user.id,
                selected_time,
                now,
                reminder_at,
                is_coordinator=is_coordinator,
            )
        except Exception:
            logger.exception("Could not save an event claim.")
            await interaction.followup.send(
                "The event claim could not be saved. Please try again later.",
                ephemeral=True,
            )
            return
        if not claimed:
            message = "That event has already been claimed or is no longer available."
            if is_coordinator:
                message += (
                    " You may also have reached the maximum of 2 Coordinator "
                    "claims for this week."
                )
            await interaction.followup.send(
                message,
                ephemeral=True,
            )
            return

        lead_updated = await self.service.sync_announcement_event_lead(
            week_id,
            str(event["event_id"]),
            claimant_name=(
                getattr(interaction.user, "display_name", None)
                or getattr(interaction.user, "global_name", None)
                or getattr(interaction.user, "name", None)
            ),
            claimant_id=interaction.user.id,
        )
        if not lead_updated:
            logger.error(
                "Claim for event %s in %s was saved, but Google Sheets or the "
                "announcement could not be synchronized.",
                event["event_id"],
                week_id,
            )

        try:
            claim = await self.model.get_claim(week_id, event["event_id"])
        except Exception:
            logger.exception("Could not retrieve the saved event claim.")
            await interaction.followup.send(
                "Your claim was saved, but its notification could not be prepared. "
                "The bot will retry automatically.",
                ephemeral=True,
            )
            return
        if not claim:
            await interaction.followup.send(
                "Your claim was saved, but the claim record could not be retrieved. "
                "Please notify a manager.",
                ephemeral=True,
            )
            return
        try:
            notification_result = await self.service.send_claim_notification(
                claim
            )
        except Exception:
            logger.exception("Claim was saved, but its notification needs retry.")
            notification_result = ClaimNotificationResult.FAILED

        if notification_result in (
            ClaimNotificationResult.DELIVERED,
            ClaimNotificationResult.ALREADY_DELIVERED,
        ):
            confirmation = (
                f"You claimed **{event['event_name']}**. "
                "The thread has been notified."
            )
        elif notification_result == ClaimNotificationResult.QUEUED_FOR_RETRY:
            confirmation = (
                f"Your claim for **{event['event_name']}** was saved, but the "
                "thread notification is queued for retry. Do not submit another "
                "claim."
            )
        elif notification_result == ClaimNotificationResult.STATE_CHANGED:
            confirmation = (
                f"Your claim for **{event['event_name']}** was saved, but the "
                "notification state or weekly thread changed before delivery "
                "could be confirmed. Please check the event thread; do not "
                "submit another claim."
            )
        else:
            confirmation = (
                f"Your claim for **{event['event_name']}** was saved, but the "
                "bot could not confirm notification delivery. Please notify a "
                "manager; do not submit another claim."
            )
        if not lead_updated:
            confirmation += (
                " The Sheets/announcement schedule could not be updated; "
                "please notify a manager."
            )
        await interaction.followup.send(confirmation, ephemeral=True)

async def setup(bot):
    await bot.add_cog(EventClaimsCog(bot))
