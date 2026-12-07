"""Pilot Re-engagement system targeting inactive Fleet pilots with Ready Now aircraft.

Follows a 3-wave re-nudge cycle spaced 1 hour apart, followed by an 8-hour wait.
Targeted at Middle Eastern peak hours (UTC+3) prioritizing pilots currently active in Discord.
"""

from datetime import datetime, timedelta, timezone
import asyncio
import logging
import os
import random
import time
from typing import Any, Dict, List, Optional, Set

import discord
from discord import app_commands
from discord.ext import commands

from api.if_live_manager import IFLiveRateLimitError, RequestPriority, if_live_context

from cogs.airline_hubs import (
    DEFAULT_HUB_ICAO,
    RETIRED_REGISTRATIONS,
    hubs_for_registration,
    is_cargo_registration,
)
from cogs.available_aircraft_cog import (
    _active_schedules,
    _aircraft_model,
    _get,
    _is_unavailable_status,
    _next_claimable_index,
)
from cogs.dm_logging import DM_LOG_CHANNEL_ID, post_dm_report

log = logging.getLogger(__name__)


def _crew_user_id(member: Any) -> str:
    for key in ("userId", "user_id", "ifuserid", "id"):
        value = _get(member, key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _connected_routes(first: Dict[str, Any], second: Dict[str, Any]) -> bool:
    dest = str(_get(first, "destination_icao", "") or "").strip().upper()
    orig = str(_get(second, "origin_icao", "") or "").strip().upper()
    return bool(dest and orig and dest == orig)


def _schedules_for_aircraft(schedules: List[Any], aircraft_id: str) -> List[Any]:
    expected_id = str(aircraft_id)
    return [r for r in schedules or [] if str(_get(r, "aircraft_id") or "") == expected_id]


def _route_status(route: Any) -> Optional[int]:
    try:
        return int(_get(route, "status"))
    except (TypeError, ValueError):
        return None


def _build_cargo_route_chain(
    schedules: List[Any], start_index: int = 0, max_routes: int = 2
) -> List[Any]:
    if start_index < 0 or start_index >= len(schedules):
        return []
    routes = []
    previous = None
    for route in schedules[start_index:]:
        if len(routes) >= max_routes:
            break
        if (
            _is_unavailable_status(route)
            or _route_status(route) in {6, 7, 10}
            or (_get(route, "crew", []) or [])
        ):
            break
        orig = str(_get(route, "origin_icao", "") or "").strip().upper()
        dest = str(_get(route, "destination_icao", "") or "").strip().upper()
        if not orig or not dest:
            break
        if previous is not None and not _connected_routes(previous, route):
            break
        routes.append(route)
        previous = route
    return routes


def _build_connected_route_chain(
    schedules: List[Any], start_index: int, hub_icao: Any
) -> List[Any]:
    if start_index < 0 or start_index >= len(schedules):
        return []
    if isinstance(hub_icao, str):
        hubs = {hub_icao.strip().upper()}
    else:
        hubs = {str(hub).strip().upper() for hub in (hub_icao or (DEFAULT_HUB_ICAO,)) if hub}
    routes = []
    previous = None
    for route in schedules[start_index:]:
        if _is_unavailable_status(route) or (_get(route, "crew", []) or []):
            return []
        orig = str(_get(route, "origin_icao", "") or "").strip().upper()
        dest = str(_get(route, "destination_icao", "") or "").strip().upper()
        if not orig or not dest:
            return []
        if previous is not None and not _connected_routes(previous, route):
            return []
        routes.append(route)
        if dest in hubs:
            return routes
        previous = route
    return []

ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
TOKEN_OWNER_ID = 1
FLEET_ROLE_ID = int(os.getenv("STOPPED_FLIGHT_FLEET_ROLE_ID", "0") or 0)
LOG_CHANNEL_ID = int(
    os.getenv("STOPPED_FLIGHT_DM_LOG_CHANNEL_ID")
    or os.getenv("STOPPED_FLIGHT_STAFF_CHANNEL_ID")
    or os.getenv("AIRCRAFT_STATUS_LOG_CHANNEL_ID")
    or os.getenv("FLIGHT_TRACKER_CHANNEL_ID")
    or "0"
)
GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)
QATAR_MAROON = 0x8A1538

# Timezone & Schedule configuration (Arabia Standard Time = UTC+3)
AST_OFFSET_HOURS = 3
MORNING_SESSION_HOUR_AST = int(os.getenv("REENGAGEMENT_MORNING_HOUR_AST", "10") or 10)  # 10:00 AM AST
EVENING_SESSION_HOUR_AST = int(os.getenv("REENGAGEMENT_EVENING_HOUR_AST", "20") or 20)  # 08:00 PM AST
WAVE_INTERVAL_MINUTES = 60
SESSION_COOLDOWN_HOURS = 8
MAX_WAVES = 3


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _now_ast() -> datetime:
    """Current time in Arabia Standard Time (UTC+3)."""
    return datetime.now(timezone(timedelta(hours=AST_OFFSET_HOURS)))


class ReengagementPromptView(discord.ui.View):
    """Interactive view attached to the re-engagement DM without emojis."""

    def __init__(
        self,
        aircraft_id: str = "",
        schedule_id: str = "",
        registration: str = "",
        route_str: str = "",
        cog: Optional[Any] = None,
    ):
        super().__init__(timeout=None)
        self.aircraft_id = aircraft_id
        self.schedule_id = schedule_id
        self.registration = registration
        self.route_str = route_str
        self.cog = cog

    @discord.ui.button(
        label="Request & Fly This Route",
        style=discord.ButtonStyle.success,
        custom_id="reengage:request_flight",
    )
    async def request_flight_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.defer(ephemeral=True)

        model = getattr(interaction.client, "reengagement_model", None)
        pilots_model = getattr(interaction.client, "pilots_model", None)
        manager = getattr(interaction.client, "if_live_manager", None)

        if not pilots_model:
            await interaction.followup.send(
                "Pilot database service is currently unavailable. Please try again shortly.",
                ephemeral=True,
            )
            return

        pilot = await pilots_model.get_pilot_by_discord_id(str(interaction.user.id))
        if not pilot or not pilot.get("ifuserid"):
            await interaction.followup.send(
                "Your Discord account is not linked to an active Infinite Flight pilot record. Please link your account or contact a staff member.",
                ephemeral=True,
            )
            return

        aircraft_id = self.aircraft_id
        registration = self.registration
        if (not aircraft_id or not registration) and model and interaction.message:
            try:
                nudge_row = await model.get_nudge_by_message_id(str(interaction.message.id))
                if nudge_row:
                    aircraft_id = aircraft_id or str(nudge_row.get("aircraft_id") or "")
                    registration = registration or str(nudge_row.get("registration") or "")
            except Exception:
                log.exception("Could not look up nudge record from message id")

        if not aircraft_id or not registration:
            await interaction.followup.send(
                "Aircraft details could not be resolved. Please use `/request-flight` to book manually.",
                ephemeral=True,
            )
            return

        if not manager:
            await interaction.followup.send(
                "Infinite Flight live manager is currently unavailable. Please try again shortly.",
                ephemeral=True,
            )
            return

        cog = self.cog or interaction.client.get_cog("PilotReengagementCog")
        live_fleet_svc = getattr(manager, "fleet_service", None)

        try:
            with if_live_context("Reengagement.claim", RequestPriority.HIGH):
                async with await manager.get_client(
                    TOKEN_OWNER_ID,
                    caller="Reengagement.claim",
                    priority=RequestPriority.HIGH,
                ) as client:
                    raw_schedules = None
                    if live_fleet_svc is not None:
                        shared_schedules = getattr(live_fleet_svc, "_schedules", None)
                        shared_at = float(getattr(live_fleet_svc, "_schedules_fetched_at", 0.0) or 0.0)
                        if shared_schedules is not None and shared_at > 0.0 and (time.monotonic() - shared_at) < 30.0:
                            raw_schedules = [
                                s for s in shared_schedules
                                if str(_get(s, "aircraft_id") or "") == str(aircraft_id)
                            ]
                    if raw_schedules is None:
                        raw_schedules = await client.list_aircraft_schedules(aircraft_id)
                    schedules = _schedules_for_aircraft(_active_schedules(raw_schedules), aircraft_id)

                    if not schedules:
                        await interaction.followup.send(
                            f"**{registration}** has no active scheduled routes. Please check the Flight Board or contact staff.",
                            ephemeral=True,
                        )
                        return

                    first_leg = schedules[0]
                    if _is_unavailable_status(first_leg) or bool(_get(first_leg, "crew", []) or []):
                        button.disabled = True
                        button.label = "No Longer Available"
                        if interaction.message:
                            try:
                                await interaction.message.edit(view=self)
                            except Exception:
                                pass
                        if cog and hasattr(cog, "expire_aircraft_nudges"):
                            try:
                                await cog.expire_aircraft_nudges(
                                    registration=registration,
                                    reason="This flight has already been claimed by another pilot.",
                                )
                            except Exception:
                                log.exception("Could not expire nudge messages for %s", registration)
                        await interaction.followup.send(
                            f"The upcoming flight for **{registration}** has already been claimed by another pilot or is no longer available.",
                            ephemeral=True,
                        )
                        return

                    # Build chain of legs (outbound + inbound)
                    is_cargo = is_cargo_registration(registration)
                    hubs = hubs_for_registration(registration)
                    if is_cargo:
                        routes_to_assign = _build_cargo_route_chain(schedules, start_index=0, max_routes=2)
                    else:
                        routes_to_assign = _build_connected_route_chain(schedules, start_index=0, hub_icao=hubs)

                    if not routes_to_assign:
                        routes_to_assign = [first_leg]
                        if (
                            len(schedules) > 1
                            and not bool(_get(schedules[1], "crew", []) or [])
                            and not _is_unavailable_status(schedules[1])
                            and _connected_routes(first_leg, schedules[1])
                        ):
                            routes_to_assign.append(schedules[1])

                    for r in routes_to_assign:
                        if bool(_get(r, "crew", []) or []) or _is_unavailable_status(r):
                            await interaction.followup.send(
                                f"One or more routes for **{registration}** are no longer available. Nothing was assigned; please run `/request-flight`.",
                                ephemeral=True,
                            )
                            return

                    pilot_if_user_id = str(pilot["ifuserid"])
                    assigned_routes = []
                    for current in routes_to_assign:
                        r_id = str(_get(current, "id"))
                        updated = await client.assign_crew(
                            r_id,
                            pilot_if_user_id,
                            0,  # Captain role
                        )
                        crew = _get(updated, "crew", []) or []
                        if not any(_crew_user_id(m) == pilot_if_user_id for m in crew):
                            log.error("Pilot %s was not verified on route %s", pilot_if_user_id, r_id)
                            break
                        assigned_routes.append(current)

                    if not assigned_routes:
                        await interaction.followup.send(
                            "Could not complete the flight assignment in Infinite Flight. Please try again or contact staff.",
                            ephemeral=True,
                        )
                        return

        except IFLiveRateLimitError as e:
            log.warning("Rate limited assigning re-engagement flight for %s: %s", registration, e)
            await interaction.followup.send(
                f"Infinite Flight Live is temporarily rate-limited ({e}). Please wait a moment and try again.",
                ephemeral=True,
            )
            return

        except Exception as e:
            log.exception("Error assigning re-engagement flight for %s", registration)
            await interaction.followup.send(
                f"An error occurred while booking this flight: {e}. Please contact a staff member or try `/request-flight`.",
                ephemeral=True,
            )
            return

        # Update nudge status to 'claimed'
        if model and interaction.message:
            try:
                await model.update_nudge_status(str(interaction.message.id), "claimed")
            except Exception:
                log.exception("Could not update nudge click status")

        # Terminate active campaign for this aircraft since it's now booked
        if cog and hasattr(cog, "_active_campaigns") and registration in cog._active_campaigns:
            del cog._active_campaigns[registration]
            cog._last_session_finished_at = _utcnow()

        # Disable button on message
        button.disabled = True
        button.label = "Claimed & Booked"
        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except Exception:
                pass

        pilot_callsign = pilot.get("callsign", "Captain")

        # Expire any other sent DMs for this aircraft so other pilots see it is booked
        if cog and hasattr(cog, "expire_aircraft_nudges"):
            try:
                await cog.expire_aircraft_nudges(
                    registration=registration,
                    reason=f"This flight has been booked by Captain {pilot_callsign}.",
                    exclude_message_id=str(interaction.message.id) if interaction.message else None,
                )
            except Exception:
                log.exception("Could not expire other nudge messages for %s", registration)
        route_lines = "\n".join(
            f"• **{_get(r, 'callsign') or registration}**: {_get(r, 'origin_icao')} → {_get(r, 'destination_icao')}"
            for r in assigned_routes
        )

        await interaction.followup.send(
            f"Flight booked successfully, Captain {pilot_callsign}!\n\n"
            f"You have been assigned as Captain to **{registration}** for the following leg(s):\n"
            f"{route_lines}\n\n"
            "Welcome back to the skies!",
            ephemeral=True,
        )

        staff_lines = [
            "**Pilot Re-engagement Claimed**",
            f"• **Pilot:** <@{interaction.user.id}> ({pilot_callsign})",
            f"• **Aircraft:** **{registration}**",
            f"• **Assigned Legs ({len(assigned_routes)}):**",
            route_lines,
        ]
        if cog and hasattr(cog, "_post_staff_report"):
            try:
                await cog._post_staff_report("\n".join(staff_lines))
            except Exception:
                log.exception("Could not post staff report for claimed re-engagement flight")

    @discord.ui.button(
        label="Snooze for 30 Days",
        style=discord.ButtonStyle.secondary,
        custom_id="reengage:snooze",
    )
    async def snooze_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        model = getattr(interaction.client, "reengagement_model", None)
        if model:
            try:
                await model.snooze_pilot(
                    discord_user_id=str(interaction.user.id),
                    snooze_days=30,
                )
            except Exception:
                log.exception("Could not record pilot snooze")

        button.disabled = True
        self.stop()
        if interaction.message:
            try:
                await interaction.message.edit(view=self)
            except Exception:
                pass

        await interaction.response.send_message(
            "Re-engagement alerts snoozed for **30 days**. We won't nudge you while you're taking time off. "
            "Take care, and welcome back whenever you're ready!",
            ephemeral=True,
        )


class PilotReengagementCog(commands.Cog):
    """Cog managing 3-wave pilot re-engagement for Ready Now aircraft."""

    CONSUMER_NAME = "pilot_reengagement"
    REENGAGEMENT_INTERVAL_SECONDS = 300.0

    def __init__(self, bot: commands.Bot, auto_start: bool = True):
        self.bot = bot
        self._active_campaigns: Dict[str, Dict[str, Any]] = {}
        self._last_session_finished_at: Optional[datetime] = None
        self._auto_start = auto_start
        self._last_cycle_at = 0.0
        if auto_start:
            self._register_with_coordinator()

    def _register_with_coordinator(self) -> None:
        manager = getattr(self.bot, "if_live_manager", None)
        fleet_service = getattr(manager, "fleet_service", None) if manager else None
        if fleet_service is not None and hasattr(fleet_service, "register_consumer"):
            fleet_service.register_consumer(self.CONSUMER_NAME, self.on_fleet_snapshot)
            try:
                fleet_service.start_coordinator()
            except Exception:
                pass

    def cog_unload(self):
        manager = getattr(self.bot, "if_live_manager", None)
        fleet_service = getattr(manager, "fleet_service", None) if manager else None
        if fleet_service is not None and hasattr(fleet_service, "unregister_consumer"):
            fleet_service.unregister_consumer(self.CONSUMER_NAME)

    async def on_fleet_snapshot(self, fleet_snapshot) -> None:
        """Coordinator consumer callback reusing the shared snapshot (0 IF v3 API calls)."""
        if not self._auto_start:
            return
        if hasattr(self.bot, "is_ready") and not self.bot.is_ready():
            return
        now = time.monotonic()
        if self._last_cycle_at > 0.0 and (now - self._last_cycle_at) < self.REENGAGEMENT_INTERVAL_SECONDS:
            return
        self._last_cycle_at = now
        try:
            await self._process_reengagement_cycle(fleet_snapshot=fleet_snapshot)
        except Exception:
            log.exception("Error in pilot re-engagement monitor cycle")

    async def _post_staff_report(self, report_text: str) -> bool:
        """Post a summary report to the designated staff/DM log channel."""
        posted = await post_dm_report(
            self.bot,
            report_text,
            log,
            "pilot-reengagement-wave",
        )
        if not posted and LOG_CHANNEL_ID:
            try:
                channel = self.bot.get_channel(LOG_CHANNEL_ID)
                if channel is None:
                    channel = await self.bot.fetch_channel(LOG_CHANNEL_ID)
                if channel:
                    await channel.send(
                        report_text,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return True
            except Exception:
                log.exception("Could not post re-engagement report to channel %s", LOG_CHANNEL_ID)
        return posted

    async def expire_aircraft_nudges(
        self,
        registration: str,
        reason: str = "This flight has already been claimed by another pilot.",
        exclude_message_id: Optional[str] = None,
    ) -> int:
        """Edit previously sent DMs for this aircraft to show it has been taken and disable their buttons."""
        model = getattr(self.bot, "reengagement_model", None)
        if not model:
            return 0

        try:
            active_nudges = await model.get_active_nudges_for_registration(registration)
        except Exception:
            log.exception("Could not fetch active nudges to expire for %s", registration)
            return 0

        if not active_nudges:
            return 0

        expired_ids = []
        for nudge in active_nudges:
            msg_id_str = str(nudge.get("message_id") or "")
            chan_id_str = str(nudge.get("channel_id") or "")
            if not msg_id_str or not chan_id_str:
                continue
            if exclude_message_id and msg_id_str == str(exclude_message_id):
                continue

            expired_ids.append(nudge["id"])

            try:
                channel = self.bot.get_channel(int(chan_id_str))
                if channel is None:
                    channel = await self.bot.fetch_channel(int(chan_id_str))
                if not channel:
                    continue

                msg = await channel.fetch_message(int(msg_id_str))
                if not msg:
                    continue

                expired_embeds = []
                for emb in msg.embeds:
                    emb_dict = emb.to_dict()
                    orig_title = emb_dict.get("title", "Aircraft Departure")
                    if not orig_title.startswith("[UNAVAILABLE]"):
                        emb_dict["title"] = f"[UNAVAILABLE] {orig_title}"
                    emb_dict["color"] = 0x72767D  # Neutral Discord gray
                    orig_desc = emb_dict.get("description", "")
                    if "Notice:" not in orig_desc:
                        emb_dict["description"] = f"{orig_desc}\n\n**Notice: {reason}**"
                    emb_dict["footer"] = {
                        "text": "Qatar Airways Virtual · Re-engagement · Flight No Longer Available"
                    }
                    expired_embeds.append(discord.Embed.from_dict(emb_dict))

                disabled_view = discord.ui.View()
                disabled_view.add_item(
                    discord.ui.Button(
                        label="Flight Claimed / Unavailable",
                        style=discord.ButtonStyle.secondary,
                        disabled=True,
                    )
                )

                await msg.edit(
                    embeds=expired_embeds if expired_embeds else discord.utils.MISSING,
                    view=disabled_view,
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.debug("Could not edit expired re-engagement message %s", msg_id_str)
            except Exception:
                log.warning("Unexpected error expiring re-engagement message %s", msg_id_str, exc_info=True)

        if expired_ids:
            try:
                await model.mark_nudges_expired(expired_ids)
            except Exception:
                log.exception("Could not mark nudges as expired in database for %s", registration)

        return len(expired_ids)

    def _get_ready_now_aircraft(self, fleet_snapshot) -> List[Dict[str, Any]]:
        """Identify aircraft that are Ready now (unassigned first leg, zero queue)."""
        ready_aircraft = []
        for ac in fleet_snapshot:
            registration = str(ac.registration or "").strip().upper()
            norm_reg = registration.replace("-", "")
            if (
                not registration
                or registration in RETIRED_REGISTRATIONS
                or norm_reg in RETIRED_REGISTRATIONS
            ):
                continue

            schedules = _active_schedules(getattr(ac, "schedules", []))
            if not schedules:
                continue

            claim_idx = _next_claimable_index(schedules)
            if claim_idx is None or claim_idx != 0:
                continue

            first_leg = schedules[0]
            origin = str(_get(first_leg, "origin_icao") or "???").upper()
            dest = str(_get(first_leg, "destination_icao") or "???").upper()
            schedule_id = str(_get(first_leg, "id") or "")
            callsign = str(_get(first_leg, "callsign") or registration).upper()

            model_name = ""
            if hasattr(self.bot, "aircraft_name_map") and self.bot.aircraft_name_map:
                model_name = self.bot.aircraft_name_map.get(ac.aircraft_id, "")
            if not model_name:
                model_name = _aircraft_model(ac) or "Aircraft"

            ready_aircraft.append(
                {
                    "aircraft_id": ac.aircraft_id,
                    "registration": registration,
                    "model": model_name,
                    "origin_icao": origin,
                    "destination_icao": dest,
                    "schedule_id": schedule_id,
                    "callsign": callsign,
                    "schedules": schedules,
                }
            )
        return ready_aircraft

    def _build_nudge_embed(
        self,
        candidate: Dict[str, Any],
        aircraft: Dict[str, Any],
        wave: int = 1,
    ) -> discord.Embed:
        """Create a personalized Discord embed without emojis."""
        callsign = candidate.get("callsign", "Captain")
        days = candidate.get("days_inactive", 14)

        title = f"Captain {callsign}, your aircraft is ready for departure!"
        if wave > 1:
            title = f"Captain {callsign}, open flight waiting on the ramp"

        embed = discord.Embed(
            title=title,
            description=(
                f"It's been **{days} days** since your last flight with Qatari Virtual. "
                "An aircraft is fueled and ready on the ramp for immediate departure with **zero wait time**."
            ),
            color=QATAR_MAROON,
            timestamp=datetime.now(timezone.utc),
        )

        route_val = f"**{aircraft['origin_icao']} → {aircraft['destination_icao']}**"
        ac_val = f"**{aircraft['registration']}** ({aircraft['model']})"

        embed.add_field(
            name="Ready Now Aircraft",
            value=f"{ac_val}\nFlight number: `{aircraft['callsign']}`",
            inline=False,
        )
        embed.add_field(
            name="Assigned Route",
            value=route_val,
            inline=True,
        )
        embed.add_field(
            name="Queue Status",
            value="**0 flights ahead** (Ramp Ready)",
            inline=True,
        )

        embed.set_footer(
            text=f"Max 1 alert / week"
        )
        return embed

    def _get_fleet_members(self, default_guild: Optional[discord.Guild] = None) -> Dict[str, discord.Member]:
        """Resolve fleet members from configured role, or fallback to guild members."""
        guild = self.bot.get_guild(GUILD_ID) if GUILD_ID else default_guild
        if not guild and hasattr(self.bot, "guilds") and self.bot.guilds:
            guild = self.bot.guilds[0]
        if not guild:
            return {}

        fleet_role = guild.get_role(FLEET_ROLE_ID) if FLEET_ROLE_ID else None
        if fleet_role and fleet_role.members:
            return {str(m.id): m for m in fleet_role.members if not m.bot}

        # Fallback to guild members if role is not configured or in unit test mocks
        members = getattr(guild, "members", []) or []
        return {str(m.id): m for m in members if not getattr(m, "bot", False)}

    def _select_candidate_for_aircraft(
        self,
        candidates: List[Dict[str, Any]],
        fleet_members: Dict[str, discord.Member],
        already_contacted: Set[str],
    ) -> Optional[Dict[str, Any]]:
        """Select 1 candidate pilot for an aircraft, prioritizing active Discord users with offline fallback."""
        online_pool = []
        offline_pool = []

        for cand in candidates:
            discord_id = str(cand["discordid"])
            if discord_id in already_contacted:
                continue

            member = fleet_members.get(discord_id)
            if not member:
                continue

            cand_with_member = {**cand, "member": member}
            if member.status in (discord.Status.online, discord.Status.idle, discord.Status.dnd):
                online_pool.append(cand_with_member)
            else:
                offline_pool.append(cand_with_member)

        # Prioritize online candidates; fallback to offline if no online candidates exist
        if online_pool:
            return random.choice(online_pool)
        elif offline_pool:
            return random.choice(offline_pool)
        return None

    def _is_session_time_ast(self) -> bool:
        """Check if current time in Qatar / AST is within morning or evening launch windows."""
        now_ast = _now_ast()
        hour = now_ast.hour

        # Morning window: e.g. 10:00 to 11:00 AST
        # Evening window: e.g. 20:00 to 21:00 AST
        is_morning = hour == MORNING_SESSION_HOUR_AST
        is_evening = hour == EVENING_SESSION_HOUR_AST
        return is_morning or is_evening

    async def _process_reengagement_cycle(self, fleet_snapshot: Any = None):
        """Main processing loop: handles Wave 2/3 follow-ups, and launches Wave 1 at session times."""
        manager = getattr(self.bot, "if_live_manager", None)
        model = getattr(self.bot, "reengagement_model", None)
        if not manager or not model:
            return

        now = _utcnow()

        # 1. Check live fleet state (consume coordinator snapshot directly when available)
        try:
            if fleet_snapshot is None:
                fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
            ready_aircraft = self._get_ready_now_aircraft(fleet_snapshot)
        except Exception:
            log.exception("Error checking live fleet in re-engagement cycle")
            return

        ready_by_reg = {ac["registration"]: ac for ac in ready_aircraft}

        # 2. Check and clean up existing campaigns
        finished_regs = []
        followup_needed: List[Dict[str, Any]] = []

        for reg, campaign in list(self._active_campaigns.items()):
            current_ready = ready_by_reg.get(reg)

            # If the aircraft is no longer ready now or its schedule changed/claimed, campaign terminates
            if not current_ready or current_ready["schedule_id"] != campaign["schedule_id"]:
                log.info("Re-engagement campaign for %s ended (claimed or departed).", reg)
                finished_regs.append(reg)
                continue

            # Check if 1 hour has elapsed since the last wave
            elapsed = (now - campaign["wave_sent_at"]).total_seconds()
            if elapsed >= (WAVE_INTERVAL_MINUTES * 60):
                next_wave = campaign["wave"] + 1
                if next_wave <= MAX_WAVES:
                    followup_needed.append(
                        {
                            "registration": reg,
                            "aircraft": current_ready,
                            "campaign": campaign,
                            "next_wave": next_wave,
                        }
                    )
                else:
                    log.info("Re-engagement campaign for %s completed all %s waves.", reg, MAX_WAVES)
                    finished_regs.append(reg)

        for reg in finished_regs:
            del self._active_campaigns[reg]
            self._last_session_finished_at = now
            try:
                await self.expire_aircraft_nudges(
                    registration=reg,
                    reason="This aircraft is no longer available on the ramp (claimed or departed).",
                )
            except Exception:
                log.exception("Error expiring nudges for finished campaign %s", reg)

        # 3. Query inactive pilot candidates
        try:
            candidates = await model.get_inactive_pilot_candidates(min_days=14, max_days=180, cooldown_days=7)
        except Exception:
            log.exception("Error querying inactive pilots in re-engagement cycle")
            return

        fleet_members = self._get_fleet_members()

        global_contacted_in_tick: Set[str] = set()

        # 4. Handle follow-up waves (Wave 2 and Wave 3)
        if followup_needed:
            delivered_followups = []
            failed_followups = []

            for item in followup_needed:
                reg = item["registration"]
                ac = item["aircraft"]
                camp = item["campaign"]
                wave = item["next_wave"]

                already_contacted = camp["contacted_pilot_ids"].union(global_contacted_in_tick)
                cand = self._select_candidate_for_aircraft(candidates, fleet_members, already_contacted)

                if not cand:
                    log.info("No eligible candidates available for follow-up wave %s on %s.", wave, reg)
                    continue

                discord_id = str(cand["discordid"])
                global_contacted_in_tick.add(discord_id)
                camp["contacted_pilot_ids"].add(discord_id)

                success, err = await self._send_nudge(cand, ac, model, wave=wave)
                if success:
                    camp["wave"] = wave
                    camp["wave_sent_at"] = now
                    presence_label = "online" if cand["member"].status != discord.Status.offline else "offline"
                    delivered_followups.append(
                        f"• <@{discord_id}> ({cand['callsign']}) -> **{reg}** ({ac['origin_icao']} → {ac['destination_icao']}) [Discord: {presence_label}]"
                    )
                else:
                    failed_followups.append(f"• <@{discord_id}> ({cand['callsign']}): {err}")

            if delivered_followups or failed_followups:
                report_lines = [
                    f"**Pilot Re-engagement Follow-up Report**",
                    f"**Delivered ({len(delivered_followups)}):**",
                    *(delivered_followups if delivered_followups else ["None"]),
                ]
                if failed_followups:
                    report_lines.extend(["**Failed:**", *failed_followups])
                await self._post_staff_report("\n".join(report_lines))

        # 5. Check if it's time to start a NEW session (Wave 1)
        # Conditions:
        # a) No active campaigns running
        # b) Either no previous session, or at least 8 hours passed since previous session
        # c) Current time in Qatar / AST is at session start window (10:00 AST or 20:00 AST)
        has_active_campaigns = bool(self._active_campaigns)
        time_since_last_session = (
            (now - self._last_session_finished_at).total_seconds()
            if self._last_session_finished_at
            else float("inf")
        )

        should_start_session = (
            not has_active_campaigns
            and time_since_last_session >= (SESSION_COOLDOWN_HOURS * 3600)
            and self._is_session_time_ast()
        )

        if should_start_session and ready_aircraft:
            log.info("Starting new scheduled re-engagement session (Wave 1)...")
            await self._dispatch_wave_1(ready_aircraft, candidates, fleet_members, model)

    async def _dispatch_wave_1(
        self,
        ready_aircraft: List[Dict[str, Any]],
        candidates: List[Dict[str, Any]],
        fleet_members: Dict[str, discord.Member],
        model: Any,
    ) -> Dict[str, Any]:
        """Dispatch Wave 1: 1 pilot per ready aircraft, active Discord users prioritized."""
        now = _utcnow()
        delivered = []
        failed = []
        contacted_in_wave: Set[str] = set()

        for ac in ready_aircraft:
            reg = ac["registration"]
            cand = self._select_candidate_for_aircraft(candidates, fleet_members, contacted_in_wave)
            if not cand:
                continue

            discord_id = str(cand["discordid"])
            contacted_in_wave.add(discord_id)

            success, err = await self._send_nudge(cand, ac, model, wave=1)
            if success:
                self._active_campaigns[reg] = {
                    "schedule_id": ac["schedule_id"],
                    "wave": 1,
                    "wave_sent_at": now,
                    "contacted_pilot_ids": {discord_id},
                    "aircraft": ac,
                }
                presence_label = "online" if cand["member"].status != discord.Status.offline else "offline"
                delivered.append(
                    f"• <@{discord_id}> ({cand['callsign']}) -> **{reg}** ({ac['origin_icao']} → {ac['destination_icao']}) [Discord: {presence_label}]"
                )
            else:
                failed.append(f"• <@{discord_id}> ({cand['callsign']}): {err}")

        report_lines = [
            f"**Pilot Re-engagement Dispatch Report · Wave 1/3**",
            f"**Ready Now Aircraft:** {len(ready_aircraft)}",
            f"**Delivered ({len(delivered)}):**",
            *(delivered if delivered else ["None"]),
        ]
        if failed:
            report_lines.extend(["**Failed:**", *failed])

        await self._post_staff_report("\n".join(report_lines))

        return {
            "success": True,
            "delivered": delivered,
            "failed": failed,
            "ready_count": len(ready_aircraft),
        }

    async def _send_nudge(
        self,
        candidate: Dict[str, Any],
        aircraft: Dict[str, Any],
        model: Any,
        wave: int = 1,
    ) -> (bool, Optional[str]):
        """Send a single re-engagement nudge DM and log it to the database."""
        discord_id = int(candidate["discordid"])
        route_str = f"{aircraft['origin_icao']} → {aircraft['destination_icao']}"
        embed = self._build_nudge_embed(candidate, aircraft, wave=wave)
        view = ReengagementPromptView(
            aircraft_id=aircraft["aircraft_id"],
            schedule_id=aircraft["schedule_id"],
            registration=aircraft["registration"],
            route_str=route_str,
            cog=self,
        )

        try:
            user = self.bot.get_user(discord_id)
            if user is None:
                user = await self.bot.fetch_user(discord_id)

            msg = await user.send(embed=embed, view=view)

            await model.record_nudge(
                pilot_id=candidate.get("pilot_id"),
                discord_user_id=str(discord_id),
                if_user_id=candidate.get("ifuserid"),
                aircraft_id=aircraft["aircraft_id"],
                registration=aircraft["registration"],
                aircraft_model=aircraft["model"],
                origin_icao=aircraft["origin_icao"],
                destination_icao=aircraft["destination_icao"],
                channel_id=str(msg.channel.id),
                message_id=str(msg.id),
                delivery_status=f"wave_{wave}",
            )
            return True, None
        except Exception as e:
            log.warning("Could not send re-engagement DM to pilot %s: %s", discord_id, e)
            try:
                await model.record_nudge(
                    pilot_id=candidate.get("pilot_id"),
                    discord_user_id=str(discord_id),
                    if_user_id=candidate.get("ifuserid"),
                    aircraft_id=aircraft["aircraft_id"],
                    registration=aircraft["registration"],
                    aircraft_model=aircraft["model"],
                    origin_icao=aircraft["origin_icao"],
                    destination_icao=aircraft["destination_icao"],
                    delivery_status="failed",
                )
            except Exception:
                pass
            return False, str(e)

    @app_commands.command(
        name="dispatch-reengagement",
        description="Manually dispatch or preview Ready Now aircraft re-engagement DMs.",
    )
    @app_commands.describe(
        dry_run="If True, shows what would be sent without messaging pilots",
    )
    async def dispatch_reengagement(
        self,
        interaction: discord.Interaction,
        dry_run: bool = False,
    ):
        await interaction.response.defer(ephemeral=True)

        model = getattr(self.bot, "reengagement_model", None)
        manager = getattr(self.bot, "if_live_manager", None)
        if not model or not manager:
            await interaction.followup.send("Live API or Re-engagement database service is not available.", ephemeral=True)
            return

        try:
            live_fleet_svc = getattr(manager, "fleet_service", None)
            cached_snap = getattr(live_fleet_svc, "_cached_snapshot", None) if live_fleet_svc else None
            snap_at = float(getattr(live_fleet_svc, "_snapshot_created_at", 0.0) or 0.0) if live_fleet_svc else 0.0
            if cached_snap is not None and snap_at > 0.0 and (time.monotonic() - snap_at) < 120.0:
                fleet_snapshot = cached_snap
            else:
                with if_live_context("Reengagement.dispatch_command", RequestPriority.HIGH):
                    fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
            ready_aircraft = self._get_ready_now_aircraft(fleet_snapshot)
        except Exception as e:
            await interaction.followup.send(f"Failed to fetch live fleet state: {e}", ephemeral=True)
            return

        if not ready_aircraft:
            await interaction.followup.send("No Ready Now aircraft currently on the ramp.", ephemeral=True)
            return

        try:
            candidates = await model.get_inactive_pilot_candidates(min_days=14, max_days=180, cooldown_days=7)
        except Exception as e:
            await interaction.followup.send(f"Failed to query inactive pilots: {e}", ephemeral=True)
            return

        fleet_members = self._get_fleet_members(interaction.guild)

        if dry_run:
            preview_lines = [
                "**[DRY RUN] Pilot Re-engagement Preview**",
                f"• **Ready Now Aircraft:** {len(ready_aircraft)}",
                f"• **Eligible Inactive Pilots:** {len(candidates)}",
                "\n**Pairings (1 Pilot per Aircraft):**",
            ]
            contacted = set()
            for ac in ready_aircraft:
                cand = self._select_candidate_for_aircraft(candidates, fleet_members, contacted)
                if cand:
                    contacted.add(str(cand["discordid"]))
                    status = "online" if cand["member"].status != discord.Status.offline else "offline"
                    preview_lines.append(
                        f"• <@{cand['discordid']}> ({cand['callsign']}) [{status}] -> **{ac['registration']}** ({ac['origin_icao']} → {ac['destination_icao']})"
                    )
                else:
                    preview_lines.append(f"• **{ac['registration']}**: No remaining candidate pilots available")
            await interaction.followup.send("\n".join(preview_lines), ephemeral=True)
            return

        result = await self._dispatch_wave_1(ready_aircraft, candidates, fleet_members, model)
        delivered_count = len(result.get("delivered", []))
        failed_count = len(result.get("failed", []))
        await interaction.followup.send(
            f"Wave 1 dispatched: {delivered_count} DMs sent, {failed_count} failed. Follow-up waves will check in 1 hour.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    cog = PilotReengagementCog(bot)
    await bot.add_cog(cog)
    bot.add_view(ReengagementPromptView(cog=cog))

# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] """Pilot Re-engagement system targeting inactive Fleet pilots with Ready Now aircraft.
# [LEGACY] 
# [LEGACY] Follows a 3-wave re-nudge cycle spaced 1 hour apart, followed by an 8-hour wait.
# [LEGACY] Targeted at Middle Eastern peak hours (UTC+3) prioritizing pilots currently active in Discord.
# [LEGACY] """
# [LEGACY] 
# [LEGACY] from datetime import datetime, timedelta, timezone
# [LEGACY] import asyncio
# [LEGACY] import logging
# [LEGACY] import os
# [LEGACY] import random
# [LEGACY] from typing import Any, Dict, List, Optional, Set
# [LEGACY] 
# [LEGACY] import discord
# [LEGACY] from discord import app_commands
# [LEGACY] from discord.ext import commands, tasks
# [LEGACY] 
# [LEGACY] from cogs.airline_hubs import (
# [LEGACY]     DEFAULT_HUB_ICAO,
# [LEGACY]     RETIRED_REGISTRATIONS,
# [LEGACY]     hubs_for_registration,
# [LEGACY]     is_cargo_registration,
# [LEGACY] )
# [LEGACY] from cogs.available_aircraft_cog import (
# [LEGACY]     _active_schedules,
# [LEGACY]     _aircraft_model,
# [LEGACY]     _get,
# [LEGACY]     _is_unavailable_status,
# [LEGACY]     _next_claimable_index,
# [LEGACY] )
# [LEGACY] from cogs.dm_logging import DM_LOG_CHANNEL_ID, post_dm_report
# [LEGACY] 
# [LEGACY] log = logging.getLogger(__name__)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _crew_user_id(member: Any) -> str:
# [LEGACY]     for key in ("userId", "user_id", "ifuserid", "id"):
# [LEGACY]         value = _get(member, key)
# [LEGACY]         if value not in (None, ""):
# [LEGACY]             return str(value).strip()
# [LEGACY]     return ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _connected_routes(first: Dict[str, Any], second: Dict[str, Any]) -> bool:
# [LEGACY]     dest = str(_get(first, "destination_icao", "") or "").strip().upper()
# [LEGACY]     orig = str(_get(second, "origin_icao", "") or "").strip().upper()
# [LEGACY]     return bool(dest and orig and dest == orig)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _schedules_for_aircraft(schedules: List[Any], aircraft_id: str) -> List[Any]:
# [LEGACY]     expected_id = str(aircraft_id)
# [LEGACY]     return [r for r in schedules or [] if str(_get(r, "aircraft_id") or "") == expected_id]
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _route_status(route: Any) -> Optional[int]:
# [LEGACY]     try:
# [LEGACY]         return int(_get(route, "status"))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_cargo_route_chain(
# [LEGACY]     schedules: List[Any], start_index: int = 0, max_routes: int = 2
# [LEGACY] ) -> List[Any]:
# [LEGACY]     if start_index < 0 or start_index >= len(schedules):
# [LEGACY]         return []
# [LEGACY]     routes = []
# [LEGACY]     previous = None
# [LEGACY]     for route in schedules[start_index:]:
# [LEGACY]         if len(routes) >= max_routes:
# [LEGACY]             break
# [LEGACY]         if (
# [LEGACY]             _is_unavailable_status(route)
# [LEGACY]             or _route_status(route) in {6, 7, 10}
# [LEGACY]             or (_get(route, "crew", []) or [])
# [LEGACY]         ):
# [LEGACY]             break
# [LEGACY]         orig = str(_get(route, "origin_icao", "") or "").strip().upper()
# [LEGACY]         dest = str(_get(route, "destination_icao", "") or "").strip().upper()
# [LEGACY]         if not orig or not dest:
# [LEGACY]             break
# [LEGACY]         if previous is not None and not _connected_routes(previous, route):
# [LEGACY]             break
# [LEGACY]         routes.append(route)
# [LEGACY]         previous = route
# [LEGACY]     return routes
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_connected_route_chain(
# [LEGACY]     schedules: List[Any], start_index: int, hub_icao: Any
# [LEGACY] ) -> List[Any]:
# [LEGACY]     if start_index < 0 or start_index >= len(schedules):
# [LEGACY]         return []
# [LEGACY]     if isinstance(hub_icao, str):
# [LEGACY]         hubs = {hub_icao.strip().upper()}
# [LEGACY]     else:
# [LEGACY]         hubs = {str(hub).strip().upper() for hub in (hub_icao or (DEFAULT_HUB_ICAO,)) if hub}
# [LEGACY]     routes = []
# [LEGACY]     previous = None
# [LEGACY]     for route in schedules[start_index:]:
# [LEGACY]         if _is_unavailable_status(route) or (_get(route, "crew", []) or []):
# [LEGACY]             return []
# [LEGACY]         orig = str(_get(route, "origin_icao", "") or "").strip().upper()
# [LEGACY]         dest = str(_get(route, "destination_icao", "") or "").strip().upper()
# [LEGACY]         if not orig or not dest:
# [LEGACY]             return []
# [LEGACY]         if previous is not None and not _connected_routes(previous, route):
# [LEGACY]             return []
# [LEGACY]         routes.append(route)
# [LEGACY]         if dest in hubs:
# [LEGACY]             return routes
# [LEGACY]         previous = route
# [LEGACY]     return []
# [LEGACY] 
# [LEGACY] ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
# [LEGACY] TOKEN_OWNER_ID = 1
# [LEGACY] FLEET_ROLE_ID = int(os.getenv("STOPPED_FLIGHT_FLEET_ROLE_ID", "0") or 0)
# [LEGACY] LOG_CHANNEL_ID = int(
# [LEGACY]     os.getenv("STOPPED_FLIGHT_DM_LOG_CHANNEL_ID")
# [LEGACY]     or os.getenv("STOPPED_FLIGHT_STAFF_CHANNEL_ID")
# [LEGACY]     or os.getenv("AIRCRAFT_STATUS_LOG_CHANNEL_ID")
# [LEGACY]     or os.getenv("FLIGHT_TRACKER_CHANNEL_ID")
# [LEGACY]     or "0"
# [LEGACY] )
# [LEGACY] GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)
# [LEGACY] QATAR_MAROON = 0x8A1538
# [LEGACY] 
# [LEGACY] # Timezone & Schedule configuration (Arabia Standard Time = UTC+3)
# [LEGACY] AST_OFFSET_HOURS = 3
# [LEGACY] MORNING_SESSION_HOUR_AST = int(os.getenv("REENGAGEMENT_MORNING_HOUR_AST", "10") or 10)  # 10:00 AM AST
# [LEGACY] EVENING_SESSION_HOUR_AST = int(os.getenv("REENGAGEMENT_EVENING_HOUR_AST", "20") or 20)  # 08:00 PM AST
# [LEGACY] WAVE_INTERVAL_MINUTES = 60
# [LEGACY] SESSION_COOLDOWN_HOURS = 8
# [LEGACY] MAX_WAVES = 3
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _utcnow() -> datetime:
# [LEGACY]     return datetime.now(timezone.utc)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _now_ast() -> datetime:
# [LEGACY]     """Current time in Arabia Standard Time (UTC+3)."""
# [LEGACY]     return datetime.now(timezone(timedelta(hours=AST_OFFSET_HOURS)))
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class ReengagementPromptView(discord.ui.View):
# [LEGACY]     """Interactive view attached to the re-engagement DM without emojis."""
# [LEGACY] 
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         aircraft_id: str = "",
# [LEGACY]         schedule_id: str = "",
# [LEGACY]         registration: str = "",
# [LEGACY]         route_str: str = "",
# [LEGACY]         cog: Optional[Any] = None,
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=None)
# [LEGACY]         self.aircraft_id = aircraft_id
# [LEGACY]         self.schedule_id = schedule_id
# [LEGACY]         self.registration = registration
# [LEGACY]         self.route_str = route_str
# [LEGACY]         self.cog = cog
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="Request & Fly This Route",
# [LEGACY]         style=discord.ButtonStyle.success,
# [LEGACY]         custom_id="reengage:request_flight",
# [LEGACY]     )
# [LEGACY]     async def request_flight_button(
# [LEGACY]         self, interaction: discord.Interaction, button: discord.ui.Button
# [LEGACY]     ):
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY] 
# [LEGACY]         model = getattr(interaction.client, "reengagement_model", None)
# [LEGACY]         pilots_model = getattr(interaction.client, "pilots_model", None)
# [LEGACY]         manager = getattr(interaction.client, "if_live_manager", None)
# [LEGACY] 
# [LEGACY]         if not pilots_model:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "Pilot database service is currently unavailable. Please try again shortly.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         pilot = await pilots_model.get_pilot_by_discord_id(str(interaction.user.id))
# [LEGACY]         if not pilot or not pilot.get("ifuserid"):
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "Your Discord account is not linked to an active Infinite Flight pilot record. Please link your account or contact a staff member.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         aircraft_id = self.aircraft_id
# [LEGACY]         registration = self.registration
# [LEGACY]         if (not aircraft_id or not registration) and model and interaction.message:
# [LEGACY]             try:
# [LEGACY]                 nudge_row = await model.get_nudge_by_message_id(str(interaction.message.id))
# [LEGACY]                 if nudge_row:
# [LEGACY]                     aircraft_id = aircraft_id or str(nudge_row.get("aircraft_id") or "")
# [LEGACY]                     registration = registration or str(nudge_row.get("registration") or "")
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Could not look up nudge record from message id")
# [LEGACY] 
# [LEGACY]         if not aircraft_id or not registration:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "Aircraft details could not be resolved. Please use `/request-flight` to book manually.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if not manager:
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "Infinite Flight live manager is currently unavailable. Please try again shortly.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         cog = self.cog or interaction.client.get_cog("PilotReengagementCog")
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]                 raw_schedules = await client.list_aircraft_schedules(aircraft_id)
# [LEGACY]                 schedules = _schedules_for_aircraft(_active_schedules(raw_schedules), aircraft_id)
# [LEGACY] 
# [LEGACY]                 if not schedules:
# [LEGACY]                     await interaction.followup.send(
# [LEGACY]                         f"**{registration}** has no active scheduled routes. Please check the Flight Board or contact staff.",
# [LEGACY]                         ephemeral=True,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 first_leg = schedules[0]
# [LEGACY]                 if _is_unavailable_status(first_leg) or bool(_get(first_leg, "crew", []) or []):
# [LEGACY]                     button.disabled = True
# [LEGACY]                     button.label = "No Longer Available"
# [LEGACY]                     if interaction.message:
# [LEGACY]                         try:
# [LEGACY]                             await interaction.message.edit(view=self)
# [LEGACY]                         except Exception:
# [LEGACY]                             pass
# [LEGACY]                     if cog and hasattr(cog, "expire_aircraft_nudges"):
# [LEGACY]                         try:
# [LEGACY]                             await cog.expire_aircraft_nudges(
# [LEGACY]                                 registration=registration,
# [LEGACY]                                 reason="This flight has already been claimed by another pilot.",
# [LEGACY]                             )
# [LEGACY]                         except Exception:
# [LEGACY]                             log.exception("Could not expire nudge messages for %s", registration)
# [LEGACY]                     await interaction.followup.send(
# [LEGACY]                         f"The upcoming flight for **{registration}** has already been claimed by another pilot or is no longer available.",
# [LEGACY]                         ephemeral=True,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]                 # Build chain of legs (outbound + inbound)
# [LEGACY]                 is_cargo = is_cargo_registration(registration)
# [LEGACY]                 hubs = hubs_for_registration(registration)
# [LEGACY]                 if is_cargo:
# [LEGACY]                     routes_to_assign = _build_cargo_route_chain(schedules, start_index=0, max_routes=2)
# [LEGACY]                 else:
# [LEGACY]                     routes_to_assign = _build_connected_route_chain(schedules, start_index=0, hub_icao=hubs)
# [LEGACY] 
# [LEGACY]                 if not routes_to_assign:
# [LEGACY]                     routes_to_assign = [first_leg]
# [LEGACY]                     if (
# [LEGACY]                         len(schedules) > 1
# [LEGACY]                         and not bool(_get(schedules[1], "crew", []) or [])
# [LEGACY]                         and not _is_unavailable_status(schedules[1])
# [LEGACY]                         and _connected_routes(first_leg, schedules[1])
# [LEGACY]                     ):
# [LEGACY]                         routes_to_assign.append(schedules[1])
# [LEGACY] 
# [LEGACY]                 for r in routes_to_assign:
# [LEGACY]                     if bool(_get(r, "crew", []) or []) or _is_unavailable_status(r):
# [LEGACY]                         await interaction.followup.send(
# [LEGACY]                             f"One or more routes for **{registration}** are no longer available. Nothing was assigned; please run `/request-flight`.",
# [LEGACY]                             ephemeral=True,
# [LEGACY]                         )
# [LEGACY]                         return
# [LEGACY] 
# [LEGACY]                 pilot_if_user_id = str(pilot["ifuserid"])
# [LEGACY]                 assigned_routes = []
# [LEGACY]                 for current in routes_to_assign:
# [LEGACY]                     r_id = str(_get(current, "id"))
# [LEGACY]                     updated = await client.assign_crew(
# [LEGACY]                         r_id,
# [LEGACY]                         pilot_if_user_id,
# [LEGACY]                         0,  # Captain role
# [LEGACY]                     )
# [LEGACY]                     crew = _get(updated, "crew", []) or []
# [LEGACY]                     if not any(_crew_user_id(m) == pilot_if_user_id for m in crew):
# [LEGACY]                         log.error("Pilot %s was not verified on route %s", pilot_if_user_id, r_id)
# [LEGACY]                         break
# [LEGACY]                     assigned_routes.append(current)
# [LEGACY] 
# [LEGACY]                 if not assigned_routes:
# [LEGACY]                     await interaction.followup.send(
# [LEGACY]                         "Could not complete the flight assignment in Infinite Flight. Please try again or contact staff.",
# [LEGACY]                         ephemeral=True,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]         except Exception as e:
# [LEGACY]             log.exception("Error assigning re-engagement flight for %s", registration)
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 f"An error occurred while booking this flight: {e}. Please contact a staff member or try `/request-flight`.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         # Update nudge status to 'claimed'
# [LEGACY]         if model and interaction.message:
# [LEGACY]             try:
# [LEGACY]                 await model.update_nudge_status(str(interaction.message.id), "claimed")
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Could not update nudge click status")
# [LEGACY] 
# [LEGACY]         # Terminate active campaign for this aircraft since it's now booked
# [LEGACY]         if cog and hasattr(cog, "_active_campaigns") and registration in cog._active_campaigns:
# [LEGACY]             del cog._active_campaigns[registration]
# [LEGACY]             cog._last_session_finished_at = _utcnow()
# [LEGACY] 
# [LEGACY]         # Disable button on message
# [LEGACY]         button.disabled = True
# [LEGACY]         button.label = "Claimed & Booked"
# [LEGACY]         if interaction.message:
# [LEGACY]             try:
# [LEGACY]                 await interaction.message.edit(view=self)
# [LEGACY]             except Exception:
# [LEGACY]                 pass
# [LEGACY] 
# [LEGACY]         pilot_callsign = pilot.get("callsign", "Captain")
# [LEGACY] 
# [LEGACY]         # Expire any other sent DMs for this aircraft so other pilots see it is booked
# [LEGACY]         if cog and hasattr(cog, "expire_aircraft_nudges"):
# [LEGACY]             try:
# [LEGACY]                 await cog.expire_aircraft_nudges(
# [LEGACY]                     registration=registration,
# [LEGACY]                     reason=f"This flight has been booked by Captain {pilot_callsign}.",
# [LEGACY]                     exclude_message_id=str(interaction.message.id) if interaction.message else None,
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Could not expire other nudge messages for %s", registration)
# [LEGACY]         route_lines = "\n".join(
# [LEGACY]             f"• **{_get(r, 'callsign') or registration}**: {_get(r, 'origin_icao')} → {_get(r, 'destination_icao')}"
# [LEGACY]             for r in assigned_routes
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         await interaction.followup.send(
# [LEGACY]             f"Flight booked successfully, Captain {pilot_callsign}!\n\n"
# [LEGACY]             f"You have been assigned as Captain to **{registration}** for the following leg(s):\n"
# [LEGACY]             f"{route_lines}\n\n"
# [LEGACY]             "Welcome back to the skies!",
# [LEGACY]             ephemeral=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         staff_lines = [
# [LEGACY]             "**Pilot Re-engagement Claimed**",
# [LEGACY]             f"• **Pilot:** <@{interaction.user.id}> ({pilot_callsign})",
# [LEGACY]             f"• **Aircraft:** **{registration}**",
# [LEGACY]             f"• **Assigned Legs ({len(assigned_routes)}):**",
# [LEGACY]             route_lines,
# [LEGACY]         ]
# [LEGACY]         if cog and hasattr(cog, "_post_staff_report"):
# [LEGACY]             try:
# [LEGACY]                 await cog._post_staff_report("\n".join(staff_lines))
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Could not post staff report for claimed re-engagement flight")
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="Snooze for 30 Days",
# [LEGACY]         style=discord.ButtonStyle.secondary,
# [LEGACY]         custom_id="reengage:snooze",
# [LEGACY]     )
# [LEGACY]     async def snooze_button(
# [LEGACY]         self, interaction: discord.Interaction, button: discord.ui.Button
# [LEGACY]     ):
# [LEGACY]         model = getattr(interaction.client, "reengagement_model", None)
# [LEGACY]         if model:
# [LEGACY]             try:
# [LEGACY]                 await model.snooze_pilot(
# [LEGACY]                     discord_user_id=str(interaction.user.id),
# [LEGACY]                     snooze_days=30,
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Could not record pilot snooze")
# [LEGACY] 
# [LEGACY]         button.disabled = True
# [LEGACY]         self.stop()
# [LEGACY]         if interaction.message:
# [LEGACY]             try:
# [LEGACY]                 await interaction.message.edit(view=self)
# [LEGACY]             except Exception:
# [LEGACY]                 pass
# [LEGACY] 
# [LEGACY]         await interaction.response.send_message(
# [LEGACY]             "Re-engagement alerts snoozed for **30 days**. We won't nudge you while you're taking time off. "
# [LEGACY]             "Take care, and welcome back whenever you're ready!",
# [LEGACY]             ephemeral=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class PilotReengagementCog(commands.Cog):
# [LEGACY]     """Cog managing 3-wave pilot re-engagement for Ready Now aircraft."""
# [LEGACY] 
# [LEGACY]     def __init__(self, bot: commands.Bot, auto_start: bool = True):
# [LEGACY]         self.bot = bot
# [LEGACY]         # In-memory campaign state: registration -> campaign_info
# [LEGACY]         # {
# [LEGACY]         #    "schedule_id": str,
# [LEGACY]         #    "wave": int (1, 2, 3),
# [LEGACY]         #    "wave_sent_at": datetime,
# [LEGACY]         #    "contacted_pilot_ids": set[str],
# [LEGACY]         #    "aircraft_info": dict,
# [LEGACY]         # }
# [LEGACY]         self._active_campaigns: Dict[str, Dict[str, Any]] = {}
# [LEGACY]         self._last_session_finished_at: Optional[datetime] = None
# [LEGACY] 
# [LEGACY]         if auto_start:
# [LEGACY]             try:
# [LEGACY]                 self.reengagement_loop.start()
# [LEGACY]             except RuntimeError:
# [LEGACY]                 pass
# [LEGACY] 
# [LEGACY]     def cog_unload(self):
# [LEGACY]         self.reengagement_loop.cancel()
# [LEGACY] 
# [LEGACY]     @tasks.loop(minutes=5)
# [LEGACY]     async def reengagement_loop(self):
# [LEGACY]         """Background monitor running every 5 minutes to manage wave follow-ups and sessions."""
# [LEGACY]         try:
# [LEGACY]             await self._process_reengagement_cycle()
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Error in pilot re-engagement monitor cycle")
# [LEGACY] 
# [LEGACY]     @reengagement_loop.before_loop
# [LEGACY]     async def before_reengagement_loop(self):
# [LEGACY]         await self.bot.wait_until_ready()
# [LEGACY] 
# [LEGACY]     async def _post_staff_report(self, report_text: str) -> bool:
# [LEGACY]         """Post a summary report to the designated staff/DM log channel."""
# [LEGACY]         posted = await post_dm_report(
# [LEGACY]             self.bot,
# [LEGACY]             report_text,
# [LEGACY]             log,
# [LEGACY]             "pilot-reengagement-wave",
# [LEGACY]         )
# [LEGACY]         if not posted and LOG_CHANNEL_ID:
# [LEGACY]             try:
# [LEGACY]                 channel = self.bot.get_channel(LOG_CHANNEL_ID)
# [LEGACY]                 if channel is None:
# [LEGACY]                     channel = await self.bot.fetch_channel(LOG_CHANNEL_ID)
# [LEGACY]                 if channel:
# [LEGACY]                     await channel.send(
# [LEGACY]                         report_text,
# [LEGACY]                         allowed_mentions=discord.AllowedMentions.none(),
# [LEGACY]                     )
# [LEGACY]                     return True
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Could not post re-engagement report to channel %s", LOG_CHANNEL_ID)
# [LEGACY]         return posted
# [LEGACY] 
# [LEGACY]     async def expire_aircraft_nudges(
# [LEGACY]         self,
# [LEGACY]         registration: str,
# [LEGACY]         reason: str = "This flight has already been claimed by another pilot.",
# [LEGACY]         exclude_message_id: Optional[str] = None,
# [LEGACY]     ) -> int:
# [LEGACY]         """Edit previously sent DMs for this aircraft to show it has been taken and disable their buttons."""
# [LEGACY]         model = getattr(self.bot, "reengagement_model", None)
# [LEGACY]         if not model:
# [LEGACY]             return 0
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             active_nudges = await model.get_active_nudges_for_registration(registration)
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Could not fetch active nudges to expire for %s", registration)
# [LEGACY]             return 0
# [LEGACY] 
# [LEGACY]         if not active_nudges:
# [LEGACY]             return 0
# [LEGACY] 
# [LEGACY]         expired_ids = []
# [LEGACY]         for nudge in active_nudges:
# [LEGACY]             msg_id_str = str(nudge.get("message_id") or "")
# [LEGACY]             chan_id_str = str(nudge.get("channel_id") or "")
# [LEGACY]             if not msg_id_str or not chan_id_str:
# [LEGACY]                 continue
# [LEGACY]             if exclude_message_id and msg_id_str == str(exclude_message_id):
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             expired_ids.append(nudge["id"])
# [LEGACY] 
# [LEGACY]             try:
# [LEGACY]                 channel = self.bot.get_channel(int(chan_id_str))
# [LEGACY]                 if channel is None:
# [LEGACY]                     channel = await self.bot.fetch_channel(int(chan_id_str))
# [LEGACY]                 if not channel:
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 msg = await channel.fetch_message(int(msg_id_str))
# [LEGACY]                 if not msg:
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 expired_embeds = []
# [LEGACY]                 for emb in msg.embeds:
# [LEGACY]                     emb_dict = emb.to_dict()
# [LEGACY]                     orig_title = emb_dict.get("title", "Aircraft Departure")
# [LEGACY]                     if not orig_title.startswith("[UNAVAILABLE]"):
# [LEGACY]                         emb_dict["title"] = f"[UNAVAILABLE] {orig_title}"
# [LEGACY]                     emb_dict["color"] = 0x72767D  # Neutral Discord gray
# [LEGACY]                     orig_desc = emb_dict.get("description", "")
# [LEGACY]                     if "Notice:" not in orig_desc:
# [LEGACY]                         emb_dict["description"] = f"{orig_desc}\n\n**Notice: {reason}**"
# [LEGACY]                     emb_dict["footer"] = {
# [LEGACY]                         "text": "Qatar Airways Virtual · Re-engagement · Flight No Longer Available"
# [LEGACY]                     }
# [LEGACY]                     expired_embeds.append(discord.Embed.from_dict(emb_dict))
# [LEGACY] 
# [LEGACY]                 disabled_view = discord.ui.View()
# [LEGACY]                 disabled_view.add_item(
# [LEGACY]                     discord.ui.Button(
# [LEGACY]                         label="Flight Claimed / Unavailable",
# [LEGACY]                         style=discord.ButtonStyle.secondary,
# [LEGACY]                         disabled=True,
# [LEGACY]                     )
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 await msg.edit(
# [LEGACY]                     embeds=expired_embeds if expired_embeds else discord.utils.MISSING,
# [LEGACY]                     view=disabled_view,
# [LEGACY]                 )
# [LEGACY]             except (discord.NotFound, discord.Forbidden, discord.HTTPException):
# [LEGACY]                 log.debug("Could not edit expired re-engagement message %s", msg_id_str)
# [LEGACY]             except Exception:
# [LEGACY]                 log.warning("Unexpected error expiring re-engagement message %s", msg_id_str, exc_info=True)
# [LEGACY] 
# [LEGACY]         if expired_ids:
# [LEGACY]             try:
# [LEGACY]                 await model.mark_nudges_expired(expired_ids)
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Could not mark nudges as expired in database for %s", registration)
# [LEGACY] 
# [LEGACY]         return len(expired_ids)
# [LEGACY] 
# [LEGACY]     def _get_ready_now_aircraft(self, fleet_snapshot) -> List[Dict[str, Any]]:
# [LEGACY]         """Identify aircraft that are Ready now (unassigned first leg, zero queue)."""
# [LEGACY]         ready_aircraft = []
# [LEGACY]         for ac in fleet_snapshot:
# [LEGACY]             registration = str(ac.registration or "").strip().upper()
# [LEGACY]             norm_reg = registration.replace("-", "")
# [LEGACY]             if (
# [LEGACY]                 not registration
# [LEGACY]                 or registration in RETIRED_REGISTRATIONS
# [LEGACY]                 or norm_reg in RETIRED_REGISTRATIONS
# [LEGACY]             ):
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             schedules = _active_schedules(getattr(ac, "schedules", []))
# [LEGACY]             if not schedules:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             claim_idx = _next_claimable_index(schedules)
# [LEGACY]             if claim_idx is None or claim_idx != 0:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             first_leg = schedules[0]
# [LEGACY]             origin = str(_get(first_leg, "origin_icao") or "???").upper()
# [LEGACY]             dest = str(_get(first_leg, "destination_icao") or "???").upper()
# [LEGACY]             schedule_id = str(_get(first_leg, "id") or "")
# [LEGACY]             callsign = str(_get(first_leg, "callsign") or registration).upper()
# [LEGACY] 
# [LEGACY]             model_name = ""
# [LEGACY]             if hasattr(self.bot, "aircraft_name_map") and self.bot.aircraft_name_map:
# [LEGACY]                 model_name = self.bot.aircraft_name_map.get(ac.aircraft_id, "")
# [LEGACY]             if not model_name:
# [LEGACY]                 model_name = _aircraft_model(ac) or "Aircraft"
# [LEGACY] 
# [LEGACY]             ready_aircraft.append(
# [LEGACY]                 {
# [LEGACY]                     "aircraft_id": ac.aircraft_id,
# [LEGACY]                     "registration": registration,
# [LEGACY]                     "model": model_name,
# [LEGACY]                     "origin_icao": origin,
# [LEGACY]                     "destination_icao": dest,
# [LEGACY]                     "schedule_id": schedule_id,
# [LEGACY]                     "callsign": callsign,
# [LEGACY]                     "schedules": schedules,
# [LEGACY]                 }
# [LEGACY]             )
# [LEGACY]         return ready_aircraft
# [LEGACY] 
# [LEGACY]     def _build_nudge_embed(
# [LEGACY]         self,
# [LEGACY]         candidate: Dict[str, Any],
# [LEGACY]         aircraft: Dict[str, Any],
# [LEGACY]         wave: int = 1,
# [LEGACY]     ) -> discord.Embed:
# [LEGACY]         """Create a personalized Discord embed without emojis."""
# [LEGACY]         callsign = candidate.get("callsign", "Captain")
# [LEGACY]         days = candidate.get("days_inactive", 14)
# [LEGACY] 
# [LEGACY]         title = f"Captain {callsign}, your aircraft is ready for departure!"
# [LEGACY]         if wave > 1:
# [LEGACY]             title = f"Captain {callsign}, open flight waiting on the ramp"
# [LEGACY] 
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=title,
# [LEGACY]             description=(
# [LEGACY]                 f"It's been **{days} days** since your last flight with Qatari Virtual. "
# [LEGACY]                 "An aircraft is fueled and ready on the ramp for immediate departure with **zero wait time**."
# [LEGACY]             ),
# [LEGACY]             color=QATAR_MAROON,
# [LEGACY]             timestamp=datetime.now(timezone.utc),
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         route_val = f"**{aircraft['origin_icao']} → {aircraft['destination_icao']}**"
# [LEGACY]         ac_val = f"**{aircraft['registration']}** ({aircraft['model']})"
# [LEGACY] 
# [LEGACY]         embed.add_field(
# [LEGACY]             name="Ready Now Aircraft",
# [LEGACY]             value=f"{ac_val}\nFlight number: `{aircraft['callsign']}`",
# [LEGACY]             inline=False,
# [LEGACY]         )
# [LEGACY]         embed.add_field(
# [LEGACY]             name="Assigned Route",
# [LEGACY]             value=route_val,
# [LEGACY]             inline=True,
# [LEGACY]         )
# [LEGACY]         embed.add_field(
# [LEGACY]             name="Queue Status",
# [LEGACY]             value="**0 flights ahead** (Ramp Ready)",
# [LEGACY]             inline=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         embed.set_footer(
# [LEGACY]             text=f"Max 1 alert / week"
# [LEGACY]         )
# [LEGACY]         return embed
# [LEGACY] 
# [LEGACY]     def _get_fleet_members(self, default_guild: Optional[discord.Guild] = None) -> Dict[str, discord.Member]:
# [LEGACY]         """Resolve fleet members from configured role, or fallback to guild members."""
# [LEGACY]         guild = self.bot.get_guild(GUILD_ID) if GUILD_ID else default_guild
# [LEGACY]         if not guild and hasattr(self.bot, "guilds") and self.bot.guilds:
# [LEGACY]             guild = self.bot.guilds[0]
# [LEGACY]         if not guild:
# [LEGACY]             return {}
# [LEGACY] 
# [LEGACY]         fleet_role = guild.get_role(FLEET_ROLE_ID) if FLEET_ROLE_ID else None
# [LEGACY]         if fleet_role and fleet_role.members:
# [LEGACY]             return {str(m.id): m for m in fleet_role.members if not m.bot}
# [LEGACY] 
# [LEGACY]         # Fallback to guild members if role is not configured or in unit test mocks
# [LEGACY]         members = getattr(guild, "members", []) or []
# [LEGACY]         return {str(m.id): m for m in members if not getattr(m, "bot", False)}
# [LEGACY] 
# [LEGACY]     def _select_candidate_for_aircraft(
# [LEGACY]         self,
# [LEGACY]         candidates: List[Dict[str, Any]],
# [LEGACY]         fleet_members: Dict[str, discord.Member],
# [LEGACY]         already_contacted: Set[str],
# [LEGACY]     ) -> Optional[Dict[str, Any]]:
# [LEGACY]         """Select 1 candidate pilot for an aircraft, prioritizing active Discord users with offline fallback."""
# [LEGACY]         online_pool = []
# [LEGACY]         offline_pool = []
# [LEGACY] 
# [LEGACY]         for cand in candidates:
# [LEGACY]             discord_id = str(cand["discordid"])
# [LEGACY]             if discord_id in already_contacted:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             member = fleet_members.get(discord_id)
# [LEGACY]             if not member:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             cand_with_member = {**cand, "member": member}
# [LEGACY]             if member.status in (discord.Status.online, discord.Status.idle, discord.Status.dnd):
# [LEGACY]                 online_pool.append(cand_with_member)
# [LEGACY]             else:
# [LEGACY]                 offline_pool.append(cand_with_member)
# [LEGACY] 
# [LEGACY]         # Prioritize online candidates; fallback to offline if no online candidates exist
# [LEGACY]         if online_pool:
# [LEGACY]             return random.choice(online_pool)
# [LEGACY]         elif offline_pool:
# [LEGACY]             return random.choice(offline_pool)
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     def _is_session_time_ast(self) -> bool:
# [LEGACY]         """Check if current time in Qatar / AST is within morning or evening launch windows."""
# [LEGACY]         now_ast = _now_ast()
# [LEGACY]         hour = now_ast.hour
# [LEGACY] 
# [LEGACY]         # Morning window: e.g. 10:00 to 11:00 AST
# [LEGACY]         # Evening window: e.g. 20:00 to 21:00 AST
# [LEGACY]         is_morning = hour == MORNING_SESSION_HOUR_AST
# [LEGACY]         is_evening = hour == EVENING_SESSION_HOUR_AST
# [LEGACY]         return is_morning or is_evening
# [LEGACY] 
# [LEGACY]     async def _process_reengagement_cycle(self):
# [LEGACY]         """Main processing loop: handles Wave 2/3 follow-ups, and launches Wave 1 at session times."""
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         model = getattr(self.bot, "reengagement_model", None)
# [LEGACY]         if not manager or not model:
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         now = _utcnow()
# [LEGACY] 
# [LEGACY]         # 1. Check live fleet state
# [LEGACY]         try:
# [LEGACY]             fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
# [LEGACY]             ready_aircraft = self._get_ready_now_aircraft(fleet_snapshot)
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Error checking live fleet in re-engagement cycle")
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         ready_by_reg = {ac["registration"]: ac for ac in ready_aircraft}
# [LEGACY] 
# [LEGACY]         # 2. Check and clean up existing campaigns
# [LEGACY]         finished_regs = []
# [LEGACY]         followup_needed: List[Dict[str, Any]] = []
# [LEGACY] 
# [LEGACY]         for reg, campaign in list(self._active_campaigns.items()):
# [LEGACY]             current_ready = ready_by_reg.get(reg)
# [LEGACY] 
# [LEGACY]             # If the aircraft is no longer ready now or its schedule changed/claimed, campaign terminates
# [LEGACY]             if not current_ready or current_ready["schedule_id"] != campaign["schedule_id"]:
# [LEGACY]                 log.info("Re-engagement campaign for %s ended (claimed or departed).", reg)
# [LEGACY]                 finished_regs.append(reg)
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             # Check if 1 hour has elapsed since the last wave
# [LEGACY]             elapsed = (now - campaign["wave_sent_at"]).total_seconds()
# [LEGACY]             if elapsed >= (WAVE_INTERVAL_MINUTES * 60):
# [LEGACY]                 next_wave = campaign["wave"] + 1
# [LEGACY]                 if next_wave <= MAX_WAVES:
# [LEGACY]                     followup_needed.append(
# [LEGACY]                         {
# [LEGACY]                             "registration": reg,
# [LEGACY]                             "aircraft": current_ready,
# [LEGACY]                             "campaign": campaign,
# [LEGACY]                             "next_wave": next_wave,
# [LEGACY]                         }
# [LEGACY]                     )
# [LEGACY]                 else:
# [LEGACY]                     log.info("Re-engagement campaign for %s completed all %s waves.", reg, MAX_WAVES)
# [LEGACY]                     finished_regs.append(reg)
# [LEGACY] 
# [LEGACY]         for reg in finished_regs:
# [LEGACY]             del self._active_campaigns[reg]
# [LEGACY]             self._last_session_finished_at = now
# [LEGACY]             try:
# [LEGACY]                 await self.expire_aircraft_nudges(
# [LEGACY]                     registration=reg,
# [LEGACY]                     reason="This aircraft is no longer available on the ramp (claimed or departed).",
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Error expiring nudges for finished campaign %s", reg)
# [LEGACY] 
# [LEGACY]         # 3. Query inactive pilot candidates
# [LEGACY]         try:
# [LEGACY]             candidates = await model.get_inactive_pilot_candidates(min_days=14, max_days=180, cooldown_days=7)
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Error querying inactive pilots in re-engagement cycle")
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         fleet_members = self._get_fleet_members()
# [LEGACY] 
# [LEGACY]         global_contacted_in_tick: Set[str] = set()
# [LEGACY] 
# [LEGACY]         # 4. Handle follow-up waves (Wave 2 and Wave 3)
# [LEGACY]         if followup_needed:
# [LEGACY]             delivered_followups = []
# [LEGACY]             failed_followups = []
# [LEGACY] 
# [LEGACY]             for item in followup_needed:
# [LEGACY]                 reg = item["registration"]
# [LEGACY]                 ac = item["aircraft"]
# [LEGACY]                 camp = item["campaign"]
# [LEGACY]                 wave = item["next_wave"]
# [LEGACY] 
# [LEGACY]                 already_contacted = camp["contacted_pilot_ids"].union(global_contacted_in_tick)
# [LEGACY]                 cand = self._select_candidate_for_aircraft(candidates, fleet_members, already_contacted)
# [LEGACY] 
# [LEGACY]                 if not cand:
# [LEGACY]                     log.info("No eligible candidates available for follow-up wave %s on %s.", wave, reg)
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 discord_id = str(cand["discordid"])
# [LEGACY]                 global_contacted_in_tick.add(discord_id)
# [LEGACY]                 camp["contacted_pilot_ids"].add(discord_id)
# [LEGACY] 
# [LEGACY]                 success, err = await self._send_nudge(cand, ac, model, wave=wave)
# [LEGACY]                 if success:
# [LEGACY]                     camp["wave"] = wave
# [LEGACY]                     camp["wave_sent_at"] = now
# [LEGACY]                     presence_label = "online" if cand["member"].status != discord.Status.offline else "offline"
# [LEGACY]                     delivered_followups.append(
# [LEGACY]                         f"• <@{discord_id}> ({cand['callsign']}) -> **{reg}** ({ac['origin_icao']} → {ac['destination_icao']}) [Discord: {presence_label}]"
# [LEGACY]                     )
# [LEGACY]                 else:
# [LEGACY]                     failed_followups.append(f"• <@{discord_id}> ({cand['callsign']}): {err}")
# [LEGACY] 
# [LEGACY]             if delivered_followups or failed_followups:
# [LEGACY]                 report_lines = [
# [LEGACY]                     f"**Pilot Re-engagement Follow-up Report**",
# [LEGACY]                     f"**Delivered ({len(delivered_followups)}):**",
# [LEGACY]                     *(delivered_followups if delivered_followups else ["None"]),
# [LEGACY]                 ]
# [LEGACY]                 if failed_followups:
# [LEGACY]                     report_lines.extend(["**Failed:**", *failed_followups])
# [LEGACY]                 await self._post_staff_report("\n".join(report_lines))
# [LEGACY] 
# [LEGACY]         # 5. Check if it's time to start a NEW session (Wave 1)
# [LEGACY]         # Conditions:
# [LEGACY]         # a) No active campaigns running
# [LEGACY]         # b) Either no previous session, or at least 8 hours passed since previous session
# [LEGACY]         # c) Current time in Qatar / AST is at session start window (10:00 AST or 20:00 AST)
# [LEGACY]         has_active_campaigns = bool(self._active_campaigns)
# [LEGACY]         time_since_last_session = (
# [LEGACY]             (now - self._last_session_finished_at).total_seconds()
# [LEGACY]             if self._last_session_finished_at
# [LEGACY]             else float("inf")
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         should_start_session = (
# [LEGACY]             not has_active_campaigns
# [LEGACY]             and time_since_last_session >= (SESSION_COOLDOWN_HOURS * 3600)
# [LEGACY]             and self._is_session_time_ast()
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         if should_start_session and ready_aircraft:
# [LEGACY]             log.info("Starting new scheduled re-engagement session (Wave 1)...")
# [LEGACY]             await self._dispatch_wave_1(ready_aircraft, candidates, fleet_members, model)
# [LEGACY] 
# [LEGACY]     async def _dispatch_wave_1(
# [LEGACY]         self,
# [LEGACY]         ready_aircraft: List[Dict[str, Any]],
# [LEGACY]         candidates: List[Dict[str, Any]],
# [LEGACY]         fleet_members: Dict[str, discord.Member],
# [LEGACY]         model: Any,
# [LEGACY]     ) -> Dict[str, Any]:
# [LEGACY]         """Dispatch Wave 1: 1 pilot per ready aircraft, active Discord users prioritized."""
# [LEGACY]         now = _utcnow()
# [LEGACY]         delivered = []
# [LEGACY]         failed = []
# [LEGACY]         contacted_in_wave: Set[str] = set()
# [LEGACY] 
# [LEGACY]         for ac in ready_aircraft:
# [LEGACY]             reg = ac["registration"]
# [LEGACY]             cand = self._select_candidate_for_aircraft(candidates, fleet_members, contacted_in_wave)
# [LEGACY]             if not cand:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             discord_id = str(cand["discordid"])
# [LEGACY]             contacted_in_wave.add(discord_id)
# [LEGACY] 
# [LEGACY]             success, err = await self._send_nudge(cand, ac, model, wave=1)
# [LEGACY]             if success:
# [LEGACY]                 self._active_campaigns[reg] = {
# [LEGACY]                     "schedule_id": ac["schedule_id"],
# [LEGACY]                     "wave": 1,
# [LEGACY]                     "wave_sent_at": now,
# [LEGACY]                     "contacted_pilot_ids": {discord_id},
# [LEGACY]                     "aircraft": ac,
# [LEGACY]                 }
# [LEGACY]                 presence_label = "online" if cand["member"].status != discord.Status.offline else "offline"
# [LEGACY]                 delivered.append(
# [LEGACY]                     f"• <@{discord_id}> ({cand['callsign']}) -> **{reg}** ({ac['origin_icao']} → {ac['destination_icao']}) [Discord: {presence_label}]"
# [LEGACY]                 )
# [LEGACY]             else:
# [LEGACY]                 failed.append(f"• <@{discord_id}> ({cand['callsign']}): {err}")
# [LEGACY] 
# [LEGACY]         report_lines = [
# [LEGACY]             f"**Pilot Re-engagement Dispatch Report · Wave 1/3**",
# [LEGACY]             f"**Ready Now Aircraft:** {len(ready_aircraft)}",
# [LEGACY]             f"**Delivered ({len(delivered)}):**",
# [LEGACY]             *(delivered if delivered else ["None"]),
# [LEGACY]         ]
# [LEGACY]         if failed:
# [LEGACY]             report_lines.extend(["**Failed:**", *failed])
# [LEGACY] 
# [LEGACY]         await self._post_staff_report("\n".join(report_lines))
# [LEGACY] 
# [LEGACY]         return {
# [LEGACY]             "success": True,
# [LEGACY]             "delivered": delivered,
# [LEGACY]             "failed": failed,
# [LEGACY]             "ready_count": len(ready_aircraft),
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     async def _send_nudge(
# [LEGACY]         self,
# [LEGACY]         candidate: Dict[str, Any],
# [LEGACY]         aircraft: Dict[str, Any],
# [LEGACY]         model: Any,
# [LEGACY]         wave: int = 1,
# [LEGACY]     ) -> (bool, Optional[str]):
# [LEGACY]         """Send a single re-engagement nudge DM and log it to the database."""
# [LEGACY]         discord_id = int(candidate["discordid"])
# [LEGACY]         route_str = f"{aircraft['origin_icao']} → {aircraft['destination_icao']}"
# [LEGACY]         embed = self._build_nudge_embed(candidate, aircraft, wave=wave)
# [LEGACY]         view = ReengagementPromptView(
# [LEGACY]             aircraft_id=aircraft["aircraft_id"],
# [LEGACY]             schedule_id=aircraft["schedule_id"],
# [LEGACY]             registration=aircraft["registration"],
# [LEGACY]             route_str=route_str,
# [LEGACY]             cog=self,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             user = self.bot.get_user(discord_id)
# [LEGACY]             if user is None:
# [LEGACY]                 user = await self.bot.fetch_user(discord_id)
# [LEGACY] 
# [LEGACY]             msg = await user.send(embed=embed, view=view)
# [LEGACY] 
# [LEGACY]             await model.record_nudge(
# [LEGACY]                 pilot_id=candidate.get("pilot_id"),
# [LEGACY]                 discord_user_id=str(discord_id),
# [LEGACY]                 if_user_id=candidate.get("ifuserid"),
# [LEGACY]                 aircraft_id=aircraft["aircraft_id"],
# [LEGACY]                 registration=aircraft["registration"],
# [LEGACY]                 aircraft_model=aircraft["model"],
# [LEGACY]                 origin_icao=aircraft["origin_icao"],
# [LEGACY]                 destination_icao=aircraft["destination_icao"],
# [LEGACY]                 channel_id=str(msg.channel.id),
# [LEGACY]                 message_id=str(msg.id),
# [LEGACY]                 delivery_status=f"wave_{wave}",
# [LEGACY]             )
# [LEGACY]             return True, None
# [LEGACY]         except Exception as e:
# [LEGACY]             log.warning("Could not send re-engagement DM to pilot %s: %s", discord_id, e)
# [LEGACY]             try:
# [LEGACY]                 await model.record_nudge(
# [LEGACY]                     pilot_id=candidate.get("pilot_id"),
# [LEGACY]                     discord_user_id=str(discord_id),
# [LEGACY]                     if_user_id=candidate.get("ifuserid"),
# [LEGACY]                     aircraft_id=aircraft["aircraft_id"],
# [LEGACY]                     registration=aircraft["registration"],
# [LEGACY]                     aircraft_model=aircraft["model"],
# [LEGACY]                     origin_icao=aircraft["origin_icao"],
# [LEGACY]                     destination_icao=aircraft["destination_icao"],
# [LEGACY]                     delivery_status="failed",
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 pass
# [LEGACY]             return False, str(e)
# [LEGACY] 
# [LEGACY]     @app_commands.command(
# [LEGACY]         name="dispatch-reengagement",
# [LEGACY]         description="Manually dispatch or preview Ready Now aircraft re-engagement DMs.",
# [LEGACY]     )
# [LEGACY]     @app_commands.describe(
# [LEGACY]         dry_run="If True, shows what would be sent without messaging pilots",
# [LEGACY]     )
# [LEGACY]     async def dispatch_reengagement(
# [LEGACY]         self,
# [LEGACY]         interaction: discord.Interaction,
# [LEGACY]         dry_run: bool = False,
# [LEGACY]     ):
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY] 
# [LEGACY]         model = getattr(self.bot, "reengagement_model", None)
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if not model or not manager:
# [LEGACY]             await interaction.followup.send("Live API or Re-engagement database service is not available.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
# [LEGACY]             ready_aircraft = self._get_ready_now_aircraft(fleet_snapshot)
# [LEGACY]         except Exception as e:
# [LEGACY]             await interaction.followup.send(f"Failed to fetch live fleet state: {e}", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         if not ready_aircraft:
# [LEGACY]             await interaction.followup.send("No Ready Now aircraft currently on the ramp.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             candidates = await model.get_inactive_pilot_candidates(min_days=14, max_days=180, cooldown_days=7)
# [LEGACY]         except Exception as e:
# [LEGACY]             await interaction.followup.send(f"Failed to query inactive pilots: {e}", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         fleet_members = self._get_fleet_members(interaction.guild)
# [LEGACY] 
# [LEGACY]         if dry_run:
# [LEGACY]             preview_lines = [
# [LEGACY]                 "**[DRY RUN] Pilot Re-engagement Preview**",
# [LEGACY]                 f"• **Ready Now Aircraft:** {len(ready_aircraft)}",
# [LEGACY]                 f"• **Eligible Inactive Pilots:** {len(candidates)}",
# [LEGACY]                 "\n**Pairings (1 Pilot per Aircraft):**",
# [LEGACY]             ]
# [LEGACY]             contacted = set()
# [LEGACY]             for ac in ready_aircraft:
# [LEGACY]                 cand = self._select_candidate_for_aircraft(candidates, fleet_members, contacted)
# [LEGACY]                 if cand:
# [LEGACY]                     contacted.add(str(cand["discordid"]))
# [LEGACY]                     status = "online" if cand["member"].status != discord.Status.offline else "offline"
# [LEGACY]                     preview_lines.append(
# [LEGACY]                         f"• <@{cand['discordid']}> ({cand['callsign']}) [{status}] -> **{ac['registration']}** ({ac['origin_icao']} → {ac['destination_icao']})"
# [LEGACY]                     )
# [LEGACY]                 else:
# [LEGACY]                     preview_lines.append(f"• **{ac['registration']}**: No remaining candidate pilots available")
# [LEGACY]             await interaction.followup.send("\n".join(preview_lines), ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         result = await self._dispatch_wave_1(ready_aircraft, candidates, fleet_members, model)
# [LEGACY]         delivered_count = len(result.get("delivered", []))
# [LEGACY]         failed_count = len(result.get("failed", []))
# [LEGACY]         await interaction.followup.send(
# [LEGACY]             f"Wave 1 dispatched: {delivered_count} DMs sent, {failed_count} failed. Follow-up waves will check in 1 hour.",
# [LEGACY]             ephemeral=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def setup(bot: commands.Bot):
# [LEGACY]     cog = PilotReengagementCog(bot)
# [LEGACY]     await bot.add_cog(cog)
# [LEGACY]     bot.add_view(ReengagementPromptView(cog=cog))
# [LEGACY] 
