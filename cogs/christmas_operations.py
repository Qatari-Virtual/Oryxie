"""Discord presentation layer for QRV Christmas Operations 2026."""

from __future__ import annotations

import asyncio
import io
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

log = logging.getLogger(__name__)

VIEW_TIMEOUT_SECONDS = 300
CHRISTMAS_BOARD_BANNER_FILENAME = "christmas_operations_2026.webp"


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


def _build_christmas_guide_text(cfg: Optional[Dict[str, Any]] = None) -> str:
    """Build the up-to-date Pilot Guide text from the active Christmas config."""
    cfg = cfg or {}
    hub = str(cfg.get("hub_icao") or "OTHH").strip().upper()
    target_pax = int(cfg.get("target_pax") or 8000)
    max_dispatches = int(cfg.get("max_active_dispatches_per_pilot") or 3)
    west_ratio_pct = int(round(float(cfg.get("west_min_pool_ratio") or 0.90) * 100))
    ticket_rate = int(cfg.get("ticket_per_pax") or 1)
    ticket_unit = "Ticket" if ticket_rate == 1 else "Tickets"
    lift_lbl = str(cfg.get("pirep_lift_multiplier_label") or "3x")
    non_lift_lbl = str(cfg.get("pirep_multiplier_label") or "2x")

    return f"""### 🎄 **QRV Christmas Operations 2026 — Pilot Guide**

Welcome to **Christmas Operations 2026**!
This Christmas, **{target_pax:,} passengers** are travelling home from the East to the West, and we **Qatari Virtual Fleet pilots** are flying them through our hub in **Doha (`{hub}`)**:
1. **Collect from the East:** Pilots fly out from `{hub}` to **selected Eastern airports** to pick up passengers and bring them to Doha (`{hub}`).
2. **Wait at {hub} Hub:** Passengers brought in from the East wait in the **`{hub}` Transfer Pool**.
3. **Deliver to the West:** Pilots then fly those passengers from `{hub}` to **selected Western airports** so they make it home for Christmas! *(West dispatches require at least **{west_ratio_pct}%** of your aircraft's capacity available in the `{hub}` pool.)*

> 📍 **Selected Airports & Active Limit:** Only specific chosen Eastern and Western airports are included in this event *(not all QRV routes)*. When you click **`🛫 Dispatch Flight`**, the menu shows eligible aircraft parked at `{hub}` and the airports you can fly to. Pilots can hold up to **{max_dispatches} active dispatches** at a time.

#### 📊 **How the Live Board Works**
- The pinned **Live Board** updates automatically every few minutes and whenever a PIREP is approved.
- It tracks our **{target_pax:,} PAX** goal across the **Airlift Pipeline**:
  - **Overall Airlift Goal** — Total passengers safely delivered to the West out of **{target_pax:,} PAX**.
  - **East → {hub}** — Passengers collected from the East, currently in transit, and still remaining.
  - **{hub} Hub** — Passengers ready in Doha for Westbound flights and seats currently reserved.
  - **West Delivered** — Passengers delivered home and total active dispatches in progress.
- *(Passengers are officially added to the board **only after your PIREP is approved** by staff.)*

#### ✈️ **Which Legs Earn Tickets?**
- **East Operations (Collecting Passengers):**
  - **Leg 1 (`{hub} → East`):** Empty ferry flight to pick up passengers → **No tickets** *(still earns VA flight hours)*.
  - **Leg 2 (`East → {hub}`):** Brings passengers back to Doha → **Earns ChristmasTickets!**
- **West Operations (Delivering Passengers):**
  - **Leg 1 (`{hub} → West`):** Flies passengers from Doha to their destination → **Earns ChristmasTickets!**
  - **Leg 2 (`West → {hub}`):** Empty return flight back to Doha → **No tickets** *(still earns VA flight hours)*.

#### 📌 **Pilot Responsibility & Return Legs**
- When you dispatch a round-trip route, **it is your responsibility to bring the aircraft back to `{hub}`**.
- Need to cancel before takeoff? Use **`🗑️ Remove Dispatch`** to cancel a pre-takeoff dispatch (returning PAX to the pool) or unassign yourself from a claimed Leg 2 return flight.
- If a Leg 2 return flight becomes **OPEN**, any eligible pilot can pick it up using **`🔄 Claim Open Return Leg`** to bring the aircraft back to `{hub}`.

#### 🎟️ **Christmas Tickets**
- You earn **{ticket_rate:,} {ticket_unit} per passenger** you carry on passenger legs *(Leg 2 for East, Leg 1 for West)*.
- Longer flights earn **higher-class tickets**:
  - 🥇 **First Class** *(12+ hr flights)*
  - 🥈 **Business Class** *(6 – 12 hr flights)*
  - 🥉 **Economy Class** *(under 6 hr flights)*
- Flying with a **Co-pilot**? Flight time and passenger tickets are split **50/50** between both of you!

#### 🔘 **What Each Button Does**
- **`🛫 Dispatch Flight`** — Book a 2-leg round trip from `{hub}` (pick your aircraft, East or West, destination, and optional co-pilot). Your flight links will be sent to your **DMs**.
- **`🔄 Claim Open Return Leg`** — Claim an **OPEN** Leg 2 return flight back to `{hub}` from another pilot's dispatch.
- **`📝 PIREPs`** — File your completed Christmas flight for approval (**{lift_lbl}** for active Lift pilots, **{non_lift_lbl}** for Non-Lift pilots).
- **`🎟️ My Tickets`** — Check your First / Business / Economy ticket balances and the leaderboard.
- **`📋 My Dispatches`** — View your active Christmas flights and check if their PIREPs are filed.
- **`🍪 Exchange Tickets`** — Available in the **Christmas Shop** to exchange your Christmas Tickets for Cookies.
- **`🛍️ Shop Purchase History`** — Open the Christmas 2026 Shop and view your Cookie balance and shop purchase history.
- **`🗑️ Remove Dispatch`** — Cancel your pre-takeoff dispatch or unassign a claimed Leg 2 return leg before takeoff.
- **`📖 Guide`** — Opens this guide anytime!

**NOTE:**
- *Remember to keep your Discord **DMs open** so the bot can send your flight briefings and Reward Tickets!*
- *Aircraft not showing in **Dispatch Flight**? Contact **Ayush** for a manual dispatch. If you face any bugs or issues, DM **Ayush** or **Hamza**!*

🎄 **Merry Christmas!**"""


CHRISTMAS_GUIDE_TEXT = _build_christmas_guide_text()


def _split_message_chunks(content: str, limit: int = 1950) -> List[str]:
    """Split text into <= limit char chunks at paragraph/line boundaries."""
    text = str(content or "")
    if len(text) <= limit:
        return [text]

    chunks: List[str] = []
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
    return chunks


async def _send_dm_chunks(user: discord.abc.Messageable, content: str, suppress_embeds: bool = True, limit: int = 1950) -> None:
    """Send a DM, splitting into <= limit char chunks so briefings never hit Discord's 2000-char cap."""
    for chunk in _split_message_chunks(content, limit=limit):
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

        await interaction.response.defer()
        copilot, error = await self.parent_view.cog.bot.christmas_service.resolve_copilot_by_callsign(
            self.callsign.value
        )
        if error or not copilot:
            await interaction.followup.send(f"❌ {error or 'Co-pilot lookup failed.'}", ephemeral=True)
            return
        if int(copilot["id"]) == int(self.parent_view.pilot["id"]):
            await interaction.followup.send("❌ You cannot assign yourself as co-pilot.", ephemeral=True)
            return

        self.parent_view.copilot = copilot
        self.parent_view._refresh_buttons()
        await interaction.edit_original_response(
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

        await interaction.response.defer()
        ok, err = await self.cog.bot.christmas_service.check_frame_schedule_availability(
            frame["if_org_aircraft_id"],
            frame["registration"],
        )
        if not ok:
            await interaction.followup.send(f"❌ {err}", ephemeral=True)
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
        await interaction.edit_original_response(content=None, embed=embed, view=view)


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
        try:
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
        except Exception as exc:
            log.exception("Failed claiming open return leg for Discord user %s", interaction.user.id)
            await interaction.edit_original_response(
                content=f"❌ Could not claim return leg right now: {exc}",
                embed=None,
                view=None,
            )


class RemoveDispatchSelectView(discord.ui.View):
    def __init__(
        self,
        cog: "ChristmasOperationsCog",
        pilot: Dict[str, Any],
        owner_discord_id: int,
        dispatches: List[Dict[str, Any]],
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.pilot = pilot
        self.owner_discord_id = owner_discord_id
        options = []
        for d in dispatches[:25]:
            code = str(d["dispatch_code"])
            reg = str(d["registration"])
            route = str(d["route_label"])
            role_note = str(d["role_note"])
            options.append(
                discord.SelectOption(
                    label=f"{code} · {reg} ({route})"[:100],
                    value=code,
                    description=role_note[:100],
                )
            )
        select = discord.ui.Select(
            placeholder="Select a dispatch to remove...",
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
        dispatch_code = interaction.data["values"][0]
        res = await self.cog.bot.christmas_service.remove_pilot_dispatch(self.pilot, dispatch_code)
        if not res.get("ok"):
            await interaction.edit_original_response(content=f"❌ {res.get('error')}", embed=None, view=None)
            return

        action = res.get("action")
        code = res["dispatch_code"]
        reg = res.get("registration", "")
        orig = res.get("origin_icao", "")
        dest = res.get("destination_icao", "")
        pilot_callsign = self.pilot.get("callsign") or self.pilot.get("name") or "Pilot"

        if action == "dispatch_cancelled":
            title = f"🗑️ Dispatch Removed · {code}"
            desc = (
                f"**Airframe:** `{reg}`\n"
                f"**Route:** `{orig} ↔ {dest}`\n\n"
                "Your Infinite Flight Live schedules and crew assignments have been deleted, "
                "and reserved PAX have been released back to the pool."
            )
            log_msg = (
                f"🗑️ **Dispatch Removed by Pilot:** `{code}` by `{pilot_callsign}` "
                f"(`{reg}` {orig} ↔ {dest})"
            )
        elif action == "return_leg_reopened":
            title = f"🔄 Return Leg Removed · {code} L2"
            desc = (
                f"**Airframe:** `{reg}`\n"
                f"**Route:** `{orig} → {dest}` (Leg 2)\n\n"
                "Your crew assignment has been removed on Infinite Flight Live, and Leg 2 is now **OPEN** "
                "for another pilot to claim."
            )
            log_msg = (
                f"🔄 **Return Leg Unassigned by Pilot:** `{code}` Leg 2 by `{pilot_callsign}` "
                f"(`{reg}` {orig} → {dest}) — now **OPEN**"
            )
        else:
            title = f"👥 Co-pilot Assignment Removed · {code}"
            desc = (
                f"**Airframe:** `{reg}`\n\n"
                "You have been removed as co-pilot from this dispatch on Infinite Flight Live."
            )
            log_msg = f"👥 **Co-pilot Removed Self:** `{code}` by `{pilot_callsign}` (`{reg}`)"

        embed = discord.Embed(title=title, description=desc, color=0xE67E22)
        await interaction.edit_original_response(content=None, embed=embed, view=None)
        await self.cog.post_log_message(log_msg)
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
        non_lift_lbl = service.get_christmas_multiplier(has_active_lift=False)["multiplier_label"]
        lift_lbl = service.get_christmas_multiplier(has_active_lift=True)["multiplier_label"]
        copilot_line = f"`{cop_callsign}`" if cop_callsign else "None (Solo · 100% hours)"
        embed = discord.Embed(
            title="🎄 Confirm Christmas PIREP",
            description=(
                f"**Flight Number:** `{flight_num}`\n"
                f"**Route:** `{self.leg['origin_icao']} → {self.leg['destination_icao']}` (Leg {self.leg['leg_number']})\n"
                f"**Flight Date (UTC):** `{self.flight_date}`\n"
                f"**Duration:** {dur_text}\n"
                f"**Co-Pilot:** {copilot_line}\n"
                f"**CrewCenter Aircraft ID:** `11` • **Multiplier:** **{lift_lbl}** *(Lift)* / **{non_lift_lbl}** *(Non-Lift)*\n"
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
        await interaction.response.defer()
        pilot_row, err = await self.cog.bot.christmas_service.resolve_pilot_by_discord_id(chosen.id)
        if err or not pilot_row:
            await interaction.followup.send(f"❌ Co-pilot error: {err or 'Pilot not found.'}", ephemeral=True)
            return
        self.copilot_override = pilot_row
        self.clear_copilot = False
        self._refresh_buttons()
        await interaction.message.edit(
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


class TicketExchangeModal(discord.ui.Modal):
    def __init__(
        self,
        parent_view: "TicketExchangeView",
        ticket_class: str,
        class_label: str,
        max_tickets: int,
    ):
        super().__init__(title=f"Exchange {class_label} Tickets")
        self.parent_view = parent_view
        self.ticket_class = ticket_class
        self.class_label = class_label
        self.max_tickets = max_tickets
        self.amount_input = discord.ui.TextInput(
            label=f"Tickets to exchange (max {max_tickets:,})",
            placeholder=f"Enter 1–{max_tickets} or 'all'",
            default=str(max_tickets),
            required=True,
            max_length=16,
        )
        self.add_item(self.amount_input)

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.amount_input.value or "").strip().lower()
        if raw == "all":
            qty = self.max_tickets
        else:
            try:
                qty = int(raw)
            except ValueError:
                await interaction.response.send_message("❌ Please enter a valid whole number or `all`.", ephemeral=True)
                return

        if qty <= 0 or qty > self.max_tickets:
            await interaction.response.send_message(
                f"❌ Enter an amount between `1` and `{self.max_tickets:,}`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        svc = self.parent_view.bot.christmas_service
        res = await svc.exchange_tickets_to_cookies(
            int(self.parent_view.pilot["id"]),
            qty,
            ticket_class=self.ticket_class,
        )
        if not res.get("ok"):
            await interaction.followup.send(f"❌ {res.get('error') or 'Exchange failed.'}", ephemeral=True)
            return

        try:
            xmas_cog = self.parent_view.xmas_cog or self.parent_view.bot.get_cog("ChristmasOperationsCog")
            if xmas_cog is not None:
                await xmas_cog.post_log_message(
                    f"🍪 **Ticket Exchange:** `{self.parent_view.pilot.get('callsign')}` exchanged "
                    f"**{res['tickets_exchanged']:,} {self.class_label}** → **+{res['cookies_awarded']:,} Cookies**"
                )
        except Exception:
            log.exception("Failed posting Ticket Exchange to Christmas log channel")

        try:
            if self.parent_view.shop_cog is not None and self.parent_view.shop_name:
                await self.parent_view.shop_cog.log_exchange_to_thread(
                    interaction.guild,
                    interaction.user,
                    self.parent_view.shop_name,
                    self.parent_view.pilot,
                    self.class_label,
                    res["tickets_exchanged"],
                    res["cookies_awarded"],
                )
        except Exception:
            log.exception("Failed posting Ticket Exchange to Shop log thread")

        refreshed = await self.parent_view.refresh_summary()
        await interaction.followup.send(
            content=(
                f"✅ **Exchange Successful!** Exchanged **{res['tickets_exchanged']:,} {self.class_label} Tickets** → "
                f"🍪 **+{res['cookies_awarded']:,} Cookies** added!\n"
                f"**New Cookie Balance:** 🍪 **{refreshed['cookie_balance']:,} Cookies**"
            ),
            embed=refreshed["embed"],
            ephemeral=True,
        )


class TicketExchangeView(discord.ui.View):
    def __init__(
        self,
        bot: commands.Bot,
        pilot: Dict[str, Any],
        owner_discord_id: int,
        balances: Dict[str, int],
        cookie_balance: int,
        *,
        xmas_cog: Optional["ChristmasOperationsCog"] = None,
        shop_cog: Optional[Any] = None,
        shop_name: Optional[str] = None,
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.bot = bot
        self.pilot = pilot
        self.owner_discord_id = owner_discord_id
        self.balances = balances
        self.cookie_balance = cookie_balance
        self.xmas_cog = xmas_cog
        self.shop_cog = shop_cog
        self.shop_name = shop_name
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.first_btn.disabled = int(self.balances.get("FIRST", 0)) <= 0
        self.biz_btn.disabled = int(self.balances.get("BUSINESS", 0)) <= 0
        self.eco_btn.disabled = int(self.balances.get("ECONOMY", 0)) <= 0

    def build_embed(self) -> discord.Embed:
        f_bal = int(self.balances.get("FIRST", 0))
        b_bal = int(self.balances.get("BUSINESS", 0))
        e_bal = int(self.balances.get("ECONOMY", 0))
        return discord.Embed(
            title=f"🍪 Ticket → Cookie Exchanger · {self.pilot.get('callsign')}",
            description=(
                "Select a ticket class below to exchange your Christmas Tickets into **Cookies** for the Shop:\n\n"
                f"🥇 **First Class** *(3:1)*: **{f_bal:,}** Tickets\n"
                f"🥈 **Business Class** *(2:1)*: **{b_bal:,}** Tickets\n"
                f"🥉 **Economy Class** *(1:1)*: **{e_bal:,}** Tickets\n\n"
                f"**Your Cookie Balance:** 🍪 **{self.cookie_balance:,} Cookies**"
            ),
            color=0x8A1538,
        )

    async def refresh_summary(self) -> Dict[str, Any]:
        svc = self.bot.christmas_service
        pid = int(self.pilot["id"])
        info = await svc.get_pilot_ticket_summary(pid)
        cookie_bal = await self.bot.event_transaction_model.get_strict_balance(
            pid,
            event_name=svc._event_name(),
            currency_name=svc._cookie_currency(),
        )
        self.balances = {
            "FIRST": int(info.get("first_balance") or 0),
            "BUSINESS": int(info.get("business_balance") or 0),
            "ECONOMY": int(info.get("economy_balance") or 0),
        }
        self.cookie_balance = int(cookie_bal or 0)
        self._sync_buttons()
        return {"cookie_balance": self.cookie_balance, "embed": self.build_embed()}

    async def _open_modal(self, interaction: discord.Interaction, cls_key: str, label: str) -> None:
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message("Only the requesting pilot can use this exchanger.", ephemeral=True)
            return
        max_t = int(self.balances.get(cls_key, 0))
        if max_t <= 0:
            await interaction.response.send_message(f"You have no {label} Tickets to exchange.", ephemeral=True)
            return
        await interaction.response.send_modal(TicketExchangeModal(self, cls_key, label, max_t))

    @discord.ui.button(label="🥇 Exchange First (3:1)", style=discord.ButtonStyle.primary)
    async def first_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._open_modal(interaction, "FIRST", "First Class")

    @discord.ui.button(label="🥈 Exchange Business (2:1)", style=discord.ButtonStyle.primary)
    async def biz_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._open_modal(interaction, "BUSINESS", "Business Class")

    @discord.ui.button(label="🥉 Exchange Economy (1:1)", style=discord.ButtonStyle.secondary)
    async def eco_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._open_modal(interaction, "ECONOMY", "Economy Class")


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
        label="📖 Guide",
        style=discord.ButtonStyle.secondary,
        custom_id="xmas_board:guide",
    )
    async def guide_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_guide_click(interaction)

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

    @discord.ui.button(
        label="🗑️ Remove Dispatch",
        style=discord.ButtonStyle.danger,
        custom_id="xmas_board:remove_dispatch",
        row=1,
    )
    async def remove_dispatch_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_remove_dispatch_click(interaction)

    @discord.ui.button(
        label="🛍️ Shop Purchase History",
        style=discord.ButtonStyle.secondary,
        custom_id="xmas_board:shop",
        row=1,
    )
    async def shop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_shop_click(interaction)


class ChristmasOperationsCog(commands.Cog):
    """Live Board, Dispatch Flow, `📝 PIREPs`, `/xmas-admin`, and 2-min sync loop."""

    xmas_admin = app_commands.Group(
        name="xmas-admin",
        description="Admin controls for QRV Christmas Operations 2026",
        default_permissions=discord.Permissions(administrator=True),
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._table_ensured = False
        self.board_message: Optional[discord.Message] = None
        try:
            self.log_channel_id: Optional[int] = int(os.getenv("CANDY_LOGS_CHANNEL_ID", "0") or 0) or None
        except ValueError:
            self.log_channel_id = None

        self.persistent_view = ChristmasLiveBoardView(self)
        self.bot.add_view(self.persistent_view)
        self.sync_loop.start()

    def cog_unload(self):
        self.sync_loop.cancel()

    async def _ensure_table_once(self) -> None:
        if self._table_ensured:
            return
        db = getattr(self.bot, "db_manager", None)
        if db is None or getattr(db, "_pool", None) is None:
            return
        await self.bot.christmas_model.ensure_table()
        self._table_ensured = True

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
                cls_label = note.get("ticket_class_label") or "Economy Class"
                split_note = " *(50/50 dual-pilot split)*" if note.get("dual_pilot") else ""

                files: List[discord.File] = []
                png_bytes = note.get("png_bytes")
                if png_bytes:
                    fname = f"christmas_ticket_{dispatch_code}_L{leg_num}.png"
                    files.append(discord.File(io.BytesIO(png_bytes), filename=fname))

                dm_text = (
                    f"🎄 **PIREP Approved · {dispatch_code} Leg {leg_num}**\n"
                    "Thanks for flying Qatar Virtual Christmas Operations 2026!\n\n"
                    f"**Route:** `{note['origin_icao']}` ({note['origin_city']}) → "
                    f"`{note['destination_icao']}` ({note['destination_city']})\n"
                    f"**Flight:** `{note['flight_number']}` • **PIREP:** `#{note['pirep_id']}`\n"
                    f"**Cabin Class:** **{cls_label}**\n"
                    f"**Reward Credited:** **+{tickets:,} {cls_label} Tickets**{split_note}\n"
                    f"**Total Balance:** **{balance:,} Tickets**"
                )

                await user.send(
                    content=dm_text,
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
            or "🎄 QATAR VIRTUAL | CHRISTMAS OPERATIONS 2026"
        )
        color = _parse_hex_color(branding.get("board_color_hex"), 0x8A1538)
        bar_emojis = branding.get("bar_emojis")
        has_custom_bar = isinstance(bar_emojis, dict) and any(bar_emojis.values())
        hub = str(cfg.get("hub_icao") or "OTHH").strip().upper()
        target = int(summary.get("target_pax") or cfg.get("target_pax") or 5000)
        east_collected = int(summary.get("east_collected") or 0)
        east_reserved = int(summary.get("east_reserved") or 0)
        east_available = int(summary.get("east_available") or 0)
        othh_pool = int(summary.get("othh_pool") or 0)
        othh_reserved = int(summary.get("othh_reserved") or 0)
        othh_available = int(summary.get("othh_available") or 0)
        west_delivered = int(summary.get("west_delivered") or 0)
        active_dispatches = int(summary.get("active_dispatches") or 0)

        overall_pct = (west_delivered / target * 100.0) if target > 0 else 0.0

        def _fmt_bar(pct: float) -> str:
            raw = _progress_bar(pct, length=12, emojis=bar_emojis if has_custom_bar else None)
            return raw if has_custom_bar else f"`{raw}`"

        embed = discord.Embed(
            title=title,
            description=(
                f"✈️ Holiday Airlift (`East → {hub} → West`) • "
                "Click **🛫 Dispatch Flight** to start or **📖 Guide** for rules."
            ),
            color=color,
        )
        if branding.get("board_banner_url") or branding.get("banner_url"):
            embed.set_image(url=branding.get("board_banner_url") or branding.get("banner_url"))
        if branding.get("board_thumbnail_url"):
            embed.set_thumbnail(url=branding["board_thumbnail_url"])

        embed.add_field(
            name="🎯 Overall Airlift Goal",
            value=(
                f"{_fmt_bar(overall_pct)} **{overall_pct:.1f}%** • "
                f"**{west_delivered:,} / {target:,} PAX** delivered"
            ),
            inline=False,
        )

        embed.add_field(
            name="✈️ Airlift Pipeline",
            value=(
                f"> 🛬 **East → {hub}:** **{east_collected:,}** collected · **{east_reserved:,}** in transit · **{east_available:,}** left\n"
                f"> 🇶🇦 **{hub} Hub:** **{othh_available:,} PAX** ready for West · **{othh_reserved:,}** reserved *(Total: {othh_pool:,})*\n"
                f"> 🏠 **West Delivered:** **{west_delivered:,} PAX** home · **{active_dispatches}** active dispatches\n"
                "> ⚠️ **Dispatch Issue?** Aircraft not showing in **Dispatch Flight**? Contact **Ayush** for a **manual dispatch**."
            ),
            inline=False,
        )

        ticket_rate = int(cfg.get("ticket_per_pax") or 1)
        ticket_unit = "Ticket" if ticket_rate == 1 else "Tickets"
        lift_lbl = self.bot.christmas_service.get_christmas_multiplier(has_active_lift=True)["multiplier_label"]
        non_lift_lbl = self.bot.christmas_service.get_christmas_multiplier(has_active_lift=False)["multiplier_label"]
        embed.add_field(
            name="🎟️ Ticket Rewards",
            value=(
                f"**1 PAX = {ticket_rate:,} {ticket_unit}** ({lift_lbl} Lift / {non_lift_lbl} Non-Lift) • "
                "🥇 **First** *(12h+)* • 🥈 **Business** *(6–12h)* • 🥉 **Economy** *(<6h)*"
            ),
            inline=False,
        )

        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        embed.set_footer(text=f"Qatar Virtual • Christmas Operations 2026 • 🎄 Updated {now_utc}")
        return embed

    async def refresh_live_board(self) -> Optional[discord.Message]:
        """Find or create the pinned Live Operations Board and update its embed."""
        cfg = self.bot.christmas_service.load_config()
        env_channel_id = os.getenv("CHRISTMAS_LIVE_BOARD_CHANNEL_ID", "").strip()
        channel_id = int(env_channel_id) if env_channel_id.isdigit() else int(cfg.get("live_board_channel_id") or 0)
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
        banner_file = None
        branding = cfg.get("ui_branding") or {}
        has_configured_banner = bool(branding.get("board_banner_url") or branding.get("banner_url"))
        banner_path = (
            Path(__file__).resolve().parent.parent
            / "assets"
            / CHRISTMAS_BOARD_BANNER_FILENAME
        )

        if not has_configured_banner:
            banner_attachment = next(
                (
                    attachment
                    for attachment in (self.board_message.attachments if self.board_message else [])
                    if attachment.filename == CHRISTMAS_BOARD_BANNER_FILENAME
                ),
                None,
            )
            if banner_attachment:
                embed.set_image(url=f"attachment://{CHRISTMAS_BOARD_BANNER_FILENAME}")
            else:
                if banner_path.is_file():
                    embed.set_image(url=f"attachment://{CHRISTMAS_BOARD_BANNER_FILENAME}")
                    banner_file = discord.File(
                        str(banner_path),
                        filename=CHRISTMAS_BOARD_BANNER_FILENAME,
                    )
                else:
                    log.warning("Christmas Live Board banner image not found: %s", banner_path)

        if self.board_message is not None:
            try:
                attachments = list(self.board_message.attachments)
                if banner_file:
                    attachments.append(banner_file)
                if attachments:
                    await self.board_message.edit(
                        embed=embed,
                        view=self.persistent_view,
                        attachments=attachments,
                    )
                else:
                    await self.board_message.edit(embed=embed, view=self.persistent_view)
                return self.board_message
            except discord.NotFound:
                self.board_message = None
                if banner_file:
                    banner_file = discord.File(
                        str(banner_path),
                        filename=CHRISTMAS_BOARD_BANNER_FILENAME,
                    )
            except Exception as exc:
                log.warning("Failed editing Christmas Live Board: %s", exc)
                return self.board_message

        if banner_file:
            msg = await channel.send(embed=embed, view=self.persistent_view, file=banner_file)
        else:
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

    @tasks.loop(minutes=2)
    async def sync_loop(self):
        await self.bot.wait_until_ready()
        try:
            await self._ensure_table_once()
            if not self._table_ensured:
                return
            summary = await self.bot.christmas_service.run_sync_cycle()
            await self._dispatch_sync_outputs(summary, refresh_if_unpinned=True)
        except Exception:
            log.exception("Unhandled error in ChristmasOperationsCog sync_loop")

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
                    "⚠️ **All eligible Christmas aircraft are currently booked or not at `OTHH`.**\n\n"
                    "• If an aircraft is away from `OTHH`, fly it back to Doha with **staff permission**.\n"
                    "• Check the **Live Website** — if any aircraft is at `OTHH` *(except `A321` or `A333`)* "
                    "and is not showing here, contact **Ayush** for a **manual dispatch**.",
                    ephemeral=True,
                )
                return

            embed = discord.Embed(
                title="✈️ Step 1: Select Available Aircraft at OTHH",
                description=(
                    f"Found **{len(frames)}** eligible Qatar Airways passenger frame(s) parked at `OTHH`.\n\n"
                    "> ⚠️ **Missing an aircraft?** If you face any issue with dispatch (e.g. an aircraft at `OTHH` not showing), contact **Ayush** for a **manual dispatch**."
                ),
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
            lb_lines = []
            for i, r in enumerate(info["top_holders"], 1):
                t_val = int(r.get("total_tickets") if r.get("total_tickets") is not None else r.get("total_balance", 0))
                lb_lines.append(f"`#{i}` **{r['callsign']}** — **{t_val:,} Tickets**")
            if not lb_lines:
                lb_lines = ["No Tickets earned yet."]

            recent_lines = [
                f"• `{int(r['amount']):+}` — {r['reason']}"
                for r in info["recent"]
            ] or ["No Ticket transactions yet."]

            first_b = int(info.get("first_balance") or 0)
            biz_b = int(info.get("business_balance") or 0)
            eco_b = int(info.get("economy_balance") or 0)

            embed = discord.Embed(
                title=f"🎟️ ChristmasTickets · {pilot.get('callsign')}",
                description=(
                    f"🥇 **First Class** *(12h+)*: **{first_b:,}** Tickets\n"
                    f"🥈 **Business Class** *(6–12h)*: **{biz_b:,}** Tickets\n"
                    f"🥉 **Economy Class** *(<6h)*: **{eco_b:,}** Tickets\n\n"
                    f"**Total Tickets:** **{info['balance']:,}**"
                ),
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

    async def handle_remove_dispatch_click(self, interaction: discord.Interaction) -> None:
        try:
            pilot, error = await self.bot.christmas_service.resolve_pilot_by_discord_id(interaction.user.id)
            if error or not pilot:
                await interaction.followup.send(f"❌ {error}", ephemeral=True)
                return

            pilot_id = int(pilot["id"])
            legs = await self.bot.christmas_model.get_active_dispatches_for_pilot(pilot_id)
            dispatched_legs = [leg for leg in legs if leg.get("status") == "DISPATCHED"]
            if not dispatched_legs:
                await interaction.followup.send("You have no active Christmas dispatches to remove.", ephemeral=True)
                return

            grouped: Dict[str, List[Dict[str, Any]]] = {}
            for leg in dispatched_legs:
                grouped.setdefault(str(leg["dispatch_code"]), []).append(leg)

            options: List[Dict[str, Any]] = []
            for code, group_legs in grouped.items():
                group_legs.sort(key=lambda x: int(x["leg_number"]))
                first = group_legs[0]
                is_captain = any(leg.get("pilot_id") == pilot_id for leg in group_legs)
                if not is_captain:
                    route_label = f"{first['origin_icao']} → {first['destination_icao']}"
                    role_note = "Remove yourself as co-pilot (if not taken off)"
                elif len(group_legs) >= 2 and int(first["leg_number"]) == 1:
                    route_label = f"{first['origin_icao']} ↔ {first['destination_icao']}"
                    pax = sum(int(leg.get("allocated_pax") or 0) for leg in group_legs)
                    role_note = f"Full dispatch · {pax:,} PAX (if not taken off)"
                else:
                    route_label = f"{first['origin_icao']} → {first['destination_icao']} (L{first['leg_number']})"
                    role_note = f"Return leg · {int(first.get('allocated_pax') or 0):,} PAX (if not taken off)"

                options.append(
                    {
                        "dispatch_code": code,
                        "registration": first["registration"],
                        "route_label": route_label,
                        "role_note": role_note,
                    }
                )

            view = RemoveDispatchSelectView(self, pilot, interaction.user.id, options)
            embed = discord.Embed(
                title="🗑️ Remove Christmas Dispatch",
                description=(
                    "Select an active dispatch below to remove it.\n"
                    "• Only dispatches that **have not taken off yet** can be removed.\n"
                    "• Full dispatches will be cancelled on Infinite Flight Live and PAX returned to the pool.\n"
                    "• Claimed Leg 2 return flights will be unassigned and reopened for other pilots."
                ),
                color=0xE67E22,
            )
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        except Exception as exc:
            log.exception("Failed handling Christmas remove-dispatch button for Discord user %s", interaction.user.id)
            await interaction.followup.send(
                f"❌ Could not load dispatches to remove right now: {exc}",
                ephemeral=True,
            )

    async def handle_guide_click(self, interaction: discord.Interaction) -> None:
        try:
            cfg = self.bot.christmas_service.load_config()
            guide_text = _build_christmas_guide_text(cfg)
            for chunk in _split_message_chunks(guide_text, limit=1950):
                await interaction.followup.send(chunk, ephemeral=True)
        except Exception as exc:
            log.exception("Failed handling Christmas guide button for Discord user %s", interaction.user.id)
            await interaction.followup.send(
                f"❌ Could not open the Pilot Guide right now: {exc}",
                ephemeral=True,
            )

    async def handle_shop_click(self, interaction: discord.Interaction) -> None:
        """Open the Christmas 2026 Shop link and show the pilot's purchase history."""
        try:
            from cogs.shop_cog import ShopView, is_christmas_2026_shop

            shop_cog = self.bot.get_cog("ShopCog")
            if shop_cog is None:
                await interaction.followup.send("❌ Shop system is currently unavailable.", ephemeral=True)
                return

            all_shops = await shop_cog.shop_model.get_all_shops()
            target_shop = next(
                (s for s in (all_shops or []) if str(s.get("shop_name") or "").strip().lower() == "christmas 2026"),
                None,
            ) or next(
                (s for s in (all_shops or []) if is_christmas_2026_shop(s.get("shop_name"))),
                None,
            )
            if not target_shop:
                await interaction.followup.send("❌ Christmas 2026 Shop is not configured yet.", ephemeral=True)
                return

            shop_name = str(target_shop["shop_name"])
            embed, image_file = await shop_cog._build_shop_embed_and_file(shop_name)
            if embed is None:
                await interaction.followup.send("❌ Could not load Christmas 2026 Shop.", ephemeral=True)
                return

            if target_shop.get("channel_id") and target_shop.get("message_id") and interaction.guild_id:
                shop_url = (
                    f"https://discord.com/channels/{interaction.guild_id}/"
                    f"{target_shop['channel_id']}/{target_shop['message_id']}"
                )
                embed.add_field(
                    name="🔗 Deployed Shop",
                    value=f"[Jump to Christmas Shop]({shop_url})",
                    inline=False,
                )

            pilot, _ = await self.bot.christmas_service.resolve_pilot_by_discord_id(interaction.user.id)
            if pilot is not None:
                pid = int(pilot["id"])
                svc = self.bot.christmas_service
                cookie_bal = await self.bot.event_transaction_model.get_strict_balance(
                    pid,
                    event_name=svc._event_name(),
                    currency_name=svc._cookie_currency(),
                )
                rows = await self.bot.db_manager.fetch_all(
                    """
                    SELECT amount, reason, transaction_date
                    FROM event_transactions
                    WHERE pilot_id = %s
                      AND event_name = %s
                      AND currency_name = %s
                      AND reason LIKE 'Shop Purchase:%%'
                    ORDER BY transaction_date DESC, id DESC
                    LIMIT 10
                    """,
                    (pid, svc._event_name(), svc._cookie_currency()),
                )
                if rows:
                    history_lines = []
                    for r in rows:
                        item_label = str(r.get("reason") or "").replace("Shop Purchase:", "", 1).strip()
                        cost = abs(int(r.get("amount") or 0))
                        dt = r.get("transaction_date")
                        dt_str = dt.strftime("%d %b") if hasattr(dt, "strftime") else str(dt or "")[:10]
                        history_lines.append(f"• **{item_label}** — `{cost:,}` 🍪 *({dt_str})*")
                    history_text = "\n".join(history_lines)
                else:
                    history_text = "No shop purchases yet."

                embed.add_field(
                    name=f"🛍️ Your Purchase History (🍪 {int(cookie_bal or 0):,} Cookies)",
                    value=history_text[:1024],
                    inline=False,
                )

            view = ShopView(shop_cog, shop_name)
            if image_file is not None:
                await interaction.followup.send(embed=embed, file=image_file, view=view, ephemeral=True)
            else:
                await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        except Exception as exc:
            log.exception("Failed handling Christmas shop button for Discord user %s", interaction.user.id)
            await interaction.followup.send(
                f"❌ Could not open Christmas Shop right now: {exc}",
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
        active_legs = await self.bot.christmas_model.get_active_legs()
        if active_legs:
            lines = []
            for leg in active_legs[:20]:
                pilot_label = leg.get("pilot_callsign") or leg.get("pilot_name") or "Unassigned"
                if leg.get("copilot_callsign") or leg.get("copilot_name"):
                    pilot_label += f" + {leg.get('copilot_callsign') or leg.get('copilot_name')}"
                lines.append(
                    f"• `{leg['dispatch_code']} L{leg['leg_number']}` **{leg['registration']}** "
                    f"`{leg['origin_icao']}→{leg['destination_icao']}` · {leg['status']} · {pilot_label}"
                )
            if len(active_legs) > 20:
                lines.append(f"*…and {len(active_legs) - 20} more active leg(s).*")
            field_val = "\n".join(lines)
            if len(field_val) > 1024:
                field_val = field_val[:1020] + "…"
            embed.add_field(
                name=f"✈️ Active Dispatches ({len(active_legs)} leg(s))",
                value=field_val,
                inline=False,
            )
        else:
            embed.add_field(
                name="✈️ Active Dispatches (0)",
                value="No active `DISPATCHED` or `OPEN` legs in `christmas_dispatches`.",
                inline=False,
            )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @xmas_admin.command(name="sync_now", description="Run the Christmas Ops sync & PIREP poller immediately")
    async def admin_sync_now(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self._ensure_table_once()
        summary = await self.bot.christmas_service.run_sync_cycle()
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
        ticket_class="Ticket class to adjust (First, Business, or Economy)",
        amount="Positive to add, negative to deduct",
        reason="Reason for adjustment",
    )
    @app_commands.choices(
        ticket_class=[
            app_commands.Choice(name="🥇 First Class", value="FIRST"),
            app_commands.Choice(name="🥈 Business Class", value="BUSINESS"),
            app_commands.Choice(name="🥉 Economy Class", value="ECONOMY"),
        ]
    )
    async def admin_adjust_tickets(
        self,
        interaction: discord.Interaction,
        pilot: discord.Member,
        ticket_class: str,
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
        cls_key = str(ticket_class or "ECONOMY").strip().upper()
        cls_label = {
            "FIRST": "🥇 First Class",
            "BUSINESS": "🥈 Business Class",
            "ECONOMY": "🥉 Economy Class",
        }.get(cls_key, cls_key)
        ok = await self.bot.christmas_service.admin_adjust_tickets(
            int(pilot_row["id"]),
            amount,
            f"Admin ({interaction.user.display_name}): {reason}",
            ticket_class=cls_key,
        )
        if not ok:
            await interaction.followup.send("❌ Failed saving Ticket adjustment.", ephemeral=True)
            return
        await self.post_log_message(
            f"🎟️ **Admin Ticket Adjustment:** `{pilot_row['callsign']}` `{amount:+}` **{cls_label} Tickets** — {reason} (by {interaction.user.mention})"
        )
        await self.refresh_live_board()
        await interaction.followup.send(
            f"✅ Applied `{amount:+}` **{cls_label} Tickets** to `{pilot_row['callsign']}`.",
            ephemeral=True,
        )

    @xmas_admin.command(name="manual_dispatch", description="Manually dispatch any aircraft at OTHH for a pilot")
    @app_commands.describe(
        pilot="Target Captain (Discord member)",
        registration="Aircraft registration e.g. A7-BAE",
        operation="East Collection or West Distribution",
        destination="Destination ICAO e.g. WSSS or KJFK",
        copilot="Optional Co-pilot (Discord member)",
    )
    @app_commands.choices(
        operation=[
            app_commands.Choice(name="East Collection (→ OTHH)", value="EAST"),
            app_commands.Choice(name="West Distribution (OTHH →)", value="WEST"),
        ]
    )
    async def admin_manual_dispatch(
        self,
        interaction: discord.Interaction,
        pilot: discord.Member,
        registration: str,
        operation: str,
        destination: str,
        copilot: Optional[discord.Member] = None,
    ):
        await interaction.response.defer(ephemeral=True)
        try:
            await self._ensure_table_once()

            pilot_row, p_err = await self.bot.christmas_service.resolve_pilot_by_discord_id(pilot.id)
            if p_err or not pilot_row:
                await interaction.followup.send(f"❌ Captain error: {p_err}", ephemeral=True)
                return

            copilot_row: Optional[Dict[str, Any]] = None
            if copilot is not None:
                copilot_row, cp_err = await self.bot.christmas_service.resolve_pilot_by_discord_id(copilot.id)
                if cp_err or not copilot_row:
                    await interaction.followup.send(f"❌ Co-pilot error: {cp_err}", ephemeral=True)
                    return

            res = await self.bot.christmas_service.manual_create_dispatch(
                pilot=pilot_row,
                registration=registration,
                operation=operation,
                destination_icao=destination,
                copilot=copilot_row,
            )
            if not res.get("ok"):
                await interaction.followup.send(f"❌ {res.get('error')}", ephemeral=True)
                return

            pilot_dm_text = _build_christmas_dispatch_dm(res, pilot_row, copilot_row)
            pilot_dm_ok = False
            try:
                await _send_dm_chunks(pilot, pilot_dm_text, suppress_embeds=True)
                pilot_dm_ok = True
            except (discord.Forbidden, discord.HTTPException):
                log.warning("Could not send manual dispatch DM to pilot %s", pilot.id)

            copilot_dm_ok = True
            if copilot is not None:
                copilot_dm_ok = False
                try:
                    await _send_dm_chunks(copilot, pilot_dm_text, suppress_embeds=True)
                    copilot_dm_ok = True
                except (discord.Forbidden, discord.HTTPException):
                    log.warning("Could not send manual dispatch DM to co-pilot %s", copilot.id)

            crew_txt = f"`{pilot_row['callsign']}`"
            if copilot_row:
                crew_txt += f" & `{copilot_row['callsign']}`"
            await self.post_log_message(
                f"🛠️ **Manual Dispatch Created:** `{res['dispatch_code']}` by {interaction.user.mention} "
                f"for {crew_txt} (`{res['registration']}` {res['hub_icao']} ↔ {res['destination_icao']}, "
                f"**{res['allocated_pax']:,} PAX**, `{res['operation']}`)"
            )
            await self.refresh_live_board()

            dm_note = (
                "✅ Flight briefing DMed to crew."
                if (pilot_dm_ok and copilot_dm_ok)
                else "⚠️ Dispatch created, but one or more crew DMs could not be delivered (DMs closed)."
            )
            await interaction.followup.send(
                f"✅ Manual dispatch **`{res['dispatch_code']}`** created for {pilot.mention} (`{res['registration']}` "
                f"`{res['hub_icao']} ↔ {res['destination_icao']}`, **{res['allocated_pax']:,} PAX**).\n{dm_note}",
                ephemeral=True,
            )
        except Exception as exc:
            log.exception("Failed handling /xmas-admin manual_dispatch")
            await interaction.followup.send(f"❌ Manual dispatch failed: {exc}", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(ChristmasOperationsCog(bot))
