import logging
import math
import re
from datetime import date, datetime, time, timezone
from typing import List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.featured_routes_config import (
    FEATURED_ROUTES_CHANNEL_ID,
    FEATURED_ROUTES_STAFF_ROLE_IDS,
)
from database.featured_routes import (
    FeatureRouteSelection,
    FeaturedRoute,
    FeaturedRoutesDataError,
    FeaturedRoutesIntegrationUnavailable,
)

logger = logging.getLogger("oryxie.cogs.featured_routes")

FEATURE_DATE_MARKER = re.compile(r"^FRDATE=(\d{4}-\d{2}-\d{2})$")
ROUTES_PER_PAGE = 25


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


def build_featured_routes_embed(
    selection: FeatureRouteSelection,
    routes: List[FeaturedRoute],
) -> discord.Embed:
    embed = discord.Embed(
        title=f"Featured Routes · {selection.feature_date.isoformat()}",
        description=(
            f"**Airport:** {selection.airport_name} "
            f"(`{selection.airport_icao}`)\n"
            f"**Date (UTC):** {selection.feature_date.isoformat()}"
        ),
        color=0x8A1538,
    )

    fields = []
    for category, field_title in (
        ("mainline", "Qatar Airways Mainline"),
        ("codeshare", "Codeshare"),
    ):
        category_routes = [route for route in routes if route.category == category]
        lines = [
            (
                f"{route.airline_emoji} | {route.flight_number} | "
                f"{route.origin_icao} → {route.destination_icao} | "
                f"{_format_flight_time(route.flight_time_seconds)} | "
                f"{route.aircraft_name or route.aircraft_icao or 'Unknown'}"
            )
            for route in category_routes
        ]
        if not lines:
            lines = ["No routes available."]

        chunks = []
        current = ""
        for line in lines:
            candidate = f"{current}\n{line}" if current else line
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

    if len(fields) > 25:
        raise FeaturedRoutesDataError(
            "The routes exceed the 25-field Discord embed limit."
        )
    for name, value in fields:
        embed.add_field(name=name, value=value, inline=False)

    total_length = (
        len(embed.title or "")
        + len(embed.description or "")
        + sum(len(field.name) + len(field.value) for field in embed.fields)
    )
    if total_length > 6000:
        raise FeaturedRoutesDataError(
            "The routes exceed Discord's total embed character limit."
        )

    embed.set_footer(text=f"FRDATE={selection.feature_date.isoformat()}")
    return embed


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
        self.page_count = max(1, math.ceil(len(routes) / ROUTES_PER_PAGE))
        self._add_page_items()

    def _add_page_items(self) -> None:
        start = self.page * ROUTES_PER_PAGE
        page_routes = self.routes[start : start + ROUTES_PER_PAGE]
        options = []
        for index, route in enumerate(page_routes, start=start):
            label = (
                f"{route.airline_code} {route.flight_number} · "
                f"{route.origin_icao}-{route.destination_icao}"
            )[:100]
            description = (
                f"{_format_flight_time(route.flight_time_seconds)} · "
                f"{route.aircraft_name or route.aircraft_icao or 'Aircraft unavailable'}"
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

        try:
            await self.cog._send_route_links(interaction, route)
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

    def _is_staff(self, interaction: discord.Interaction) -> bool:
        roles = getattr(interaction.user, "roles", [])
        return any(role.id in self.staff_role_ids for role in roles)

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
        marker = f"FRDATE={feature_date.isoformat()}"
        after = datetime.combine(
            feature_date,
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
                embed.footer and embed.footer.text == marker
                for embed in message.embeds
            ):
                return message
        return None

    async def _publish_for_date(self, feature_date: date):
        channel = await self._get_channel()
        publication = await self.model.get_publication(feature_date)
        if publication and publication.get("status") == "published":
            return publication, True

        existing_message = await self._find_existing_message(channel, feature_date)
        if existing_message:
            if publication:
                await self.model.mark_published(feature_date, existing_message.id)
            else:
                logger.warning(
                    "Found a Feature Routes announcement for %s without a "
                    "publication database record.",
                    feature_date.isoformat(),
                )
            return existing_message, True

        selection, routes = await self.model.get_routes_for_date(feature_date)
        if not routes:
            raise FeaturedRoutesDataError(
                f"No mainline or codeshare routes were found for "
                f"{selection.airport_name} ({selection.airport_icao}) on "
                f"{feature_date.isoformat()}."
            )
        embed = build_featured_routes_embed(selection, routes)

        claimed = await self.model.claim_publication(
            feature_date,
            selection,
            routes,
            channel.id,
        )
        if not claimed:
            publication = await self.model.get_publication(feature_date)
            if publication and publication.get("status") == "published":
                return publication, True
            raise RuntimeError(
                "A Feature Routes publication for this date is already in "
                "progress. Check the channel before retrying."
            )

        try:
            message = await channel.send(
                embed=embed,
                view=FeaturedRoutesDispatchView(self),
            )
        except Exception as exc:
            try:
                await self.model.mark_failed(feature_date, str(exc))
            except Exception:
                logger.exception(
                    "Could not record the failed Feature Routes publication."
                )
            raise

        try:
            await self.model.mark_published(feature_date, message.id)
        except Exception as exc:
            logger.exception(
                "Feature Routes announcement was sent but publication state "
                "could not be recorded."
            )
            raise RuntimeError(
                "The announcement was sent, but its publication status could "
                "not be recorded. Check the channel before retrying."
            ) from exc
        return message, False

    async def _open_dispatch(self, interaction: discord.Interaction) -> None:
        if not await _defer_ephemeral(interaction):
            return
        try:
            marker_text = None
            if interaction.message and interaction.message.embeds:
                footer = interaction.message.embeds[0].footer
                marker_text = footer.text if footer else None
            match = FEATURE_DATE_MARKER.fullmatch(marker_text or "")
            if not match:
                await interaction.followup.send(
                    "This Feature Routes announcement has no valid date marker.",
                    ephemeral=True,
                )
                return
            feature_date = date.fromisoformat(match.group(1))
            publication = await self.model.get_publication(feature_date)
            if not publication or publication.get("status") != "published":
                await interaction.followup.send(
                    "The saved route dispatch data is unavailable for this announcement.",
                    ephemeral=True,
                )
                return
            routes = self.model.routes_from_publication(publication)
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
    ) -> None:
        if not route.aircraft_icao:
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
            or route.aircraft_icao.upper() not in supported_aircraft
        ):
            await interaction.followup.send(
                f"Aircraft type {route.aircraft_icao} is not listed in the "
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
                aircraft_type=route.aircraft_icao,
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

        message = (
            f"**{route.airline_code} {route.flight_number}** · "
            f"{route.origin_icao} → {route.destination_icao}\n"
            f"SimBrief: {simbrief_link}\n"
            f"FlightAware: {flightaware_link}"
        )
        try:
            await interaction.user.send(message)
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
        try:
            message, already_published = await self._publish_for_date(_utc_today())
            if already_published:
                logger.info(
                    "Feature Routes for %s were already published/recovered.",
                    _utc_today().isoformat(),
                )
            else:
                logger.info(
                    "Published Feature Routes announcement %s.",
                    message.id,
                )
        except FeaturedRoutesIntegrationUnavailable as exc:
            logger.error("Feature Routes publication skipped: %s", exc)
        except Exception:
            logger.exception("The scheduled Feature Routes publication failed.")

    @daily_publisher.before_loop
    async def before_daily_publisher(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="review",
        description="Review Feature Routes for a UTC date.",
    )
    @app_commands.describe(feature_date="Date to review in YYYY-MM-DD format; defaults to today UTC.")
    async def review(
        self,
        interaction: discord.Interaction,
        feature_date: Optional[str] = None,
    ) -> None:
        if not self._is_staff(interaction):
            try:
                await interaction.response.send_message(
                    "Limited to Executives and Managers only.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                logger.warning(
                    "Could not send /review permission response.",
                    exc_info=True,
                )
            return
        if not await _defer_ephemeral(interaction):
            return
        try:
            target_date = _parse_feature_date(feature_date)
            publication = await self.model.get_publication(target_date)
            if publication:
                selection = FeatureRouteSelection(
                    feature_date=target_date,
                    airport_name=publication["airport_name"],
                    airport_icao=publication["airport_icao"],
                )
                routes = self.model.routes_from_publication(publication)
                status = publication.get("status", "unknown")
                embed = build_featured_routes_embed(selection, routes)
                review_status = f"Publication status: **{status}**"
                if publication.get("last_error"):
                    review_status += (
                        f"\nLast error: {str(publication['last_error'])[:1200]}"
                    )
            else:
                selection, routes = await self.model.get_routes_for_date(target_date)
                embed = build_featured_routes_embed(selection, routes)
                review_status = "Preview — not published."
            await interaction.followup.send(
                content=review_status,
                embed=embed,
                ephemeral=True,
            )
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        except FeaturedRoutesIntegrationUnavailable as exc:
            await interaction.followup.send(
                f"Feature Routes preview unavailable: {exc}",
                ephemeral=True,
            )
        except discord.HTTPException:
            logger.warning("Could not respond to /review interaction.", exc_info=True)
        except Exception:
            logger.exception("Could not review Feature Routes.")
            await interaction.followup.send(
                "I couldn't load the Feature Routes review. Check the bot logs.",
                ephemeral=True,
            )

    @app_commands.command(
        name="featured_routes_publish",
        description="Manually publish Feature Routes for a UTC date.",
    )
    @app_commands.describe(
        feature_date="Date to publish in YYYY-MM-DD format; defaults to today UTC."
    )
    async def featured_routes_publish(
        self,
        interaction: discord.Interaction,
        feature_date: Optional[str] = None,
    ) -> None:
        if not self._is_staff(interaction):
            try:
                await interaction.response.send_message(
                    "Limited to Executives and Managers only.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                logger.warning(
                    "Could not send manual publication permission response.",
                    exc_info=True,
                )
            return
        if not await _defer_ephemeral(interaction):
            return
        try:
            target_date = _parse_feature_date(feature_date)
            message, already_published = await self._publish_for_date(target_date)
            if already_published:
                await interaction.followup.send(
                    f"Feature Routes for {target_date.isoformat()} were already "
                    "published; no duplicate was sent.",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                f"Published Feature Routes for {target_date.isoformat()}: "
                f"{message.jump_url}",
                ephemeral=True,
            )
        except FeaturedRoutesIntegrationUnavailable as exc:
            await interaction.followup.send(
                f"Publication is blocked: {exc}",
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
