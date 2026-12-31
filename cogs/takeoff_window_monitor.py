"""Ground takeoff window notifier cog backed by OryxGate.

OryxGate owns all parked takeoff timers, flight-log verification, and automatic
crew release (`if_schedule_monitor_state`). This cog is presentation-only:
  - Polls `GET /api/v1/monitors?monitor_type=takeoff&needs_notification=true` to
    send reminder DMs before the takeoff limit expires and calls
    `POST /api/v1/monitors/{schedule_id}/ack`.
  - Polls `GET /api/v1/monitors?monitor_type=takeoff&lifecycle=unassigned` to
    notify pilots when OryxGate has auto-released an expired booking.
  - Zero direct SQL to `if_ground_takeoff_monitor_state` and zero direct IF v2/v3 calls.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, List, Optional, Tuple

from discord.ext import commands, tasks

from api.oryxgate_manager import OryxGateError
from cogs.dm_logging import post_dm_report

log = logging.getLogger(__name__)

POLL_INTERVAL_MINUTES = 2


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _extract_crew_ids(monitor: dict[str, Any]) -> List[str]:
    snapshot = monitor.get("snapshot") if isinstance(monitor.get("snapshot"), dict) else {}
    raw = snapshot.get("crew_user_ids") or []
    crew_ids = [str(uid).strip() for uid in raw if str(uid or "").strip()]
    claim_uid = str(monitor.get("claim_user_id") or "").strip()
    if claim_uid and claim_uid not in crew_ids:
        crew_ids.append(claim_uid)
    return list(dict.fromkeys(crew_ids))


class TakeoffWindowMonitor(commands.Cog):
    """Thin Discord DM notifier for OryxGate-managed takeoff windows."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._unassigned_seeded = False
        self._notified_unassigned: set[tuple[str, str]] = set()
        self.monitor_takeoff_windows.start()

    def cog_unload(self):
        self.monitor_takeoff_windows.cancel()

    def _get_oryxgate(self) -> Any:
        og = getattr(self.bot, "oryxgate_manager", None)
        if og is None or not getattr(og, "is_configured", False):
            return None
        return og

    async def _send_warning_dm(
        self,
        registration: str,
        parked_icao: str,
        elapsed_hours: int,
        limit_hours: int,
        crew_ids: List[str],
    ) -> Tuple[List[str], List[str]]:
        delivered: List[str] = []
        failed: List[str] = []
        pilots_model = getattr(self.bot, "pilots_model", None)
        remaining_hours = max(1, limit_hours - elapsed_hours)

        for if_user_id in crew_ids:
            try:
                pilot = await pilots_model.get_pilot_by_ifuserid(if_user_id) if pilots_model else None
            except Exception:
                pilot = None
            discord_id = str((pilot or {}).get("discordid") or "")
            if not discord_id.isdigit():
                failed.append(f"IF user `{if_user_id}`: no linked Discord account.")
                continue
            try:
                user = self.bot.get_user(int(discord_id))
                if user is None:
                    user = await self.bot.fetch_user(int(discord_id))
                await user.send(
                    f"⚠️ **Takeoff window alert**\n"
                    f"**{registration}** has been parked on the ground at **{parked_icao or 'an unknown airport'}** "
                    f"for {max(1, elapsed_hours)} hours. "
                    f"If it has not departed within the next {remaining_hours} hour(s), this assignment will be unassigned."
                )
                delivered.append(f"<@{discord_id}> ({(pilot or {}).get('callsign') or 'Pilot'})")
            except Exception as exc:
                log.warning("Could not DM takeoff warning to IF user %s (%s): %s", if_user_id, discord_id, exc)
                failed.append(f"<@{discord_id}>: message could not be delivered.")
        return delivered, failed

    async def _send_unassign_dm(
        self,
        registration: str,
        callsign: str,
        origin_icao: str,
        destination_icao: str,
        parked_icao: str,
        limit_hours: int,
        if_user_id: str,
    ) -> Tuple[Optional[str], Optional[str]]:
        pilots_model = getattr(self.bot, "pilots_model", None)
        try:
            pilot = await pilots_model.get_pilot_by_ifuserid(if_user_id) if pilots_model else None
        except Exception:
            pilot = None
        discord_id = str((pilot or {}).get("discordid") or "")
        if not discord_id.isdigit():
            return None, f"IF user `{if_user_id}`: no linked Discord account."
        try:
            user = self.bot.get_user(int(discord_id))
            if user is None:
                user = await self.bot.fetch_user(int(discord_id))
            await user.send(
                f"⚠️ **Takeoff window expired**\n"
                f"Your assignment on **{registration} · {callsign}** ({origin_icao} → {destination_icao}) "
                f"was unassigned because the aircraft remained parked at **{parked_icao or 'an unknown airport'}** "
                f"for {limit_hours} hours without taking off."
            )
            return f"<@{discord_id}> ({(pilot or {}).get('callsign') or 'Pilot'})", None
        except Exception as exc:
            log.warning("Could not DM takeoff expired notice to IF user %s (%s): %s", if_user_id, discord_id, exc)
            return None, f"<@{discord_id}>: message could not be delivered."

    async def _report_dm_outcome(
        self,
        title: str,
        registration: str,
        callsign: str,
        origin: str,
        destination: str,
        limit_hours: int,
        delivered: List[str],
        failed: List[str],
    ) -> None:
        sections = [
            "**Delivered:**\n"
            + ("\n".join(f"• {r}" for r in delivered) if delivered else "• None")
        ]
        if failed:
            sections.append(
                "**Not delivered:**\n" + "\n".join(f"• {r}" for r in failed)
            )
        content = (
            f"📨 **{title}**\n"
            f"**{registration} · {callsign}** ({origin} → {destination}) · {limit_hours}-hour takeoff limit\n"
            + "\n".join(sections)
        )
        await post_dm_report(self.bot, content, log, f"takeoff window {callsign}")

    @tasks.loop(minutes=POLL_INTERVAL_MINUTES)
    async def monitor_takeoff_windows(self):
        """Poll OryxGate takeoff monitors and deliver warning/expiry DMs."""
        try:
            await self._run_cycle()
        except Exception:
            log.exception("Unexpected error in monitor_takeoff_windows cycle")

    @monitor_takeoff_windows.before_loop
    async def before_monitor_takeoff_windows(self):
        await self.bot.wait_until_ready()

    async def _run_cycle(self) -> None:
        oryxgate = self._get_oryxgate()
        if oryxgate is None:
            return

        now = _utcnow()
        now_iso = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")

        # 1. Reminder DMs for takeoff timers approaching their deadline
        try:
            due_resp = await oryxgate.get_monitors(
                monitor_type="takeoff",
                needs_notification=True,
                limit=100,
            )
            due_monitors = (due_resp.get("data") or {}).get("monitors") or []
        except OryxGateError as exc:
            log.warning("Could not fetch due takeoff monitors from OryxGate: %s", exc)
            due_monitors = []

        for monitor in due_monitors:
            schedule_id = str(monitor.get("schedule_id") or "").strip()
            reg = str(monitor.get("registration") or "").strip().upper()
            if not schedule_id or not reg:
                continue

            crew_ids = _extract_crew_ids(monitor)
            snapshot = monitor.get("snapshot") if isinstance(monitor.get("snapshot"), dict) else {}
            callsign = str(snapshot.get("callsign") or "Unknown flight")
            origin_icao = str(snapshot.get("origin_icao") or "").strip().upper()
            destination_icao = str(snapshot.get("destination_icao") or "").strip().upper()
            parked_icao = str(monitor.get("parked_icao") or origin_icao or "unknown airport").strip().upper()
            limit_hours = int(monitor.get("limit_hours") or 6)
            started_at = _parse_utc(monitor.get("timer_started_at")) or now
            elapsed_hours = int(max(0.0, (now - started_at).total_seconds()) // 3600)
            prev_attempts = int(monitor.get("warning_attempts") or 0)

            delivered, failed = await self._send_warning_dm(
                reg,
                parked_icao,
                elapsed_hours,
                limit_hours,
                crew_ids,
            )
            try:
                await oryxgate.ack_monitor(
                    schedule_id,
                    warning_sent_at=now_iso,
                    warning_attempts=prev_attempts + 1,
                )
            except OryxGateError as exc:
                log.warning(
                    "Sent takeoff warning for %s (%s) but ack_monitor failed: %s",
                    reg,
                    schedule_id,
                    exc,
                )

            if delivered or failed:
                await self._report_dm_outcome(
                    "Takeoff window warning",
                    reg,
                    callsign,
                    origin_icao,
                    destination_icao,
                    limit_hours,
                    delivered,
                    failed,
                )

        # 2. Unassignment DMs for takeoff timers released by OryxGate
        try:
            unassigned_resp = await oryxgate.get_monitors(
                monitor_type="takeoff",
                lifecycle="unassigned",
                limit=100,
            )
            unassigned_monitors = (unassigned_resp.get("data") or {}).get("monitors") or []
        except OryxGateError as exc:
            log.warning("Could not fetch unassigned takeoff monitors from OryxGate: %s", exc)
            return

        if not self._unassigned_seeded:
            for monitor in unassigned_monitors:
                sid = str(monitor.get("schedule_id") or "").strip()
                updated = str(monitor.get("updated_at") or "").strip()
                if sid:
                    self._notified_unassigned.add((sid, updated))
            self._unassigned_seeded = True
            return

        for monitor in unassigned_monitors:
            schedule_id = str(monitor.get("schedule_id") or "").strip()
            updated = str(monitor.get("updated_at") or "").strip()
            key = (schedule_id, updated)
            if not schedule_id or key in self._notified_unassigned:
                continue

            self._notified_unassigned.add(key)
            reg = str(monitor.get("registration") or "").strip().upper()
            crew_ids = _extract_crew_ids(monitor)
            snapshot = monitor.get("snapshot") if isinstance(monitor.get("snapshot"), dict) else {}
            callsign = str(snapshot.get("callsign") or "Unknown flight")
            origin_icao = str(snapshot.get("origin_icao") or "").strip().upper()
            destination_icao = str(snapshot.get("destination_icao") or "").strip().upper()
            parked_icao = str(monitor.get("parked_icao") or origin_icao or "unknown airport").strip().upper()
            limit_hours = int(monitor.get("limit_hours") or 6)

            delivered_unassign: List[str] = []
            failed_unassign: List[str] = []
            for if_user_id in crew_ids:
                d, f = await self._send_unassign_dm(
                    reg,
                    callsign,
                    origin_icao,
                    destination_icao,
                    parked_icao,
                    limit_hours,
                    if_user_id,
                )
                if d:
                    delivered_unassign.append(d)
                if f:
                    failed_unassign.append(f)

            if delivered_unassign or failed_unassign:
                await self._report_dm_outcome(
                    "Takeoff window expired — Crew unassigned",
                    reg,
                    callsign,
                    origin_icao,
                    destination_icao,
                    limit_hours,
                    delivered_unassign,
                    failed_unassign,
                )


async def setup(bot: commands.Bot):
    await bot.add_cog(TakeoffWindowMonitor(bot))
