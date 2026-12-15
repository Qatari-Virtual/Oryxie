import logging
import math
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from database.featured_routes_model import (
    FeatureRouteSelection,
    FeaturedRoute,
    FeaturedRoutesDataError,
)
from services.flight_board_service import FlightBoardService

FEATURED_ROUTES_CHANNEL_ID = 1580274661525028874
FEATURED_ROUTES_MANAGER_ROLE_ID = 1150344935095152731
FEATURED_ROUTES_EXECUTIVE_ROLE_ID = 1090751678564810913
FEATURED_ROUTES_STAFF_ROLE_IDS = frozenset(
    {
        FEATURED_ROUTES_MANAGER_ROLE_ID,
        FEATURED_ROUTES_EXECUTIVE_ROLE_ID,
    }
)

logger = logging.getLogger("oryxie.cogs.featured_routes")

FEATURE_DATE_MARKER = re.compile(r"Featured Routes \| (\d{4}-\d{2}-\d{2})")
HEADING_EMOJI = "<:qatari:1094679033205227580>"
ROUTES_PER_PAGE = 25
MAINLINE_COLOR = 0x8A1538
CODESHARE_COLOR = 0xD4AF37


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def _parse_feature_date(value: Optional[str]) -> date:
    if not value:
        return _utc_today()
    try:
        return date.fromisoformat(value.strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("Use the date format YYYY-MM-DD.") from exc


async def _defer_ephemeral(interaction: discord.Interaction) -> bool:
    try:
        await interaction.response.defer(ephemeral=True)
        return True
    except discord.HTTPException:
        logger.warning(
            "Could not acknowledge Feature Routes interaction for user %s.",
            interaction.user.id,
            exc_info=True,
        )
        return False


def _format_flight_time(seconds: Optional[int]) -> str:
    if seconds is None or seconds < 0:
        return "Unknown"
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    return f"{hours:02d}:{minutes:02d}"


def _country_flag(iso_country: str) -> str:
    code = (iso_country or "").strip().upper()
    if len(code) == 2 and code.isascii() and code.isalpha():
        return "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in code)
    return "✈️"


def _airport_info(flightdata, icao: str) -> Tuple[str, str]:
    db = getattr(flightdata, "airports_db", None) or {}
    row = db.get(icao.strip().upper()) or {}
    city = str(row.get("municipality") or row.get("name") or icao).strip()
    flag = _country_flag(str(row.get("iso_country") or ""))
    return flag, city


def _valid_until_timestamp(feature_date: date) -> int:
    valid_until = datetime.combine(
        feature_date,
        time(hour=18, minute=0),
        tzinfo=timezone.utc,
    )
    return int(valid_until.timestamp())


def _format_mainline_lines(
    selection: FeatureRouteSelection,
    mainline_routes: List[FeaturedRoute],
    flightdata=None,
) -> List[str]:
    if not mainline_routes:
        return ["No routes available."]

    by_airport: dict[str, dict[str, List[FeaturedRoute]]] = {}
    for route in mainline_routes:
        target = (
            route.destination_icao
            if route.origin_icao == "OTHH"
            else route.origin_icao
        )
        bucket = by_airport.setdefault(target, {"out": [], "in": []})
        if route.origin_icao == "OTHH":
            bucket["out"].append(route)
        else:
            bucket["in"].append(route)

    ordered_airports = [a for a in selection.airports if a in by_airport]
    for a in by_airport:
        if a not in ordered_airports:
            ordered_airports.append(a)

    lines: List[str] = []
    for airport_icao in ordered_airports:
        bucket = by_airport[airport_icao]
        flag, city = _airport_info(flightdata, airport_icao)
        out_routes = bucket["out"]
        in_routes = bucket["in"]
        pair_count = max(len(out_routes), len(in_routes))

        block_lines = [f"{flag} **{city}** · `{airport_icao}`"]
        for i in range(pair_count):
            out_r = out_routes[i] if i < len(out_routes) else None
            in_r = in_routes[i] if i < len(in_routes) else None
            emoji = (out_r or in_r).airline_emoji
            if out_r and in_r:
                route_line = (
                    f"{emoji} **{out_r.flight_number} ⇄ {in_r.flight_number}** · "
                    f"{_format_flight_time(out_r.flight_time_seconds)} / "
                    f"{_format_flight_time(in_r.flight_time_seconds)}"
                )
            elif out_r:
                route_line = (
                    f"{emoji} **{out_r.flight_number}** · "
                    f"{out_r.origin_icao} → {out_r.destination_icao} · "
                    f"{_format_flight_time(out_r.flight_time_seconds)}"
                )
            else:
                route_line = (
                    f"{emoji} **{in_r.flight_number}** · "
                    f"{in_r.origin_icao} → {in_r.destination_icao} · "
                    f"{_format_flight_time(in_r.flight_time_seconds)}"
                )

            aircraft_list: List[str] = []
            for r in (out_r, in_r):
                if not r:
                    continue
                for ac in (r.aircraft_icaos or r.aircraft_names):
                    if ac not in aircraft_list:
                        aircraft_list.append(ac)
            ac_chips = " ".join(f"`{ac}`" for ac in aircraft_list) or "`Unknown`"
            block_lines.append(route_line)
            block_lines.append(ac_chips)

        lines.append("\n".join(block_lines))
    return lines


def build_featured_routes_embeds(
    selection: FeatureRouteSelection,
    routes: List[FeaturedRoute],
    flightdata=None,
) -> List[discord.Embed]:
    airports_display = ", ".join(f"`{code}`" for code in selection.airports) or "Unknown"
    base_heading = (
        f"## {HEADING_EMOJI} Featured Routes | {selection.feature_date.isoformat()}"
    )
    valid_ts = _valid_until_timestamp(selection.feature_date)
    body_description = (
        f"**Airports:** {airports_display}\n"
        f"**Featured Date (UTC):** {selection.feature_date.isoformat()}\n\n"
        f"🇶🇦 **Qatar Airways Mainline** · **2.0×** multiplier\n"
        f"🤝 **Codeshare** · **1.5×** multiplier\n"
        f"⏳ Valid for takeoff until <t:{valid_ts}:F> (<t:{valid_ts}:R>)"
    )
    footer_text = "Happy flying! 🛫"
    embed_color = MAINLINE_COLOR

    fields: List[Tuple[str, str]] = []
    mainline_routes = [r for r in routes if r.category == "mainline"]
    codeshare_routes = [r for r in routes if r.category == "codeshare"]

    codeshare_lines = []
    for route in codeshare_routes:
        dep_flag, _ = _airport_info(flightdata, route.origin_icao)
        ac_chips = " ".join(
            f"`{ac}`" for ac in (route.aircraft_icaos or route.aircraft_names)
        ) or "`Unknown`"
        codeshare_lines.append(
            f"{dep_flag} {route.airline_emoji} **{route.flight_number}** · "
            f"{route.origin_icao} → {route.destination_icao} · "
            f"{_format_flight_time(route.flight_time_seconds)}\n{ac_chips}"
        )
    if not codeshare_lines:
        codeshare_lines = ["No routes available."]

    sections = (
        ("Qatar Airways Mainline", _format_mainline_lines(selection, mainline_routes, flightdata)),
        ("Codeshare", codeshare_lines),
    )

    for field_title, lines in sections:
        chunks = []
        current = ""
        for line in lines:
            separator = "\n\n" if current and field_title == "Qatar Airways Mainline" else "\n"
            candidate = f"{current}{separator}{line}" if current else line
            if len(candidate) > 1024:
                if not current:
                    raise FeaturedRoutesDataError(
                        "A formatted route exceeds Discord's embed field limit."
                    )
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)

        for index, chunk in enumerate(chunks):
            suffix = "" if index == 0 else f" (continued {index + 1})"
            fields.append((f"{field_title}{suffix}", chunk))

    embed_groups: List[List[Tuple[str, str]]] = []
    current_group: List[Tuple[str, str]] = []
    base_overhead = len(base_heading) + 20 + len(body_description) + len(footer_text)
    current_chars = base_overhead

    for name, value in fields:
        field_len = len(name) + len(value)
        if current_group and (
            len(current_group) >= 25 or current_chars + field_len > 5800
        ):
            embed_groups.append(current_group)
            current_group = []
            current_chars = base_overhead
        current_group.append((name, value))
        current_chars += field_len

    if current_group:
        embed_groups.append(current_group)

    total_parts = len(embed_groups)
    embeds: List[discord.Embed] = []
    for part_idx, group in enumerate(embed_groups, start=1):
        heading = (
            base_heading
            if total_parts == 1
            else f"{base_heading} (Part {part_idx}/{total_parts})"
        )
        part_description = (
            f"{heading}\n{body_description}" if part_idx == 1 else heading
        )
        embed = discord.Embed(
            description=part_description,
            color=embed_color,
        )
        for name, value in group:
            embed.add_field(name=name, value=value, inline=False)
        embed.set_footer(text=footer_text)
        embeds.append(embed)

    return embeds


class FeaturedRouteAircraftSelectView(discord.ui.View):
    def __init__(
        self,
        cog: "FeaturedRoutesCog",
        route: FeaturedRoute,
    ):
        super().__init__(timeout=180)
        self.cog = cog
        self.route = route
        options = [
            discord.SelectOption(
                label=aircraft_icao[:100],
                description=f"{route.airline_code} {route.flight_number} · {route.origin_icao} → {route.destination_icao}"[:100],
                value=aircraft_icao,
            )
            for aircraft_icao in route.aircraft_icaos[:25]
        ]
        select = discord.ui.Select(
            placeholder="Select aircraft to dispatch",
            min_values=1,
            max_values=1,
            options=options,
        )
        select.callback = self._aircraft_selected
        self.add_item(select)

    async def _aircraft_selected(self, interaction: discord.Interaction) -> None:
        if not await _defer_ephemeral(interaction):
            return
        try:
            aircraft_icao = interaction.data["values"][0]
        except (KeyError, IndexError, TypeError):
            await interaction.followup.send(
                "That aircraft selection is invalid. Please open Dispatch again.",
                ephemeral=True,
            )
            return
        try:
            await self.cog._send_route_links(interaction, self.route, aircraft_icao)
        except discord.HTTPException:
            logger.warning(
                "Could not complete Feature Routes aircraft selection.",
                exc_info=True,
            )


class FeaturedRouteSelectView(discord.ui.View):
    def __init__(
        self,
        cog: "FeaturedRoutesCog",
        feature_date: date,
        routes: List[FeaturedRoute],
        page: int = 0,
    ):
        super().__init__(timeout=180)
        self.cog = cog
        self.feature_date = feature_date
        self.routes = routes
        self.page = page
        self.page_count = max(1, math.ceil(len(self.routes) / ROUTES_PER_PAGE))
        self._add_page_items()

    def _add_page_items(self) -> None:
        start = self.page * ROUTES_PER_PAGE
        page_items = self.routes[start : start + ROUTES_PER_PAGE]
        options = []
        for index, route in enumerate(page_items, start=start):
            label = (
                f"{route.airline_code} {route.flight_number} · "
                f"{route.origin_icao}-{route.destination_icao}"
            )[:100]
            aircraft_label = (
                ", ".join(route.aircraft_icaos or route.aircraft_names)
                or "Aircraft unavailable"
            )
            description = (
                f"{_format_flight_time(route.flight_time_seconds)} · "
                f"{aircraft_label}"
            )[:100]
            options.append(
                discord.SelectOption(
                    label=label,
                    description=description,
                    value=str(index),
                    emoji=route.airline_emoji
                    if route.airline_emoji and not route.airline_emoji.startswith("<:")
                    else None,
                )
            )

        select = discord.ui.Select(
            placeholder="Select one route to dispatch",
            min_values=1,
            max_values=1,
            options=options,
        )
        select.callback = self._route_selected
        self.add_item(select)

        previous = discord.ui.Button(
            label="Previous",
            style=discord.ButtonStyle.secondary,
            disabled=self.page <= 0,
        )
        previous.callback = self._previous_page
        self.add_item(previous)

        next_page = discord.ui.Button(
            label="Next",
            style=discord.ButtonStyle.secondary,
            disabled=self.page >= self.page_count - 1,
        )
        next_page.callback = self._next_page
        self.add_item(next_page)

    async def _route_selected(self, interaction: discord.Interaction) -> None:
        if not await _defer_ephemeral(interaction):
            return
        try:
            selected_index = int(interaction.data["values"][0])
            route = self.routes[selected_index]
        except (KeyError, IndexError, TypeError, ValueError):
            await interaction.followup.send(
                "That route selection is invalid. Please open Dispatch again.",
                ephemeral=True,
            )
            return

        if len(route.aircraft_icaos) > 1:
            await interaction.followup.send(
                f"Select an aircraft for **{route.airline_code} {route.flight_number}** "
                f"({route.origin_icao} → {route.destination_icao}):",
                view=FeaturedRouteAircraftSelectView(self.cog, route),
                ephemeral=True,
            )
            return

        aircraft_icao = route.aircraft_icaos[0] if route.aircraft_icaos else None
        try:
            await self.cog._send_route_links(interaction, route, aircraft_icao)
        except discord.HTTPException:
            logger.warning(
                "Could not complete Feature Routes selection interaction.",
                exc_info=True,
            )

    async def _change_page(self, interaction: discord.Interaction, page: int) -> None:
        self.page = page
        self.clear_items()
        self._add_page_items()
        try:
            await interaction.response.edit_message(
                content=(
                    f"Select a route to dispatch "
                    f"(page {self.page + 1} of {self.page_count})."
                ),
                view=self,
            )
        except discord.HTTPException:
            logger.warning(
                "Could not update expired Feature Routes pagination interaction.",
                exc_info=True,
            )

    async def _previous_page(self, interaction: discord.Interaction) -> None:
        if self.page > 0:
            await self._change_page(interaction, self.page - 1)

    async def _next_page(self, interaction: discord.Interaction) -> None:
        if self.page < self.page_count - 1:
            await self._change_page(interaction, self.page + 1)


class FeaturedRoutesDispatchView(discord.ui.View):
    def __init__(self, cog: "FeaturedRoutesCog"):
        super().__init__(timeout=None)
        self.cog = cog
        button = discord.ui.Button(
            label="Dispatch",
            style=discord.ButtonStyle.primary,
            custom_id="featured_routes:dispatch",
        )
        button.callback = self._dispatch
        self.add_item(button)

    async def _dispatch(self, interaction: discord.Interaction) -> None:
        await self.cog._open_dispatch(interaction)


class FeaturedRoutesPreviewView(discord.ui.View):
    def __init__(
        self,
        cog: "FeaturedRoutesCog",
        available_dates: List[Tuple[date, Tuple[str, ...]]],
    ):
        super().__init__(timeout=180)
        self.cog = cog
        today = _utc_today()
        options = []
        for feature_date, airports in available_dates[:25]:
            label = feature_date.isoformat()
            if feature_date == today:
                label = f"{label} (Today)"
            description = (", ".join(airports) or "No airports")[:100]
            options.append(
                discord.SelectOption(
                    label=label[:100],
                    description=description,
                    value=feature_date.isoformat(),
                )
            )

        select = discord.ui.Select(
            placeholder="Select a date to preview",
            min_values=1,
            max_values=1,
            options=options,
        )
        select.callback = self._date_selected
        self.add_item(select)

    async def _date_selected(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.defer()
        except discord.HTTPException:
            logger.warning(
                "Could not acknowledge Feature Routes preview selection.",
                exc_info=True,
            )
            return

        try:
            selected_date = date.fromisoformat(interaction.data["values"][0])
        except (KeyError, IndexError, TypeError, ValueError):
            await interaction.edit_original_response(
                content="That date selection is invalid. Please run `/featured_routes_preview` again.",
                embed=None,
                view=self,
            )
            return

        try:
            selection, routes = await self.cog.model.get_routes_for_date(selected_date)
            embeds = build_featured_routes_embeds(
                selection, routes, getattr(self.cog.bot, "flightdata", None)
            )
            await interaction.edit_original_response(
                content=f"Preview for **{selected_date.isoformat()}** (UTC):",
                embed=embeds[0],
                view=self,
            )
            for extra_embed in embeds[1:]:
                await interaction.followup.send(embed=extra_embed, ephemeral=True)
        except FeaturedRoutesDataError as exc:
            await interaction.edit_original_response(
                content=f"Feature Routes preview unavailable for {selected_date.isoformat()}: {exc}",
                embed=None,
                view=self,
            )
        except Exception:
            logger.exception("Could not load Feature Routes preview for %s.", selected_date)
            await interaction.edit_original_response(
                content="I couldn't load that Feature Routes preview. Check the bot logs.",
                embed=None,
                view=self,
            )


class FeaturedRoutesCog(commands.Cog):
    """Publishes daily feature routes and dispatches selected route links."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.model = bot.featured_routes_model
        self.dispatch_view = FeaturedRoutesDispatchView(self)
        if FEATURED_ROUTES_CHANNEL_ID > 0:
            self.channel_id = FEATURED_ROUTES_CHANNEL_ID
        else:
            self.channel_id = None
            logger.error(
                "FEATURED_ROUTES_CHANNEL_ID is not set in "
                "cogs/featured_routes_config.py; Feature Routes announcements "
                "are disabled."
            )
        self.staff_role_ids = FEATURED_ROUTES_STAFF_ROLE_IDS
        if not self.staff_role_ids:
            logger.error(
                "No Feature Routes staff role IDs are configured in "
                "cogs/featured_routes_config.py; staff commands will deny access."
            )
        self.daily_publisher.start()

    async def cog_load(self) -> None:
        self.bot.add_view(self.dispatch_view)

    def cog_unload(self) -> None:
        self.daily_publisher.cancel()
        self.dispatch_view.stop()

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type != discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "")
        if not custom_id.startswith("frfb:"):
            return
        if not await _defer_ephemeral(interaction):
            return
        try:
            _, flight_num, dep, arr, aircraft_icao, duration_str = custom_id.split(":", 5)
            duration_sec = int(duration_str) if duration_str.isdigit() else 0
            fb_service = getattr(self.bot, "flight_board_service", None) or FlightBoardService(self.bot)
            aircraft_name = fb_service.aircraft_db.get("infinite_flight", {}).get(
                aircraft_icao, aircraft_icao
            )
            livery = "Qatar Airways" if flight_num.upper().startswith("QR") else ""
            routes_model = getattr(self.bot, "routes_model", None)
            if routes_model is not None:
                try:
                    route_data = await routes_model.find_route_by_fltnum(flight_num)
                    if route_data and route_data.get("livery"):
                        livery = route_data["livery"]
                except Exception:
                    logger.warning(
                        "Could not look up livery for Flight Board post %s.",
                        flight_num,
                        exc_info=True,
                    )

            flight_data = {
                "flight_num": flight_num,
                "departure": dep,
                "arrival": arr,
                "duration": duration_sec,
                "aircraft": aircraft_icao,
                "aircraft_name": aircraft_name,
                "livery": livery,
                "status": "Scheduled",
                "pilot_name": interaction.user.display_name,
                "pilot_id": interaction.user.id,
            }
            msg = await fb_service.post_flight_board(flight_data)
            if msg:
                await interaction.followup.send(
                    f"✅ Live board is posted: {msg.jump_url}",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    "❌ Failed to post flight to the Flight Board.",
                    ephemeral=True,
                )
        except Exception:
            logger.exception("Failed to post Featured Route to Flight Board.")
            try:
                await interaction.followup.send(
                    "❌ Error posting to the Flight Board.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                pass

    async def _is_staff(self, interaction: discord.Interaction) -> bool:
        pilots_model = getattr(self.bot, "pilots_model", None)
        if pilots_model is None:
            return False
        return await pilots_model.is_senior_management(str(interaction.user.id))

    async def _get_channel(self):
        if self.channel_id is None:
            raise RuntimeError(
                "FEATURED_ROUTES_CHANNEL_ID is not set in "
                "cogs/featured_routes_config.py."
            )
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            channel = await self.bot.fetch_channel(self.channel_id)
        if not hasattr(channel, "send") or not hasattr(channel, "history"):
            raise RuntimeError(
                "FEATURED_ROUTES_CHANNEL_ID must refer to a text channel with "
                "message-history access."
            )
        return channel

    async def _find_existing_message(self, channel, feature_date: date):
        marker = f"Featured Routes | {feature_date.isoformat()}"
        after = datetime.combine(
            feature_date - timedelta(days=1),
            time.min,
            tzinfo=timezone.utc,
        ) - timedelta(seconds=1)
        before = datetime.combine(
            feature_date + timedelta(days=1),
            time.min,
            tzinfo=timezone.utc,
        )
        async for message in channel.history(
            limit=None,
            oldest_first=False,
            after=after,
            before=before,
        ):
            if self.bot.user and message.author.id != self.bot.user.id:
                continue
            if any(
                marker in ((embed.description or "") + "\n" + (embed.title or ""))
                for embed in message.embeds
            ):
                return message
        return None

    async def _publish_for_date(self, feature_date: date):
        channel = await self._get_channel()
        existing_message = await self._find_existing_message(channel, feature_date)
        if existing_message:
            return existing_message, True

        selection, routes = await self.model.get_routes_for_date(feature_date)
        if not routes:
            raise FeaturedRoutesDataError(
                f"No mainline or codeshare routes were found for "
                f"{', '.join(selection.airports)} on "
                f"{feature_date.isoformat()}."
            )
        embeds = build_featured_routes_embeds(
            selection, routes, getattr(self.bot, "flightdata", None)
        )
        last_index = len(embeds) - 1
        sent_messages = []
        for idx, embed in enumerate(embeds):
            msg = await channel.send(
                embed=embed,
                view=FeaturedRoutesDispatchView(self) if idx == last_index else None,
            )
            sent_messages.append(msg)
        return sent_messages[-1], False

    async def _open_dispatch(self, interaction: discord.Interaction) -> None:
        if not await _defer_ephemeral(interaction):
            return
        try:
            marker_text = ""
            if interaction.message and interaction.message.embeds:
                first_embed = interaction.message.embeds[0]
                marker_text = (
                    (first_embed.description or "")
                    + "\n"
                    + (first_embed.title or "")
                )
            match = FEATURE_DATE_MARKER.search(marker_text)
            if not match:
                await interaction.followup.send(
                    "This Feature Routes announcement has no valid date marker.",
                    ephemeral=True,
                )
                return
            feature_date = date.fromisoformat(match.group(1))
            valid_ts = _valid_until_timestamp(feature_date)
            if datetime.now(timezone.utc).timestamp() >= valid_ts:
                await interaction.followup.send(
                    f"These Featured Routes expired on <t:{valid_ts}:F>.",
                    ephemeral=True,
                )
                return
            _, routes = await self.model.get_routes_for_date(feature_date)
            if not routes:
                await interaction.followup.send(
                    "There are no dispatchable routes in this announcement.",
                    ephemeral=True,
                )
                return
            view = FeaturedRouteSelectView(self, feature_date, routes)
            await interaction.followup.send(
                f"Select a route to dispatch (page 1 of {view.page_count}).",
                view=view,
                ephemeral=True,
            )
        except FeaturedRoutesDataError as exc:
            await interaction.followup.send(
                f"Could not load routes for this announcement: {exc}",
                ephemeral=True,
            )
        except discord.HTTPException:
            logger.warning(
                "Could not complete Feature Routes dispatch interaction.",
                exc_info=True,
            )
        except Exception:
            logger.exception("Could not open Feature Routes dispatch selection.")
            try:
                await interaction.followup.send(
                    "I couldn't load these routes. Please contact staff.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                logger.warning(
                    "Could not send the Feature Routes dispatch error response.",
                    exc_info=True,
                )

    async def _send_route_links(
        self,
        interaction: discord.Interaction,
        route: FeaturedRoute,
        aircraft_icao: Optional[str],
    ) -> None:
        if not aircraft_icao:
            await interaction.followup.send(
                "This route has no aircraft ICAO, so a SimBrief plan cannot be generated.",
                ephemeral=True,
            )
            return
        simbrief_service = getattr(self.bot, "simbrief_service", None)
        if simbrief_service is None:
            await interaction.followup.send(
                "The SimBrief/FlightAware link service is unavailable.",
                ephemeral=True,
            )
            return
        aircraft_data = getattr(simbrief_service, "aircraft_data", None) or {}
        supported_aircraft = aircraft_data.get("infinite_flight", {})
        if (
            not isinstance(supported_aircraft, dict)
            or aircraft_icao.upper() not in supported_aircraft
        ):
            await interaction.followup.send(
                f"Aircraft type {aircraft_icao} is not listed in the "
                "SimBrief aircraft configuration.",
                ephemeral=True,
            )
            return

        pilots_model = getattr(self.bot, "pilots_model", None)
        if pilots_model is None:
            await interaction.followup.send(
                "Pilot callsign lookup is unavailable.",
                ephemeral=True,
            )
            return

        try:
            pilot = await pilots_model.get_pilot_by_discord_id(
                str(interaction.user.id)
            )
            callsign = (pilot or {}).get("callsign")
            if not callsign:
                await interaction.followup.send(
                    "Your pilot callsign is not linked. Please contact staff.",
                    ephemeral=True,
                )
                return
            simbrief_link = simbrief_service.generate_dispatch_link(
                origin=route.origin_icao,
                destination=route.destination_icao,
                aircraft_type=aircraft_icao,
                callsign=callsign,
                flight_number=route.flight_number,
            )
            flightaware_link = simbrief_service.generate_flightaware_link(
                origin=route.origin_icao,
                destination=route.destination_icao,
            )
        except Exception:
            logger.exception(
                "Could not generate dispatch links for route %s.",
                route.flight_number,
            )
            await interaction.followup.send(
                "I couldn't generate links for that route. Please contact staff.",
                ephemeral=True,
            )
            return

        flightdata = getattr(self.bot, "flightdata", None)
        dep_flag, dep_city = _airport_info(flightdata, route.origin_icao)
        arr_flag, arr_city = _airport_info(flightdata, route.destination_icao)
        is_codeshare = route.category == "codeshare"
        multiplier_label = "1.5× Codeshare" if is_codeshare else "2.0× Mainline"
        embed_color = MAINLINE_COLOR

        dm_embed = discord.Embed(
            title=f"✈️ Flight Dispatched · {route.flight_number}",
            description=(
                f"{dep_flag} **{dep_city}** (`{route.origin_icao}`)  "
                f"──✈️──  "
                f"{arr_flag} **{arr_city}** (`{route.destination_icao}`)"
            ),
            color=embed_color,
        )
        dm_embed.add_field(
            name="Flight Time",
            value=_format_flight_time(route.flight_time_seconds),
            inline=True,
        )
        dm_embed.add_field(name="Aircraft", value=f"`{aircraft_icao}`", inline=True)
        dm_embed.add_field(name="Callsign", value=f"`{callsign}`", inline=True)
        dm_embed.add_field(name="Multiplier", value=multiplier_label, inline=True)
        dm_embed.set_footer(
            text=(
                f"Happy flying! 🛫 · Dispatched at "
                f"{datetime.now(timezone.utc).strftime('%H:%M')} UTC"
            )
        )

        dm_view = discord.ui.View(timeout=None)
        dm_view.add_item(
            discord.ui.Button(
                label="Open SimBrief",
                emoji="📋",
                style=discord.ButtonStyle.link,
                url=simbrief_link,
            )
        )
        dm_view.add_item(
            discord.ui.Button(
                label="FlightAware",
                emoji="🛰️",
                style=discord.ButtonStyle.link,
                url=flightaware_link,
            )
        )
        duration_sec = (
            route.flight_time_seconds
            if route.flight_time_seconds and route.flight_time_seconds > 0
            else 0
        )
        fb_custom_id = (
            f"frfb:{route.flight_number}:{route.origin_icao}:"
            f"{route.destination_icao}:{aircraft_icao}:{duration_sec}"
        )[:100]
        dm_view.add_item(
            discord.ui.Button(
                label="Flight Board",
                emoji="🛫",
                style=discord.ButtonStyle.primary,
                custom_id=fb_custom_id,
            )
        )

        try:
            await interaction.user.send(embed=dm_embed, view=dm_view)
        except discord.Forbidden:
            await interaction.followup.send(
                "I couldn't DM you. Please enable direct messages from this server.",
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            logger.exception(
                "Discord rejected Feature Routes DM for user %s.",
                interaction.user.id,
            )
            await interaction.followup.send(
                "Discord couldn't deliver the DM. Please try again later.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            "Both route links were sent to your DMs.",
            ephemeral=True,
        )

    @tasks.loop(time=time(hour=18, minute=0, tzinfo=timezone.utc))
    async def daily_publisher(self) -> None:
        target_date = _utc_today() + timedelta(days=1)
        try:
            message, already_published = await self._publish_for_date(target_date)
            if already_published:
                logger.info(
                    "Feature Routes for %s were already published.",
                    target_date.isoformat(),
                )
            else:
                logger.info(
                    "Published Feature Routes announcement %s for %s.",
                    message.id,
                    target_date.isoformat(),
                )
        except FeaturedRoutesDataError as exc:
            logger.warning("Feature Routes publication skipped: %s", exc)
        except Exception:
            logger.exception("The scheduled Feature Routes publication failed.")

    @daily_publisher.before_loop
    async def before_daily_publisher(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="featured_routes_preview",
        description="Preview Feature Routes from available dates (±5 days UTC).",
    )
    @app_commands.describe(
        feature_date="Optional specific date in YYYY-MM-DD format; omit to pick from ±5 days."
    )
    async def featured_routes_preview(
        self,
        interaction: discord.Interaction,
        feature_date: Optional[str] = None,
    ) -> None:
        if not await _defer_ephemeral(interaction):
            return
        if not await self._is_staff(interaction):
            await interaction.followup.send(
                "Limited to QRV001–QRV007 only.",
                ephemeral=True,
            )
            return
        try:
            if feature_date:
                target_date = _parse_feature_date(feature_date)
                selection, routes = await self.model.get_routes_for_date(target_date)
                embeds = build_featured_routes_embeds(
            selection, routes, getattr(self.bot, "flightdata", None)
        )
                await interaction.followup.send(
                    content=f"Preview for **{target_date.isoformat()}** (UTC):",
                    embed=embeds[0],
                    ephemeral=True,
                )
                for extra_embed in embeds[1:]:
                    await interaction.followup.send(embed=extra_embed, ephemeral=True)
                return

            today = _utc_today()
            start_date = today - timedelta(days=5)
            end_date = today + timedelta(days=5)
            available_dates = await self.model.get_available_dates(
                start_date, end_date
            )
            if not available_dates:
                await interaction.followup.send(
                    f"No featured routes are scheduled between "
                    f"**{start_date.isoformat()}** and **{end_date.isoformat()}** (UTC).",
                    ephemeral=True,
                )
                return

            view = FeaturedRoutesPreviewView(self, available_dates)
            await interaction.followup.send(
                f"Select a date to preview ({start_date.isoformat()} to {end_date.isoformat()} UTC):",
                view=view,
                ephemeral=True,
            )
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        except FeaturedRoutesDataError as exc:
            await interaction.followup.send(
                f"Feature Routes preview unavailable: {exc}",
                ephemeral=True,
            )
        except discord.HTTPException:
            logger.warning(
                "Could not respond to /featured_routes_preview interaction.",
                exc_info=True,
            )
        except Exception:
            logger.exception("Could not preview Feature Routes.")
            await interaction.followup.send(
                "I couldn't load the Feature Routes preview. Check the bot logs.",
                ephemeral=True,
            )

    @app_commands.command(
        name="featured_routes_publish",
        description="Manually publish Feature Routes for a UTC date.",
    )
    @app_commands.describe(
        feature_date="Date in featured_routes (YYYY-MM-DD); defaults to active/upcoming UTC feature date."
    )
    async def featured_routes_publish(
        self,
        interaction: discord.Interaction,
        feature_date: Optional[str] = None,
    ) -> None:
        if not await _defer_ephemeral(interaction):
            return
        if not await self._is_staff(interaction):
            await interaction.followup.send(
                "Limited to QRV001–QRV007 only.",
                ephemeral=True,
            )
            return
        try:
            if feature_date:
                target_date = _parse_feature_date(feature_date)
            else:
                now_utc = datetime.now(timezone.utc)
                target_date = (
                    now_utc.date() + timedelta(days=1)
                    if now_utc.hour >= 18
                    else now_utc.date()
                )
            message, already_published = await self._publish_for_date(target_date)
            if already_published:
                await interaction.followup.send(
                    f"Feature Routes for {target_date.isoformat()} were already "
                    "published in the channel; no duplicate was sent.",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                f"Published Feature Routes for {target_date.isoformat()}: "
                f"{message.jump_url}",
                ephemeral=True,
            )
        except FeaturedRoutesDataError as exc:
            await interaction.followup.send(
                f"Publication skipped: {exc}",
                ephemeral=True,
            )
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        except discord.HTTPException:
            logger.warning(
                "Could not respond to manual Feature Routes publication interaction.",
                exc_info=True,
            )
        except Exception as exc:
            logger.exception("Manual Feature Routes publication failed.")
            await interaction.followup.send(
                f"Feature Routes publication failed: {str(exc)[:1500]}",
                ephemeral=True,
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FeaturedRoutesCog(bot))
