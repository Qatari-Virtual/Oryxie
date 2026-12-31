"""Persistent LIVE Mode Fleet Dispatch Center panel cog."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.airline_hubs import is_cargo_registration

log = logging.getLogger(__name__)

# Banner image stored in assets/ (disk filename has a space; attachment URL uses a safe alias).
DISPATCH_CENTER_BANNER_FILENAME = "QRV fleet.png"
DISPATCH_CENTER_ATTACHMENT_NAME = "qrv_fleet.png"
ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"

DISPATCH_CENTER_CONFIG_PATH = ASSETS_DIR / "live_dispatch_center_config.json"
DEFAULT_FLEET_PIREP_CHANNEL_ID = 1578097344463896636


def _load_fleet_pirep_channel_id() -> int:
    """Load the Live Fleet Dispatch Center PIREP/log channel ID from config."""
    try:
        with DISPATCH_CENTER_CONFIG_PATH.open("r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        val = int(cfg.get("fleet_pirep_channel_id") or 0)
        if val > 0:
            return val
    except FileNotFoundError:
        log.warning("Dispatch Center config not found at %s; using default.", DISPATCH_CENTER_CONFIG_PATH)
    except Exception as exc:
        log.warning("Failed reading %s: %s; using default.", DISPATCH_CENTER_CONFIG_PATH, exc)

    env_val = os.getenv("FLEET_PIREP_CHANNEL_ID", "").strip()
    if env_val.isdigit() and int(env_val) > 0:
        return int(env_val)
    return DEFAULT_FLEET_PIREP_CHANNEL_ID


# Target channel for Live Fleet Dispatch Center public PIREP handoff/logs.
FLEET_PIREP_CHANNEL_ID = _load_fleet_pirep_channel_id()

# Role guard matching cogs/fleet_pirep_cog.py
FLEET_ROLE_ID = 1484645309983490119
EXECUTIVE_ROLE_ID = 1421074400773668894
ALLOWED_PIREP_ROLE_IDS = (FLEET_ROLE_ID, EXECUTIVE_ROLE_ID)

VIEW_TIMEOUT_SECONDS = 180
MAX_SELECT_OPTIONS = 25


def _has_pirep_role(member: discord.abc.User) -> bool:
    return any(
        getattr(role, "id", None) in ALLOWED_PIREP_ROLE_IDS
        for role in getattr(member, "roles", ())
    )


def _frame_category(registration: str, frame_data: Dict[str, Any]) -> str:
    reg = str(registration or "").strip().upper()
    if is_cargo_registration(reg):
        return "Qatar Cargo"

    icao = re.sub(r"[^a-z0-9]", "", str(frame_data.get("icao") or "").lower())
    model = str(frame_data.get("model") or "").lower()
    livery = str(frame_data.get("livery") or "").lower()
    if icao.startswith(("a3", "a2", "a1")) or "airbus" in model or "airbus" in livery:
        return "Airbus"
    if icao.startswith(("b7", "b3", "b4", "b5", "b6", "7")) or "boeing" in model or "boeing" in livery:
        return "Boeing"
    return "Other"


def build_dispatch_center_embed() -> tuple[discord.Embed, Optional[discord.File]]:
    """Build the LIVE Mode Fleet Dispatch Center embed and optional banner File."""
    embed = discord.Embed(
        title="LIVE Mode Fleet Dispatch Center",
        description=(
            "Welcome to **Qatari Virtual · LIVE Mode Fleet Dispatch Center**.\n\n"
            "• **See Available Flights** — Browse stopped & on-ground aircraft with claimable routes, then book directly.\n"
            "• **My Assignments** — View your currently assigned aircraft and route legs.\n"
            "• **Remove Assignment** — Release an active pre-takeoff assignment from your aircraft.\n"
            "• **PIREP** — File a completed fleet flight *(Fleet & Executive roles)*."
        ),
        color=0x8A1538,
    )
    embed.set_footer(text="Qatari Virtual · LIVE Mode Operations")

    banner_path = ASSETS_DIR / DISPATCH_CENTER_BANNER_FILENAME
    banner_file: Optional[discord.File] = None
    if banner_path.is_file():
        embed.set_image(url=f"attachment://{DISPATCH_CENTER_ATTACHMENT_NAME}")
        banner_file = discord.File(
            str(banner_path),
            filename=DISPATCH_CENTER_ATTACHMENT_NAME,
        )
    else:
        log.warning("Dispatch Center banner image not found: %s", banner_path)

    return embed, banner_file


class RemoveAssignmentAircraftSelect(discord.ui.Select):
    def __init__(self, cog: LiveDispatchCenterCog, options: List[discord.SelectOption]):
        self.cog = cog
        super().__init__(
            placeholder="Select an assigned aircraft to remove…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        registration = self.values[0]
        remove_cog = self.cog.bot.get_cog("RemoveAssignmentCog")
        if remove_cog is None or not hasattr(remove_cog, "start_remove_assignment_flow"):
            await interaction.response.send_message(
                "❌ Assignment removal service is currently unavailable. Please try `/remove-assignment`.",
                ephemeral=True,
            )
            return
        await remove_cog.start_remove_assignment_flow(interaction, registration)


class RemoveAssignmentAircraftSelectView(discord.ui.View):
    """Ephemeral dropdown listing only the invoking pilot's assigned aircraft."""

    def __init__(
        self,
        cog: LiveDispatchCenterCog,
        owner_discord_id: int,
        options: List[discord.SelectOption],
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.owner_discord_id = owner_discord_id
        self.add_item(RemoveAssignmentAircraftSelect(cog, options[:MAX_SELECT_OPTIONS]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message(
                "Only the pilot who opened this menu can use it.",
                ephemeral=True,
            )
            return False
        return True


class FleetPirepFrameSelect(discord.ui.Select):
    def __init__(self, parent_view: FleetPirepFrameSelectView, page_items: List[tuple[str, Dict[str, Any]]]):
        self.parent_view = parent_view
        options = []
        for reg, data in page_items:
            icao = str(data.get("icao") or "").strip()
            livery = str(data.get("livery") or "").strip()
            desc = " · ".join(part for part in (icao, livery) if part) or "Fleet aircraft"
            options.append(
                discord.SelectOption(
                    label=reg[:100],
                    value=reg[:100],
                    description=desc[:100],
                )
            )
        super().__init__(
            placeholder="Select an aircraft registration…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        selected_reg = self.values[0]
        await interaction.response.defer()
        fleet_pirep_cog = self.parent_view.fleet_pirep_cog
        target_message = interaction.message or self.parent_view.starter_message
        await fleet_pirep_cog.start_fleet_pirep_on_message(
            target_message=target_message,
            owner_discord_id=self.parent_view.owner_discord_id,
            frame=selected_reg,
        )


class FleetPirepFrameSelectView(discord.ui.View):
    """Public, initiator-only paginated aircraft selector for the PIREP channel handoff."""

    def __init__(
        self,
        fleet_pirep_cog: Any,
        owner_discord_id: int,
        starter_message: discord.Message,
        category: str,
        frames: List[tuple[str, Dict[str, Any]]],
        all_frames_map: Dict[str, Dict[str, Any]],
        page: int = 0,
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.fleet_pirep_cog = fleet_pirep_cog
        self.owner_discord_id = owner_discord_id
        self.starter_message = starter_message
        self.category = category
        self.frames = sorted(frames, key=lambda item: item[0].upper())
        self.all_frames_map = all_frames_map
        self.page = page
        self._build_items()

    def _total_pages(self) -> int:
        return max(1, (len(self.frames) + MAX_SELECT_OPTIONS - 1) // MAX_SELECT_OPTIONS)

    def _build_items(self) -> None:
        self.clear_items()
        start = self.page * MAX_SELECT_OPTIONS
        page_items = self.frames[start : start + MAX_SELECT_OPTIONS]
        if page_items:
            self.add_item(FleetPirepFrameSelect(self, page_items))

        if self._total_pages() > 1:
            prev_btn = discord.ui.Button(
                label="◀ Prev",
                style=discord.ButtonStyle.secondary,
                disabled=self.page <= 0,
                row=1,
            )
            prev_btn.callback = self._prev_page
            self.add_item(prev_btn)

            next_btn = discord.ui.Button(
                label="Next ▶",
                style=discord.ButtonStyle.secondary,
                disabled=self.page + 1 >= self._total_pages(),
                row=1,
            )
            next_btn.callback = self._next_page
            self.add_item(next_btn)

        back_btn = discord.ui.Button(
            label="⬅ Categories",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        back_btn.callback = self._back_to_categories
        self.add_item(back_btn)

    def build_embed(self) -> discord.Embed:
        return discord.Embed(
            title=f"📝 Select Fleet Aircraft · {self.category}",
            description=(
                "Choose the aircraft registration you flew.\n"
                f"Page **{self.page + 1}/{self._total_pages()}**"
            ),
            color=0x8A1538,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message(
                "❌ Only the pilot who started this PIREP flow can use these controls.",
                ephemeral=True,
            )
            return False
        return True

    async def _prev_page(self, interaction: discord.Interaction):
        self.page = max(0, self.page - 1)
        self._build_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _next_page(self, interaction: discord.Interaction):
        self.page = min(self._total_pages() - 1, self.page + 1)
        self._build_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _back_to_categories(self, interaction: discord.Interaction):
        cat_view = FleetPirepCategoryView(
            self.fleet_pirep_cog,
            self.owner_discord_id,
            self.starter_message,
            self.all_frames_map,
        )
        await interaction.response.edit_message(
            content=f"<@{self.owner_discord_id}>, please select an aircraft category:",
            embed=cat_view.build_embed(),
            view=cat_view,
        )


class FleetPirepCategorySelect(discord.ui.Select):
    def __init__(self, parent_view: FleetPirepCategoryView, grouped: Dict[str, List[tuple[str, Dict[str, Any]]]]):
        self.parent_view = parent_view
        self.grouped = grouped
        options = [
            discord.SelectOption(
                label=cat,
                value=cat,
                description=f"{len(items)} aircraft",
            )
            for cat, items in grouped.items()
            if items
        ]
        super().__init__(
            placeholder="Choose aircraft category…",
            min_values=1,
            max_values=1,
            options=options[:MAX_SELECT_OPTIONS],
        )

    async def callback(self, interaction: discord.Interaction):
        category = self.values[0]
        frame_view = FleetPirepFrameSelectView(
            self.parent_view.fleet_pirep_cog,
            self.parent_view.owner_discord_id,
            self.parent_view.starter_message,
            category,
            self.grouped.get(category, []),
            self.parent_view.frames_map,
        )
        await interaction.response.edit_message(
            content=f"<@{self.parent_view.owner_discord_id}>, please select the aircraft registration:",
            embed=frame_view.build_embed(),
            view=frame_view,
        )


class FleetPirepCategoryView(discord.ui.View):
    """Public, initiator-only aircraft category selector posted in the PIREP channel."""

    def __init__(
        self,
        fleet_pirep_cog: Any,
        owner_discord_id: int,
        starter_message: discord.Message,
        frames_map: Dict[str, Dict[str, Any]],
    ):
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self.fleet_pirep_cog = fleet_pirep_cog
        self.owner_discord_id = owner_discord_id
        self.starter_message = starter_message
        self.frames_map = frames_map

        grouped: Dict[str, List[tuple[str, Dict[str, Any]]]] = {
            "Airbus": [],
            "Boeing": [],
            "Qatar Cargo": [],
            "Other": [],
        }
        for reg, data in sorted(frames_map.items(), key=lambda item: item[0].upper()):
            grouped[_frame_category(reg, data)].append((reg, data))

        self.add_item(FleetPirepCategorySelect(self, grouped))

    def build_embed(self) -> discord.Embed:
        return discord.Embed(
            title="📝 File Fleet PIREP",
            description="Select the aircraft category below to choose your frame and load recent Infinite Flight flights.",
            color=0x8A1538,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message(
                "❌ Only the pilot who started this PIREP flow can use these controls.",
                ephemeral=True,
            )
            return False
        return True


class LiveDispatchCenterView(discord.ui.View):
    """Persistent button panel for the LIVE Mode Fleet Dispatch Center."""

    def __init__(self, cog: LiveDispatchCenterCog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="See Available Flights",
        style=discord.ButtonStyle.primary,
        emoji="🛫",
        custom_id="live_dispatch:available_flights",
    )
    async def available_flights_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await self.cog.handle_available_flights(interaction)

    @discord.ui.button(
        label="My Assignments",
        style=discord.ButtonStyle.secondary,
        emoji="📋",
        custom_id="live_dispatch:my_assignments",
    )
    async def my_assignments_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await self.cog.handle_my_assignments(interaction)

    @discord.ui.button(
        label="Remove Assignment",
        style=discord.ButtonStyle.danger,
        emoji="🗑️",
        custom_id="live_dispatch:remove_assignment",
    )
    async def remove_assignment_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await self.cog.handle_remove_assignment(interaction)

    @discord.ui.button(
        label="PIREP",
        style=discord.ButtonStyle.success,
        emoji="📝",
        custom_id="live_dispatch:pirep",
    )
    async def pirep_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await self.cog.handle_pirep(interaction)


class LiveDispatchCenterCog(commands.Cog):
    """Pinned LIVE Mode Fleet Dispatch Center panel."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(LiveDispatchCenterView(self))

    async def handle_available_flights(self, interaction: discord.Interaction) -> None:
        avail_cog = self.bot.get_cog("AvailableAircraftCog")
        if avail_cog is None or not hasattr(avail_cog, "open_ephemeral_availability"):
            await interaction.response.send_message(
                "❌ Aircraft availability service is currently unavailable. Please try `/available-aircraft`.",
                ephemeral=True,
            )
            return
        await avail_cog.open_ephemeral_availability(interaction)

    async def handle_my_assignments(self, interaction: discord.Interaction) -> None:
        req_cog = self.bot.get_cog("RequestFlightCog")
        if req_cog is None or not hasattr(req_cog, "show_current_assignments"):
            await interaction.response.send_message(
                "❌ Assignments service is currently unavailable. Please try `/current-assignments`.",
                ephemeral=True,
            )
            return
        await req_cog.show_current_assignments(interaction)

    async def handle_remove_assignment(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)

        req_cog = self.bot.get_cog("RequestFlightCog")
        if req_cog is None or not hasattr(req_cog, "get_pilot_assigned_aircraft"):
            await interaction.followup.send(
                "❌ Assignment lookup is currently unavailable. Please try `/remove-assignment`.",
                ephemeral=True,
            )
            return

        try:
            _pilot, assignments, reg_by_ac, error = (
                await req_cog.get_pilot_assigned_aircraft(interaction.user.id)
            )
            if error:
                await interaction.followup.send(error, ephemeral=True)
                return

            if not assignments:
                await interaction.followup.send(
                    "You have no current aircraft assignments to remove.",
                    ephemeral=True,
                )
                return

            options = []
            for ac_id, routes in sorted(
                assignments.items(),
                key=lambda item: reg_by_ac.get(item[0], item[0]),
            )[:MAX_SELECT_OPTIONS]:
                reg = reg_by_ac.get(ac_id) or str(ac_id)
                leg_count = len(routes)
                options.append(
                    discord.SelectOption(
                        label=reg[:100],
                        value=reg[:100],
                        description=f"{leg_count} active leg(s)"[:100],
                    )
                )

            view = RemoveAssignmentAircraftSelectView(self, interaction.user.id, options)
            await interaction.followup.send(
                "Select which assigned aircraft you want to remove:",
                view=view,
                ephemeral=True,
            )
        except Exception:
            log.exception("Failed to open Remove Assignment dropdown for user %s", interaction.user.id)
            await interaction.followup.send(
                "❌ I couldn't load your current assignments right now. Please try again shortly.",
                ephemeral=True,
            )

    async def handle_pirep(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)

        if not _has_pirep_role(interaction.user):
            await interaction.followup.send(
                "❌ You do not have the required Fleet or Executive role to file a fleet PIREP.",
                ephemeral=True,
            )
            return

        fleet_pirep_cog = self.bot.get_cog("FleetPirepCog")
        if fleet_pirep_cog is None or not hasattr(fleet_pirep_cog, "start_fleet_pirep_on_message"):
            await interaction.followup.send(
                "❌ Fleet PIREP service is currently unavailable. Please try `/live_fleet_pirep`.",
                ephemeral=True,
            )
            return

        pirep_channel_id = _load_fleet_pirep_channel_id()
        pirep_channel = self.bot.get_channel(pirep_channel_id)
        if pirep_channel is None:
            try:
                pirep_channel = await self.bot.fetch_channel(pirep_channel_id)
            except Exception as exc:
                log.warning(
                    "Could not resolve Fleet PIREP channel %s: %s",
                    pirep_channel_id,
                    exc,
                )
                await interaction.followup.send(
                    "❌ Could not access the Fleet PIREP channel. Please contact staff.",
                    ephemeral=True,
                )
                return

        try:
            starter_msg = await pirep_channel.send(
                f"{interaction.user.mention} 🔄 Loading fleet aircraft for PIREP filing..."
            )
            await interaction.followup.send(
                f"✅ Started your PIREP flow in <#{pirep_channel_id}> → [Jump to message]({starter_msg.jump_url})",
                ephemeral=True,
            )

            frames_map = await fleet_pirep_cog._get_live_fleet_frames_fast(timeout_seconds=8.0)
            if not frames_map:
                await starter_msg.edit(
                    content=f"{interaction.user.mention} ❌ Could not load fleet aircraft right now. Please try again later.",
                    embed=None,
                    view=None,
                )
                return

            cat_view = FleetPirepCategoryView(
                fleet_pirep_cog,
                interaction.user.id,
                starter_msg,
                frames_map,
            )
            await starter_msg.edit(
                content=f"{interaction.user.mention}, please select an aircraft category:",
                embed=cat_view.build_embed(),
                view=cat_view,
            )
        except Exception:
            log.exception("Unhandled error in Dispatch Center handle_pirep")
            await interaction.followup.send(
                "❌ An unexpected error occurred while starting your PIREP flow. Please try again.",
                ephemeral=True,
            )

    @app_commands.command(
        name="setup-dispatch-center",
        description="Post the LIVE Mode Fleet Dispatch Center button panel (Admin only).",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(channel="Channel to post the Dispatch Center panel in (defaults to current channel)")
    async def setup_dispatch_center(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
    ):
        await interaction.response.defer(ephemeral=True, thinking=True)

        if not interaction.user.guild_permissions.administrator:
            await interaction.followup.send(
                "❌ Only Administrators can run `/setup-dispatch-center`.",
                ephemeral=True,
            )
            return

        target_channel = channel or interaction.channel
        if target_channel is None:
            await interaction.followup.send("❌ Could not determine target channel.", ephemeral=True)
            return

        try:
            embed, banner_file = build_dispatch_center_embed()
            view = LiveDispatchCenterView(self)
            if banner_file is not None:
                posted = await target_channel.send(embed=embed, file=banner_file, view=view)
            else:
                posted = await target_channel.send(embed=embed, view=view)

            await interaction.followup.send(
                f"✅ Posted **LIVE Mode Fleet Dispatch Center** in {target_channel.mention} → [Jump to message]({posted.jump_url})",
                ephemeral=True,
            )
        except Exception:
            log.exception("Failed to post LIVE Mode Fleet Dispatch Center")
            await interaction.followup.send(
                "❌ Could not post the Dispatch Center panel. Check my channel permissions.",
                ephemeral=True,
            )


async def setup(bot: commands.Bot):
    await bot.add_cog(LiveDispatchCenterCog(bot))
