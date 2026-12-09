"""Manual stopped-flight announcement & crash-safe Claim-on-Click recovery cog.

Replaces the 2-minute background IF Live v3 polling loop with:
  - `/announce-stopped-flight`: staff-triggered, 0 IF Live v3 API calls, posts an
    anonymous system-style alert with a persistent `Claim & Recover` button.
  - Persistent `stopped_claim:<REG>` interaction handler: survives restarts via
    `custom_id`, verifies the aircraft is still stopped in air (Stale /
    Already-Landed Guard), and removes/assigns crew only on claim.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger("oryxie.stopped_flight_monitor")

ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
TOKEN_OWNER_ID = 1
RECOVERY_CHANNEL_ID = int(
    os.getenv("STOPPED_FLIGHT_RECOVERY_CHANNEL_ID")
    or os.getenv("STOPPED_FLIGHT_STAFF_CHANNEL_ID")
    or "0"
)
IN_FLIGHT_SCHEDULE_STATUS = 6


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _norm_reg(reg: str) -> str:
    return str(reg or "").strip().upper()


def _crew_user_id(member: Any) -> str:
    for key in ("userId", "user_id", "ifuserid", "id"):
        val = _get(member, key)
        if val not in (None, ""):
            return str(val).strip()
    return ""


class StoppedFlightClaimView(discord.ui.View):
    """Per-message view attached when posting a stopped-flight alert."""

    def __init__(self, registration: str, *, disabled: bool = False, label: str = "✈️ Claim & Recover"):
        super().__init__(timeout=None)
        btn = discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.danger if not disabled else discord.ButtonStyle.secondary,
            custom_id=f"stopped_claim:{_norm_reg(registration)}",
            disabled=disabled,
        )
        self.add_item(btn)


class StoppedFlightMonitor(commands.Cog):
    """Manual stopped-flight announcement & crash-safe Claim-on-Click recovery."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="announce-stopped-flight",
        description="Post an anonymous system-style stopped-flight recovery alert (0 API calls).",
    )
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.describe(
        registration="Aircraft registration (e.g. A7-BAE)",
        callsign="Optional flight callsign (e.g. QRV102)",
        origin="Optional departure ICAO (e.g. OTHH)",
        destination="Optional arrival ICAO (e.g. EGLL)",
        notes="Optional notes for the recovering pilot",
        channel="Target channel (defaults to configured recovery channel or current channel)",
    )
    async def announce_stopped_flight(
        self,
        interaction: discord.Interaction,
        registration: str,
        callsign: Optional[str] = None,
        origin: Optional[str] = None,
        destination: Optional[str] = None,
        notes: Optional[str] = None,
        channel: Optional[discord.TextChannel] = None,
    ):
        await interaction.response.defer(ephemeral=True)

        reg = _norm_reg(registration)
        if not reg:
            await interaction.followup.send("❌ Please provide a valid aircraft registration.", ephemeral=True)
            return

        target_channel = channel
        if target_channel is None and RECOVERY_CHANNEL_ID:
            target_channel = self.bot.get_channel(RECOVERY_CHANNEL_ID)
            if target_channel is None:
                try:
                    target_channel = await self.bot.fetch_channel(RECOVERY_CHANNEL_ID)
                except Exception:
                    target_channel = None
        if target_channel is None:
            target_channel = interaction.channel

        if target_channel is None:
            await interaction.followup.send("❌ Could not resolve a target channel.", ephemeral=True)
            return

        route_str = (
            f"`{origin.strip().upper()} → {destination.strip().upper()}`"
            if origin and destination
            else "See active IF Live schedule"
        )
        embed = discord.Embed(
            title=f"🛑 Stopped Flight Recovery · {reg}",
            description=(
                "An aircraft has been detected **stopped in air** and is available for recovery.\n"
                "Click **✈️ Claim & Recover** below to take over the flight."
            ),
            color=discord.Color.red(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Aircraft", value=f"**{reg}**", inline=True)
        embed.add_field(name="Callsign", value=f"`{callsign.strip().upper()}`" if callsign else "Active leg", inline=True)
        embed.add_field(name="Route", value=route_str, inline=True)
        if notes:
            embed.add_field(name="Notes", value=notes[:500], inline=False)
        embed.set_footer(text="Qatari Virtual · Flight Operations")

        view = StoppedFlightClaimView(reg)
        await target_channel.send(embed=embed, view=view)

        await interaction.followup.send(
            f"✅ Posted stopped-flight alert for **{reg}** in {target_channel.mention}.",
            ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data or {}
        custom_id = str(data.get("custom_id") or "")
        if not custom_id.startswith("stopped_claim:"):
            return

        reg = _norm_reg(custom_id.split(":", 1)[1])
        await interaction.response.defer(ephemeral=True, thinking=True)

        pilots_model = getattr(self.bot, "pilots_model", None)
        manager = getattr(self.bot, "if_live_manager", None)
        if pilots_model is None or manager is None or not ORG_ID:
            await interaction.followup.send(
                "❌ Live API or pilot database is unavailable right now.",
                ephemeral=True,
            )
            return

        pilot = await pilots_model.get_pilot_by_discord_id(str(interaction.user.id))
        pilot_if_id = str((pilot or {}).get("ifuserid") or "").strip()
        if not pilot or not pilot_if_id:
            await interaction.followup.send(
                "❌ Your Discord account is not linked to an active Infinite Flight pilot ID.",
                ephemeral=True,
            )
            return

        try:
            async with await manager.get_client(TOKEN_OWNER_ID) as client:
                fleet = await client.list_organization_aircraft(ORG_ID)
                aircraft = next(
                    (ac for ac in (fleet or []) if _norm_reg(_get(ac, "registration", "")) == reg),
                    None,
                )
                if aircraft is None:
                    await interaction.followup.send(
                        f"❌ Aircraft **{reg}** was not found in the organization fleet.",
                        ephemeral=True,
                    )
                    return

                aircraft_id = str(_get(aircraft, "id") or "")
                position = await client.get_aircraft_position(aircraft_id)
                schedules = await client.list_aircraft_schedules(aircraft_id)

                pos_state = int(_get(position, "state", 0) or 0)
                is_on_ground = bool(_get(position, "is_on_ground", False))
                in_flight_sched = next(
                    (
                        s for s in (schedules or [])
                        if int(_get(s, "status", 0) or 0) == IN_FLIGHT_SCHEDULE_STATUS
                    ),
                    None,
                )

                # Stale / Already-Landed Guard
                if is_on_ground or pos_state in (1, 2) or in_flight_sched is None:
                    await self._mark_message_closed(
                        interaction.message,
                        reg,
                        title_suffix="Resolved / No Longer Stopped",
                        note="Original crew resumed/landed or no active in-flight schedule remains.",
                        button_label="Resolved / Landed",
                    )
                    await interaction.followup.send(
                        f"ℹ️ **{reg}** is no longer stopped in air (already landed, flying, or schedule closed).",
                        ephemeral=True,
                    )
                    return

                schedule_id = str(_get(in_flight_sched, "id") or "")
                existing_crew = list(_get(in_flight_sched, "crew", []) or [])
                for member in existing_crew:
                    uid = _crew_user_id(member)
                    if uid and uid != pilot_if_id:
                        try:
                            await client.remove_crew(schedule_id, uid)
                        except Exception:
                            log.warning("Could not remove crew %s from schedule %s", uid, schedule_id)

                if not any(_crew_user_id(m) == pilot_if_id for m in existing_crew):
                    await client.assign_crew(schedule_id, pilot_if_id, 0)

        except Exception as exc:
            log.exception("Failed claiming stopped flight %s", reg)
            await interaction.followup.send(
                f"❌ Could not claim **{reg}** right now: {exc}",
                ephemeral=True,
            )
            return

        pilot_label = (pilot.get("callsign") or interaction.user.display_name)
        await self._mark_message_closed(
            interaction.message,
            reg,
            title_suffix=f"Claimed by {pilot_label}",
            note=f"Claimed for recovery by {interaction.user.mention} (**{pilot_label}**).",
            button_label=f"Claimed by {pilot_label}"[:80],
        )
        await interaction.followup.send(
            f"✅ You have claimed **{reg}** for recovery! You are now assigned on Infinite Flight Live.",
            ephemeral=True,
        )

    @staticmethod
    async def _mark_message_closed(
        message: Optional[discord.Message],
        reg: str,
        *,
        title_suffix: str,
        note: str,
        button_label: str,
    ) -> None:
        if message is None:
            return
        try:
            embed = message.embeds[0].copy() if message.embeds else discord.Embed(title=f"🛑 Stopped Flight · {reg}")
            embed.title = f"🛑 {reg} · {title_suffix}"[:256]
            embed.color = discord.Color.green() if "Claimed" in title_suffix else discord.Color.light_grey()
            embed.add_field(name="Status", value=note[:1024], inline=False)
            await message.edit(embed=embed, view=StoppedFlightClaimView(reg, disabled=True, label=button_label))
        except Exception:
            log.debug("Could not update stopped-flight message %s", getattr(message, "id", "?"), exc_info=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(StoppedFlightMonitor(bot))
