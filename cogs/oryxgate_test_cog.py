"""Admin-only test cog for inspecting raw and interpreted OryxGate API responses."""

from __future__ import annotations

import io
import json
import logging
from typing import Any, Dict, List

import discord
from discord import app_commands
from discord.ext import commands

from api.live_fleet_state import LiveFleetSnapshot
from api.oryxgate_manager import OryxGateError, OryxGateManager

log = logging.getLogger(__name__)

ITEMS_PER_PAGE = 12
RAW_CHUNK_LIMIT = 1800


def _chunk_text(text: str, limit: int = RAW_CHUNK_LIMIT) -> List[str]:
    """Split text into Discord-safe chunks without breaking lines unnecessarily."""
    if len(text) <= limit:
        return [text]

    chunks: List[str] = []
    current_lines: List[str] = []
    current_len = 0

    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current_lines:
                chunks.append("".join(current_lines))
                current_lines = []
                current_len = 0
            for i in range(0, len(line), limit):
                chunks.append(line[i : i + limit])
            continue

        if current_len + len(line) > limit and current_lines:
            chunks.append("".join(current_lines))
            current_lines = [line]
            current_len = len(line)
        else:
            current_lines.append(line)
            current_len += len(line)

    if current_lines:
        chunks.append("".join(current_lines))

    return chunks or [text[:limit]]


class OryxGateEmbedPaginatorView(discord.ui.View):
    """Pagination view for multi-page interpreter embeds."""

    def __init__(self, embeds: List[discord.Embed], author_id: int) -> None:
        super().__init__(timeout=300)
        self.embeds = embeds
        self.author_id = author_id
        self.index = 0
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.index <= 0
        self.next_button.disabled = self.index >= len(self.embeds) - 1
        self.page_indicator.label = f"Page {self.index + 1}/{len(self.embeds)}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Only the invoking admin can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀️ Prev", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = max(0, self.index - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.embeds[self.index], view=self)

    @discord.ui.button(label="Page 1/1", style=discord.ButtonStyle.primary, disabled=True)
    async def page_indicator(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()

    @discord.ui.button(label="Next ▶️", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = min(len(self.embeds) - 1, self.index + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.embeds[self.index], view=self)


class OryxGateRawPaginatorView(discord.ui.View):
    """Pagination view for multi-chunk raw JSON responses."""

    def __init__(self, header: str, chunks: List[str], author_id: int) -> None:
        super().__init__(timeout=300)
        self.header = header
        self.chunks = chunks
        self.author_id = author_id
        self.index = 0
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.index <= 0
        self.next_button.disabled = self.index >= len(self.chunks) - 1
        self.page_indicator.label = f"Chunk {self.index + 1}/{len(self.chunks)}"

    def current_content(self) -> str:
        return f"{self.header} · Chunk **{self.index + 1}/{len(self.chunks)}**\n```json\n{self.chunks[self.index]}\n```"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Only the invoking admin can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀️ Prev", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = max(0, self.index - 1)
        self._sync_buttons()
        await interaction.response.edit_message(content=self.current_content(), view=self)

    @discord.ui.button(label="Chunk 1/1", style=discord.ButtonStyle.primary, disabled=True)
    async def page_indicator(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()

    @discord.ui.button(label="Next ▶️", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = min(len(self.chunks) - 1, self.index + 1)
        self._sync_buttons()
        await interaction.response.edit_message(content=self.current_content(), view=self)


class OryxGateTestCog(commands.Cog):
    """Admin test harness for calling OryxGate endpoints (raw JSON or interpreted)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _get_manager(self) -> OryxGateManager | None:
        return getattr(self.bot, "oryxgate_manager", None)

    async def _fetch_endpoint(self, manager: OryxGateManager, endpoint: str) -> Dict[str, Any]:
        if endpoint == "health":
            return await manager.get_health()
        if endpoint == "fleet_live":
            return await manager.get_live_fleet()
        if endpoint == "fleet_live_in_flight":
            return await manager.get_live_fleet(status="IN_FLIGHT")
        if endpoint == "fleet_live_on_ground":
            return await manager.get_live_fleet(status="ON_GROUND")
        if endpoint == "fleet_live_stopped":
            return await manager.get_live_fleet(status="STOPPED")
        if endpoint == "fleet_stopped":
            return await manager.get_stopped_fleet()
        raise ValueError(f"Unsupported endpoint selection: {endpoint}")

    @staticmethod
    def _build_footer(meta: Dict[str, Any], page: int | None = None, total_pages: int | None = None) -> str:
        parts: List[str] = []
        if page is not None and total_pages is not None:
            parts.append(f"page={page}/{total_pages}")
        if "cached" in meta:
            parts.append(f"cached={meta['cached']}")
        if "cache_age_seconds" in meta:
            parts.append(f"age={meta['cache_age_seconds']}s")
        if meta.get("request_id"):
            parts.append(f"req={meta['request_id']}")
        return " · ".join(parts)

    def _interpret_response(self, endpoint: str, payload: Dict[str, Any]) -> List[discord.Embed]:
        """Extensible interpreter converting raw OryxGate JSON into paginated Discord embeds."""
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

        if endpoint == "health":
            status = data.get("status") or payload.get("status") or "unknown"
            uptime = data.get("uptime_seconds") or data.get("uptime") or "N/A"
            upstream = data.get("upstream_status") if isinstance(data.get("upstream_status"), dict) else {}
            embed = discord.Embed(
                title=f"OryxGate Interpreter · {endpoint}",
                color=discord.Color.green() if str(status).lower() == "healthy" else discord.Color.orange(),
            )
            embed.add_field(name="Gateway Status", value=f"`{status}`", inline=True)
            embed.add_field(name="Uptime (s)", value=f"`{uptime}`", inline=True)
            if upstream:
                up_lines = [f"• **{k}**: `{v}`" for k, v in upstream.items()]
                embed.add_field(name="Upstream Status", value="\n".join(up_lines)[:1024], inline=False)
            footer = self._build_footer(meta)
            if footer:
                embed.set_footer(text=footer)
            return [embed]

        if endpoint.startswith("fleet_live"):
            snap = LiveFleetSnapshot.from_oryxgate_payload(payload)
            in_flight = snap.get_active_flights()
            parked = snap.get_parked_aircraft()
            stopped = snap.get_stopped_aircraft()
            all_ac = list(snap)

            lines: List[str] = []
            for ac in all_ac:
                sched = ac.active_schedule or {}
                callsign = sched.get("callsign") or ac.multiplayer_callsign or "No callsign"
                route = (
                    f"{sched.get('origin_icao')}→{sched.get('destination_icao')}"
                    if sched.get("origin_icao") and sched.get("destination_icao")
                    else "No route"
                )
                pilot = ac.last_pilot_username or ac.last_pilot_id or "Unknown"
                lines.append(f"`{ac.registration}` · **{ac.formatted_status}** · `{callsign}` ({route}) · {pilot}")

            pages = [lines[i : i + ITEMS_PER_PAGE] for i in range(0, len(lines), ITEMS_PER_PAGE)] or [[]]
            embeds: List[discord.Embed] = []
            for idx, page_lines in enumerate(pages, start=1):
                embed = discord.Embed(
                    title=f"OryxGate Interpreter · {endpoint}",
                    color=discord.Color.blue(),
                )
                embed.add_field(
                    name="Counts",
                    value=(
                        f"Total: **{len(snap)}** | "
                        f"In Flight: **{len(in_flight)}** | "
                        f"On Ground: **{len(parked)}** | "
                        f"Stopped: **{len(stopped)}**"
                    ),
                    inline=False,
                )
                body = "\n".join(page_lines) if page_lines else "No aircraft returned for this filter."
                embed.add_field(name="Aircraft", value=body[:1024], inline=False)
                footer = self._build_footer(meta, idx, len(pages))
                if footer:
                    embed.set_footer(text=footer)
                embeds.append(embed)
            return embeds

        if endpoint == "fleet_stopped":
            stopped_list = data.get("stopped_aircraft") or []
            count = data.get("count", len(stopped_list))

            lines = []
            for item in stopped_list:
                if not isinstance(item, dict):
                    continue
                reg = item.get("registration", "?")
                disp = item.get("stopped_display_time") or "N/A"
                tod = "TOD" if item.get("stopped_at_tod") else "Air"
                pilot = (item.get("last_pilot") or {}).get("username") or (item.get("last_pilot") or {}).get("user_id") or "Unknown"
                sched = item.get("active_schedule") or {}
                cs = sched.get("callsign") or "No callsign"
                lines.append(f"`{reg}` · {tod} · **{disp}** · `{cs}` · {pilot}")

            pages = [lines[i : i + ITEMS_PER_PAGE] for i in range(0, len(lines), ITEMS_PER_PAGE)] or [[]]
            embeds = []
            for idx, page_lines in enumerate(pages, start=1):
                embed = discord.Embed(
                    title=f"OryxGate Interpreter · {endpoint}",
                    color=discord.Color.red() if count else discord.Color.green(),
                )
                embed.add_field(name="Stopped Count", value=f"**{count}**", inline=True)
                body = "\n".join(page_lines) if page_lines else "No stopped aircraft currently detected."
                embed.add_field(name="Stopped Aircraft", value=body[:1024], inline=False)
                footer = self._build_footer(meta, idx, len(pages))
                if footer:
                    embed.set_footer(text=footer)
                embeds.append(embed)
            return embeds

        embed = discord.Embed(title=f"OryxGate Interpreter · {endpoint}", color=discord.Color.blue())
        embed.description = "No interpreter defined for this endpoint yet."
        return [embed]

    @app_commands.command(
        name="oryxgate-test",
        description="Admin-only test command to call OryxGate and inspect raw or interpreted output.",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(
        endpoint="Which OryxGate endpoint to call",
        mode="Return raw JSON or run the interpreter",
    )
    @app_commands.choices(
        endpoint=[
            app_commands.Choice(name="Health (GET /health)", value="health"),
            app_commands.Choice(name="Live Fleet - All (GET /fleet/live)", value="fleet_live"),
            app_commands.Choice(name="Live Fleet - In Flight", value="fleet_live_in_flight"),
            app_commands.Choice(name="Live Fleet - On Ground", value="fleet_live_on_ground"),
            app_commands.Choice(name="Live Fleet - Stopped", value="fleet_live_stopped"),
            app_commands.Choice(name="Stopped Fleet (GET /fleet/stopped)", value="fleet_stopped"),
        ],
        mode=[
            app_commands.Choice(name="Raw JSON", value="raw"),
            app_commands.Choice(name="Interpreter", value="interpreter"),
        ],
    )
    async def oryxgate_test(
        self,
        interaction: discord.Interaction,
        endpoint: app_commands.Choice[str],
        mode: app_commands.Choice[str],
    ) -> None:
        await interaction.response.defer(ephemeral=False, thinking=True)

        manager = self._get_manager()
        if manager is None:
            await interaction.followup.send("❌ `oryxgate_manager` is not initialized on this bot.", ephemeral=False)
            return

        if endpoint.value != "health" and not manager.is_configured:
            await interaction.followup.send(
                "❌ `ORYXGATE_API_TOKEN` is not set in `.env`. Add it and restart the bot.",
                ephemeral=False,
            )
            return

        try:
            payload = await self._fetch_endpoint(manager, endpoint.value)
        except OryxGateError as exc:
            await interaction.followup.send(
                f"❌ **OryxGate Error** (`{exc.code or 'ERROR'}`, status `{exc.status_code}`"
                f"{f', req `{exc.request_id}`' if exc.request_id else ''}):\n{exc}",
                ephemeral=False,
            )
            return
        except Exception as exc:
            log.exception("Unexpected error calling OryxGate test endpoint %s", endpoint.value)
            await interaction.followup.send(f"❌ Unexpected error: `{exc}`", ephemeral=False)
            return

        if mode.value == "raw":
            formatted = json.dumps(payload, indent=2, default=str)
            meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
            header = (
                f"**Raw OryxGate Response** (`{endpoint.value}`)\n"
                f"cached=`{meta.get('cached')}` · age=`{meta.get('cache_age_seconds')}s` · req=`{meta.get('request_id')}`"
            )
            chunks = _chunk_text(formatted, RAW_CHUNK_LIMIT)
            if len(chunks) == 1:
                await interaction.followup.send(f"{header}\n```json\n{chunks[0]}\n```", ephemeral=False)
            else:
                view = OryxGateRawPaginatorView(header, chunks, interaction.user.id)
                buf = io.BytesIO(formatted.encode("utf-8"))
                file = discord.File(buf, filename=f"oryxgate_{endpoint.value}.json")
                await interaction.followup.send(
                    content=view.current_content(),
                    view=view,
                    file=file,
                    ephemeral=False,
                )
            return

        embeds = self._interpret_response(endpoint.value, payload)
        if len(embeds) == 1:
            await interaction.followup.send(embed=embeds[0], ephemeral=False)
        else:
            view = OryxGateEmbedPaginatorView(embeds, interaction.user.id)
            await interaction.followup.send(embed=embeds[0], view=view, ephemeral=False)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(OryxGateTestCog(bot))
