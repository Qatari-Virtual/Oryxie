"""Discord presentation layer for QRV Christmas Operations 2026."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands

from api.if_live_manager import RequestPriority

log = logging.getLogger(__name__)

VIEW_TIMEOUT_SECONDS = 300


def _progress_bar(pct: float, length: int = 12, emojis: Optional[Dict[str, str]] = None) -> str:
    clamped = min(100.0, max(0.0, float(pct)))
    filled = int(round((clamped / 100.0) * length))

    if emojis:
        keys_6 = ("left_filled", "left_empty", "mid_filled", "mid_empty", "right_filled", "right_empty")
        if all(k in emojis and emojis[k] for k in keys_6):
            segs = []
            for i in range(length):
                is_filled = i < filled
                if i == 0:
                    segs.append(emojis["left_filled"] if is_filled else emojis["left_empty"])
                elif i == length - 1:
                    segs.append(emojis["right_filled"] if is_filled else emojis["right_empty"])
                else:
                    segs.append(emojis["mid_filled"] if is_filled else emojis["mid_empty"])
            return "".join(segs)

        if emojis.get("filled") and emojis.get("empty"):
            return str(emojis["filled"]) * filled + str(emojis["empty"]) * (length - filled)

    return "█" * filled + "░" * (length - filled)


CHRISTMAS_FLIGHT_RULES = (
    "• Take off within 6 hours at OTHH or 12 hours at outstations\n"
    "• Stopped in air for 6 hours: assignment removed and public recovery claim posted\n"
    "• Click **📝 PIREPs** on the Live Board after landing each leg to file your CrewCenter PIREP\n"
    "• Reward Ticket PNG & ChristmasTickets are sent via DM upon PIREP approval"
)


async def _send_dm_chunks(user: discord.abc.Messageable, content: str, suppress_embeds: bool = True, limit: int = 1950) -> None:
    """Send a DM, splitting into <= limit char chunks so briefings never hit Discord's 2000-char cap."""
    text = str(content or "")
    if len(text) <= limit:
        await user.send(text, suppress_embeds=suppress_embeds)
        return

    chunks = []
    current = ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
                current = ""
            if len(block) <= limit:
                current = block
            else:
                for line in block.split("\n"):
                    line_candidate = f"{current}\n{line}" if current else line
                    if len(line_candidate) <= limit:
                        current = line_candidate
                    else:
                        if current:
                            chunks.append(current)
                        current = line[:limit]
    if current:
        chunks.append(current)

    for chunk in chunks:
        await user.send(chunk, suppress_embeds=suppress_embeds)


def _format_christmas_leg_block(
    label: str,
    origin: str,
    destination: str,
    flight_num: str,
    pax_note: str,
    simbrief_link: Optional[str],
    flightaware_link: Optional[str],
) -> str:
    text = f"**{label}:** `{origin} → {destination}` (`{flight_num}` · {pax_note})"
    links = []
    if simbrief_link:
        links.append(f"🛫 [SimBrief Flight Plan Generator]({simbrief_link})")
    if flightaware_link:
        links.append(f"📡 [FlightAware Live Flight Tracker]({flightaware_link})")
    if links:
        text += "\n" + "\n".join(links)
    return text


def _build_christmas_dispatch_dm(
    res: Dict[str, Any],
    pilot: Dict[str, Any],
    copilot: Optional[Dict[str, Any]] = None,
) -> str:
    pilot_name = pilot.get("callsign") or pilot.get("name") or "Pilot"
    copilot_line = (
        f"Co-pilot: **{copilot.get('callsign') or copilot.get('name')}**\n"
        if copilot
        else ""
    )
    hub = res["hub_icao"]
    dest = res["destination_icao"]
    op = str(res.get("operation") or "EAST").upper()
    if op == "EAST":
        leg1_pax = "Empty positioning leg (0 PAX)"
        leg2_pax = f"{int(res.get('allocated_pax') or 0):,} PAX"
    else:
        leg1_pax = f"{int(res.get('allocated_pax') or 0):,} PAX"
        leg2_pax = "Empty return leg (0 PAX)"

    leg1_block = _format_christmas_leg_block(
        "Route leg 1",
        hub,
        dest,
        res.get("leg1_callsign") or res["dispatch_code"],
        leg1_pax,
        res.get("simbrief_leg1"),
        res.get("flightaware_leg1"),
    )
    leg2_block = _format_christmas_leg_block(
        "Route leg 2",
        dest,
        hub,
        res.get("leg2_callsign") or res["dispatch_code"],
        leg2_pax,
        res.get("simbrief_leg2"),
        res.get("flightaware_leg2"),
    )
    return (
        f"✅ **Christmas Flight assignment confirmation** (`{res['dispatch_code']}`)\n"
        f"Pilot: **{pilot_name}**\n"
        f"{copilot_line}"
        f"Aircraft: **{res['registration']}** ({res['aircraft_model']})\n"
        f"Airline hub: **QRV · {hub}**\n\n"
        f"{leg1_block}\n\n"
        f"{leg2_block}\n\n"
        "Schedule: Leg 1 is scheduled before Leg 2. Please fly them in order.\n\n"
        f"**Rules**\n{CHRISTMAS_FLIGHT_RULES}"
    )


def _build_christmas_return_dm(res: Dict[str, Any], pilot: Dict[str, Any]) -> str:
    leg = res["leg"]
    pilot_name = pilot.get("callsign") or pilot.get("name") or "Pilot"
    origin = str(leg["origin_icao"]).upper()
    dest = str(leg["destination_icao"]).upper()
    pax = int(leg.get("allocated_pax") or 0)
    pax_note = f"{pax:,} PAX" if pax > 0 else "Empty return leg (0 PAX)"
    leg_block = _format_christmas_leg_block(
        "Route leg",
        origin,
        dest,
        res.get("flight_number") or leg["dispatch_code"],
        pax_note,
        res.get("simbrief_link"),
        res.get("flightaware_link"),
    )
    return (
        f"✅ **Christmas Return Leg confirmation** (`{leg['dispatch_code']}` Leg 2)\n"
        f"Pilot: **{pilot_name}**\n"
        f"Aircraft: **{leg['registration']}** ({res.get('aircraft_icao') or 'QRV Fleet'})\n"
        f"Airline hub: **QRV · {dest}**\n\n"
        f"{leg_block}\n\n"
        "Schedule: Return leg to hub.\n\n"
        f"**Rules**\n{CHRISTMAS_FLIGHT_RULES}"
    )


def _parse_hex_color(value: str, fallback: int = 0x8A1538) -> int:
    raw = str(value or "").strip().lstrip("#")
    if len(raw) == 6:
        try:
            return int(raw, 16)
        except ValueError:
            pass
    return fallback


class DispatchCopilotModal(discord.ui.Modal, title="Set Christmas Co-pilot"):
    callsign = discord.ui.TextInput(
        label="Co-pilot Callsign",
        placeholder="e.g. QRV133 or 133",
        required=True,
        max_length=32,
    )

    def __init__(self, parent_view: "DispatchConfirmView"):
        super().__init__(timeout=180)
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.parent_view.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can edit this dispatch.", ephemeral=True)
            return

        copilot, error = await self.parent_view.cog.bot.christmas_service.resolve_copilot_by_callsign(
            self.callsign.value
        )
        if error or not copilot:
            await interaction.response.send_message(f"❌ {error or 'Co-pilot lookup failed.'}", ephemeral=True)
            return
        if int(copilot["id"]) == int(self.parent_view.pilot["id"]):
            await interaction.response.send_message("❌ You cannot assign yourself as co-pilot.", ephemeral=True)
            return

        self.parent_view.copilot = copilot
        self.parent_view._refresh_buttons()
        await interaction.response.edit_message(
            embed=self.parent_view.build_embed(),
            view=self.parent_view,
        )


class CpscDurationModal(discord.ui.Modal, title="Enter Flight Duration & Date"):
    hours = discord.ui.TextInput(
        label="Flight Hours (HH)",
        placeholder="e.g. 06",
        required=True,
        max_length=2,
    )
    minutes = discord.ui.TextInput(
        label="Flight Minutes (MM)",
        placeholder="e.g. 45",
        required=True,
        max_length=2,
    )
    flight_date = discord.ui.TextInput(
        label="Flight Date (YYYY-MM-DD UTC)",
        placeholder="e.g. 2026-12-05",
        required=True,
        max_length=10,
    )

    def __init__(self, parent_view: "CpscConfirmView"):
        super().__init__(timeout=180)
        self.parent_view = parent_view
        if parent_view.total_minutes and parent_view.total_minutes > 0:
            hrs, mins = divmod(parent_view.total_minutes, 60)
            self.hours.default = f"{hrs:02d}"
            self.minutes.default = f"{mins:02d}"
        self.flight_date.default = parent_view.flight_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.parent_view.owner_discord_id:
            await interaction.response.send_message("Only the filing pilot can edit this PIREP.", ephemeral=True)
            return
        try:
            hrs = int(self.hours.value)
            mins = int(self.minutes.value)
            if not (0 <= hrs <= 99 and 0 <= mins <= 59) or (hrs == 0 and mins == 0):
                raise ValueError()
        except ValueError:
            await interaction.response.send_message("❌ Enter valid Hours (0-99) and Minutes (0-59), > 00:00.", ephemeral=True)
            return

        raw_date = str(self.flight_date.value or "").strip()
        try:
            datetime.strptime(raw_date, "%Y-%m-%d")
        except ValueError:
            await interaction.response.send_message("❌ Enter a valid Flight Date in `YYYY-MM-DD` format.", ephemeral=True)
            return

        self.parent_view.total_minutes = (hrs * 60) + mins
        self.parent_view.flight_date = raw_date
        self.parent_view.duration_source = "Manual Entry"
        self.parent_view._refresh_buttons()
        await interaction.response.edit_message(
            content=f"<@{self.parent_view.owner_discord_id}>",
            embed=self.parent_view.build_embed(),
            view=self.parent_view,
        )


class FrameSelectView(discord.ui.View):
    def __init__(
        self,
        cog: "ChristmasOperationsCog",
        pilot: Dict[str, Any],
        owner_discord_id: int,
        frames: List[Dict[str, Any]],
        page: int = 0,
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.pilot = pilot
        self.owner_discord_id = owner_discord_id
        self.frames = frames
        self.page = page
        self._build_items()

    def _build_items(self) -> None:
        self.clear_items()
        page_items = self.frames[self.page * 25 : (self.page + 1) * 25]
        options = [
            discord.SelectOption(
                label=f"{f['registration']} · {f['icao']} · {f['capacity']} PAX"[:100],
                description=f"{f['model']} · {f['distance_nm']} NM from OTHH"[:100],
                value=f["if_org_aircraft_id"],
            )
            for f in page_items
        ]
        select = discord.ui.Select(
            placeholder=f"Select parked QR passenger frame (page {self.page + 1})…",
            options=options,
            min_values=1,
            max_values=1,
        )
        select.callback = self._on_select
        self.add_item(select)

        if self.page > 0:
            prev_btn = discord.ui.Button(label="◀️ Prev", style=discord.ButtonStyle.secondary, row=1)
            prev_btn.callback = self._prev_page
            self.add_item(prev_btn)
        if (self.page + 1) * 25 < len(self.frames):
            next_btn = discord.ui.Button(label="Next ▶️", style=discord.ButtonStyle.secondary, row=1)
            next_btn.callback = self._next_page
            self.add_item(next_btn)

    async def _prev_page(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
            return
        self.page = max(0, self.page - 1)
        self._build_items()
        await interaction.response.edit_message(view=self)

    async def _next_page(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
            return
        max_page = max(0, (len(self.frames) - 1) // 25)
        self.page = min(max_page, self.page + 1)
        self._build_items()
        await interaction.response.edit_message(view=self)

    async def _on_select(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
            return
        selected_id = interaction.data["values"][0]
        frame = next((f for f in self.frames if f["if_org_aircraft_id"] == selected_id), None)
        if not frame:
            await interaction.response.send_message("❌ Frame not found. Please start dispatch again.", ephemeral=True)
            return

        view = OperationSelectView(self.cog, self.pilot, self.owner_discord_id, frame)
        embed = discord.Embed(
            title="🛫 Step 2: Select Christmas Operation",
            description=(
                f"**Frame:** `{frame['registration']}` · {frame['model']} (**{frame['capacity']:,} PAX**)\n\n"
                "Choose whether to collect passengers from the East into Doha (`OTHH`), or distribute "
                "passengers from Doha (`OTHH`) to the West (requires **90%** capacity available in the OTHH pool)."
            ),
            color=0x8A1538,
        )
        await interaction.response.edit_message(content=None, embed=embed, view=view)


class OperationSelectView(discord.ui.View):
    def __init__(
        self,
        cog: "ChristmasOperationsCog",
        pilot: Dict[str, Any],
        owner_discord_id: int,
        frame: Dict[str, Any],
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.pilot = pilot
        self.owner_discord_id = owner_discord_id
        self.frame = frame

    @discord.ui.button(label="🟢 East Collection", style=discord.ButtonStyle.success)
    async def east_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_operation(interaction, "EAST")

    @discord.ui.button(label="🔵 West Distribution", style=discord.ButtonStyle.primary)
    async def west_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_operation(interaction, "WEST")

    async def _handle_operation(self, interaction: discord.Interaction, operation: str):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        res = await self.cog.bot.christmas_service.check_operation_and_routes(operation, self.frame)
        if not res.get("ok"):
            await interaction.edit_original_response(
                content=res.get("error") or "❌ No eligible routes available.",
                embed=None,
                view=self,
            )
            return

        view = DestinationSelectView(
            self.cog,
            self.pilot,
            self.owner_discord_id,
            self.frame,
            operation,
            int(res["allocated_pax"]),
            res["destinations"],
        )
        op_title = "🟢 East Collection" if operation == "EAST" else "🔵 West Distribution"
        embed = discord.Embed(
            title=f"🗺️ Step 3: Select Destination ({op_title})",
            description=(
                f"**Frame:** `{self.frame['registration']}` (`{self.frame['icao']}`)\n"
                f"**Allocated Payload:** **{res['allocated_pax']:,} PAX**\n"
                f"**Eligible Destinations:** {len(res['destinations'])} route(s) matched\n\n"
                "Choose your destination airport below:"
            ),
            color=0x1E7E34 if operation == "EAST" else 0x1F6FEB,
        )
        await interaction.edit_original_response(content=None, embed=embed, view=view)


class DestinationSelectView(discord.ui.View):
    def __init__(
        self,
        cog: "ChristmasOperationsCog",
        pilot: Dict[str, Any],
        owner_discord_id: int,
        frame: Dict[str, Any],
        operation: str,
        allocated_pax: int,
        destinations: List[Dict[str, Any]],
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.pilot = pilot
        self.owner_discord_id = owner_discord_id
        self.frame = frame
        self.operation = operation
        self.allocated_pax = allocated_pax
        self.destinations = destinations

        options = [
            discord.SelectOption(
                label=f"{d['icao']} · {d['city']}"[:100],
                description=f"Outbound: {d['outbound_fltnum'] or 'Charter'} · Return: {d['return_fltnum'] or 'Charter'}"[:100],
                value=d["icao"],
            )
            for d in destinations[:25]
        ]
        select = discord.ui.Select(
            placeholder="Select destination airport…",
            options=options,
            min_values=1,
            max_values=1,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
            return

        dest_icao = interaction.data["values"][0]
        destination = next((d for d in self.destinations if d["icao"] == dest_icao), None)
        if not destination:
            await interaction.response.send_message("❌ Destination not found.", ephemeral=True)
            return

        confirm_view = DispatchConfirmView(
            self.cog,
            self.pilot,
            self.owner_discord_id,
            self.frame,
            self.operation,
            self.allocated_pax,
            destination,
            back_destinations=self.destinations,
        )
        await interaction.response.edit_message(
            content=None,
            embed=confirm_view.build_embed(),
            view=confirm_view,
        )


class DispatchConfirmView(discord.ui.View):
    def __init__(
        self,
        cog: "ChristmasOperationsCog",
        pilot: Dict[str, Any],
        owner_discord_id: int,
        frame: Dict[str, Any],
        operation: str,
        allocated_pax: int,
        destination: Dict[str, Any],
        back_destinations: List[Dict[str, Any]],
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.pilot = pilot
        self.owner_discord_id = owner_discord_id
        self.frame = frame
        self.operation = operation
        self.allocated_pax = allocated_pax
        self.destination = destination
        self.back_destinations = back_destinations
        self.copilot: Optional[Dict[str, Any]] = None
        self.submitted = False
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        self.clear_cop_btn.disabled = self.copilot is None or self.submitted
        self.confirm_btn.disabled = self.submitted
        self.set_cop_btn.disabled = self.submitted
        self.back_btn.disabled = self.submitted

    def build_embed(self) -> discord.Embed:
        op_label = "🟢 East Collection" if self.operation == "EAST" else "🔵 West Distribution"
        dest_icao = self.destination["icao"]
        dest_city = self.destination["city"]
        carrying = f"Leg 2 (`{dest_icao} → OTHH`)" if self.operation == "EAST" else f"Leg 1 (`OTHH → {dest_icao}`)"
        crew_str = (
            f"**{self.pilot.get('callsign')}** + **{self.copilot.get('callsign')}** (50/50 Tickets & Hours)"
            if self.copilot
            else f"**{self.pilot.get('callsign')}** (Solo)"
        )
        embed = discord.Embed(
            title="🎫 Step 4: Confirm Christmas Dispatch",
            description=(
                f"**Operation:** {op_label}\n"
                f"**Frame:** `{self.frame['registration']}` · {self.frame['model']}\n"
                f"**2-Leg Route:** `OTHH` → `{dest_icao}` ({dest_city}) → `OTHH`\n"
                f"**Payload:** **{self.allocated_pax:,} PAX** on {carrying}\n"
                f"**Ticket Reward:** **{self.allocated_pax:,} ChristmasTickets** *(credited on **📝 PIREPs** approval)*\n"
                f"**Crew:** {crew_str}"
            ),
            color=0x1E7E34 if self.operation == "EAST" else 0x1F6FEB,
        )
        embed.set_footer(text="Takeoff windows: 6h at OTHH, 12h at outstations • Click 📝 PIREPs on the Live Board after landing")
        return embed

    @discord.ui.button(label="✅ Confirm & Dispatch", style=discord.ButtonStyle.success)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can confirm this dispatch.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        self.submitted = True
        self._refresh_buttons()

        res = await self.cog.bot.christmas_service.create_dispatch(
            pilot=self.pilot,
            frame=self.frame,
            operation=self.operation,
            destination=self.destination,
            copilot=self.copilot,
        )
        if not res.get("ok"):
            self.submitted = False
            self._refresh_buttons()
            await interaction.edit_original_response(
                content=f"❌ {res.get('error') or 'Dispatch failed.'}",
                embed=self.build_embed(),
                view=self,
            )
            return

        dm_body = _build_christmas_dispatch_dm(res, self.pilot, self.copilot)
        dm_sent = False
        try:
            await _send_dm_chunks(interaction.user, dm_body, suppress_embeds=True)
            dm_sent = True
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not send Christmas dispatch DM to pilot %s", interaction.user.id)

        if self.copilot:
            cop_did = self.copilot.get("discordid") or self.copilot.get("discord_id")
            if cop_did and str(cop_did).isdigit():
                try:
                    cop_user = self.cog.bot.get_user(int(cop_did)) or await self.cog.bot.fetch_user(int(cop_did))
                    if cop_user:
                        await _send_dm_chunks(cop_user, dm_body, suppress_embeds=True)
                except (discord.Forbidden, discord.HTTPException):
                    log.warning("Could not send Christmas dispatch DM to co-pilot %s", cop_did)

        dm_note = (
            "Dispatch briefing, SimBrief, and FlightAware links have been sent to your **DMs**."
            if dm_sent
            else "⚠️ Could not send your dispatch briefing via DM (your DMs appear to be closed). Please enable direct messages."
        )
        embed = discord.Embed(
            title=f"✅ Dispatch Confirmed · {res['dispatch_code']}",
            description=(
                f"**Airframe:** `{res['registration']}` ({res['aircraft_model']})\n"
                f"**Route:** `{res['hub_icao']} → {res['destination_icao']} → {res['hub_icao']}`\n"
                f"**Payload:** **{res['allocated_pax']:,} PAX** · **{res['ticket_reward']:,} ChristmasTickets** on approval\n\n"
                f"{dm_note}\n"
                "Click **`📝 PIREPs`** on the Live Board after landing each leg to file your CrewCenter PIREP!"
            ),
            color=0x2ECC71,
        )

        await interaction.edit_original_response(content=None, embed=embed, view=None)
        await self.cog.post_log_message(
            f"🛫 **Christmas Dispatch Created:** `{res['dispatch_code']}` ({res['operation']}) — "
            f"`{self.pilot.get('callsign')}` on `{res['registration']}` "
            f"(`{res['hub_icao']} ↔ {res['destination_icao']}`, **{res['allocated_pax']:,} PAX**)"
        )
        await self.cog.refresh_live_board()

    @discord.ui.button(label="👥 Set Co-pilot", style=discord.ButtonStyle.secondary)
    async def set_cop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can edit this dispatch.", ephemeral=True)
            return
        await interaction.response.send_modal(DispatchCopilotModal(self))

    @discord.ui.button(label="🧹 Clear Co-pilot", style=discord.ButtonStyle.secondary)
    async def clear_cop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can edit this dispatch.", ephemeral=True)
            return
        self.copilot = None
        self._refresh_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="⬅️ Back", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can use this button.", ephemeral=True)
            return
        view = DestinationSelectView(
            self.cog,
            self.pilot,
            self.owner_discord_id,
            self.frame,
            self.operation,
            self.allocated_pax,
            self.back_destinations,
        )
        op_title = "🟢 East Collection" if self.operation == "EAST" else "🔵 West Distribution"
        embed = discord.Embed(
            title=f"🗺️ Step 3: Select Destination ({op_title})",
            description=(
                f"**Frame:** `{self.frame['registration']}` (`{self.frame['icao']}`)\n"
                f"**Allocated Payload:** **{self.allocated_pax:,} PAX**\n"
                f"**Eligible Destinations:** {len(self.back_destinations)} route(s) matched\n\n"
                "Choose your destination airport below:"
            ),
            color=0x1E7E34 if self.operation == "EAST" else 0x1F6FEB,
        )
        await interaction.response.edit_message(content=None, embed=embed, view=view)


class OpenReturnSelectView(discord.ui.View):
    def __init__(
        self,
        cog: "ChristmasOperationsCog",
        pilot: Dict[str, Any],
        owner_discord_id: int,
        open_legs: List[Dict[str, Any]],
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.pilot = pilot
        self.owner_discord_id = owner_discord_id
        self.open_legs = open_legs

        options = [
            discord.SelectOption(
                label=f"{leg['dispatch_code']} · {leg['registration']} ({leg['origin_icao']} → {leg['destination_icao']})"[:100],
                description=f"PAX: {int(leg.get('allocated_pax') or 0):,} · Schedule {str(leg['schedule_id'])[:12]}"[:100],
                value=str(leg["schedule_id"]),
            )
            for leg in open_legs[:25]
        ]
        select = discord.ui.Select(
            placeholder="Select an open return leg to claim…",
            options=options,
            min_values=1,
            max_values=1,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        sched_id = interaction.data["values"][0]
        res = await self.cog.bot.christmas_service.claim_open_return_leg(self.pilot, sched_id)
        if not res.get("ok"):
            await interaction.edit_original_response(content=f"❌ {res.get('error')}", embed=None, view=None)
            return

        leg = res["leg"]
        dm_body = _build_christmas_return_dm(res, self.pilot)
        dm_sent = False
        try:
            await _send_dm_chunks(interaction.user, dm_body, suppress_embeds=True)
            dm_sent = True
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not send Christmas return leg DM to pilot %s", interaction.user.id)

        dm_note = (
            "Dispatch briefing, SimBrief, and FlightAware links have been sent to your **DMs**."
            if dm_sent
            else "⚠️ Could not send your dispatch briefing via DM (your DMs appear to be closed). Please enable direct messages."
        )
        embed = discord.Embed(
            title=f"🔄 Return Leg Claimed · {leg['dispatch_code']}",
            description=(
                f"**Airframe:** `{leg['registration']}`\n"
                f"**Route:** `{leg['origin_icao']} → {leg['destination_icao']}` (Leg 2)\n"
                f"**Payload:** **{int(leg.get('allocated_pax') or 0):,} PAX** · **{res['ticket_reward']:,} Tickets** on approval\n\n"
                f"{dm_note}\n"
                "Click **`📝 PIREPs`** on the Live Board after landing — your **Reward Ticket & ChristmasTickets** will arrive via DM upon approval!"
            ),
            color=0x2ECC71,
        )

        await interaction.edit_original_response(content=None, embed=embed, view=None)
        await self.cog.post_log_message(
            f"🔄 **Open Return Leg Claimed:** `{leg['dispatch_code']}` Leg 2 by `{self.pilot.get('callsign')}` "
            f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']})"
        )
        await self.cog.refresh_live_board()


class CpscLegSelectView(discord.ui.View):
    def __init__(
        self,
        cog: "ChristmasOperationsCog",
        caller_pilot: Dict[str, Any],
        owner_discord_id: int,
        legs: List[Dict[str, Any]],
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.caller_pilot = caller_pilot
        self.owner_discord_id = owner_discord_id
        self.legs = legs
        self._in_flight = False

        options = [
            discord.SelectOption(
                label=f"{l['dispatch_code']} L{l['leg_number']} · {l['registration']} ({l['origin_icao']}→{l['destination_icao']})"[:100],
                description=f"PAX: {int(l.get('allocated_pax') or 0):,} · Status: {l['status']}"[:100],
                value=str(l["schedule_id"]),
            )
            for l in legs[:25]
        ]
        select = discord.ui.Select(
            placeholder="Select your Christmas leg to file…",
            options=options,
            min_values=1,
            max_values=1,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the filing pilot can use this menu.", ephemeral=True)
            return
        if self._in_flight:
            await interaction.response.send_message("⏳ Already loading this leg...", ephemeral=True)
            return
        self._in_flight = True

        await interaction.response.defer()
        sched_id = interaction.data["values"][0]
        leg = next((l for l in self.legs if str(l["schedule_id"]) == sched_id), None)
        if not leg:
            await interaction.message.edit(content=f"<@{self.owner_discord_id}> ❌ Leg not found.", embed=None, view=None)
            return

        await self.cog._start_leg_pirep_flow(
            target_message=interaction.message,
            caller_pilot=self.caller_pilot,
            owner_discord_id=self.owner_discord_id,
            leg=leg,
        )


class ChristmasFlightSelectionView(discord.ui.View):
    """Step 1: ACARS-style selection view for the latest completed IF v3 flights on the dispatched aircraft."""

    def __init__(
        self,
        cog: "ChristmasOperationsCog",
        caller_pilot: Dict[str, Any],
        owner_discord_id: int,
        leg: Dict[str, Any],
        flights: List[Dict[str, Any]],
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.caller_pilot = caller_pilot
        self.owner_discord_id = owner_discord_id
        self.leg = leg
        self.flights = list(flights[:4])
        self._in_flight = False

        for idx, _ in enumerate(self.flights, start=1):
            btn = discord.ui.Button(
                label=f"Flight {idx}",
                style=discord.ButtonStyle.primary,
                row=0,
            )
            btn.callback = self._make_flight_callback(idx - 1)
            self.add_item(btn)

        manual_btn = discord.ui.Button(
            label="📝 Manual Entry",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        manual_btn.callback = self._manual_entry_callback
        self.add_item(manual_btn)

    def build_embed(self) -> discord.Embed:
        service = self.cog.bot.christmas_service
        flight_num = service.format_flight_num(
            self.leg["registration"],
            self.leg["dispatch_code"],
            int(self.leg["leg_number"]),
        )
        leg_dep = str(self.leg["origin_icao"]).upper()
        leg_arr = str(self.leg["destination_icao"]).upper()

        embed = discord.Embed(
            title=f"🎄 Christmas PIREP · {self.leg['registration']}",
            description=(
                f"**Dispatch:** `{flight_num}` (`{leg_dep} → {leg_arr}`)\n"
                f"Showing the latest **{len(self.flights)}** completed flight(s) from Infinite Flight.\n"
                "Select a flight below or use **📝 Manual Entry**:"
            ),
            color=0x8A1538,
        )
        for idx, fl in enumerate(self.flights, start=1):
            dep = fl.get("departure") or "????"
            arr = fl.get("arrival") or "????"
            match_tag = " ✅ *(Matches leg)*" if dep == leg_dep and arr == leg_arr else ""
            route_str = f"{dep} → {arr}{match_tag}"
            crew_names = ", ".join(
                c.get("username") or str(c.get("user_id") or "")[:8]
                for c in (fl.get("crew") or [])
            ) or "Not recorded"
            embed.add_field(
                name=f"Flight {idx} · {route_str}",
                value=(
                    f"📅 Date: `{fl.get('flight_date', 'N/A')}`\n"
                    f"⏱️ Duration: `{fl.get('total_duration_hhmm', '00:00')}`\n"
                    f"👨‍✈️ Crew: {crew_names}"
                ),
                inline=False,
            )
        return embed

    def _make_flight_callback(self, index: int):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.owner_discord_id:
                await interaction.response.send_message("Only the filing pilot can use these buttons.", ephemeral=True)
                return
            if self._in_flight:
                await interaction.response.send_message("⏳ Processing selection...", ephemeral=True)
                return
            self._in_flight = True
            await interaction.response.defer()

            fl = self.flights[index]
            service = self.cog.bot.christmas_service
            total_seconds = int(fl.get("total_seconds") or 0)
            total_minutes = max(0, round(total_seconds / 60)) if total_seconds > 0 else None
            flight_date = fl.get("flight_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")

            copilot_override = None
            if not self.leg.get("copilot_id") and fl.get("crew"):
                copilot_override = await service.resolve_copilot_from_v3_crew(
                    fl["crew"],
                    int(self.caller_pilot["id"]),
                )

            view = CpscConfirmView(
                self.cog,
                self.caller_pilot,
                self.owner_discord_id,
                self.leg,
                total_minutes,
                "Auto-detected from IF Live v3",
                copilot_override,
                flight_date=flight_date,
                flights=self.flights,
            )
            await interaction.message.edit(
                content=f"<@{self.owner_discord_id}>",
                embed=view.build_embed(),
                view=view,
            )

        return callback

    async def _manual_entry_callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the filing pilot can use these buttons.", ephemeral=True)
            return
        if self._in_flight:
            await interaction.response.send_message("⏳ Processing selection...", ephemeral=True)
            return
        self._in_flight = True
        await interaction.response.defer()

        view = CpscConfirmView(
            self.cog,
            self.caller_pilot,
            self.owner_discord_id,
            self.leg,
            None,
            "Manual Entry",
            None,
            flight_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            flights=self.flights,
        )
        await interaction.message.edit(
            content=f"<@{self.owner_discord_id}>",
            embed=view.build_embed(),
            view=view,
        )


class CpscConfirmView(discord.ui.View):
    def __init__(
        self,
        cog: "ChristmasOperationsCog",
        caller_pilot: Dict[str, Any],
        owner_discord_id: int,
        leg: Dict[str, Any],
        total_minutes: Optional[int],
        duration_source: str,
        copilot_override: Optional[Dict[str, Any]],
        flight_date: Optional[str] = None,
        flights: Optional[List[Dict[str, Any]]] = None,
        clear_copilot: bool = False,
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.caller_pilot = caller_pilot
        self.owner_discord_id = owner_discord_id
        self.leg = leg
        self.total_minutes = total_minutes
        self.duration_source = duration_source
        self.copilot_override = copilot_override
        self.flight_date = flight_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.flights = list(flights or [])
        self.clear_copilot = clear_copilot
        self._submit_lock = asyncio.Lock()
        self.submitted = False

        if not self.flights:
            self.remove_item(self.back_btn)
        self._refresh_buttons()

    def _active_copilot_callsign(self) -> Optional[str]:
        if self.clear_copilot:
            return None
        if self.copilot_override:
            return self.copilot_override.get("callsign")
        return self.leg.get("copilot_callsign")

    def _refresh_buttons(self) -> None:
        self.submit_btn.disabled = self.submitted or not self.total_minutes or self.total_minutes <= 0
        self.edit_btn.disabled = self.submitted
        self.clear_copilot_btn.disabled = self.submitted or not bool(self._active_copilot_callsign())
        self.copilot_select.disabled = self.submitted
        if self.flights:
            self.back_btn.disabled = self.submitted

    def build_embed(self) -> discord.Embed:
        service = self.cog.bot.christmas_service
        flight_num = service.format_flight_num(
            self.leg["registration"],
            self.leg["dispatch_code"],
            int(self.leg["leg_number"]),
        )
        cop_callsign = self._active_copilot_callsign()
        dual_pilot = bool(cop_callsign)
        if self.total_minutes and self.total_minutes > 0:
            p1_m, p2_m = service.split_duration_minutes(self.total_minutes, dual_pilot=dual_pilot)
            dur_text = f"**{service.format_hhmm(self.total_minutes)}** *({self.duration_source})*"
            if dual_pilot:
                dur_text += f"\n└ Split 50/50: `{self.caller_pilot.get('callsign')}` **{service.format_hhmm(p1_m)}** · `{cop_callsign}` **{service.format_hhmm(p2_m)}**"
        else:
            dur_text = "⚠️ **Not auto-detected** — click **✏️ Edit Duration / Date** to enter HH:MM."

        pax = int(self.leg.get("allocated_pax") or 0)
        tickets_note = (
            f"**{pax:,} ChristmasTickets** on approval"
            + (" *(50/50 split)*" if dual_pilot else "")
            if pax > 0
            else "**0 Tickets** *(empty ferry leg — still earns VA hours)*"
        )
        mult_label = service.get_christmas_multiplier()["multiplier_label"]
        copilot_line = f"`{cop_callsign}`" if cop_callsign else "None (Solo · 100% hours)"
        embed = discord.Embed(
            title="🎄 Confirm Christmas PIREP",
            description=(
                f"**Flight Number:** `{flight_num}`\n"
                f"**Route:** `{self.leg['origin_icao']} → {self.leg['destination_icao']}` (Leg {self.leg['leg_number']})\n"
                f"**Flight Date (UTC):** `{self.flight_date}`\n"
                f"**Duration:** {dur_text}\n"
                f"**Co-Pilot:** {copilot_line}\n"
                f"**CrewCenter Aircraft ID:** `11` • **Multiplier:** **{mult_label}**\n"
                f"**Tickets:** {tickets_note}"
            ),
            color=0x8A1538,
        )
        return embed

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="Select / Change Co-Pilot (Optional)...",
        min_values=1,
        max_values=1,
        row=0,
    )
    async def copilot_select(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the filing pilot can edit this PIREP.", ephemeral=True)
            return
        chosen = select.values[0]
        if chosen.id == self.owner_discord_id:
            await interaction.response.send_message("❌ You cannot select yourself as co-pilot.", ephemeral=True)
            return
        pilot_row, err = await self.cog.bot.christmas_service.resolve_pilot_by_discord_id(chosen.id)
        if err or not pilot_row:
            await interaction.response.send_message(f"❌ Co-pilot error: {err or 'Pilot not found.'}", ephemeral=True)
            return
        self.copilot_override = pilot_row
        self.clear_copilot = False
        self._refresh_buttons()
        await interaction.response.edit_message(
            content=f"<@{self.owner_discord_id}>",
            embed=self.build_embed(),
            view=self,
        )

    @discord.ui.button(label="✅ Submit PIREP", style=discord.ButtonStyle.success, row=1)
    async def submit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the filing pilot can submit this PIREP.", ephemeral=True)
            return
        if not self.total_minutes or self.total_minutes <= 0:
            await interaction.response.send_message("⚠️ Enter flight duration first.", ephemeral=True)
            return

        async with self._submit_lock:
            if self.submitted:
                await interaction.response.send_message("⏳ This PIREP has already been submitted.", ephemeral=True)
                return
            await interaction.response.defer()
            self.submitted = True
            self._refresh_buttons()

            res = await self.cog.bot.christmas_service.submit_cpsc_pirep(
                caller_pilot=self.caller_pilot,
                caller_discord_id=self.owner_discord_id,
                leg=self.leg,
                total_minutes=int(self.total_minutes),
                copilot_override=self.copilot_override,
                flight_date=self.flight_date,
                clear_copilot=self.clear_copilot,
            )
            if not res.get("ok"):
                self.submitted = False
                self._refresh_buttons()
                await interaction.message.edit(
                    content=f"<@{self.owner_discord_id}> ❌ {res.get('error') or 'Submission failed.'}",
                    embed=self.build_embed(),
                    view=self,
                )
                return

            p1 = res["pilot1"]
            lines = [
                f"**Flight:** `{res['flight_num']}` (`{res['origin_icao']} → {res['destination_icao']}`)",
                f"**Flight Date:** `{self.flight_date}`",
                f"**Linked CrewCenter PIREP:** `#{res['pirep_id']}` *(Pending Staff Review)*",
                f"**Pilot 1:** `{p1['callsign']}` — **{p1['duration']}** · **{p1['multiplier_label']}**",
            ]
            if res.get("pilot2"):
                p2 = res["pilot2"]
                p2_status = "✅" if p2.get("ok") else f"⚠️ ({p2.get('error')})"
                lines.append(f"**Pilot 2:** `{p2['callsign']}` — **{p2['duration']}** · **{p2['multiplier_label']}** {p2_status}")

            lines.append("\nYour **Reward Ticket PNG & ChristmasTickets** will be DMed to you once staff approve the PIREP!")
            embed = discord.Embed(
                title="✅ Christmas PIREP Submitted!",
                description="\n".join(lines),
                color=0x2ECC71,
            )
            await interaction.message.edit(content=f"<@{self.owner_discord_id}>", embed=embed, view=None)
            await self.cog.post_log_message(
                f"📝 **Christmas PIREP Filed:** `{res['flight_num']}` (`{res['origin_icao']} → {res['destination_icao']}`) "
                f"— `PIREP #{res['pirep_id']}` by `{p1['callsign']}`"
            )
            await self.cog.refresh_live_board()

    @discord.ui.button(label="✏️ Edit Duration / Date", style=discord.ButtonStyle.secondary, row=1)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the filing pilot can edit this PIREP.", ephemeral=True)
            return
        await interaction.response.send_modal(CpscDurationModal(self))

    @discord.ui.button(label="🧹 Clear Co-Pilot", style=discord.ButtonStyle.secondary, row=1)
    async def clear_copilot_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the filing pilot can edit this PIREP.", ephemeral=True)
            return
        self.copilot_override = None
        self.clear_copilot = True
        self._refresh_buttons()
        await interaction.response.edit_message(
            content=f"<@{self.owner_discord_id}>",
            embed=self.build_embed(),
            view=self,
        )

    @discord.ui.button(label="⬅️ Back to Flights", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the filing pilot can use these buttons.", ephemeral=True)
            return
        sel_view = ChristmasFlightSelectionView(
            self.cog,
            self.caller_pilot,
            self.owner_discord_id,
            self.leg,
            self.flights,
        )
        await interaction.response.edit_message(
            content=f"<@{self.owner_discord_id}>, please select a flight:",
            embed=sel_view.build_embed(),
            view=sel_view,
        )


class ChristmasLiveBoardView(discord.ui.View):
    """Persistent Live Operations Board buttons."""

    def __init__(self, cog: "ChristmasOperationsCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="🛫 Dispatch Flight",
        style=discord.ButtonStyle.success,
        custom_id="xmas_board:dispatch",
    )
    async def dispatch_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_dispatch_click(interaction)

    @discord.ui.button(
        label="🔄 Claim Open Return Leg",
        style=discord.ButtonStyle.primary,
        custom_id="xmas_board:claim_open",
    )
    async def claim_open_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_claim_open_click(interaction)

    @discord.ui.button(
        label="📝 PIREPs",
        style=discord.ButtonStyle.primary,
        custom_id="xmas_board:pireps",
    )
    async def pireps_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_pireps_click(interaction)

    @discord.ui.button(
        label="🎟️ My Tickets",
        style=discord.ButtonStyle.secondary,
        custom_id="xmas_board:my_tickets",
    )
    async def my_tickets_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_my_tickets_click(interaction)

    @discord.ui.button(
        label="📋 My Dispatches",
        style=discord.ButtonStyle.secondary,
        custom_id="xmas_board:my_dispatches",
    )
    async def my_dispatches_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_my_dispatches_click(interaction)


class ChristmasOperationsCog(commands.Cog):
    """Live Board, Dispatch Flow, `📝 PIREPs`, `/xmas-admin`, and coordinator-driven sync."""

    CONSUMER_NAME = "christmas_operations"
    SYNC_INTERVAL_SECONDS = 115.0

    xmas_admin = app_commands.Group(
        name="xmas-admin",
        description="Admin controls for QRV Christmas Operations 2026",
        default_permissions=discord.Permissions(administrator=True),
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._table_ensured = False
        self._last_sync_at = 0.0
        self.board_message: Optional[discord.Message] = None
        try:
            self.log_channel_id: Optional[int] = int(os.getenv("CANDY_LOGS_CHANNEL_ID", "0") or 0) or None
        except ValueError:
            self.log_channel_id = None

        self.persistent_view = ChristmasLiveBoardView(self)
        self.bot.add_view(self.persistent_view)

    async def cog_load(self) -> None:
        manager = getattr(self.bot, "if_live_manager", None)
        if manager is not None and hasattr(manager, "fleet_service"):
            manager.fleet_service.register_consumer(self.CONSUMER_NAME, self.on_fleet_snapshot)
            manager.fleet_service.start_coordinator()

    def cog_unload(self) -> None:
        manager = getattr(self.bot, "if_live_manager", None)
        if manager is not None and hasattr(manager, "fleet_service"):
            manager.fleet_service.unregister_consumer(self.CONSUMER_NAME)

    async def _ensure_table_once(self) -> None:
        if self._table_ensured:
            return
        db = getattr(self.bot, "db_manager", None)
        if db is None or getattr(db, "_pool", None) is None:
            return
        try:
            await self.bot.christmas_model.ensure_table()
            self._table_ensured = True
        except Exception as exc:
            log.warning("ChristmasOperationsCog ensure_table failed (%s); testing read-only table access", exc)
            try:
                await self.bot.christmas_model.get_active_legs()
                self._table_ensured = True
            except Exception as probe_exc:
                log.error("ChristmasOperationsCog table unreachable: %s", probe_exc)

    async def post_log_message(self, content: str) -> None:
        if not self.log_channel_id:
            return
        channel = self.bot.get_channel(self.log_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.log_channel_id)
            except Exception:
                return
        try:
            await channel.send(content)
        except Exception as exc:
            log.warning("Failed posting Christmas log message: %s", exc)

    async def _send_reward_dms(self, dm_notifications: List[Dict[str, Any]]) -> None:
        """Send PIREP-Approved v7 Reward Ticket PNG + Ticket balance DM to credited pilots."""
        for note in dm_notifications or []:
            discord_id = note.get("discord_id")
            if not discord_id:
                continue
            try:
                user = self.bot.get_user(int(discord_id))
                if user is None:
                    user = await self.bot.fetch_user(int(discord_id))
                if user is None:
                    continue

                dispatch_code = note["dispatch_code"]
                leg_num = int(note["leg_number"])
                tickets = int(note["tickets_earned"])
                balance = int(note["new_balance"])
                split_note = " *(50/50 dual-pilot split)*" if note.get("dual_pilot") else ""

                embed = discord.Embed(
                    title=f"🎄 PIREP Approved · {dispatch_code} Leg {leg_num}",
                    description=(
                        f"Thanks for flying Qatar Virtual Christmas Operations 2026!\n\n"
                        f"**Route:** `{note['origin_icao']}` ({note['origin_city']}) → "
                        f"`{note['destination_icao']}` ({note['destination_city']})\n"
                        f"**Flight:** `{note['flight_number']}` • **PIREP:** `#{note['pirep_id']}`\n"
                        f"**Reward Credited:** **+{tickets:,} ChristmasTickets**{split_note}\n"
                        f"**Total Balance:** **{balance:,} ChristmasTickets**\n\n"
                        "*Can be exchanged for Cookies once the Christmas Shop deploys!*"
                    ),
                    color=0x1E7E34,
                )

                files: List[discord.File] = []
                png_bytes = note.get("png_bytes")
                if png_bytes:
                    fname = f"christmas_ticket_{dispatch_code}_L{leg_num}.png"
                    files.append(discord.File(io.BytesIO(png_bytes), filename=fname))
                    embed.set_image(url=f"attachment://{fname}")

                await user.send(
                    content=(
                        f"🎟️ Thanks for flying! Here are **+{tickets:,} ChristmasTickets** "
                        "*(exchangeable in the Shop for Cookies once deployed)*."
                    ),
                    embed=embed,
                    files=files,
                )
            except (discord.Forbidden, discord.HTTPException) as exc:
                log.info(
                    "Could not DM Christmas Reward Ticket to Discord ID %s (%s): %s",
                    discord_id,
                    note.get("dispatch_code"),
                    exc,
                )
            except Exception:
                log.exception(
                    "Unexpected error sending Christmas Reward Ticket DM to Discord ID %s",
                    discord_id,
                )

    def _build_board_embed(self, summary: Dict[str, Any]) -> discord.Embed:
        cfg = self.bot.christmas_service.load_config()
        branding = cfg.get("ui_branding") or {}
        title = str(
            branding.get("board_title")
            or "<:Christmas:1453377550716895463> QATAR VIRTUAL | CHRISTMAS OPERATIONS 2026"
        )
        color = _parse_hex_color(branding.get("board_color_hex"), 0x8A1538)
        bar_emojis = branding.get("bar_emojis")
        has_custom_bar = isinstance(bar_emojis, dict) and any(bar_emojis.values())
        hub = str(cfg.get("hub_icao") or "OTHH").strip().upper()
        target = int(summary.get("target_pax") or cfg.get("target_pax") or 0)
        east_collected = int(summary.get("east_collected") or 0)
        east_reserved = int(summary.get("east_reserved") or 0)
        east_available = int(summary.get("east_available") or 0)
        othh_pool = int(summary.get("othh_pool") or 0)
        othh_reserved = int(summary.get("othh_reserved") or 0)
        othh_available = int(summary.get("othh_available") or 0)
        west_delivered = int(summary.get("west_delivered") or 0)

        overall_pct = (west_delivered / target * 100.0) if target > 0 else 0.0
        east_pct = (east_collected / target * 100.0) if target > 0 else 0.0
        remaining_pax = max(0, target - west_delivered)

        def _fmt_bar(pct: float) -> str:
            raw = _progress_bar(pct, length=12, emojis=bar_emojis if has_custom_bar else None)
            return raw if has_custom_bar else f"`{raw}`"

        embed = discord.Embed(
            title=title,
            description=(
                "🎅 **CHRISTMAS OPERATIONS 2026** 🎄\n"
                f"East Collection → Doha (`{hub}`) → West Delivery\n"
                "Dispatch below; click **📝 PIREPs** after landing to file each leg."
            ),
            color=color,
        )
        if branding.get("board_banner_url") or branding.get("banner_url"):
            embed.set_image(url=branding.get("board_banner_url") or branding.get("banner_url"))
        if branding.get("board_thumbnail_url"):
            embed.set_thumbnail(url=branding["board_thumbnail_url"])

        embed.add_field(
            name="🎯 ✦ West delivery · Overall goal",
            value=(
                f"**{west_delivered:,} / {target:,} PAX delivered** · **{overall_pct:.1f}%**\n"
                f"{_fmt_bar(overall_pct)}\n"
                f"**{remaining_pax:,} PAX** remaining to the target"
            ),
            inline=False,
        )

        embed.add_field(
            name="🎄 Collection & transfer",
            value=(
                f"**East collection → {hub}**\n"
                f"{_fmt_bar(east_pct)} **{east_pct:.1f}%** · **{east_collected:,} PAX** collected\n"
                f"Allocated, not yet credited: **{east_reserved:,} PAX**\n"
                f"Available to collect: **{east_available:,} PAX**\n\n"
                f"**{hub} transfer pool**\n"
                f"**{othh_available:,} PAX** available for West dispatch\n"
                f"At hub: **{othh_pool:,} PAX** · Reserved outbound: **{othh_reserved:,} PAX**"
            ),
            inline=False,
        )

        ticket_rate = int(cfg.get("ticket_per_pax") or 1)
        ticket_unit = "ChristmasTicket" if ticket_rate == 1 else "ChristmasTickets"
        multiplier_label = self.bot.christmas_service.get_christmas_multiplier()["multiplier_label"]
        embed.add_field(
            name="🎟️ Passenger rewards · 🍪",
            value=(
                f"**{ticket_rate:,} {ticket_unit} per passenger** · credited after PIREP approval\n"
                f"CrewCenter multiplier: **{multiplier_label}** · dual-crew ticket rewards are split evenly\n"
                "Empty positioning and return legs earn no passenger tickets."
            ),
            inline=False,
        )

        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        embed.set_footer(text=f"Qatar Virtual · Christmas Operations 2026 · 🎄 Updated {now_utc}")
        return embed

    async def refresh_live_board(self) -> Optional[discord.Message]:
        """Find or create the pinned Live Operations Board and update its embed."""
        cfg = self.bot.christmas_service.load_config()
        channel_id = int(cfg.get("live_board_channel_id") or 0)
        if not channel_id:
            return None

        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except Exception as exc:
                log.warning("Could not resolve Christmas board channel %s: %s", channel_id, exc)
                return None

        board_title = str((cfg.get("ui_branding") or {}).get("board_title") or "⚡ CHRISTMAS OPS 2026 // COMMAND BOARD")
        if self.board_message is None:
            try:
                for msg in await channel.pins():
                    if msg.author == self.bot.user and msg.embeds:
                        t = (msg.embeds[0].title or "").upper()
                        if t == board_title.upper() or "CHRISTMAS" in t or "COMMAND BOARD" in t:
                            self.board_message = msg
                            break
            except Exception as exc:
                log.warning("Could not scan pins in channel %s: %s", channel_id, exc)

        summary = await self.bot.christmas_service.get_pool_summary()
        embed = self._build_board_embed(summary)

        if self.board_message is not None:
            try:
                await self.board_message.edit(embed=embed, view=self.persistent_view)
                return self.board_message
            except discord.NotFound:
                self.board_message = None
            except Exception as exc:
                log.warning("Failed editing Christmas Live Board: %s", exc)
                return self.board_message

        msg = await channel.send(embed=embed, view=self.persistent_view)
        try:
            await msg.pin()
        except Exception as exc:
            log.warning("Could not pin Christmas Live Board message: %s", exc)
        self.board_message = msg
        return msg

    async def _dispatch_sync_outputs(
        self,
        summary: Dict[str, Any],
        *,
        refresh_if_unpinned: bool = False,
    ) -> None:
        """Deliver channel logs, Reward Ticket DMs, and Live Board refreshes."""
        for msg in summary.get("log_events") or []:
            await self.post_log_message(msg)
        dm_notes = summary.get("dm_notifications") or []
        if dm_notes:
            await self._send_reward_dms(dm_notes)
        if summary.get("board_needs_refresh") or (refresh_if_unpinned and self.board_message is None):
            await self.refresh_live_board()

    async def on_fleet_snapshot(self, snapshot: Any) -> None:
        """Coordinator consumer callback syncing Christmas legs off the shared fleet snapshot."""
        if hasattr(self.bot, "is_ready") and not self.bot.is_ready():
            return
        now = time.monotonic()
        if self._last_sync_at > 0.0 and (now - self._last_sync_at) < self.SYNC_INTERVAL_SECONDS:
            return
        try:
            await self._ensure_table_once()
            if not self._table_ensured:
                return
            self._last_sync_at = now
            summary = await self.bot.christmas_service.run_sync_cycle(
                snapshot=snapshot,
                priority=RequestPriority.LOW,
            )
            await self._dispatch_sync_outputs(summary, refresh_if_unpinned=True)
        except Exception:
            log.exception("Unhandled error in ChristmasOperationsCog on_fleet_snapshot")

    async def handle_dispatch_click(self, interaction: discord.Interaction) -> None:
        try:
            pilot, error = await self.bot.christmas_service.resolve_pilot_by_discord_id(interaction.user.id)
            if error or not pilot:
                await interaction.followup.send(f"❌ {error}", ephemeral=True)
                return

            max_dispatches = int(self.bot.christmas_service.load_config().get("max_active_dispatches_per_pilot") or 2)
            active_count = await self.bot.christmas_model.count_active_dispatches_for_pilot(int(pilot["id"]))
            if active_count >= max_dispatches:
                await interaction.followup.send(
                    f"⛔ You already have **{active_count}/{max_dispatches}** active Christmas dispatches.",
                    ephemeral=True,
                )
                return

            frames, f_err = await self.bot.christmas_service.get_dispatchable_frames_at_hub()
            if f_err:
                await interaction.followup.send(f"❌ {f_err}", ephemeral=True)
                return
            if not frames:
                await interaction.followup.send(
                    "No eligible Qatar Airways passenger frames are currently parked & uncrewed at `OTHH`.",
                    ephemeral=True,
                )
                return

            embed = discord.Embed(
                title="✈️ Step 1: Select Available Aircraft at OTHH",
                description=f"Found **{len(frames)}** eligible Qatar Airways passenger frame(s) parked at `OTHH`.",
                color=0x8A1538,
            )
            view = FrameSelectView(self, pilot, interaction.user.id, frames)
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        except Exception as exc:
            log.exception("Failed handling Christmas dispatch button for Discord user %s", interaction.user.id)
            await interaction.followup.send(
                f"❌ Could not load Christmas dispatch right now: {exc}",
                ephemeral=True,
            )

    async def handle_claim_open_click(self, interaction: discord.Interaction) -> None:
        try:
            pilot, error = await self.bot.christmas_service.resolve_pilot_by_discord_id(interaction.user.id)
            if error or not pilot:
                await interaction.followup.send(f"❌ {error}", ephemeral=True)
                return

            max_dispatches = int(self.bot.christmas_service.load_config().get("max_active_dispatches_per_pilot") or 2)
            active_count = await self.bot.christmas_model.count_active_dispatches_for_pilot(int(pilot["id"]))
            if active_count >= max_dispatches:
                await interaction.followup.send(
                    f"⛔ You already have **{active_count}/{max_dispatches}** active Christmas dispatches.",
                    ephemeral=True,
                )
                return

            open_legs = await self.bot.christmas_model.get_open_return_legs()
            if not open_legs:
                await interaction.followup.send("There are currently no open return legs awaiting a pilot.", ephemeral=True)
                return

            view = OpenReturnSelectView(self, pilot, interaction.user.id, open_legs)
            embed = discord.Embed(
                title="🔄 Claim an Open Christmas Return Leg",
                description="Select an open Leg 2 return flight to `OTHH` below:",
                color=0x1F6FEB,
            )
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        except Exception as exc:
            log.exception("Failed handling Christmas claim-open button for Discord user %s", interaction.user.id)
            await interaction.followup.send(
                f"❌ Could not load open return legs right now: {exc}",
                ephemeral=True,
            )

    async def handle_my_tickets_click(self, interaction: discord.Interaction) -> None:
        try:
            pilot, error = await self.bot.christmas_service.resolve_pilot_by_discord_id(interaction.user.id)
            if error or not pilot:
                await interaction.followup.send(f"❌ {error}", ephemeral=True)
                return

            info = await self.bot.christmas_service.get_pilot_ticket_summary(int(pilot["id"]))
            lb_lines = [
                f"`#{i}` **{r['callsign']}** — {int(r['total_balance']):,} Tickets"
                for i, r in enumerate(info["top_holders"], 1)
            ] or ["No Tickets earned yet."]
            recent_lines = [
                f"• `{int(r['amount']):+}` — {r['reason']}"
                for r in info["recent"]
            ] or ["No Ticket transactions yet."]

            embed = discord.Embed(
                title=f"🎟️ ChristmasTickets · {pilot.get('callsign')}",
                description=f"**Current Balance:** **{info['balance']:,} ChristmasTickets**",
                color=0x8A1538,
            )
            embed.add_field(name="🏆 Leaderboard (Top 10)", value="\n".join(lb_lines), inline=False)
            embed.add_field(name="🧾 Your Recent Activity", value="\n".join(recent_lines), inline=False)
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:
            log.exception("Failed handling Christmas my-tickets button for Discord user %s", interaction.user.id)
            await interaction.followup.send(
                f"❌ Could not load ChristmasTickets right now: {exc}",
                ephemeral=True,
            )

    async def handle_my_dispatches_click(self, interaction: discord.Interaction) -> None:
        try:
            pilot, error = await self.bot.christmas_service.resolve_pilot_by_discord_id(interaction.user.id)
            if error or not pilot:
                await interaction.followup.send(f"❌ {error}", ephemeral=True)
                return

            legs = await self.bot.christmas_model.get_active_dispatches_for_pilot(int(pilot["id"]))
            if not legs:
                await interaction.followup.send("You have no active Christmas dispatches.", ephemeral=True)
                return

            lines = []
            for leg in legs[:15]:
                pirep_label = f"PIREP #{leg['pirep_id']}" if leg.get("pirep_id") else "Not filed (use `📝 PIREPs`)"
                lines.append(
                    f"• **{leg['dispatch_code']} L{leg['leg_number']}** (`{leg['registration']}`) — "
                    f"`{leg['origin_icao']} → {leg['destination_icao']}` · "
                    f"**{int(leg.get('allocated_pax') or 0):,} PAX** · {leg['status']} · {pirep_label}"
                )
            embed = discord.Embed(
                title=f"📋 Active Christmas Dispatches · {pilot.get('callsign')}",
                description="\n".join(lines),
                color=0x8A1538,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:
            log.exception("Failed handling Christmas my-dispatches button for Discord user %s", interaction.user.id)
            await interaction.followup.send(
                f"❌ Could not load active Christmas dispatches right now: {exc}",
                ephemeral=True,
            )

    async def _start_leg_pirep_flow(
        self,
        target_message: discord.Message,
        caller_pilot: Dict[str, Any],
        owner_discord_id: int,
        leg: Dict[str, Any],
    ) -> None:
        service = self.bot.christmas_service
        leg = await service.enrich_leg_with_recovery_copilot(leg)

        # Step 1: Try IF PublicApi v3 aircraft flight history first (mirrors /live_fleet_pirep)
        org_ac_id = str(leg.get("if_org_aircraft_id") or "").strip()
        if org_ac_id:
            try:
                v3_res = await asyncio.wait_for(
                    service.fetch_leg_v3_completed_flights(org_ac_id, limit=4, page_size=10),
                    timeout=8.0,
                )
            except asyncio.TimeoutError:
                v3_res = {"success": False, "flights": [], "error": "Timed out"}
            if v3_res.get("success") and v3_res.get("flights"):
                sel_view = ChristmasFlightSelectionView(
                    self,
                    caller_pilot,
                    owner_discord_id,
                    leg,
                    v3_res["flights"],
                )
                await target_message.edit(
                    content=f"<@{owner_discord_id}>, please select a flight:",
                    embed=sel_view.build_embed(),
                    view=sel_view,
                )
                return

        # Step 2: Fallback to IF API v2 pilot logbook detection, else Manual Entry
        cop_discord = None
        if leg.get("copilot_discordid") and str(leg.get("copilot_discordid")).isdigit():
            cop_discord = int(leg["copilot_discordid"])

        detected = await service.detect_leg_duration(
            pilot_discord_id=owner_discord_id,
            copilot_discord_id=cop_discord,
            origin_icao=leg["origin_icao"],
            destination_icao=leg["destination_icao"],
        )
        total_minutes = detected["total_minutes"] if detected else None
        flight_date = (detected.get("date") if detected else None) or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        source = "Auto-detected from IF Logbook" if detected else "Not Detected"

        view = CpscConfirmView(
            self,
            caller_pilot,
            owner_discord_id,
            leg,
            total_minutes,
            source,
            None,
            flight_date=flight_date,
        )
        await target_message.edit(
            content=f"<@{owner_discord_id}>",
            embed=view.build_embed(),
            view=view,
        )

    async def handle_pireps_click(self, interaction: discord.Interaction) -> None:
        try:
            service = self.bot.christmas_service
            caller_pilot, err = await service.resolve_pilot_by_discord_id(interaction.user.id)
            if err or not caller_pilot:
                await interaction.followup.send(f"❌ {err}", ephemeral=True)
                return

            unfiled = await self.bot.christmas_model.get_unfiled_legs_for_pilot(int(caller_pilot["id"]))
            if not unfiled:
                await interaction.followup.send(
                    "You have no unfiled Christmas dispatch legs awaiting a PIREP.",
                    ephemeral=True,
                )
                return

            caller_id = int(caller_pilot["id"])
            captain_legs = [
                l for l in unfiled if l.get("pilot_id") is None or int(l["pilot_id"]) == caller_id
            ]
            if not captain_legs:
                sample = unfiled[0]
                captain_label = sample.get("pilot_callsign") or f"Pilot #{sample.get('pilot_id')}"
                await interaction.followup.send(
                    f"ℹ️ You are listed as Co-pilot on `{sample['dispatch_code']}` Leg {sample['leg_number']}. "
                    f"Only the Captain (`{captain_label}`) files the PIREP for both crew members.",
                    ephemeral=True,
                )
                return

            cfg = service.load_config()
            pirep_channel_id = int(cfg.get("pirep_channel_id") or 1578097344463896636)
            pirep_channel = self.bot.get_channel(pirep_channel_id)
            if pirep_channel is None:
                try:
                    pirep_channel = await self.bot.fetch_channel(pirep_channel_id)
                except Exception as exc:
                    log.warning("Could not resolve Christmas PIREP channel %s: %s", pirep_channel_id, exc)
                    await interaction.followup.send(
                        "❌ Could not access the Christmas PIREP channel. Please contact staff.",
                        ephemeral=True,
                    )
                    return

            starter_msg = await pirep_channel.send(
                f"{interaction.user.mention} 🔄 Fetching your Christmas leg & Infinite Flight history..."
            )
            await interaction.followup.send(
                f"✅ Started your PIREP flow in <#{pirep_channel_id}> → [Jump to message]({starter_msg.jump_url})",
                ephemeral=True,
            )

            if len(captain_legs) == 1:
                await self._start_leg_pirep_flow(
                    target_message=starter_msg,
                    caller_pilot=caller_pilot,
                    owner_discord_id=interaction.user.id,
                    leg=captain_legs[0],
                )
                return

            leg_view = CpscLegSelectView(self, caller_pilot, interaction.user.id, captain_legs)
            embed = discord.Embed(
                title="🎄 Select Christmas Leg for PIREP",
                description="Select which completed/active Christmas leg you want to file a PIREP for:",
                color=0x8A1538,
            )
            await starter_msg.edit(
                content=f"{interaction.user.mention}, please select your leg:",
                embed=embed,
                view=leg_view,
            )
        except Exception:
            log.exception("Unhandled error in Christmas handle_pireps_click")
            await interaction.followup.send(
                "❌ An unexpected error occurred while starting your PIREP flow. Please try again.",
                ephemeral=True,
            )

    @xmas_admin.command(name="refresh_board", description="Create or refresh the Live Operations Board")
    async def admin_refresh_board(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self._ensure_table_once()
        msg = await self.refresh_live_board()
        if msg:
            await interaction.followup.send(f"✅ Live Board updated: {msg.jump_url}", ephemeral=True)
        else:
            await interaction.followup.send("❌ Could not locate Live Board channel.", ephemeral=True)

    @xmas_admin.command(name="status", description="Show Christmas Ops pool and dispatch summary")
    async def admin_status(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self._ensure_table_once()
        summary = await self.bot.christmas_service.get_pool_summary()
        embed = self._build_board_embed(summary)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @xmas_admin.command(name="sync_now", description="Run the Christmas Ops sync & PIREP poller immediately")
    async def admin_sync_now(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self._ensure_table_once()
        summary = await self.bot.christmas_service.run_sync_cycle(priority=RequestPriority.HIGH)
        await self._dispatch_sync_outputs(summary, refresh_if_unpinned=False)
        dm_count = len(summary.get("dm_notifications") or [])
        await interaction.followup.send(
            f"✅ Sync complete — Arrived: {summary['arrived_updated']}, "
            f"Cancelled: {summary['cancelled_dispatches']}, "
            f"Reopened: {summary['reopened_legs']}, "
            f"PIREPs Approved: {summary['approved_legs']}, "
            f"PIREPs Rejected: {summary['rejected_legs']}, "
            f"Reward DMs: {dm_count}.",
            ephemeral=True,
        )

    @xmas_admin.command(name="cancel_dispatch", description="Cancel a Christmas dispatch and free reserved PAX")
    @app_commands.describe(dispatch_code="Dispatch code e.g. XMAS-0001")
    async def admin_cancel_dispatch(self, interaction: discord.Interaction, dispatch_code: str):
        await interaction.response.defer(ephemeral=True)
        res = await self.bot.christmas_service.admin_cancel_dispatch(dispatch_code)
        if not res.get("ok"):
            await interaction.followup.send(f"❌ {res.get('error')}", ephemeral=True)
            return
        await self.post_log_message(
            f"🛑 **Admin Cancelled Dispatch:** `{res['dispatch_code']}` by {interaction.user.mention}"
        )
        await self.refresh_live_board()
        await interaction.followup.send(
            f"✅ Cancelled `{res['dispatch_code']}` ({res['cancelled_rows']} row(s) updated).",
            ephemeral=True,
        )

    @xmas_admin.command(name="adjust_tickets", description="Add or remove ChristmasTickets for a pilot")
    @app_commands.describe(
        pilot="Target Discord member",
        amount="Positive to add, negative to deduct",
        reason="Reason for adjustment",
    )
    async def admin_adjust_tickets(
        self,
        interaction: discord.Interaction,
        pilot: discord.Member,
        amount: int,
        reason: str,
    ):
        await interaction.response.defer(ephemeral=True)
        if amount == 0:
            await interaction.followup.send("❌ Amount cannot be 0.", ephemeral=True)
            return
        pilot_row, err = await self.bot.christmas_service.resolve_pilot_by_discord_id(pilot.id)
        if err or not pilot_row:
            await interaction.followup.send(f"❌ {err}", ephemeral=True)
            return
        ok = await self.bot.christmas_service.admin_adjust_tickets(
            int(pilot_row["id"]),
            amount,
            f"Admin ({interaction.user.display_name}): {reason}",
        )
        if not ok:
            await interaction.followup.send("❌ Failed saving Ticket adjustment.", ephemeral=True)
            return
        await self.post_log_message(
            f"🎟️ **Admin Ticket Adjustment:** `{pilot_row['callsign']}` `{amount:+}` Tickets — {reason} (by {interaction.user.mention})"
        )
        await self.refresh_live_board()
        await interaction.followup.send(
            f"✅ Applied `{amount:+}` ChristmasTickets to `{pilot_row['callsign']}`.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(ChristmasOperationsCog(bot))

# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] """Discord presentation layer for QRV Christmas Operations 2026."""
# [LEGACY] 
# [LEGACY] from __future__ import annotations
# [LEGACY] 
# [LEGACY] import asyncio
# [LEGACY] import io
# [LEGACY] import logging
# [LEGACY] import os
# [LEGACY] from datetime import datetime, timezone
# [LEGACY] from typing import Any, Dict, List, Optional
# [LEGACY] 
# [LEGACY] import discord
# [LEGACY] from discord import app_commands
# [LEGACY] from discord.ext import commands, tasks
# [LEGACY] 
# [LEGACY] log = logging.getLogger(__name__)
# [LEGACY] 
# [LEGACY] VIEW_TIMEOUT_SECONDS = 300
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _progress_bar(pct: float, length: int = 12, emojis: Optional[Dict[str, str]] = None) -> str:
# [LEGACY]     clamped = min(100.0, max(0.0, float(pct)))
# [LEGACY]     filled = int(round((clamped / 100.0) * length))
# [LEGACY] 
# [LEGACY]     if emojis:
# [LEGACY]         keys_6 = ("left_filled", "left_empty", "mid_filled", "mid_empty", "right_filled", "right_empty")
# [LEGACY]         if all(k in emojis and emojis[k] for k in keys_6):
# [LEGACY]             segs = []
# [LEGACY]             for i in range(length):
# [LEGACY]                 is_filled = i < filled
# [LEGACY]                 if i == 0:
# [LEGACY]                     segs.append(emojis["left_filled"] if is_filled else emojis["left_empty"])
# [LEGACY]                 elif i == length - 1:
# [LEGACY]                     segs.append(emojis["right_filled"] if is_filled else emojis["right_empty"])
# [LEGACY]                 else:
# [LEGACY]                     segs.append(emojis["mid_filled"] if is_filled else emojis["mid_empty"])
# [LEGACY]             return "".join(segs)
# [LEGACY] 
# [LEGACY]         if emojis.get("filled") and emojis.get("empty"):
# [LEGACY]             return str(emojis["filled"]) * filled + str(emojis["empty"]) * (length - filled)
# [LEGACY] 
# [LEGACY]     return "█" * filled + "░" * (length - filled)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] CHRISTMAS_FLIGHT_RULES = (
# [LEGACY]     "• Take off within 6 hours at OTHH or 12 hours at outstations\n"
# [LEGACY]     "• Stopped in air for 6 hours: assignment removed and public recovery claim posted\n"
# [LEGACY]     "• Click **📝 PIREPs** on the Live Board after landing each leg to file your CrewCenter PIREP\n"
# [LEGACY]     "• Reward Ticket PNG & ChristmasTickets are sent via DM upon PIREP approval"
# [LEGACY] )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def _send_dm_chunks(user: discord.abc.Messageable, content: str, suppress_embeds: bool = True, limit: int = 1950) -> None:
# [LEGACY]     """Send a DM, splitting into <= limit char chunks so briefings never hit Discord's 2000-char cap."""
# [LEGACY]     text = str(content or "")
# [LEGACY]     if len(text) <= limit:
# [LEGACY]         await user.send(text, suppress_embeds=suppress_embeds)
# [LEGACY]         return
# [LEGACY] 
# [LEGACY]     chunks = []
# [LEGACY]     current = ""
# [LEGACY]     for block in text.split("\n\n"):
# [LEGACY]         candidate = f"{current}\n\n{block}" if current else block
# [LEGACY]         if len(candidate) <= limit:
# [LEGACY]             current = candidate
# [LEGACY]         else:
# [LEGACY]             if current:
# [LEGACY]                 chunks.append(current)
# [LEGACY]                 current = ""
# [LEGACY]             if len(block) <= limit:
# [LEGACY]                 current = block
# [LEGACY]             else:
# [LEGACY]                 for line in block.split("\n"):
# [LEGACY]                     line_candidate = f"{current}\n{line}" if current else line
# [LEGACY]                     if len(line_candidate) <= limit:
# [LEGACY]                         current = line_candidate
# [LEGACY]                     else:
# [LEGACY]                         if current:
# [LEGACY]                             chunks.append(current)
# [LEGACY]                         current = line[:limit]
# [LEGACY]     if current:
# [LEGACY]         chunks.append(current)
# [LEGACY] 
# [LEGACY]     for chunk in chunks:
# [LEGACY]         await user.send(chunk, suppress_embeds=suppress_embeds)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _format_christmas_leg_block(
# [LEGACY]     label: str,
# [LEGACY]     origin: str,
# [LEGACY]     destination: str,
# [LEGACY]     flight_num: str,
# [LEGACY]     pax_note: str,
# [LEGACY]     simbrief_link: Optional[str],
# [LEGACY]     flightaware_link: Optional[str],
# [LEGACY] ) -> str:
# [LEGACY]     text = f"**{label}:** `{origin} → {destination}` (`{flight_num}` · {pax_note})"
# [LEGACY]     links = []
# [LEGACY]     if simbrief_link:
# [LEGACY]         links.append(f"🛫 [SimBrief Flight Plan Generator]({simbrief_link})")
# [LEGACY]     if flightaware_link:
# [LEGACY]         links.append(f"📡 [FlightAware Live Flight Tracker]({flightaware_link})")
# [LEGACY]     if links:
# [LEGACY]         text += "\n" + "\n".join(links)
# [LEGACY]     return text
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_christmas_dispatch_dm(
# [LEGACY]     res: Dict[str, Any],
# [LEGACY]     pilot: Dict[str, Any],
# [LEGACY]     copilot: Optional[Dict[str, Any]] = None,
# [LEGACY] ) -> str:
# [LEGACY]     pilot_name = pilot.get("callsign") or pilot.get("name") or "Pilot"
# [LEGACY]     copilot_line = (
# [LEGACY]         f"Co-pilot: **{copilot.get('callsign') or copilot.get('name')}**\n"
# [LEGACY]         if copilot
# [LEGACY]         else ""
# [LEGACY]     )
# [LEGACY]     hub = res["hub_icao"]
# [LEGACY]     dest = res["destination_icao"]
# [LEGACY]     op = str(res.get("operation") or "EAST").upper()
# [LEGACY]     if op == "EAST":
# [LEGACY]         leg1_pax = "Empty positioning leg (0 PAX)"
# [LEGACY]         leg2_pax = f"{int(res.get('allocated_pax') or 0):,} PAX"
# [LEGACY]     else:
# [LEGACY]         leg1_pax = f"{int(res.get('allocated_pax') or 0):,} PAX"
# [LEGACY]         leg2_pax = "Empty return leg (0 PAX)"
# [LEGACY] 
# [LEGACY]     leg1_block = _format_christmas_leg_block(
# [LEGACY]         "Route leg 1",
# [LEGACY]         hub,
# [LEGACY]         dest,
# [LEGACY]         res.get("leg1_callsign") or res["dispatch_code"],
# [LEGACY]         leg1_pax,
# [LEGACY]         res.get("simbrief_leg1"),
# [LEGACY]         res.get("flightaware_leg1"),
# [LEGACY]     )
# [LEGACY]     leg2_block = _format_christmas_leg_block(
# [LEGACY]         "Route leg 2",
# [LEGACY]         dest,
# [LEGACY]         hub,
# [LEGACY]         res.get("leg2_callsign") or res["dispatch_code"],
# [LEGACY]         leg2_pax,
# [LEGACY]         res.get("simbrief_leg2"),
# [LEGACY]         res.get("flightaware_leg2"),
# [LEGACY]     )
# [LEGACY]     return (
# [LEGACY]         f"✅ **Christmas Flight assignment confirmation** (`{res['dispatch_code']}`)\n"
# [LEGACY]         f"Pilot: **{pilot_name}**\n"
# [LEGACY]         f"{copilot_line}"
# [LEGACY]         f"Aircraft: **{res['registration']}** ({res['aircraft_model']})\n"
# [LEGACY]         f"Airline hub: **QRV · {hub}**\n\n"
# [LEGACY]         f"{leg1_block}\n\n"
# [LEGACY]         f"{leg2_block}\n\n"
# [LEGACY]         "Schedule: Leg 1 is scheduled before Leg 2. Please fly them in order.\n\n"
# [LEGACY]         f"**Rules**\n{CHRISTMAS_FLIGHT_RULES}"
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _build_christmas_return_dm(res: Dict[str, Any], pilot: Dict[str, Any]) -> str:
# [LEGACY]     leg = res["leg"]
# [LEGACY]     pilot_name = pilot.get("callsign") or pilot.get("name") or "Pilot"
# [LEGACY]     origin = str(leg["origin_icao"]).upper()
# [LEGACY]     dest = str(leg["destination_icao"]).upper()
# [LEGACY]     pax = int(leg.get("allocated_pax") or 0)
# [LEGACY]     pax_note = f"{pax:,} PAX" if pax > 0 else "Empty return leg (0 PAX)"
# [LEGACY]     leg_block = _format_christmas_leg_block(
# [LEGACY]         "Route leg",
# [LEGACY]         origin,
# [LEGACY]         dest,
# [LEGACY]         res.get("flight_number") or leg["dispatch_code"],
# [LEGACY]         pax_note,
# [LEGACY]         res.get("simbrief_link"),
# [LEGACY]         res.get("flightaware_link"),
# [LEGACY]     )
# [LEGACY]     return (
# [LEGACY]         f"✅ **Christmas Return Leg confirmation** (`{leg['dispatch_code']}` Leg 2)\n"
# [LEGACY]         f"Pilot: **{pilot_name}**\n"
# [LEGACY]         f"Aircraft: **{leg['registration']}** ({res.get('aircraft_icao') or 'QRV Fleet'})\n"
# [LEGACY]         f"Airline hub: **QRV · {dest}**\n\n"
# [LEGACY]         f"{leg_block}\n\n"
# [LEGACY]         "Schedule: Return leg to hub.\n\n"
# [LEGACY]         f"**Rules**\n{CHRISTMAS_FLIGHT_RULES}"
# [LEGACY]     )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _parse_hex_color(value: str, fallback: int = 0x8A1538) -> int:
# [LEGACY]     raw = str(value or "").strip().lstrip("#")
# [LEGACY]     if len(raw) == 6:
# [LEGACY]         try:
# [LEGACY]             return int(raw, 16)
# [LEGACY]         except ValueError:
# [LEGACY]             pass
# [LEGACY]     return fallback
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class DispatchCopilotModal(discord.ui.Modal, title="Set Christmas Co-pilot"):
# [LEGACY]     callsign = discord.ui.TextInput(
# [LEGACY]         label="Co-pilot Callsign",
# [LEGACY]         placeholder="e.g. QRV133 or 133",
# [LEGACY]         required=True,
# [LEGACY]         max_length=32,
# [LEGACY]     )
# [LEGACY] 
# [LEGACY]     def __init__(self, parent_view: "DispatchConfirmView"):
# [LEGACY]         super().__init__(timeout=180)
# [LEGACY]         self.parent_view = parent_view
# [LEGACY] 
# [LEGACY]     async def on_submit(self, interaction: discord.Interaction):
# [LEGACY]         if interaction.user.id != self.parent_view.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can edit this dispatch.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         copilot, error = await self.parent_view.cog.bot.christmas_service.resolve_copilot_by_callsign(
# [LEGACY]             self.callsign.value
# [LEGACY]         )
# [LEGACY]         if error or not copilot:
# [LEGACY]             await interaction.response.send_message(f"❌ {error or 'Co-pilot lookup failed.'}", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if int(copilot["id"]) == int(self.parent_view.pilot["id"]):
# [LEGACY]             await interaction.response.send_message("❌ You cannot assign yourself as co-pilot.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         self.parent_view.copilot = copilot
# [LEGACY]         self.parent_view._refresh_buttons()
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             embed=self.parent_view.build_embed(),
# [LEGACY]             view=self.parent_view,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class CpscDurationModal(discord.ui.Modal, title="Enter Flight Duration & Date"):
# [LEGACY]     hours = discord.ui.TextInput(
# [LEGACY]         label="Flight Hours (HH)",
# [LEGACY]         placeholder="e.g. 06",
# [LEGACY]         required=True,
# [LEGACY]         max_length=2,
# [LEGACY]     )
# [LEGACY]     minutes = discord.ui.TextInput(
# [LEGACY]         label="Flight Minutes (MM)",
# [LEGACY]         placeholder="e.g. 45",
# [LEGACY]         required=True,
# [LEGACY]         max_length=2,
# [LEGACY]     )
# [LEGACY]     flight_date = discord.ui.TextInput(
# [LEGACY]         label="Flight Date (YYYY-MM-DD UTC)",
# [LEGACY]         placeholder="e.g. 2026-12-05",
# [LEGACY]         required=True,
# [LEGACY]         max_length=10,
# [LEGACY]     )
# [LEGACY] 
# [LEGACY]     def __init__(self, parent_view: "CpscConfirmView"):
# [LEGACY]         super().__init__(timeout=180)
# [LEGACY]         self.parent_view = parent_view
# [LEGACY]         if parent_view.total_minutes and parent_view.total_minutes > 0:
# [LEGACY]             hrs, mins = divmod(parent_view.total_minutes, 60)
# [LEGACY]             self.hours.default = f"{hrs:02d}"
# [LEGACY]             self.minutes.default = f"{mins:02d}"
# [LEGACY]         self.flight_date.default = parent_view.flight_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
# [LEGACY] 
# [LEGACY]     async def on_submit(self, interaction: discord.Interaction):
# [LEGACY]         if interaction.user.id != self.parent_view.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the filing pilot can edit this PIREP.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         try:
# [LEGACY]             hrs = int(self.hours.value)
# [LEGACY]             mins = int(self.minutes.value)
# [LEGACY]             if not (0 <= hrs <= 99 and 0 <= mins <= 59) or (hrs == 0 and mins == 0):
# [LEGACY]                 raise ValueError()
# [LEGACY]         except ValueError:
# [LEGACY]             await interaction.response.send_message("❌ Enter valid Hours (0-99) and Minutes (0-59), > 00:00.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         raw_date = str(self.flight_date.value or "").strip()
# [LEGACY]         try:
# [LEGACY]             datetime.strptime(raw_date, "%Y-%m-%d")
# [LEGACY]         except ValueError:
# [LEGACY]             await interaction.response.send_message("❌ Enter a valid Flight Date in `YYYY-MM-DD` format.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         self.parent_view.total_minutes = (hrs * 60) + mins
# [LEGACY]         self.parent_view.flight_date = raw_date
# [LEGACY]         self.parent_view.duration_source = "Manual Entry"
# [LEGACY]         self.parent_view._refresh_buttons()
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             content=f"<@{self.parent_view.owner_discord_id}>",
# [LEGACY]             embed=self.parent_view.build_embed(),
# [LEGACY]             view=self.parent_view,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class FrameSelectView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog: "ChristmasOperationsCog",
# [LEGACY]         pilot: Dict[str, Any],
# [LEGACY]         owner_discord_id: int,
# [LEGACY]         frames: List[Dict[str, Any]],
# [LEGACY]         page: int = 0,
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.owner_discord_id = owner_discord_id
# [LEGACY]         self.frames = frames
# [LEGACY]         self.page = page
# [LEGACY]         self._build_items()
# [LEGACY] 
# [LEGACY]     def _build_items(self) -> None:
# [LEGACY]         self.clear_items()
# [LEGACY]         page_items = self.frames[self.page * 25 : (self.page + 1) * 25]
# [LEGACY]         options = [
# [LEGACY]             discord.SelectOption(
# [LEGACY]                 label=f"{f['registration']} · {f['icao']} · {f['capacity']} PAX"[:100],
# [LEGACY]                 description=f"{f['model']} · {f['distance_nm']} NM from OTHH"[:100],
# [LEGACY]                 value=f["if_org_aircraft_id"],
# [LEGACY]             )
# [LEGACY]             for f in page_items
# [LEGACY]         ]
# [LEGACY]         select = discord.ui.Select(
# [LEGACY]             placeholder=f"Select parked QR passenger frame (page {self.page + 1})…",
# [LEGACY]             options=options,
# [LEGACY]             min_values=1,
# [LEGACY]             max_values=1,
# [LEGACY]         )
# [LEGACY]         select.callback = self._on_select
# [LEGACY]         self.add_item(select)
# [LEGACY] 
# [LEGACY]         if self.page > 0:
# [LEGACY]             prev_btn = discord.ui.Button(label="◀️ Prev", style=discord.ButtonStyle.secondary, row=1)
# [LEGACY]             prev_btn.callback = self._prev_page
# [LEGACY]             self.add_item(prev_btn)
# [LEGACY]         if (self.page + 1) * 25 < len(self.frames):
# [LEGACY]             next_btn = discord.ui.Button(label="Next ▶️", style=discord.ButtonStyle.secondary, row=1)
# [LEGACY]             next_btn.callback = self._next_page
# [LEGACY]             self.add_item(next_btn)
# [LEGACY] 
# [LEGACY]     async def _prev_page(self, interaction: discord.Interaction):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         self.page = max(0, self.page - 1)
# [LEGACY]         self._build_items()
# [LEGACY]         await interaction.response.edit_message(view=self)
# [LEGACY] 
# [LEGACY]     async def _next_page(self, interaction: discord.Interaction):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         max_page = max(0, (len(self.frames) - 1) // 25)
# [LEGACY]         self.page = min(max_page, self.page + 1)
# [LEGACY]         self._build_items()
# [LEGACY]         await interaction.response.edit_message(view=self)
# [LEGACY] 
# [LEGACY]     async def _on_select(self, interaction: discord.Interaction):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         selected_id = interaction.data["values"][0]
# [LEGACY]         frame = next((f for f in self.frames if f["if_org_aircraft_id"] == selected_id), None)
# [LEGACY]         if not frame:
# [LEGACY]             await interaction.response.send_message("❌ Frame not found. Please start dispatch again.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         view = OperationSelectView(self.cog, self.pilot, self.owner_discord_id, frame)
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title="🛫 Step 2: Select Christmas Operation",
# [LEGACY]             description=(
# [LEGACY]                 f"**Frame:** `{frame['registration']}` · {frame['model']} (**{frame['capacity']:,} PAX**)\n\n"
# [LEGACY]                 "Choose whether to collect passengers from the East into Doha (`OTHH`), or distribute "
# [LEGACY]                 "passengers from Doha (`OTHH`) to the West (requires **90%** capacity available in the OTHH pool)."
# [LEGACY]             ),
# [LEGACY]             color=0x8A1538,
# [LEGACY]         )
# [LEGACY]         await interaction.response.edit_message(content=None, embed=embed, view=view)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class OperationSelectView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog: "ChristmasOperationsCog",
# [LEGACY]         pilot: Dict[str, Any],
# [LEGACY]         owner_discord_id: int,
# [LEGACY]         frame: Dict[str, Any],
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.owner_discord_id = owner_discord_id
# [LEGACY]         self.frame = frame
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="🟢 East Collection", style=discord.ButtonStyle.success)
# [LEGACY]     async def east_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         await self._handle_operation(interaction, "EAST")
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="🔵 West Distribution", style=discord.ButtonStyle.primary)
# [LEGACY]     async def west_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         await self._handle_operation(interaction, "WEST")
# [LEGACY] 
# [LEGACY]     async def _handle_operation(self, interaction: discord.Interaction, operation: str):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY]         res = await self.cog.bot.christmas_service.check_operation_and_routes(operation, self.frame)
# [LEGACY]         if not res.get("ok"):
# [LEGACY]             await interaction.edit_original_response(
# [LEGACY]                 content=res.get("error") or "❌ No eligible routes available.",
# [LEGACY]                 embed=None,
# [LEGACY]                 view=self,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         view = DestinationSelectView(
# [LEGACY]             self.cog,
# [LEGACY]             self.pilot,
# [LEGACY]             self.owner_discord_id,
# [LEGACY]             self.frame,
# [LEGACY]             operation,
# [LEGACY]             int(res["allocated_pax"]),
# [LEGACY]             res["destinations"],
# [LEGACY]         )
# [LEGACY]         op_title = "🟢 East Collection" if operation == "EAST" else "🔵 West Distribution"
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=f"🗺️ Step 3: Select Destination ({op_title})",
# [LEGACY]             description=(
# [LEGACY]                 f"**Frame:** `{self.frame['registration']}` (`{self.frame['icao']}`)\n"
# [LEGACY]                 f"**Allocated Payload:** **{res['allocated_pax']:,} PAX**\n"
# [LEGACY]                 f"**Eligible Destinations:** {len(res['destinations'])} route(s) matched\n\n"
# [LEGACY]                 "Choose your destination airport below:"
# [LEGACY]             ),
# [LEGACY]             color=0x1E7E34 if operation == "EAST" else 0x1F6FEB,
# [LEGACY]         )
# [LEGACY]         await interaction.edit_original_response(content=None, embed=embed, view=view)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class DestinationSelectView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog: "ChristmasOperationsCog",
# [LEGACY]         pilot: Dict[str, Any],
# [LEGACY]         owner_discord_id: int,
# [LEGACY]         frame: Dict[str, Any],
# [LEGACY]         operation: str,
# [LEGACY]         allocated_pax: int,
# [LEGACY]         destinations: List[Dict[str, Any]],
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.owner_discord_id = owner_discord_id
# [LEGACY]         self.frame = frame
# [LEGACY]         self.operation = operation
# [LEGACY]         self.allocated_pax = allocated_pax
# [LEGACY]         self.destinations = destinations
# [LEGACY] 
# [LEGACY]         options = [
# [LEGACY]             discord.SelectOption(
# [LEGACY]                 label=f"{d['icao']} · {d['city']}"[:100],
# [LEGACY]                 description=f"Outbound: {d['outbound_fltnum'] or 'Charter'} · Return: {d['return_fltnum'] or 'Charter'}"[:100],
# [LEGACY]                 value=d["icao"],
# [LEGACY]             )
# [LEGACY]             for d in destinations[:25]
# [LEGACY]         ]
# [LEGACY]         select = discord.ui.Select(
# [LEGACY]             placeholder="Select destination airport…",
# [LEGACY]             options=options,
# [LEGACY]             min_values=1,
# [LEGACY]             max_values=1,
# [LEGACY]         )
# [LEGACY]         select.callback = self._on_select
# [LEGACY]         self.add_item(select)
# [LEGACY] 
# [LEGACY]     async def _on_select(self, interaction: discord.Interaction):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         dest_icao = interaction.data["values"][0]
# [LEGACY]         destination = next((d for d in self.destinations if d["icao"] == dest_icao), None)
# [LEGACY]         if not destination:
# [LEGACY]             await interaction.response.send_message("❌ Destination not found.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         confirm_view = DispatchConfirmView(
# [LEGACY]             self.cog,
# [LEGACY]             self.pilot,
# [LEGACY]             self.owner_discord_id,
# [LEGACY]             self.frame,
# [LEGACY]             self.operation,
# [LEGACY]             self.allocated_pax,
# [LEGACY]             destination,
# [LEGACY]             back_destinations=self.destinations,
# [LEGACY]         )
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             content=None,
# [LEGACY]             embed=confirm_view.build_embed(),
# [LEGACY]             view=confirm_view,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class DispatchConfirmView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog: "ChristmasOperationsCog",
# [LEGACY]         pilot: Dict[str, Any],
# [LEGACY]         owner_discord_id: int,
# [LEGACY]         frame: Dict[str, Any],
# [LEGACY]         operation: str,
# [LEGACY]         allocated_pax: int,
# [LEGACY]         destination: Dict[str, Any],
# [LEGACY]         back_destinations: List[Dict[str, Any]],
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.owner_discord_id = owner_discord_id
# [LEGACY]         self.frame = frame
# [LEGACY]         self.operation = operation
# [LEGACY]         self.allocated_pax = allocated_pax
# [LEGACY]         self.destination = destination
# [LEGACY]         self.back_destinations = back_destinations
# [LEGACY]         self.copilot: Optional[Dict[str, Any]] = None
# [LEGACY]         self.submitted = False
# [LEGACY]         self._refresh_buttons()
# [LEGACY] 
# [LEGACY]     def _refresh_buttons(self) -> None:
# [LEGACY]         self.clear_cop_btn.disabled = self.copilot is None or self.submitted
# [LEGACY]         self.confirm_btn.disabled = self.submitted
# [LEGACY]         self.set_cop_btn.disabled = self.submitted
# [LEGACY]         self.back_btn.disabled = self.submitted
# [LEGACY] 
# [LEGACY]     def build_embed(self) -> discord.Embed:
# [LEGACY]         op_label = "🟢 East Collection" if self.operation == "EAST" else "🔵 West Distribution"
# [LEGACY]         dest_icao = self.destination["icao"]
# [LEGACY]         dest_city = self.destination["city"]
# [LEGACY]         carrying = f"Leg 2 (`{dest_icao} → OTHH`)" if self.operation == "EAST" else f"Leg 1 (`OTHH → {dest_icao}`)"
# [LEGACY]         crew_str = (
# [LEGACY]             f"**{self.pilot.get('callsign')}** + **{self.copilot.get('callsign')}** (50/50 Tickets & Hours)"
# [LEGACY]             if self.copilot
# [LEGACY]             else f"**{self.pilot.get('callsign')}** (Solo)"
# [LEGACY]         )
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title="🎫 Step 4: Confirm Christmas Dispatch",
# [LEGACY]             description=(
# [LEGACY]                 f"**Operation:** {op_label}\n"
# [LEGACY]                 f"**Frame:** `{self.frame['registration']}` · {self.frame['model']}\n"
# [LEGACY]                 f"**2-Leg Route:** `OTHH` → `{dest_icao}` ({dest_city}) → `OTHH`\n"
# [LEGACY]                 f"**Payload:** **{self.allocated_pax:,} PAX** on {carrying}\n"
# [LEGACY]                 f"**Ticket Reward:** **{self.allocated_pax:,} ChristmasTickets** *(credited on **📝 PIREPs** approval)*\n"
# [LEGACY]                 f"**Crew:** {crew_str}"
# [LEGACY]             ),
# [LEGACY]             color=0x1E7E34 if self.operation == "EAST" else 0x1F6FEB,
# [LEGACY]         )
# [LEGACY]         embed.set_footer(text="Takeoff windows: 6h at OTHH, 12h at outstations • Click 📝 PIREPs on the Live Board after landing")
# [LEGACY]         return embed
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="✅ Confirm & Dispatch", style=discord.ButtonStyle.success)
# [LEGACY]     async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can confirm this dispatch.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY]         self.submitted = True
# [LEGACY]         self._refresh_buttons()
# [LEGACY] 
# [LEGACY]         res = await self.cog.bot.christmas_service.create_dispatch(
# [LEGACY]             pilot=self.pilot,
# [LEGACY]             frame=self.frame,
# [LEGACY]             operation=self.operation,
# [LEGACY]             destination=self.destination,
# [LEGACY]             copilot=self.copilot,
# [LEGACY]         )
# [LEGACY]         if not res.get("ok"):
# [LEGACY]             self.submitted = False
# [LEGACY]             self._refresh_buttons()
# [LEGACY]             await interaction.edit_original_response(
# [LEGACY]                 content=f"❌ {res.get('error') or 'Dispatch failed.'}",
# [LEGACY]                 embed=self.build_embed(),
# [LEGACY]                 view=self,
# [LEGACY]             )
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         dm_body = _build_christmas_dispatch_dm(res, self.pilot, self.copilot)
# [LEGACY]         dm_sent = False
# [LEGACY]         try:
# [LEGACY]             await _send_dm_chunks(interaction.user, dm_body, suppress_embeds=True)
# [LEGACY]             dm_sent = True
# [LEGACY]         except (discord.Forbidden, discord.HTTPException):
# [LEGACY]             log.warning("Could not send Christmas dispatch DM to pilot %s", interaction.user.id)
# [LEGACY] 
# [LEGACY]         if self.copilot:
# [LEGACY]             cop_did = self.copilot.get("discordid") or self.copilot.get("discord_id")
# [LEGACY]             if cop_did and str(cop_did).isdigit():
# [LEGACY]                 try:
# [LEGACY]                     cop_user = self.cog.bot.get_user(int(cop_did)) or await self.cog.bot.fetch_user(int(cop_did))
# [LEGACY]                     if cop_user:
# [LEGACY]                         await _send_dm_chunks(cop_user, dm_body, suppress_embeds=True)
# [LEGACY]                 except (discord.Forbidden, discord.HTTPException):
# [LEGACY]                     log.warning("Could not send Christmas dispatch DM to co-pilot %s", cop_did)
# [LEGACY] 
# [LEGACY]         dm_note = (
# [LEGACY]             "Dispatch briefing, SimBrief, and FlightAware links have been sent to your **DMs**."
# [LEGACY]             if dm_sent
# [LEGACY]             else "⚠️ Could not send your dispatch briefing via DM (your DMs appear to be closed). Please enable direct messages."
# [LEGACY]         )
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=f"✅ Dispatch Confirmed · {res['dispatch_code']}",
# [LEGACY]             description=(
# [LEGACY]                 f"**Airframe:** `{res['registration']}` ({res['aircraft_model']})\n"
# [LEGACY]                 f"**Route:** `{res['hub_icao']} → {res['destination_icao']} → {res['hub_icao']}`\n"
# [LEGACY]                 f"**Payload:** **{res['allocated_pax']:,} PAX** · **{res['ticket_reward']:,} ChristmasTickets** on approval\n\n"
# [LEGACY]                 f"{dm_note}\n"
# [LEGACY]                 "Click **`📝 PIREPs`** on the Live Board after landing each leg to file your CrewCenter PIREP!"
# [LEGACY]             ),
# [LEGACY]             color=0x2ECC71,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         await interaction.edit_original_response(content=None, embed=embed, view=None)
# [LEGACY]         await self.cog.post_log_message(
# [LEGACY]             f"🛫 **Christmas Dispatch Created:** `{res['dispatch_code']}` ({res['operation']}) — "
# [LEGACY]             f"`{self.pilot.get('callsign')}` on `{res['registration']}` "
# [LEGACY]             f"(`{res['hub_icao']} ↔ {res['destination_icao']}`, **{res['allocated_pax']:,} PAX**)"
# [LEGACY]         )
# [LEGACY]         await self.cog.refresh_live_board()
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="👥 Set Co-pilot", style=discord.ButtonStyle.secondary)
# [LEGACY]     async def set_cop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can edit this dispatch.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         await interaction.response.send_modal(DispatchCopilotModal(self))
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="🧹 Clear Co-pilot", style=discord.ButtonStyle.secondary)
# [LEGACY]     async def clear_cop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can edit this dispatch.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         self.copilot = None
# [LEGACY]         self._refresh_buttons()
# [LEGACY]         await interaction.response.edit_message(embed=self.build_embed(), view=self)
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="⬅️ Back", style=discord.ButtonStyle.secondary)
# [LEGACY]     async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can use this button.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         view = DestinationSelectView(
# [LEGACY]             self.cog,
# [LEGACY]             self.pilot,
# [LEGACY]             self.owner_discord_id,
# [LEGACY]             self.frame,
# [LEGACY]             self.operation,
# [LEGACY]             self.allocated_pax,
# [LEGACY]             self.back_destinations,
# [LEGACY]         )
# [LEGACY]         op_title = "🟢 East Collection" if self.operation == "EAST" else "🔵 West Distribution"
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=f"🗺️ Step 3: Select Destination ({op_title})",
# [LEGACY]             description=(
# [LEGACY]                 f"**Frame:** `{self.frame['registration']}` (`{self.frame['icao']}`)\n"
# [LEGACY]                 f"**Allocated Payload:** **{self.allocated_pax:,} PAX**\n"
# [LEGACY]                 f"**Eligible Destinations:** {len(self.back_destinations)} route(s) matched\n\n"
# [LEGACY]                 "Choose your destination airport below:"
# [LEGACY]             ),
# [LEGACY]             color=0x1E7E34 if self.operation == "EAST" else 0x1F6FEB,
# [LEGACY]         )
# [LEGACY]         await interaction.response.edit_message(content=None, embed=embed, view=view)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class OpenReturnSelectView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog: "ChristmasOperationsCog",
# [LEGACY]         pilot: Dict[str, Any],
# [LEGACY]         owner_discord_id: int,
# [LEGACY]         open_legs: List[Dict[str, Any]],
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.pilot = pilot
# [LEGACY]         self.owner_discord_id = owner_discord_id
# [LEGACY]         self.open_legs = open_legs
# [LEGACY] 
# [LEGACY]         options = [
# [LEGACY]             discord.SelectOption(
# [LEGACY]                 label=f"{leg['dispatch_code']} · {leg['registration']} ({leg['origin_icao']} → {leg['destination_icao']})"[:100],
# [LEGACY]                 description=f"PAX: {int(leg.get('allocated_pax') or 0):,} · Schedule {str(leg['schedule_id'])[:12]}"[:100],
# [LEGACY]                 value=str(leg["schedule_id"]),
# [LEGACY]             )
# [LEGACY]             for leg in open_legs[:25]
# [LEGACY]         ]
# [LEGACY]         select = discord.ui.Select(
# [LEGACY]             placeholder="Select an open return leg to claim…",
# [LEGACY]             options=options,
# [LEGACY]             min_values=1,
# [LEGACY]             max_values=1,
# [LEGACY]         )
# [LEGACY]         select.callback = self._on_select
# [LEGACY]         self.add_item(select)
# [LEGACY] 
# [LEGACY]     async def _on_select(self, interaction: discord.Interaction):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the requesting pilot can use this menu.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY]         sched_id = interaction.data["values"][0]
# [LEGACY]         res = await self.cog.bot.christmas_service.claim_open_return_leg(self.pilot, sched_id)
# [LEGACY]         if not res.get("ok"):
# [LEGACY]             await interaction.edit_original_response(content=f"❌ {res.get('error')}", embed=None, view=None)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         leg = res["leg"]
# [LEGACY]         dm_body = _build_christmas_return_dm(res, self.pilot)
# [LEGACY]         dm_sent = False
# [LEGACY]         try:
# [LEGACY]             await _send_dm_chunks(interaction.user, dm_body, suppress_embeds=True)
# [LEGACY]             dm_sent = True
# [LEGACY]         except (discord.Forbidden, discord.HTTPException):
# [LEGACY]             log.warning("Could not send Christmas return leg DM to pilot %s", interaction.user.id)
# [LEGACY] 
# [LEGACY]         dm_note = (
# [LEGACY]             "Dispatch briefing, SimBrief, and FlightAware links have been sent to your **DMs**."
# [LEGACY]             if dm_sent
# [LEGACY]             else "⚠️ Could not send your dispatch briefing via DM (your DMs appear to be closed). Please enable direct messages."
# [LEGACY]         )
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=f"🔄 Return Leg Claimed · {leg['dispatch_code']}",
# [LEGACY]             description=(
# [LEGACY]                 f"**Airframe:** `{leg['registration']}`\n"
# [LEGACY]                 f"**Route:** `{leg['origin_icao']} → {leg['destination_icao']}` (Leg 2)\n"
# [LEGACY]                 f"**Payload:** **{int(leg.get('allocated_pax') or 0):,} PAX** · **{res['ticket_reward']:,} Tickets** on approval\n\n"
# [LEGACY]                 f"{dm_note}\n"
# [LEGACY]                 "Click **`📝 PIREPs`** on the Live Board after landing — your **Reward Ticket & ChristmasTickets** will arrive via DM upon approval!"
# [LEGACY]             ),
# [LEGACY]             color=0x2ECC71,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         await interaction.edit_original_response(content=None, embed=embed, view=None)
# [LEGACY]         await self.cog.post_log_message(
# [LEGACY]             f"🔄 **Open Return Leg Claimed:** `{leg['dispatch_code']}` Leg 2 by `{self.pilot.get('callsign')}` "
# [LEGACY]             f"(`{leg['registration']}` {leg['origin_icao']} → {leg['destination_icao']})"
# [LEGACY]         )
# [LEGACY]         await self.cog.refresh_live_board()
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class CpscLegSelectView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog: "ChristmasOperationsCog",
# [LEGACY]         caller_pilot: Dict[str, Any],
# [LEGACY]         owner_discord_id: int,
# [LEGACY]         legs: List[Dict[str, Any]],
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.caller_pilot = caller_pilot
# [LEGACY]         self.owner_discord_id = owner_discord_id
# [LEGACY]         self.legs = legs
# [LEGACY]         self._in_flight = False
# [LEGACY] 
# [LEGACY]         options = [
# [LEGACY]             discord.SelectOption(
# [LEGACY]                 label=f"{l['dispatch_code']} L{l['leg_number']} · {l['registration']} ({l['origin_icao']}→{l['destination_icao']})"[:100],
# [LEGACY]                 description=f"PAX: {int(l.get('allocated_pax') or 0):,} · Status: {l['status']}"[:100],
# [LEGACY]                 value=str(l["schedule_id"]),
# [LEGACY]             )
# [LEGACY]             for l in legs[:25]
# [LEGACY]         ]
# [LEGACY]         select = discord.ui.Select(
# [LEGACY]             placeholder="Select your Christmas leg to file…",
# [LEGACY]             options=options,
# [LEGACY]             min_values=1,
# [LEGACY]             max_values=1,
# [LEGACY]         )
# [LEGACY]         select.callback = self._on_select
# [LEGACY]         self.add_item(select)
# [LEGACY] 
# [LEGACY]     async def _on_select(self, interaction: discord.Interaction):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the filing pilot can use this menu.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if self._in_flight:
# [LEGACY]             await interaction.response.send_message("⏳ Already loading this leg...", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         self._in_flight = True
# [LEGACY] 
# [LEGACY]         await interaction.response.defer()
# [LEGACY]         sched_id = interaction.data["values"][0]
# [LEGACY]         leg = next((l for l in self.legs if str(l["schedule_id"]) == sched_id), None)
# [LEGACY]         if not leg:
# [LEGACY]             await interaction.message.edit(content=f"<@{self.owner_discord_id}> ❌ Leg not found.", embed=None, view=None)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await self.cog._start_leg_pirep_flow(
# [LEGACY]             target_message=interaction.message,
# [LEGACY]             caller_pilot=self.caller_pilot,
# [LEGACY]             owner_discord_id=self.owner_discord_id,
# [LEGACY]             leg=leg,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class ChristmasFlightSelectionView(discord.ui.View):
# [LEGACY]     """Step 1: ACARS-style selection view for the latest completed IF v3 flights on the dispatched aircraft."""
# [LEGACY] 
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog: "ChristmasOperationsCog",
# [LEGACY]         caller_pilot: Dict[str, Any],
# [LEGACY]         owner_discord_id: int,
# [LEGACY]         leg: Dict[str, Any],
# [LEGACY]         flights: List[Dict[str, Any]],
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.caller_pilot = caller_pilot
# [LEGACY]         self.owner_discord_id = owner_discord_id
# [LEGACY]         self.leg = leg
# [LEGACY]         self.flights = list(flights[:4])
# [LEGACY]         self._in_flight = False
# [LEGACY] 
# [LEGACY]         for idx, _ in enumerate(self.flights, start=1):
# [LEGACY]             btn = discord.ui.Button(
# [LEGACY]                 label=f"Flight {idx}",
# [LEGACY]                 style=discord.ButtonStyle.primary,
# [LEGACY]                 row=0,
# [LEGACY]             )
# [LEGACY]             btn.callback = self._make_flight_callback(idx - 1)
# [LEGACY]             self.add_item(btn)
# [LEGACY] 
# [LEGACY]         manual_btn = discord.ui.Button(
# [LEGACY]             label="📝 Manual Entry",
# [LEGACY]             style=discord.ButtonStyle.secondary,
# [LEGACY]             row=1,
# [LEGACY]         )
# [LEGACY]         manual_btn.callback = self._manual_entry_callback
# [LEGACY]         self.add_item(manual_btn)
# [LEGACY] 
# [LEGACY]     def build_embed(self) -> discord.Embed:
# [LEGACY]         service = self.cog.bot.christmas_service
# [LEGACY]         flight_num = service.format_flight_num(
# [LEGACY]             self.leg["registration"],
# [LEGACY]             self.leg["dispatch_code"],
# [LEGACY]             int(self.leg["leg_number"]),
# [LEGACY]         )
# [LEGACY]         leg_dep = str(self.leg["origin_icao"]).upper()
# [LEGACY]         leg_arr = str(self.leg["destination_icao"]).upper()
# [LEGACY] 
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=f"🎄 Christmas PIREP · {self.leg['registration']}",
# [LEGACY]             description=(
# [LEGACY]                 f"**Dispatch:** `{flight_num}` (`{leg_dep} → {leg_arr}`)\n"
# [LEGACY]                 f"Showing the latest **{len(self.flights)}** completed flight(s) from Infinite Flight.\n"
# [LEGACY]                 "Select a flight below or use **📝 Manual Entry**:"
# [LEGACY]             ),
# [LEGACY]             color=0x8A1538,
# [LEGACY]         )
# [LEGACY]         for idx, fl in enumerate(self.flights, start=1):
# [LEGACY]             dep = fl.get("departure") or "????"
# [LEGACY]             arr = fl.get("arrival") or "????"
# [LEGACY]             match_tag = " ✅ *(Matches leg)*" if dep == leg_dep and arr == leg_arr else ""
# [LEGACY]             route_str = f"{dep} → {arr}{match_tag}"
# [LEGACY]             crew_names = ", ".join(
# [LEGACY]                 c.get("username") or str(c.get("user_id") or "")[:8]
# [LEGACY]                 for c in (fl.get("crew") or [])
# [LEGACY]             ) or "Not recorded"
# [LEGACY]             embed.add_field(
# [LEGACY]                 name=f"Flight {idx} · {route_str}",
# [LEGACY]                 value=(
# [LEGACY]                     f"📅 Date: `{fl.get('flight_date', 'N/A')}`\n"
# [LEGACY]                     f"⏱️ Duration: `{fl.get('total_duration_hhmm', '00:00')}`\n"
# [LEGACY]                     f"👨‍✈️ Crew: {crew_names}"
# [LEGACY]                 ),
# [LEGACY]                 inline=False,
# [LEGACY]             )
# [LEGACY]         return embed
# [LEGACY] 
# [LEGACY]     def _make_flight_callback(self, index: int):
# [LEGACY]         async def callback(interaction: discord.Interaction):
# [LEGACY]             if interaction.user.id != self.owner_discord_id:
# [LEGACY]                 await interaction.response.send_message("Only the filing pilot can use these buttons.", ephemeral=True)
# [LEGACY]                 return
# [LEGACY]             if self._in_flight:
# [LEGACY]                 await interaction.response.send_message("⏳ Processing selection...", ephemeral=True)
# [LEGACY]                 return
# [LEGACY]             self._in_flight = True
# [LEGACY]             await interaction.response.defer()
# [LEGACY] 
# [LEGACY]             fl = self.flights[index]
# [LEGACY]             service = self.cog.bot.christmas_service
# [LEGACY]             total_seconds = int(fl.get("total_seconds") or 0)
# [LEGACY]             total_minutes = max(0, round(total_seconds / 60)) if total_seconds > 0 else None
# [LEGACY]             flight_date = fl.get("flight_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
# [LEGACY] 
# [LEGACY]             copilot_override = None
# [LEGACY]             if not self.leg.get("copilot_id") and fl.get("crew"):
# [LEGACY]                 copilot_override = await service.resolve_copilot_from_v3_crew(
# [LEGACY]                     fl["crew"],
# [LEGACY]                     int(self.caller_pilot["id"]),
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             view = CpscConfirmView(
# [LEGACY]                 self.cog,
# [LEGACY]                 self.caller_pilot,
# [LEGACY]                 self.owner_discord_id,
# [LEGACY]                 self.leg,
# [LEGACY]                 total_minutes,
# [LEGACY]                 "Auto-detected from IF Live v3",
# [LEGACY]                 copilot_override,
# [LEGACY]                 flight_date=flight_date,
# [LEGACY]                 flights=self.flights,
# [LEGACY]             )
# [LEGACY]             await interaction.message.edit(
# [LEGACY]                 content=f"<@{self.owner_discord_id}>",
# [LEGACY]                 embed=view.build_embed(),
# [LEGACY]                 view=view,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         return callback
# [LEGACY] 
# [LEGACY]     async def _manual_entry_callback(self, interaction: discord.Interaction):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the filing pilot can use these buttons.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if self._in_flight:
# [LEGACY]             await interaction.response.send_message("⏳ Processing selection...", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         self._in_flight = True
# [LEGACY]         await interaction.response.defer()
# [LEGACY] 
# [LEGACY]         view = CpscConfirmView(
# [LEGACY]             self.cog,
# [LEGACY]             self.caller_pilot,
# [LEGACY]             self.owner_discord_id,
# [LEGACY]             self.leg,
# [LEGACY]             None,
# [LEGACY]             "Manual Entry",
# [LEGACY]             None,
# [LEGACY]             flight_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
# [LEGACY]             flights=self.flights,
# [LEGACY]         )
# [LEGACY]         await interaction.message.edit(
# [LEGACY]             content=f"<@{self.owner_discord_id}>",
# [LEGACY]             embed=view.build_embed(),
# [LEGACY]             view=view,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class CpscConfirmView(discord.ui.View):
# [LEGACY]     def __init__(
# [LEGACY]         self,
# [LEGACY]         cog: "ChristmasOperationsCog",
# [LEGACY]         caller_pilot: Dict[str, Any],
# [LEGACY]         owner_discord_id: int,
# [LEGACY]         leg: Dict[str, Any],
# [LEGACY]         total_minutes: Optional[int],
# [LEGACY]         duration_source: str,
# [LEGACY]         copilot_override: Optional[Dict[str, Any]],
# [LEGACY]         flight_date: Optional[str] = None,
# [LEGACY]         flights: Optional[List[Dict[str, Any]]] = None,
# [LEGACY]         clear_copilot: bool = False,
# [LEGACY]     ):
# [LEGACY]         super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
# [LEGACY]         self.cog = cog
# [LEGACY]         self.caller_pilot = caller_pilot
# [LEGACY]         self.owner_discord_id = owner_discord_id
# [LEGACY]         self.leg = leg
# [LEGACY]         self.total_minutes = total_minutes
# [LEGACY]         self.duration_source = duration_source
# [LEGACY]         self.copilot_override = copilot_override
# [LEGACY]         self.flight_date = flight_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
# [LEGACY]         self.flights = list(flights or [])
# [LEGACY]         self.clear_copilot = clear_copilot
# [LEGACY]         self._submit_lock = asyncio.Lock()
# [LEGACY]         self.submitted = False
# [LEGACY] 
# [LEGACY]         if not self.flights:
# [LEGACY]             self.remove_item(self.back_btn)
# [LEGACY]         self._refresh_buttons()
# [LEGACY] 
# [LEGACY]     def _active_copilot_callsign(self) -> Optional[str]:
# [LEGACY]         if self.clear_copilot:
# [LEGACY]             return None
# [LEGACY]         if self.copilot_override:
# [LEGACY]             return self.copilot_override.get("callsign")
# [LEGACY]         return self.leg.get("copilot_callsign")
# [LEGACY] 
# [LEGACY]     def _refresh_buttons(self) -> None:
# [LEGACY]         self.submit_btn.disabled = self.submitted or not self.total_minutes or self.total_minutes <= 0
# [LEGACY]         self.edit_btn.disabled = self.submitted
# [LEGACY]         self.clear_copilot_btn.disabled = self.submitted or not bool(self._active_copilot_callsign())
# [LEGACY]         self.copilot_select.disabled = self.submitted
# [LEGACY]         if self.flights:
# [LEGACY]             self.back_btn.disabled = self.submitted
# [LEGACY] 
# [LEGACY]     def build_embed(self) -> discord.Embed:
# [LEGACY]         service = self.cog.bot.christmas_service
# [LEGACY]         flight_num = service.format_flight_num(
# [LEGACY]             self.leg["registration"],
# [LEGACY]             self.leg["dispatch_code"],
# [LEGACY]             int(self.leg["leg_number"]),
# [LEGACY]         )
# [LEGACY]         cop_callsign = self._active_copilot_callsign()
# [LEGACY]         dual_pilot = bool(cop_callsign)
# [LEGACY]         if self.total_minutes and self.total_minutes > 0:
# [LEGACY]             p1_m, p2_m = service.split_duration_minutes(self.total_minutes, dual_pilot=dual_pilot)
# [LEGACY]             dur_text = f"**{service.format_hhmm(self.total_minutes)}** *({self.duration_source})*"
# [LEGACY]             if dual_pilot:
# [LEGACY]                 dur_text += f"\n└ Split 50/50: `{self.caller_pilot.get('callsign')}` **{service.format_hhmm(p1_m)}** · `{cop_callsign}` **{service.format_hhmm(p2_m)}**"
# [LEGACY]         else:
# [LEGACY]             dur_text = "⚠️ **Not auto-detected** — click **✏️ Edit Duration / Date** to enter HH:MM."
# [LEGACY] 
# [LEGACY]         pax = int(self.leg.get("allocated_pax") or 0)
# [LEGACY]         tickets_note = (
# [LEGACY]             f"**{pax:,} ChristmasTickets** on approval"
# [LEGACY]             + (" *(50/50 split)*" if dual_pilot else "")
# [LEGACY]             if pax > 0
# [LEGACY]             else "**0 Tickets** *(empty ferry leg — still earns VA hours)*"
# [LEGACY]         )
# [LEGACY]         mult_label = service.get_christmas_multiplier()["multiplier_label"]
# [LEGACY]         copilot_line = f"`{cop_callsign}`" if cop_callsign else "None (Solo · 100% hours)"
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title="🎄 Confirm Christmas PIREP",
# [LEGACY]             description=(
# [LEGACY]                 f"**Flight Number:** `{flight_num}`\n"
# [LEGACY]                 f"**Route:** `{self.leg['origin_icao']} → {self.leg['destination_icao']}` (Leg {self.leg['leg_number']})\n"
# [LEGACY]                 f"**Flight Date (UTC):** `{self.flight_date}`\n"
# [LEGACY]                 f"**Duration:** {dur_text}\n"
# [LEGACY]                 f"**Co-Pilot:** {copilot_line}\n"
# [LEGACY]                 f"**CrewCenter Aircraft ID:** `11` • **Multiplier:** **{mult_label}**\n"
# [LEGACY]                 f"**Tickets:** {tickets_note}"
# [LEGACY]             ),
# [LEGACY]             color=0x8A1538,
# [LEGACY]         )
# [LEGACY]         return embed
# [LEGACY] 
# [LEGACY]     @discord.ui.select(
# [LEGACY]         cls=discord.ui.UserSelect,
# [LEGACY]         placeholder="Select / Change Co-Pilot (Optional)...",
# [LEGACY]         min_values=1,
# [LEGACY]         max_values=1,
# [LEGACY]         row=0,
# [LEGACY]     )
# [LEGACY]     async def copilot_select(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the filing pilot can edit this PIREP.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         chosen = select.values[0]
# [LEGACY]         if chosen.id == self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("❌ You cannot select yourself as co-pilot.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         pilot_row, err = await self.cog.bot.christmas_service.resolve_pilot_by_discord_id(chosen.id)
# [LEGACY]         if err or not pilot_row:
# [LEGACY]             await interaction.response.send_message(f"❌ Co-pilot error: {err or 'Pilot not found.'}", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         self.copilot_override = pilot_row
# [LEGACY]         self.clear_copilot = False
# [LEGACY]         self._refresh_buttons()
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             content=f"<@{self.owner_discord_id}>",
# [LEGACY]             embed=self.build_embed(),
# [LEGACY]             view=self,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="✅ Submit PIREP", style=discord.ButtonStyle.success, row=1)
# [LEGACY]     async def submit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the filing pilot can submit this PIREP.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         if not self.total_minutes or self.total_minutes <= 0:
# [LEGACY]             await interaction.response.send_message("⚠️ Enter flight duration first.", ephemeral=True)
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         async with self._submit_lock:
# [LEGACY]             if self.submitted:
# [LEGACY]                 await interaction.response.send_message("⏳ This PIREP has already been submitted.", ephemeral=True)
# [LEGACY]                 return
# [LEGACY]             await interaction.response.defer()
# [LEGACY]             self.submitted = True
# [LEGACY]             self._refresh_buttons()
# [LEGACY] 
# [LEGACY]             res = await self.cog.bot.christmas_service.submit_cpsc_pirep(
# [LEGACY]                 caller_pilot=self.caller_pilot,
# [LEGACY]                 caller_discord_id=self.owner_discord_id,
# [LEGACY]                 leg=self.leg,
# [LEGACY]                 total_minutes=int(self.total_minutes),
# [LEGACY]                 copilot_override=self.copilot_override,
# [LEGACY]                 flight_date=self.flight_date,
# [LEGACY]                 clear_copilot=self.clear_copilot,
# [LEGACY]             )
# [LEGACY]             if not res.get("ok"):
# [LEGACY]                 self.submitted = False
# [LEGACY]                 self._refresh_buttons()
# [LEGACY]                 await interaction.message.edit(
# [LEGACY]                     content=f"<@{self.owner_discord_id}> ❌ {res.get('error') or 'Submission failed.'}",
# [LEGACY]                     embed=self.build_embed(),
# [LEGACY]                     view=self,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             p1 = res["pilot1"]
# [LEGACY]             lines = [
# [LEGACY]                 f"**Flight:** `{res['flight_num']}` (`{res['origin_icao']} → {res['destination_icao']}`)",
# [LEGACY]                 f"**Flight Date:** `{self.flight_date}`",
# [LEGACY]                 f"**Linked CrewCenter PIREP:** `#{res['pirep_id']}` *(Pending Staff Review)*",
# [LEGACY]                 f"**Pilot 1:** `{p1['callsign']}` — **{p1['duration']}** · **{p1['multiplier_label']}**",
# [LEGACY]             ]
# [LEGACY]             if res.get("pilot2"):
# [LEGACY]                 p2 = res["pilot2"]
# [LEGACY]                 p2_status = "✅" if p2.get("ok") else f"⚠️ ({p2.get('error')})"
# [LEGACY]                 lines.append(f"**Pilot 2:** `{p2['callsign']}` — **{p2['duration']}** · **{p2['multiplier_label']}** {p2_status}")
# [LEGACY] 
# [LEGACY]             lines.append("\nYour **Reward Ticket PNG & ChristmasTickets** will be DMed to you once staff approve the PIREP!")
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title="✅ Christmas PIREP Submitted!",
# [LEGACY]                 description="\n".join(lines),
# [LEGACY]                 color=0x2ECC71,
# [LEGACY]             )
# [LEGACY]             await interaction.message.edit(content=f"<@{self.owner_discord_id}>", embed=embed, view=None)
# [LEGACY]             await self.cog.post_log_message(
# [LEGACY]                 f"📝 **Christmas PIREP Filed:** `{res['flight_num']}` (`{res['origin_icao']} → {res['destination_icao']}`) "
# [LEGACY]                 f"— `PIREP #{res['pirep_id']}` by `{p1['callsign']}`"
# [LEGACY]             )
# [LEGACY]             await self.cog.refresh_live_board()
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="✏️ Edit Duration / Date", style=discord.ButtonStyle.secondary, row=1)
# [LEGACY]     async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the filing pilot can edit this PIREP.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         await interaction.response.send_modal(CpscDurationModal(self))
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="🧹 Clear Co-Pilot", style=discord.ButtonStyle.secondary, row=1)
# [LEGACY]     async def clear_copilot_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the filing pilot can edit this PIREP.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         self.copilot_override = None
# [LEGACY]         self.clear_copilot = True
# [LEGACY]         self._refresh_buttons()
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             content=f"<@{self.owner_discord_id}>",
# [LEGACY]             embed=self.build_embed(),
# [LEGACY]             view=self,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     @discord.ui.button(label="⬅️ Back to Flights", style=discord.ButtonStyle.secondary, row=1)
# [LEGACY]     async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         if interaction.user.id != self.owner_discord_id:
# [LEGACY]             await interaction.response.send_message("Only the filing pilot can use these buttons.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         sel_view = ChristmasFlightSelectionView(
# [LEGACY]             self.cog,
# [LEGACY]             self.caller_pilot,
# [LEGACY]             self.owner_discord_id,
# [LEGACY]             self.leg,
# [LEGACY]             self.flights,
# [LEGACY]         )
# [LEGACY]         await interaction.response.edit_message(
# [LEGACY]             content=f"<@{self.owner_discord_id}>, please select a flight:",
# [LEGACY]             embed=sel_view.build_embed(),
# [LEGACY]             view=sel_view,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class ChristmasLiveBoardView(discord.ui.View):
# [LEGACY]     """Persistent Live Operations Board buttons."""
# [LEGACY] 
# [LEGACY]     def __init__(self, cog: "ChristmasOperationsCog"):
# [LEGACY]         super().__init__(timeout=None)
# [LEGACY]         self.cog = cog
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="🛫 Dispatch Flight",
# [LEGACY]         style=discord.ButtonStyle.success,
# [LEGACY]         custom_id="xmas_board:dispatch",
# [LEGACY]     )
# [LEGACY]     async def dispatch_button(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         await interaction.response.defer(ephemeral=True, thinking=True)
# [LEGACY]         await self.cog.handle_dispatch_click(interaction)
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="🔄 Claim Open Return Leg",
# [LEGACY]         style=discord.ButtonStyle.primary,
# [LEGACY]         custom_id="xmas_board:claim_open",
# [LEGACY]     )
# [LEGACY]     async def claim_open_button(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         await interaction.response.defer(ephemeral=True, thinking=True)
# [LEGACY]         await self.cog.handle_claim_open_click(interaction)
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="📝 PIREPs",
# [LEGACY]         style=discord.ButtonStyle.primary,
# [LEGACY]         custom_id="xmas_board:pireps",
# [LEGACY]     )
# [LEGACY]     async def pireps_button(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         await interaction.response.defer(ephemeral=True, thinking=True)
# [LEGACY]         await self.cog.handle_pireps_click(interaction)
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="🎟️ My Tickets",
# [LEGACY]         style=discord.ButtonStyle.secondary,
# [LEGACY]         custom_id="xmas_board:my_tickets",
# [LEGACY]     )
# [LEGACY]     async def my_tickets_button(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         await interaction.response.defer(ephemeral=True, thinking=True)
# [LEGACY]         await self.cog.handle_my_tickets_click(interaction)
# [LEGACY] 
# [LEGACY]     @discord.ui.button(
# [LEGACY]         label="📋 My Dispatches",
# [LEGACY]         style=discord.ButtonStyle.secondary,
# [LEGACY]         custom_id="xmas_board:my_dispatches",
# [LEGACY]     )
# [LEGACY]     async def my_dispatches_button(self, interaction: discord.Interaction, button: discord.ui.Button):
# [LEGACY]         await interaction.response.defer(ephemeral=True, thinking=True)
# [LEGACY]         await self.cog.handle_my_dispatches_click(interaction)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class ChristmasOperationsCog(commands.Cog):
# [LEGACY]     """Live Board, Dispatch Flow, `📝 PIREPs`, `/xmas-admin`, and 2-min sync loop."""
# [LEGACY] 
# [LEGACY]     xmas_admin = app_commands.Group(
# [LEGACY]         name="xmas-admin",
# [LEGACY]         description="Admin controls for QRV Christmas Operations 2026",
# [LEGACY]         default_permissions=discord.Permissions(administrator=True),
# [LEGACY]     )
# [LEGACY] 
# [LEGACY]     def __init__(self, bot: commands.Bot):
# [LEGACY]         self.bot = bot
# [LEGACY]         self._table_ensured = False
# [LEGACY]         self.board_message: Optional[discord.Message] = None
# [LEGACY]         try:
# [LEGACY]             self.log_channel_id: Optional[int] = int(os.getenv("CANDY_LOGS_CHANNEL_ID", "0") or 0) or None
# [LEGACY]         except ValueError:
# [LEGACY]             self.log_channel_id = None
# [LEGACY] 
# [LEGACY]         self.persistent_view = ChristmasLiveBoardView(self)
# [LEGACY]         self.bot.add_view(self.persistent_view)
# [LEGACY]         self.sync_loop.start()
# [LEGACY] 
# [LEGACY]     def cog_unload(self):
# [LEGACY]         self.sync_loop.cancel()
# [LEGACY] 
# [LEGACY]     async def _ensure_table_once(self) -> None:
# [LEGACY]         if self._table_ensured:
# [LEGACY]             return
# [LEGACY]         db = getattr(self.bot, "db_manager", None)
# [LEGACY]         if db is None or getattr(db, "_pool", None) is None:
# [LEGACY]             return
# [LEGACY]         await self.bot.christmas_model.ensure_table()
# [LEGACY]         self._table_ensured = True
# [LEGACY] 
# [LEGACY]     async def post_log_message(self, content: str) -> None:
# [LEGACY]         if not self.log_channel_id:
# [LEGACY]             return
# [LEGACY]         channel = self.bot.get_channel(self.log_channel_id)
# [LEGACY]         if channel is None:
# [LEGACY]             try:
# [LEGACY]                 channel = await self.bot.fetch_channel(self.log_channel_id)
# [LEGACY]             except Exception:
# [LEGACY]                 return
# [LEGACY]         try:
# [LEGACY]             await channel.send(content)
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.warning("Failed posting Christmas log message: %s", exc)
# [LEGACY] 
# [LEGACY]     async def _send_reward_dms(self, dm_notifications: List[Dict[str, Any]]) -> None:
# [LEGACY]         """Send PIREP-Approved v7 Reward Ticket PNG + Ticket balance DM to credited pilots."""
# [LEGACY]         for note in dm_notifications or []:
# [LEGACY]             discord_id = note.get("discord_id")
# [LEGACY]             if not discord_id:
# [LEGACY]                 continue
# [LEGACY]             try:
# [LEGACY]                 user = self.bot.get_user(int(discord_id))
# [LEGACY]                 if user is None:
# [LEGACY]                     user = await self.bot.fetch_user(int(discord_id))
# [LEGACY]                 if user is None:
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 dispatch_code = note["dispatch_code"]
# [LEGACY]                 leg_num = int(note["leg_number"])
# [LEGACY]                 tickets = int(note["tickets_earned"])
# [LEGACY]                 balance = int(note["new_balance"])
# [LEGACY]                 split_note = " *(50/50 dual-pilot split)*" if note.get("dual_pilot") else ""
# [LEGACY] 
# [LEGACY]                 embed = discord.Embed(
# [LEGACY]                     title=f"🎄 PIREP Approved · {dispatch_code} Leg {leg_num}",
# [LEGACY]                     description=(
# [LEGACY]                         f"Thanks for flying Qatar Virtual Christmas Operations 2026!\n\n"
# [LEGACY]                         f"**Route:** `{note['origin_icao']}` ({note['origin_city']}) → "
# [LEGACY]                         f"`{note['destination_icao']}` ({note['destination_city']})\n"
# [LEGACY]                         f"**Flight:** `{note['flight_number']}` • **PIREP:** `#{note['pirep_id']}`\n"
# [LEGACY]                         f"**Reward Credited:** **+{tickets:,} ChristmasTickets**{split_note}\n"
# [LEGACY]                         f"**Total Balance:** **{balance:,} ChristmasTickets**\n\n"
# [LEGACY]                         "*Can be exchanged for Cookies once the Christmas Shop deploys!*"
# [LEGACY]                     ),
# [LEGACY]                     color=0x1E7E34,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 files: List[discord.File] = []
# [LEGACY]                 png_bytes = note.get("png_bytes")
# [LEGACY]                 if png_bytes:
# [LEGACY]                     fname = f"christmas_ticket_{dispatch_code}_L{leg_num}.png"
# [LEGACY]                     files.append(discord.File(io.BytesIO(png_bytes), filename=fname))
# [LEGACY]                     embed.set_image(url=f"attachment://{fname}")
# [LEGACY] 
# [LEGACY]                 await user.send(
# [LEGACY]                     content=(
# [LEGACY]                         f"🎟️ Thanks for flying! Here are **+{tickets:,} ChristmasTickets** "
# [LEGACY]                         "*(exchangeable in the Shop for Cookies once deployed)*."
# [LEGACY]                     ),
# [LEGACY]                     embed=embed,
# [LEGACY]                     files=files,
# [LEGACY]                 )
# [LEGACY]             except (discord.Forbidden, discord.HTTPException) as exc:
# [LEGACY]                 log.info(
# [LEGACY]                     "Could not DM Christmas Reward Ticket to Discord ID %s (%s): %s",
# [LEGACY]                     discord_id,
# [LEGACY]                     note.get("dispatch_code"),
# [LEGACY]                     exc,
# [LEGACY]                 )
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception(
# [LEGACY]                     "Unexpected error sending Christmas Reward Ticket DM to Discord ID %s",
# [LEGACY]                     discord_id,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]     def _build_board_embed(self, summary: Dict[str, Any]) -> discord.Embed:
# [LEGACY]         cfg = self.bot.christmas_service.load_config()
# [LEGACY]         branding = cfg.get("ui_branding") or {}
# [LEGACY]         title = str(
# [LEGACY]             branding.get("board_title")
# [LEGACY]             or "<:Christmas:1453377550716895463> QATAR VIRTUAL | CHRISTMAS OPERATIONS 2026"
# [LEGACY]         )
# [LEGACY]         color = _parse_hex_color(branding.get("board_color_hex"), 0x8A1538)
# [LEGACY]         bar_emojis = branding.get("bar_emojis")
# [LEGACY]         has_custom_bar = isinstance(bar_emojis, dict) and any(bar_emojis.values())
# [LEGACY]         hub = str(cfg.get("hub_icao") or "OTHH").strip().upper()
# [LEGACY]         target = int(summary.get("target_pax") or cfg.get("target_pax") or 0)
# [LEGACY]         east_collected = int(summary.get("east_collected") or 0)
# [LEGACY]         east_reserved = int(summary.get("east_reserved") or 0)
# [LEGACY]         east_available = int(summary.get("east_available") or 0)
# [LEGACY]         othh_pool = int(summary.get("othh_pool") or 0)
# [LEGACY]         othh_reserved = int(summary.get("othh_reserved") or 0)
# [LEGACY]         othh_available = int(summary.get("othh_available") or 0)
# [LEGACY]         west_delivered = int(summary.get("west_delivered") or 0)
# [LEGACY] 
# [LEGACY]         overall_pct = (west_delivered / target * 100.0) if target > 0 else 0.0
# [LEGACY]         east_pct = (east_collected / target * 100.0) if target > 0 else 0.0
# [LEGACY]         remaining_pax = max(0, target - west_delivered)
# [LEGACY] 
# [LEGACY]         def _fmt_bar(pct: float) -> str:
# [LEGACY]             raw = _progress_bar(pct, length=12, emojis=bar_emojis if has_custom_bar else None)
# [LEGACY]             return raw if has_custom_bar else f"`{raw}`"
# [LEGACY] 
# [LEGACY]         embed = discord.Embed(
# [LEGACY]             title=title,
# [LEGACY]             description=(
# [LEGACY]                 "🎅 **CHRISTMAS OPERATIONS 2026** 🎄\n"
# [LEGACY]                 f"East Collection → Doha (`{hub}`) → West Delivery\n"
# [LEGACY]                 "Dispatch below; click **📝 PIREPs** after landing to file each leg."
# [LEGACY]             ),
# [LEGACY]             color=color,
# [LEGACY]         )
# [LEGACY]         if branding.get("board_banner_url") or branding.get("banner_url"):
# [LEGACY]             embed.set_image(url=branding.get("board_banner_url") or branding.get("banner_url"))
# [LEGACY]         if branding.get("board_thumbnail_url"):
# [LEGACY]             embed.set_thumbnail(url=branding["board_thumbnail_url"])
# [LEGACY] 
# [LEGACY]         embed.add_field(
# [LEGACY]             name="🎯 ✦ West delivery · Overall goal",
# [LEGACY]             value=(
# [LEGACY]                 f"**{west_delivered:,} / {target:,} PAX delivered** · **{overall_pct:.1f}%**\n"
# [LEGACY]                 f"{_fmt_bar(overall_pct)}\n"
# [LEGACY]                 f"**{remaining_pax:,} PAX** remaining to the target"
# [LEGACY]             ),
# [LEGACY]             inline=False,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         embed.add_field(
# [LEGACY]             name="🎄 Collection & transfer",
# [LEGACY]             value=(
# [LEGACY]                 f"**East collection → {hub}**\n"
# [LEGACY]                 f"{_fmt_bar(east_pct)} **{east_pct:.1f}%** · **{east_collected:,} PAX** collected\n"
# [LEGACY]                 f"Allocated, not yet credited: **{east_reserved:,} PAX**\n"
# [LEGACY]                 f"Available to collect: **{east_available:,} PAX**\n\n"
# [LEGACY]                 f"**{hub} transfer pool**\n"
# [LEGACY]                 f"**{othh_available:,} PAX** available for West dispatch\n"
# [LEGACY]                 f"At hub: **{othh_pool:,} PAX** · Reserved outbound: **{othh_reserved:,} PAX**"
# [LEGACY]             ),
# [LEGACY]             inline=False,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         ticket_rate = int(cfg.get("ticket_per_pax") or 1)
# [LEGACY]         ticket_unit = "ChristmasTicket" if ticket_rate == 1 else "ChristmasTickets"
# [LEGACY]         multiplier_label = self.bot.christmas_service.get_christmas_multiplier()["multiplier_label"]
# [LEGACY]         embed.add_field(
# [LEGACY]             name="🎟️ Passenger rewards · 🍪",
# [LEGACY]             value=(
# [LEGACY]                 f"**{ticket_rate:,} {ticket_unit} per passenger** · credited after PIREP approval\n"
# [LEGACY]                 f"CrewCenter multiplier: **{multiplier_label}** · dual-crew ticket rewards are split evenly\n"
# [LEGACY]                 "Empty positioning and return legs earn no passenger tickets."
# [LEGACY]             ),
# [LEGACY]             inline=False,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
# [LEGACY]         embed.set_footer(text=f"Qatar Virtual · Christmas Operations 2026 · 🎄 Updated {now_utc}")
# [LEGACY]         return embed
# [LEGACY] 
# [LEGACY]     async def refresh_live_board(self) -> Optional[discord.Message]:
# [LEGACY]         """Find or create the pinned Live Operations Board and update its embed."""
# [LEGACY]         cfg = self.bot.christmas_service.load_config()
# [LEGACY]         channel_id = int(cfg.get("live_board_channel_id") or 0)
# [LEGACY]         if not channel_id:
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         channel = self.bot.get_channel(channel_id)
# [LEGACY]         if channel is None:
# [LEGACY]             try:
# [LEGACY]                 channel = await self.bot.fetch_channel(channel_id)
# [LEGACY]             except Exception as exc:
# [LEGACY]                 log.warning("Could not resolve Christmas board channel %s: %s", channel_id, exc)
# [LEGACY]                 return None
# [LEGACY] 
# [LEGACY]         board_title = str((cfg.get("ui_branding") or {}).get("board_title") or "⚡ CHRISTMAS OPS 2026 // COMMAND BOARD")
# [LEGACY]         if self.board_message is None:
# [LEGACY]             try:
# [LEGACY]                 for msg in await channel.pins():
# [LEGACY]                     if msg.author == self.bot.user and msg.embeds:
# [LEGACY]                         t = (msg.embeds[0].title or "").upper()
# [LEGACY]                         if t == board_title.upper() or "CHRISTMAS" in t or "COMMAND BOARD" in t:
# [LEGACY]                             self.board_message = msg
# [LEGACY]                             break
# [LEGACY]             except Exception as exc:
# [LEGACY]                 log.warning("Could not scan pins in channel %s: %s", channel_id, exc)
# [LEGACY] 
# [LEGACY]         summary = await self.bot.christmas_service.get_pool_summary()
# [LEGACY]         embed = self._build_board_embed(summary)
# [LEGACY] 
# [LEGACY]         if self.board_message is not None:
# [LEGACY]             try:
# [LEGACY]                 await self.board_message.edit(embed=embed, view=self.persistent_view)
# [LEGACY]                 return self.board_message
# [LEGACY]             except discord.NotFound:
# [LEGACY]                 self.board_message = None
# [LEGACY]             except Exception as exc:
# [LEGACY]                 log.warning("Failed editing Christmas Live Board: %s", exc)
# [LEGACY]                 return self.board_message
# [LEGACY] 
# [LEGACY]         msg = await channel.send(embed=embed, view=self.persistent_view)
# [LEGACY]         try:
# [LEGACY]             await msg.pin()
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.warning("Could not pin Christmas Live Board message: %s", exc)
# [LEGACY]         self.board_message = msg
# [LEGACY]         return msg
# [LEGACY] 
# [LEGACY]     async def _dispatch_sync_outputs(
# [LEGACY]         self,
# [LEGACY]         summary: Dict[str, Any],
# [LEGACY]         *,
# [LEGACY]         refresh_if_unpinned: bool = False,
# [LEGACY]     ) -> None:
# [LEGACY]         """Deliver channel logs, Reward Ticket DMs, and Live Board refreshes."""
# [LEGACY]         for msg in summary.get("log_events") or []:
# [LEGACY]             await self.post_log_message(msg)
# [LEGACY]         dm_notes = summary.get("dm_notifications") or []
# [LEGACY]         if dm_notes:
# [LEGACY]             await self._send_reward_dms(dm_notes)
# [LEGACY]         if summary.get("board_needs_refresh") or (refresh_if_unpinned and self.board_message is None):
# [LEGACY]             await self.refresh_live_board()
# [LEGACY] 
# [LEGACY]     @tasks.loop(minutes=2)
# [LEGACY]     async def sync_loop(self):
# [LEGACY]         await self.bot.wait_until_ready()
# [LEGACY]         try:
# [LEGACY]             await self._ensure_table_once()
# [LEGACY]             if not self._table_ensured:
# [LEGACY]                 return
# [LEGACY]             summary = await self.bot.christmas_service.run_sync_cycle()
# [LEGACY]             await self._dispatch_sync_outputs(summary, refresh_if_unpinned=True)
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Unhandled error in ChristmasOperationsCog sync_loop")
# [LEGACY] 
# [LEGACY]     async def handle_dispatch_click(self, interaction: discord.Interaction) -> None:
# [LEGACY]         try:
# [LEGACY]             pilot, error = await self.bot.christmas_service.resolve_pilot_by_discord_id(interaction.user.id)
# [LEGACY]             if error or not pilot:
# [LEGACY]                 await interaction.followup.send(f"❌ {error}", ephemeral=True)
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             max_dispatches = int(self.bot.christmas_service.load_config().get("max_active_dispatches_per_pilot") or 2)
# [LEGACY]             active_count = await self.bot.christmas_model.count_active_dispatches_for_pilot(int(pilot["id"]))
# [LEGACY]             if active_count >= max_dispatches:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     f"⛔ You already have **{active_count}/{max_dispatches}** active Christmas dispatches.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             frames, f_err = await self.bot.christmas_service.get_dispatchable_frames_at_hub()
# [LEGACY]             if f_err:
# [LEGACY]                 await interaction.followup.send(f"❌ {f_err}", ephemeral=True)
# [LEGACY]                 return
# [LEGACY]             if not frames:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "No eligible Qatar Airways passenger frames are currently parked & uncrewed at `OTHH`.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title="✈️ Step 1: Select Available Aircraft at OTHH",
# [LEGACY]                 description=f"Found **{len(frames)}** eligible Qatar Airways passenger frame(s) parked at `OTHH`.",
# [LEGACY]                 color=0x8A1538,
# [LEGACY]             )
# [LEGACY]             view = FrameSelectView(self, pilot, interaction.user.id, frames)
# [LEGACY]             await interaction.followup.send(embed=embed, view=view, ephemeral=True)
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.exception("Failed handling Christmas dispatch button for Discord user %s", interaction.user.id)
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 f"❌ Could not load Christmas dispatch right now: {exc}",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def handle_claim_open_click(self, interaction: discord.Interaction) -> None:
# [LEGACY]         try:
# [LEGACY]             pilot, error = await self.bot.christmas_service.resolve_pilot_by_discord_id(interaction.user.id)
# [LEGACY]             if error or not pilot:
# [LEGACY]                 await interaction.followup.send(f"❌ {error}", ephemeral=True)
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             max_dispatches = int(self.bot.christmas_service.load_config().get("max_active_dispatches_per_pilot") or 2)
# [LEGACY]             active_count = await self.bot.christmas_model.count_active_dispatches_for_pilot(int(pilot["id"]))
# [LEGACY]             if active_count >= max_dispatches:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     f"⛔ You already have **{active_count}/{max_dispatches}** active Christmas dispatches.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             open_legs = await self.bot.christmas_model.get_open_return_legs()
# [LEGACY]             if not open_legs:
# [LEGACY]                 await interaction.followup.send("There are currently no open return legs awaiting a pilot.", ephemeral=True)
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             view = OpenReturnSelectView(self, pilot, interaction.user.id, open_legs)
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title="🔄 Claim an Open Christmas Return Leg",
# [LEGACY]                 description="Select an open Leg 2 return flight to `OTHH` below:",
# [LEGACY]                 color=0x1F6FEB,
# [LEGACY]             )
# [LEGACY]             await interaction.followup.send(embed=embed, view=view, ephemeral=True)
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.exception("Failed handling Christmas claim-open button for Discord user %s", interaction.user.id)
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 f"❌ Could not load open return legs right now: {exc}",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def handle_my_tickets_click(self, interaction: discord.Interaction) -> None:
# [LEGACY]         try:
# [LEGACY]             pilot, error = await self.bot.christmas_service.resolve_pilot_by_discord_id(interaction.user.id)
# [LEGACY]             if error or not pilot:
# [LEGACY]                 await interaction.followup.send(f"❌ {error}", ephemeral=True)
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             info = await self.bot.christmas_service.get_pilot_ticket_summary(int(pilot["id"]))
# [LEGACY]             lb_lines = [
# [LEGACY]                 f"`#{i}` **{r['callsign']}** — {int(r['total_balance']):,} Tickets"
# [LEGACY]                 for i, r in enumerate(info["top_holders"], 1)
# [LEGACY]             ] or ["No Tickets earned yet."]
# [LEGACY]             recent_lines = [
# [LEGACY]                 f"• `{int(r['amount']):+}` — {r['reason']}"
# [LEGACY]                 for r in info["recent"]
# [LEGACY]             ] or ["No Ticket transactions yet."]
# [LEGACY] 
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title=f"🎟️ ChristmasTickets · {pilot.get('callsign')}",
# [LEGACY]                 description=f"**Current Balance:** **{info['balance']:,} ChristmasTickets**",
# [LEGACY]                 color=0x8A1538,
# [LEGACY]             )
# [LEGACY]             embed.add_field(name="🏆 Leaderboard (Top 10)", value="\n".join(lb_lines), inline=False)
# [LEGACY]             embed.add_field(name="🧾 Your Recent Activity", value="\n".join(recent_lines), inline=False)
# [LEGACY]             await interaction.followup.send(embed=embed, ephemeral=True)
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.exception("Failed handling Christmas my-tickets button for Discord user %s", interaction.user.id)
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 f"❌ Could not load ChristmasTickets right now: {exc}",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def handle_my_dispatches_click(self, interaction: discord.Interaction) -> None:
# [LEGACY]         try:
# [LEGACY]             pilot, error = await self.bot.christmas_service.resolve_pilot_by_discord_id(interaction.user.id)
# [LEGACY]             if error or not pilot:
# [LEGACY]                 await interaction.followup.send(f"❌ {error}", ephemeral=True)
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             legs = await self.bot.christmas_model.get_active_dispatches_for_pilot(int(pilot["id"]))
# [LEGACY]             if not legs:
# [LEGACY]                 await interaction.followup.send("You have no active Christmas dispatches.", ephemeral=True)
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             lines = []
# [LEGACY]             for leg in legs[:15]:
# [LEGACY]                 pirep_label = f"PIREP #{leg['pirep_id']}" if leg.get("pirep_id") else "Not filed (use `📝 PIREPs`)"
# [LEGACY]                 lines.append(
# [LEGACY]                     f"• **{leg['dispatch_code']} L{leg['leg_number']}** (`{leg['registration']}`) — "
# [LEGACY]                     f"`{leg['origin_icao']} → {leg['destination_icao']}` · "
# [LEGACY]                     f"**{int(leg.get('allocated_pax') or 0):,} PAX** · {leg['status']} · {pirep_label}"
# [LEGACY]                 )
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title=f"📋 Active Christmas Dispatches · {pilot.get('callsign')}",
# [LEGACY]                 description="\n".join(lines),
# [LEGACY]                 color=0x8A1538,
# [LEGACY]             )
# [LEGACY]             await interaction.followup.send(embed=embed, ephemeral=True)
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.exception("Failed handling Christmas my-dispatches button for Discord user %s", interaction.user.id)
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 f"❌ Could not load active Christmas dispatches right now: {exc}",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     async def _start_leg_pirep_flow(
# [LEGACY]         self,
# [LEGACY]         target_message: discord.Message,
# [LEGACY]         caller_pilot: Dict[str, Any],
# [LEGACY]         owner_discord_id: int,
# [LEGACY]         leg: Dict[str, Any],
# [LEGACY]     ) -> None:
# [LEGACY]         service = self.bot.christmas_service
# [LEGACY]         leg = await service.enrich_leg_with_recovery_copilot(leg)
# [LEGACY] 
# [LEGACY]         # Step 1: Try IF PublicApi v3 aircraft flight history first (mirrors /live_fleet_pirep)
# [LEGACY]         org_ac_id = str(leg.get("if_org_aircraft_id") or "").strip()
# [LEGACY]         if org_ac_id:
# [LEGACY]             try:
# [LEGACY]                 v3_res = await asyncio.wait_for(
# [LEGACY]                     service.fetch_leg_v3_completed_flights(org_ac_id, limit=4, page_size=10),
# [LEGACY]                     timeout=8.0,
# [LEGACY]                 )
# [LEGACY]             except asyncio.TimeoutError:
# [LEGACY]                 v3_res = {"success": False, "flights": [], "error": "Timed out"}
# [LEGACY]             if v3_res.get("success") and v3_res.get("flights"):
# [LEGACY]                 sel_view = ChristmasFlightSelectionView(
# [LEGACY]                     self,
# [LEGACY]                     caller_pilot,
# [LEGACY]                     owner_discord_id,
# [LEGACY]                     leg,
# [LEGACY]                     v3_res["flights"],
# [LEGACY]                 )
# [LEGACY]                 await target_message.edit(
# [LEGACY]                     content=f"<@{owner_discord_id}>, please select a flight:",
# [LEGACY]                     embed=sel_view.build_embed(),
# [LEGACY]                     view=sel_view,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]         # Step 2: Fallback to IF API v2 pilot logbook detection, else Manual Entry
# [LEGACY]         cop_discord = None
# [LEGACY]         if leg.get("copilot_discordid") and str(leg.get("copilot_discordid")).isdigit():
# [LEGACY]             cop_discord = int(leg["copilot_discordid"])
# [LEGACY] 
# [LEGACY]         detected = await service.detect_leg_duration(
# [LEGACY]             pilot_discord_id=owner_discord_id,
# [LEGACY]             copilot_discord_id=cop_discord,
# [LEGACY]             origin_icao=leg["origin_icao"],
# [LEGACY]             destination_icao=leg["destination_icao"],
# [LEGACY]         )
# [LEGACY]         total_minutes = detected["total_minutes"] if detected else None
# [LEGACY]         flight_date = (detected.get("date") if detected else None) or datetime.now(timezone.utc).strftime("%Y-%m-%d")
# [LEGACY]         source = "Auto-detected from IF Logbook" if detected else "Not Detected"
# [LEGACY] 
# [LEGACY]         view = CpscConfirmView(
# [LEGACY]             self,
# [LEGACY]             caller_pilot,
# [LEGACY]             owner_discord_id,
# [LEGACY]             leg,
# [LEGACY]             total_minutes,
# [LEGACY]             source,
# [LEGACY]             None,
# [LEGACY]             flight_date=flight_date,
# [LEGACY]         )
# [LEGACY]         await target_message.edit(
# [LEGACY]             content=f"<@{owner_discord_id}>",
# [LEGACY]             embed=view.build_embed(),
# [LEGACY]             view=view,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     async def handle_pireps_click(self, interaction: discord.Interaction) -> None:
# [LEGACY]         try:
# [LEGACY]             service = self.bot.christmas_service
# [LEGACY]             caller_pilot, err = await service.resolve_pilot_by_discord_id(interaction.user.id)
# [LEGACY]             if err or not caller_pilot:
# [LEGACY]                 await interaction.followup.send(f"❌ {err}", ephemeral=True)
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             unfiled = await self.bot.christmas_model.get_unfiled_legs_for_pilot(int(caller_pilot["id"]))
# [LEGACY]             if not unfiled:
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     "You have no unfiled Christmas dispatch legs awaiting a PIREP.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             caller_id = int(caller_pilot["id"])
# [LEGACY]             captain_legs = [
# [LEGACY]                 l for l in unfiled if l.get("pilot_id") is None or int(l["pilot_id"]) == caller_id
# [LEGACY]             ]
# [LEGACY]             if not captain_legs:
# [LEGACY]                 sample = unfiled[0]
# [LEGACY]                 captain_label = sample.get("pilot_callsign") or f"Pilot #{sample.get('pilot_id')}"
# [LEGACY]                 await interaction.followup.send(
# [LEGACY]                     f"ℹ️ You are listed as Co-pilot on `{sample['dispatch_code']}` Leg {sample['leg_number']}. "
# [LEGACY]                     f"Only the Captain (`{captain_label}`) files the PIREP for both crew members.",
# [LEGACY]                     ephemeral=True,
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             cfg = service.load_config()
# [LEGACY]             pirep_channel_id = int(cfg.get("pirep_channel_id") or 1578097344463896636)
# [LEGACY]             pirep_channel = self.bot.get_channel(pirep_channel_id)
# [LEGACY]             if pirep_channel is None:
# [LEGACY]                 try:
# [LEGACY]                     pirep_channel = await self.bot.fetch_channel(pirep_channel_id)
# [LEGACY]                 except Exception as exc:
# [LEGACY]                     log.warning("Could not resolve Christmas PIREP channel %s: %s", pirep_channel_id, exc)
# [LEGACY]                     await interaction.followup.send(
# [LEGACY]                         "❌ Could not access the Christmas PIREP channel. Please contact staff.",
# [LEGACY]                         ephemeral=True,
# [LEGACY]                     )
# [LEGACY]                     return
# [LEGACY] 
# [LEGACY]             starter_msg = await pirep_channel.send(
# [LEGACY]                 f"{interaction.user.mention} 🔄 Fetching your Christmas leg & Infinite Flight history..."
# [LEGACY]             )
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 f"✅ Started your PIREP flow in <#{pirep_channel_id}> → [Jump to message]({starter_msg.jump_url})",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             if len(captain_legs) == 1:
# [LEGACY]                 await self._start_leg_pirep_flow(
# [LEGACY]                     target_message=starter_msg,
# [LEGACY]                     caller_pilot=caller_pilot,
# [LEGACY]                     owner_discord_id=interaction.user.id,
# [LEGACY]                     leg=captain_legs[0],
# [LEGACY]                 )
# [LEGACY]                 return
# [LEGACY] 
# [LEGACY]             leg_view = CpscLegSelectView(self, caller_pilot, interaction.user.id, captain_legs)
# [LEGACY]             embed = discord.Embed(
# [LEGACY]                 title="🎄 Select Christmas Leg for PIREP",
# [LEGACY]                 description="Select which completed/active Christmas leg you want to file a PIREP for:",
# [LEGACY]                 color=0x8A1538,
# [LEGACY]             )
# [LEGACY]             await starter_msg.edit(
# [LEGACY]                 content=f"{interaction.user.mention}, please select your leg:",
# [LEGACY]                 embed=embed,
# [LEGACY]                 view=leg_view,
# [LEGACY]             )
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Unhandled error in Christmas handle_pireps_click")
# [LEGACY]             await interaction.followup.send(
# [LEGACY]                 "❌ An unexpected error occurred while starting your PIREP flow. Please try again.",
# [LEGACY]                 ephemeral=True,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]     @xmas_admin.command(name="refresh_board", description="Create or refresh the Live Operations Board")
# [LEGACY]     async def admin_refresh_board(self, interaction: discord.Interaction):
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY]         await self._ensure_table_once()
# [LEGACY]         msg = await self.refresh_live_board()
# [LEGACY]         if msg:
# [LEGACY]             await interaction.followup.send(f"✅ Live Board updated: {msg.jump_url}", ephemeral=True)
# [LEGACY]         else:
# [LEGACY]             await interaction.followup.send("❌ Could not locate Live Board channel.", ephemeral=True)
# [LEGACY] 
# [LEGACY]     @xmas_admin.command(name="status", description="Show Christmas Ops pool and dispatch summary")
# [LEGACY]     async def admin_status(self, interaction: discord.Interaction):
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY]         await self._ensure_table_once()
# [LEGACY]         summary = await self.bot.christmas_service.get_pool_summary()
# [LEGACY]         embed = self._build_board_embed(summary)
# [LEGACY]         await interaction.followup.send(embed=embed, ephemeral=True)
# [LEGACY] 
# [LEGACY]     @xmas_admin.command(name="sync_now", description="Run the Christmas Ops sync & PIREP poller immediately")
# [LEGACY]     async def admin_sync_now(self, interaction: discord.Interaction):
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY]         await self._ensure_table_once()
# [LEGACY]         summary = await self.bot.christmas_service.run_sync_cycle()
# [LEGACY]         await self._dispatch_sync_outputs(summary, refresh_if_unpinned=False)
# [LEGACY]         dm_count = len(summary.get("dm_notifications") or [])
# [LEGACY]         await interaction.followup.send(
# [LEGACY]             f"✅ Sync complete — Arrived: {summary['arrived_updated']}, "
# [LEGACY]             f"Cancelled: {summary['cancelled_dispatches']}, "
# [LEGACY]             f"Reopened: {summary['reopened_legs']}, "
# [LEGACY]             f"PIREPs Approved: {summary['approved_legs']}, "
# [LEGACY]             f"PIREPs Rejected: {summary['rejected_legs']}, "
# [LEGACY]             f"Reward DMs: {dm_count}.",
# [LEGACY]             ephemeral=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     @xmas_admin.command(name="cancel_dispatch", description="Cancel a Christmas dispatch and free reserved PAX")
# [LEGACY]     @app_commands.describe(dispatch_code="Dispatch code e.g. XMAS-0001")
# [LEGACY]     async def admin_cancel_dispatch(self, interaction: discord.Interaction, dispatch_code: str):
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY]         res = await self.bot.christmas_service.admin_cancel_dispatch(dispatch_code)
# [LEGACY]         if not res.get("ok"):
# [LEGACY]             await interaction.followup.send(f"❌ {res.get('error')}", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         await self.post_log_message(
# [LEGACY]             f"🛑 **Admin Cancelled Dispatch:** `{res['dispatch_code']}` by {interaction.user.mention}"
# [LEGACY]         )
# [LEGACY]         await self.refresh_live_board()
# [LEGACY]         await interaction.followup.send(
# [LEGACY]             f"✅ Cancelled `{res['dispatch_code']}` ({res['cancelled_rows']} row(s) updated).",
# [LEGACY]             ephemeral=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]     @xmas_admin.command(name="adjust_tickets", description="Add or remove ChristmasTickets for a pilot")
# [LEGACY]     @app_commands.describe(
# [LEGACY]         pilot="Target Discord member",
# [LEGACY]         amount="Positive to add, negative to deduct",
# [LEGACY]         reason="Reason for adjustment",
# [LEGACY]     )
# [LEGACY]     async def admin_adjust_tickets(
# [LEGACY]         self,
# [LEGACY]         interaction: discord.Interaction,
# [LEGACY]         pilot: discord.Member,
# [LEGACY]         amount: int,
# [LEGACY]         reason: str,
# [LEGACY]     ):
# [LEGACY]         await interaction.response.defer(ephemeral=True)
# [LEGACY]         if amount == 0:
# [LEGACY]             await interaction.followup.send("❌ Amount cannot be 0.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         pilot_row, err = await self.bot.christmas_service.resolve_pilot_by_discord_id(pilot.id)
# [LEGACY]         if err or not pilot_row:
# [LEGACY]             await interaction.followup.send(f"❌ {err}", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         ok = await self.bot.christmas_service.admin_adjust_tickets(
# [LEGACY]             int(pilot_row["id"]),
# [LEGACY]             amount,
# [LEGACY]             f"Admin ({interaction.user.display_name}): {reason}",
# [LEGACY]         )
# [LEGACY]         if not ok:
# [LEGACY]             await interaction.followup.send("❌ Failed saving Ticket adjustment.", ephemeral=True)
# [LEGACY]             return
# [LEGACY]         await self.post_log_message(
# [LEGACY]             f"🎟️ **Admin Ticket Adjustment:** `{pilot_row['callsign']}` `{amount:+}` Tickets — {reason} (by {interaction.user.mention})"
# [LEGACY]         )
# [LEGACY]         await self.refresh_live_board()
# [LEGACY]         await interaction.followup.send(
# [LEGACY]             f"✅ Applied `{amount:+}` ChristmasTickets to `{pilot_row['callsign']}`.",
# [LEGACY]             ephemeral=True,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def setup(bot: commands.Bot):
# [LEGACY]     await bot.add_cog(ChristmasOperationsCog(bot))
# [LEGACY] 
