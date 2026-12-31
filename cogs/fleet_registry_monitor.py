"""Background monitor alerting staff when a new aircraft appears in OryxGate."""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Set

import discord
from discord.ext import commands, tasks

logger = logging.getLogger(__name__)

DEFAULT_FLEET_ALERT_CHANNEL_ID = 1140692016339091537
POLL_INTERVAL_MINUTES = 15


def _extract_fleet_items(payload: Any) -> List[Dict[str, Any]]:
    """Extract the list of fleet aircraft dicts from an OryxGate /fleet/live payload."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    data = payload.get("data", payload)
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        aircraft = data.get("aircraft")
        if isinstance(aircraft, list):
            return [item for item in aircraft if isinstance(item, dict)]
        for value in data.values():
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


class FleetRegistryMonitor(commands.Cog):
    """Detects newly added IF organization aircraft not yet present in live_aircraft."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        raw_ch = os.getenv("FLEET_REGISTRY_ALERT_CHANNEL_ID", "").strip()
        self.alert_channel_id = int(raw_ch) if raw_ch.isdigit() else DEFAULT_FLEET_ALERT_CHANNEL_ID
        self._alerted_org_ids: Set[str] = set()
        self._check_fleet_registry.start()

    def cog_unload(self) -> None:
        self._check_fleet_registry.cancel()

    async def _resolve_alert_channel(self) -> discord.abc.Messageable | None:
        channel = self.bot.get_channel(self.alert_channel_id)
        if channel is not None:
            return channel
        try:
            return await self.bot.fetch_channel(self.alert_channel_id)
        except Exception as exc:
            logger.warning(
                "Could not resolve fleet registry alert channel %s: %s",
                self.alert_channel_id,
                exc,
            )
            return None

    async def _build_catalog_lookup(self) -> Dict[str, Dict[str, Any]]:
        aircraft_model = getattr(self.bot, "aircraft_model", None)
        if aircraft_model is None:
            return {}
        try:
            rows = await aircraft_model.get_all_aircraft()
        except Exception as exc:
            logger.warning("Could not load aircraft catalog for fleet monitor: %s", exc)
            return {}
        lookup: Dict[str, Dict[str, Any]] = {}
        for row in rows or []:
            for col in ("ifliveryid", "ifaircraftid"):
                key = str(row.get(col) or "").strip().casefold()
                if key and key not in lookup:
                    lookup[key] = row
        return lookup

    async def check_for_new_aircraft(self) -> List[Dict[str, Any]]:
        """Compare OryxGate live fleet against live_aircraft and alert staff for missing rows."""
        oryxgate = getattr(self.bot, "oryxgate_manager", None)
        live_aircraft_model = getattr(self.bot, "live_aircraft_model", None)
        if oryxgate is None or not getattr(oryxgate, "is_configured", False):
            return []
        if live_aircraft_model is None:
            return []

        payload = await oryxgate.get_live_fleet()
        fleet_items = _extract_fleet_items(payload)
        if not fleet_items:
            return []

        known_org_ids = await live_aircraft_model.get_all_org_aircraft_ids()
        new_items: List[Dict[str, Any]] = []
        for item in fleet_items:
            org_id = str(item.get("aircraft_id") or "").strip()
            reg = str(item.get("registration") or "").strip()
            if not org_id or not reg:
                continue
            org_key = org_id.casefold()
            if org_key in known_org_ids or org_key in self._alerted_org_ids:
                continue
            new_items.append(item)

        if not new_items:
            return []

        channel = await self._resolve_alert_channel()
        if channel is None:
            return new_items

        catalog_lookup = await self._build_catalog_lookup()
        lines: List[str] = []
        for item in sorted(new_items, key=lambda x: str(x.get("registration") or "").upper()):
            reg = str(item.get("registration") or "UNKNOWN").strip()
            org_id = str(item.get("aircraft_id") or "").strip()
            liv_id = str(item.get("livery_content_id") or "").strip()
            airport = str(item.get("nearest_airport_icao") or "OTHH").strip().upper()
            match = catalog_lookup.get(liv_id.casefold()) if liv_id else None

            if match:
                icao = str(match.get("icao") or "").strip().upper()
                name = str(match.get("name") or "").strip()
                livery = str(match.get("liveryname") or "").strip()
                notes = ""
                if icao in ("", "XXXX", "UNKNOWN", "N/A"):
                    notes += " ⚠️ `aircraft.icao` is invalid (`XXXX`)"
                if match.get("status") == 0:
                    notes += " ⚠️ `aircraft.status=0`"
                catalog_info = f"`aircraft.id={match.get('id')}` ({icao} · {name} / {livery}){notes}"
            else:
                catalog_info = "⚠️ No active match in `aircraft` table"

            lines.append(
                f"• **`{reg}`** @ `{airport}`\n"
                f"  Org UUID: `{org_id}`\n"
                f"  Livery ID: `{liv_id or 'N/A'}`\n"
                f"  Catalog: {catalog_info}"
            )

        embed = discord.Embed(
            title=f"🆕 New Aircraft Detected in Fleet ({len(new_items)})",
            description=(
                "The following aircraft were found in **OryxGate** but are **not in `live_aircraft`** yet.\n"
                "Please add them with their specs so they appear in `/live_fleet_pirep` and the Dispatch Center:\n\n"
                + "\n\n".join(lines[:10])
            ),
            color=0xFFA500,
        )
        if len(lines) > 10:
            embed.set_footer(text=f"...and {len(lines) - 10} more aircraft not shown.")

        await channel.send(embed=embed)
        for item in new_items:
            org_id = str(item.get("aircraft_id") or "").strip().casefold()
            if org_id:
                self._alerted_org_ids.add(org_id)

        logger.info("Sent fleet registry alert for %d new aircraft.", len(new_items))
        return new_items

    @tasks.loop(minutes=POLL_INTERVAL_MINUTES)
    async def _check_fleet_registry(self) -> None:
        try:
            await self.check_for_new_aircraft()
        except Exception:
            logger.exception("Error while checking OryxGate fleet against live_aircraft.")

    @_check_fleet_registry.before_loop
    async def _before_check_fleet_registry(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FleetRegistryMonitor(bot))
