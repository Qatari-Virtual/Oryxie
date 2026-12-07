"""Ground takeoff window monitor cog driven by the shared LiveFleetService snapshot.

Never initiates bulk fleet refreshes or position queries for IN_FLIGHT, STOPPED,
or HANGARED aircraft. Automatically activates when any aircraft lands and enters
PARKED state with a crewed next leg, tracking 6-hour (hub) and 12-hour (outstation)
takeoff deadlines.
"""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import discord
from discord.ext import commands

from api.if_live_manager import RequestPriority, ScheduledFlightStatus
from cogs.airline_hubs import takeoff_window_hours
from cogs.dm_logging import post_dm_report

log = logging.getLogger("oryxie.takeoff_window_monitor")

ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
TOKEN_OWNER_ID = 1
POLL_INTERVAL_MINUTES = 2
UNAVAILABLE_STATUSES = {
    int(ScheduledFlightStatus.CANCELLED),  # 9
    int(ScheduledFlightStatus.ARRIVED),    # 11
}
AIRBORNE_SCHEDULE_STATUSES = {
    int(ScheduledFlightStatus.IN_FLIGHT),  # 6
    int(ScheduledFlightStatus.DIVERTED),   # 7
}

GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)
EXECUTIVE_ROLE_ID = int(
    os.getenv("STOPPED_FLIGHT_EXECUTIVE_ROLE_ID", "0") or 0
)

TABLE_DDL = """
CREATE TABLE IF NOT EXISTS if_ground_takeoff_monitor_state (
    schedule_id VARCHAR(64) NOT NULL PRIMARY KEY,
    aircraft_id VARCHAR(64) NOT NULL,
    registration VARCHAR(32) NOT NULL,
    callsign VARCHAR(64) NOT NULL,
    origin_icao VARCHAR(8) NOT NULL,
    destination_icao VARCHAR(8) NOT NULL,
    parked_icao VARCHAR(8) NOT NULL,
    crew_json TEXT NOT NULL,
    assigned_since DATETIME NOT NULL,
    takeoff_limit_hours INT NOT NULL,
    warning_sent TINYINT(1) NOT NULL DEFAULT 0,
    warning_sent_at DATETIME NULL,
    unassigned TINYINT(1) NOT NULL DEFAULT 0,
    unassigned_at DATETIME NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_takeoff_aircraft (aircraft_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_utc(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if not value:
        return None
    if isinstance(value, (int, float)) or str(value).strip().isdigit():
        try:
            timestamp = float(value)
            if timestamp > 100_000_000_000:
                timestamp /= 1000
            return datetime.fromtimestamp(timestamp, timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _status(schedule: Any) -> Optional[int]:
    try:
        val = _get(schedule, "status")
        return int(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _sequence(schedule: Any) -> int:
    try:
        val = _get(schedule, "sequence", 0)
        return int(val) if val is not None else 0
    except (TypeError, ValueError):
        return 0


def _crew_members(schedule: Any) -> List[Any]:
    return list(_get(schedule, "crew", []) or [])


def _crew_user_id(member: Any) -> str:
    value = _get(member, "userId") or _get(member, "user_id")
    return str(value).strip() if value else ""


def _distance_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius_nm = 3440.065
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    lat1 = math.radians(lat1)
    lat2 = math.radians(lat2)
    val = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return 2 * radius_nm * math.asin(math.sqrt(min(1.0, val)))


class TakeoffWindowMonitor(commands.Cog):
    """Monitors ground parked aircraft with crew assignments and enforces takeoff deadlines."""

    CONSUMER_NAME = "takeoff_window_monitor"

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._table_ready = False
        self._warned_missing_table = False
        self._memory_state: Dict[str, Dict[str, Any]] = {}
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
        """Coordinator callback executed after each shared fleet refresh."""
        try:
            await self._run_cycle(fleet_snapshot=fleet_snapshot)
        except Exception:
            log.exception("[TAKEOFF-MONITOR] Unexpected error in coordinator cycle")

    async def _ensure_table(self):
        if self._table_ready:
            return True
        db = getattr(self.bot, "db_manager", None)
        if db is None or getattr(db, "_pool", None) is None:
            return False
        try:
            table = await db.fetch_one("SHOW TABLES LIKE %s", ("if_ground_takeoff_monitor_state",))
            if not table:
                try:
                    await db.execute(TABLE_DDL)
                    table = await db.fetch_one("SHOW TABLES LIKE %s", ("if_ground_takeoff_monitor_state",))
                except Exception:
                    pass
            if table:
                self._table_ready = True
                return True
            if not self._warned_missing_table:
                log.warning(
                    "[TAKEOFF-MONITOR] Table 'if_ground_takeoff_monitor_state' unavailable; using in-memory tracking."
                )
                self._warned_missing_table = True
            return False
        except Exception:
            return False

    def _nearest_airport_icao(self, position: Any) -> Optional[str]:
        airports = getattr(getattr(self.bot, "flightdata", None), "airports_db", None)
        if not airports:
            return None
        try:
            lat = float(_get(position, "latitude"))
            lon = float(_get(position, "longitude"))
        except (TypeError, ValueError):
            return None
        if abs(lat) < 1e-4 and abs(lon) < 1e-4:
            return None

        nearest_icao = None
        nearest_distance = float("inf")
        for icao, airport in airports.items():
            try:
                distance = _distance_nm(
                    lat,
                    lon,
                    float(airport["latitude_deg"]),
                    float(airport["longitude_deg"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if distance < nearest_distance:
                nearest_distance = distance
                nearest_icao = str(icao).upper()

        return nearest_icao if nearest_distance <= 25 else None

    async def _executive_crew_ids(self, if_user_ids: List[str]) -> Set[str]:
        if not if_user_ids or not GUILD_ID or not EXECUTIVE_ROLE_ID:
            return set()
        guild = self.bot.get_guild(GUILD_ID)
        if guild is None:
            try:
                guild = await self.bot.fetch_guild(GUILD_ID)
            except Exception:
                return set()
        role = guild.get_role(EXECUTIVE_ROLE_ID) if guild else None
        if not role:
            return set()

        executive_ids = set()
        pilots_model = getattr(self.bot, "pilots_model", None)
        if not pilots_model:
            return set()

        for uid in if_user_ids:
            try:
                pilot = await pilots_model.get_pilot_by_ifuserid(str(uid))
                discord_id = str((pilot or {}).get("discordid") or "")
                if not discord_id.isdigit():
                    continue
                member = guild.get_member(int(discord_id))
                if member is None:
                    try:
                        member = await guild.fetch_member(int(discord_id))
                    except discord.NotFound:
                        continue
                if member and role in member.roles:
                    executive_ids.add(str(uid))
            except Exception:
                log.exception("[TAKEOFF-MONITOR] Error checking Executive role for IF user %s", uid)
        return executive_ids

    async def _get_state(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        if self._table_ready:
            db = getattr(self.bot, "db_manager", None)
            if db is not None and getattr(db, "_pool", None) is not None:
                try:
                    row = await db.fetch_one(
                        "SELECT * FROM if_ground_takeoff_monitor_state WHERE schedule_id = %s",
                        (schedule_id,),
                    )
                    if row:
                        return dict(row)
                except Exception:
                    log.exception("[TAKEOFF-MONITOR] Error querying state for %s", schedule_id)
        return self._memory_state.get(schedule_id)

    async def _save_state(self, state: Dict[str, Any]):
        schedule_id = state["schedule_id"]
        self._memory_state[schedule_id] = state
        if self._table_ready:
            db = getattr(self.bot, "db_manager", None)
            if db is not None and getattr(db, "_pool", None) is not None:
                try:
                    await db.execute(
                        """
                        INSERT INTO if_ground_takeoff_monitor_state (
                            schedule_id, aircraft_id, registration, callsign,
                            origin_icao, destination_icao, parked_icao, crew_json,
                            assigned_since, takeoff_limit_hours, warning_sent,
                            warning_sent_at, unassigned, unassigned_at
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                        ) ON DUPLICATE KEY UPDATE
                            parked_icao = VALUES(parked_icao),
                            crew_json = VALUES(crew_json),
                            assigned_since = VALUES(assigned_since),
                            takeoff_limit_hours = VALUES(takeoff_limit_hours),
                            warning_sent = VALUES(warning_sent),
                            warning_sent_at = VALUES(warning_sent_at),
                            unassigned = VALUES(unassigned),
                            unassigned_at = VALUES(unassigned_at)
                        """,
                        (
                            state["schedule_id"],
                            state["aircraft_id"],
                            state["registration"],
                            state["callsign"],
                            state["origin_icao"],
                            state["destination_icao"],
                            state["parked_icao"],
                            state["crew_json"],
                            state["assigned_since"],
                            state["takeoff_limit_hours"],
                            1 if state.get("warning_sent") else 0,
                            state.get("warning_sent_at"),
                            1 if state.get("unassigned") else 0,
                            state.get("unassigned_at"),
                        ),
                    )
                except Exception:
                    log.exception("[TAKEOFF-MONITOR] Error saving state for %s", schedule_id)

    async def _delete_state(self, schedule_id: str):
        self._memory_state.pop(schedule_id, None)
        if self._table_ready:
            db = getattr(self.bot, "db_manager", None)
            if db is not None and getattr(db, "_pool", None) is not None:
                try:
                    await db.execute(
                        "DELETE FROM if_ground_takeoff_monitor_state WHERE schedule_id = %s",
                        (schedule_id,),
                    )
                except Exception:
                    log.exception("[TAKEOFF-MONITOR] Error deleting state for %s", schedule_id)

    async def _send_warning_dm(
        self,
        registration: str,
        parked_icao: str,
        elapsed_hours: int,
        crew_ids: List[str],
        schedule_id: str,
    ) -> Tuple[List[str], List[str]]:
        delivered = []
        failed = []
        pilots_model = getattr(self.bot, "pilots_model", None)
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
                    f"If it has not departed within the next 2 hours, this assignment will be unassigned."
                )
                delivered.append(f"<@{discord_id}> ({(pilot or {}).get('callsign') or 'Pilot'})")
            except Exception as exc:
                log.warning("[TAKEOFF-MONITOR] Could not DM warning to IF user %s (%s): %s", if_user_id, discord_id, exc)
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
            log.warning("[TAKEOFF-MONITOR] Could not DM expired notice to IF user %s (%s): %s", if_user_id, discord_id, exc)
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
    ):
        sections = [
            "**Delivered:**\n"
            + ("\n".join(f"• {r}" for r in delivered) if delivered else "• None")
        ]
        if failed:
            sections.append("**Not delivered:**\n" + "\n".join(f"• {r}" for r in failed))
        content = (
            f"📨 **{title}**\n"
            f"**{registration} · {callsign}** ({origin} → {destination}) · {limit_hours}-hour takeoff limit\n"
            + "\n".join(sections)
        )
        await post_dm_report(self.bot, content, log, f"takeoff window {callsign}")

    async def _run_cycle(self, fleet_snapshot=None):
        manager = getattr(self.bot, "if_live_manager", None)
        if fleet_snapshot is None:
            if not manager or not hasattr(manager, "get_live_fleet"):
                return
            fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)

        await self._ensure_table()

        active_tracked_schedule_ids = set()
        now = _utcnow()

        for ac in fleet_snapshot:
            # Never track or fire actions for IN_FLIGHT, STOPPED, or HANGARED aircraft
            if (
                getattr(ac, "is_stopped", False)
                or getattr(ac, "is_actively_flying", False)
                or getattr(ac, "is_hangared", False)
                or getattr(ac, "status_category", "") in ("ENROUTE_V2", "ENROUTE_SOLO", "STOPPED_AIR", "HANGARED", "MAINTENANCE")
                or not getattr(ac, "is_parked", False)
            ):
                continue

            raw_schedules = getattr(ac, "schedules", []) or []
            active_schedules = [
                sch
                for sch in sorted(raw_schedules, key=_sequence)
                if _status(sch) not in UNAVAILABLE_STATUSES
            ]
            if not active_schedules:
                continue

            # If any active schedule is IN_FLIGHT or DIVERTED, skip ground tracking
            if any(_status(sch) in AIRBORNE_SCHEDULE_STATUSES for sch in active_schedules):
                continue

            first_leg = active_schedules[0]
            schedule_id = str(_get(first_leg, "id") or "")
            if not schedule_id:
                continue

            crew_ids = list(dict.fromkeys(filter(None, map(_crew_user_id, _crew_members(first_leg)))))
            if not crew_ids:
                continue

            registration = str(getattr(ac, "registration", "") or "").strip().upper()
            aircraft_id = str(getattr(ac, "aircraft_id", "") or "")
            active_tracked_schedule_ids.add(schedule_id)

            callsign = str(_get(first_leg, "callsign") or "Unknown flight")
            origin_icao = str(_get(first_leg, "origin_icao") or "").strip().upper()
            destination_icao = str(_get(first_leg, "destination_icao") or "").strip().upper()

            parked_icao = (
                getattr(ac, "airport_icao", None)
                or self._nearest_airport_icao(ac)
                or origin_icao
                or "unknown airport"
            )
            limit_hours = takeoff_window_hours(registration, parked_icao)
            warning_window_hours = max(0, limit_hours - 2)

            # Use explicit parked_since when transitioning back from ENROUTE/STOPPED -> PARKED
            parked_at = _parse_utc(getattr(ac, "parked_since", None) or getattr(ac, "v3_updated_at", None))
            state = await self._get_state(schedule_id)
            current_crew_json = json.dumps(crew_ids)

            if state is None:
                assigned_since = now
                state = {
                    "schedule_id": schedule_id,
                    "aircraft_id": aircraft_id,
                    "registration": registration,
                    "callsign": callsign,
                    "origin_icao": origin_icao,
                    "destination_icao": destination_icao,
                    "parked_icao": parked_icao,
                    "crew_json": current_crew_json,
                    "assigned_since": assigned_since,
                    "takeoff_limit_hours": limit_hours,
                    "warning_sent": 0,
                    "warning_sent_at": None,
                    "unassigned": 0,
                    "unassigned_at": None,
                }
                await self._save_state(state)
                log.info(
                    "[TAKEOFF-MONITOR] Tracking %s (%s, %s -> %s) parked at %s (limit=%dh)",
                    registration,
                    callsign,
                    origin_icao,
                    destination_icao,
                    parked_icao,
                    limit_hours,
                )
            else:
                prev_crew = set(json.loads(state.get("crew_json") or "[]"))
                if prev_crew != set(crew_ids):
                    state["crew_json"] = current_crew_json
                    state["assigned_since"] = now
                    state["warning_sent"] = 0
                    state["warning_sent_at"] = None
                    state["unassigned"] = 0
                    state["unassigned_at"] = None
                    await self._save_state(state)

            stored_assigned_since = _parse_utc(state["assigned_since"]) or now
            if parked_at and parked_at <= now:
                effective_assigned_since = max(stored_assigned_since, parked_at)
            else:
                effective_assigned_since = stored_assigned_since

            elapsed = now - effective_assigned_since
            elapsed_hours = int(elapsed.total_seconds() // 3600)

            if (
                elapsed >= timedelta(hours=warning_window_hours)
                and elapsed < timedelta(hours=limit_hours)
                and not state.get("warning_sent")
            ):
                delivered, failed = await self._send_warning_dm(
                    registration,
                    parked_icao,
                    elapsed_hours,
                    crew_ids,
                    schedule_id,
                )
                state["warning_sent"] = 1
                state["warning_sent_at"] = now
                await self._save_state(state)
                if delivered or failed:
                    await self._report_dm_outcome(
                        "Takeoff window 2-hour warning",
                        registration,
                        callsign,
                        origin_icao,
                        destination_icao,
                        limit_hours,
                        delivered,
                        failed,
                    )

            elif elapsed >= timedelta(hours=limit_hours) and not state.get("unassigned"):
                executive_ids = await self._executive_crew_ids(crew_ids)
                removable_ids = [uid for uid in crew_ids if uid not in executive_ids]
                delivered_unassign = []
                failed_unassign = []

                if removable_ids and manager is not None:
                    async with await manager.get_client(
                        TOKEN_OWNER_ID,
                        caller="TakeoffMonitor.unassign",
                        priority=RequestPriority.LOW,
                    ) as client:
                        for if_user_id in removable_ids:
                            try:
                                await client.remove_crew(schedule_id, if_user_id)
                                log.info(
                                    "[TAKEOFF-MONITOR] Unassigned crew %s from %s schedule %s after %dh limit",
                                    if_user_id,
                                    registration,
                                    schedule_id,
                                    limit_hours,
                                )
                                d, f = await self._send_unassign_dm(
                                    registration,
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
                            except Exception:
                                log.exception(
                                    "[TAKEOFF-MONITOR] Could not remove crew %s from schedule %s on %s",
                                    if_user_id,
                                    schedule_id,
                                    registration,
                                )
                                failed_unassign.append(f"IF user `{if_user_id}`: removal call failed.")

                state["unassigned"] = 1
                state["unassigned_at"] = now
                await self._save_state(state)

                if delivered_unassign or failed_unassign:
                    await self._report_dm_outcome(
                        "Takeoff window expired — Crew unassigned",
                        registration,
                        callsign,
                        origin_icao,
                        destination_icao,
                        limit_hours,
                        delivered_unassign,
                        failed_unassign,
                    )

        # Clean up flights that have taken off, completed, or had crew manually removed
        all_stored_ids = list(self._memory_state.keys())
        if self._table_ready:
            db = getattr(self.bot, "db_manager", None)
            if db is not None and getattr(db, "_pool", None) is not None:
                try:
                    db_rows = await db.fetch_all("SELECT schedule_id FROM if_ground_takeoff_monitor_state")
                    all_stored_ids = list({row["schedule_id"] for row in db_rows or []} | set(all_stored_ids))
                except Exception:
                    pass

        for sid in all_stored_ids:
            if sid not in active_tracked_schedule_ids:
                await self._delete_state(sid)


async def setup(bot: commands.Bot):
    await bot.add_cog(TakeoffWindowMonitor(bot))


# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] """Ground takeoff window monitor cog.
# [LEGACY] 
# [LEGACY] Monitors aircraft parked on the ground with assigned schedules and unassigns
# [LEGACY] crew if the aircraft has not departed within the designated takeoff window:
# [LEGACY]   - 6 hours at an airline hub (e.g. OTHH for Qatar Airways)
# [LEGACY]   - 12 hours at non-hub / outstation airports
# [LEGACY]   - Sends a warning DM 2 hours before the takeoff limit expires (at 4h / 10h)
# [LEGACY]   - Uses api.live_fleet_state (LiveFleetService / LiveFleetSnapshot) as the source of truth.
# [LEGACY] """
# [LEGACY] 
# [LEGACY] from __future__ import annotations
# [LEGACY] 
# [LEGACY] import asyncio
# [LEGACY] import json
# [LEGACY] import logging
# [LEGACY] import math
# [LEGACY] import os
# [LEGACY] from datetime import datetime, timedelta, timezone
# [LEGACY] from typing import Any, Dict, List, Optional, Set
# [LEGACY] 
# [LEGACY] import discord
# [LEGACY] from discord.ext import commands, tasks
# [LEGACY] 
# [LEGACY] from api.if_live_manager import ScheduledFlightStatus
# [LEGACY] from cogs.airline_hubs import hubs_for_registration, takeoff_window_hours
# [LEGACY] from cogs.dm_logging import post_dm_report
# [LEGACY] 
# [LEGACY] log = logging.getLogger(__name__)
# [LEGACY] 
# [LEGACY] ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
# [LEGACY] TOKEN_OWNER_ID = 1
# [LEGACY] POLL_INTERVAL_MINUTES = 2
# [LEGACY] UNAVAILABLE_STATUSES = {
# [LEGACY]     int(ScheduledFlightStatus.CANCELLED),  # 9
# [LEGACY]     int(ScheduledFlightStatus.ARRIVED),    # 11
# [LEGACY] }
# [LEGACY] 
# [LEGACY] GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)
# [LEGACY] EXECUTIVE_ROLE_ID = int(
# [LEGACY]     os.getenv("STOPPED_FLIGHT_EXECUTIVE_ROLE_ID", "0") or 0
# [LEGACY] )
# [LEGACY] 
# [LEGACY] TABLE_DDL = """
# [LEGACY] CREATE TABLE IF NOT EXISTS if_ground_takeoff_monitor_state (
# [LEGACY]     schedule_id VARCHAR(64) NOT NULL PRIMARY KEY,
# [LEGACY]     aircraft_id VARCHAR(64) NOT NULL,
# [LEGACY]     registration VARCHAR(32) NOT NULL,
# [LEGACY]     callsign VARCHAR(64) NOT NULL,
# [LEGACY]     origin_icao VARCHAR(8) NOT NULL,
# [LEGACY]     destination_icao VARCHAR(8) NOT NULL,
# [LEGACY]     parked_icao VARCHAR(8) NOT NULL,
# [LEGACY]     crew_json TEXT NOT NULL,
# [LEGACY]     assigned_since DATETIME NOT NULL,
# [LEGACY]     takeoff_limit_hours INT NOT NULL,
# [LEGACY]     warning_sent TINYINT(1) NOT NULL DEFAULT 0,
# [LEGACY]     warning_sent_at DATETIME NULL,
# [LEGACY]     unassigned TINYINT(1) NOT NULL DEFAULT 0,
# [LEGACY]     unassigned_at DATETIME NULL,
# [LEGACY]     updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
# [LEGACY]         ON UPDATE CURRENT_TIMESTAMP,
# [LEGACY]     INDEX idx_takeoff_aircraft (aircraft_id)
# [LEGACY] ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
# [LEGACY] """
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _utcnow() -> datetime:
# [LEGACY]     return datetime.now(timezone.utc).replace(tzinfo=None)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _parse_utc(value: Any) -> Optional[datetime]:
# [LEGACY]     if isinstance(value, datetime):
# [LEGACY]         return value.replace(tzinfo=None)
# [LEGACY]     if not value:
# [LEGACY]         return None
# [LEGACY]     if isinstance(value, (int, float)) or str(value).strip().isdigit():
# [LEGACY]         try:
# [LEGACY]             timestamp = float(value)
# [LEGACY]             if timestamp > 100_000_000_000:
# [LEGACY]                 timestamp /= 1000
# [LEGACY]             return datetime.fromtimestamp(timestamp, timezone.utc).replace(
# [LEGACY]                 tzinfo=None
# [LEGACY]             )
# [LEGACY]         except (OverflowError, OSError, ValueError):
# [LEGACY]             return None
# [LEGACY]     try:
# [LEGACY]         return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(
# [LEGACY]             tzinfo=None
# [LEGACY]         )
# [LEGACY]     except (ValueError, TypeError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _get(obj: Any, key: str, default: Any = None) -> Any:
# [LEGACY]     if isinstance(obj, dict):
# [LEGACY]         return obj.get(key, default)
# [LEGACY]     return getattr(obj, key, default)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _status(schedule: Any) -> Optional[int]:
# [LEGACY]     try:
# [LEGACY]         val = _get(schedule, "status")
# [LEGACY]         return int(val) if val is not None else None
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _sequence(schedule: Any) -> int:
# [LEGACY]     try:
# [LEGACY]         val = _get(schedule, "sequence", 0)
# [LEGACY]         return int(val) if val is not None else 0
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return 0
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _crew_members(schedule: Any) -> List[Any]:
# [LEGACY]     return list(_get(schedule, "crew", []) or [])
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _crew_user_id(member: Any) -> str:
# [LEGACY]     value = _get(member, "userId") or _get(member, "user_id")
# [LEGACY]     return str(value).strip() if value else ""
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _distance_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
# [LEGACY]     radius_nm = 3440.065
# [LEGACY]     dlat = math.radians(lat2 - lat1)
# [LEGACY]     dlon = math.radians(lon2 - lon1)
# [LEGACY]     lat1 = math.radians(lat1)
# [LEGACY]     lat2 = math.radians(lat2)
# [LEGACY]     val = (
# [LEGACY]         math.sin(dlat / 2) ** 2
# [LEGACY]         + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
# [LEGACY]     )
# [LEGACY]     return 2 * radius_nm * math.asin(math.sqrt(min(1.0, val)))
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class TakeoffWindowMonitor(commands.Cog):
# [LEGACY]     """Monitors ground parked aircraft with crew assignments and enforces takeoff deadlines."""
# [LEGACY] 
# [LEGACY]     def __init__(self, bot: commands.Bot):
# [LEGACY]         self.bot = bot
# [LEGACY]         self._table_ready = False
# [LEGACY]         self._warned_missing_table = False
# [LEGACY]         self._memory_state: Dict[str, Dict[str, Any]] = {}
# [LEGACY]         self.monitor_takeoff_windows.start()
# [LEGACY] 
# [LEGACY]     def cog_unload(self):
# [LEGACY]         self.monitor_takeoff_windows.cancel()
# [LEGACY] 
# [LEGACY]     async def _ensure_table(self):
# [LEGACY]         if self._table_ready:
# [LEGACY]             return True
# [LEGACY]         db = getattr(self.bot, "db_manager", None)
# [LEGACY]         if db is None or getattr(db, "_pool", None) is None:
# [LEGACY]             return False
# [LEGACY]         try:
# [LEGACY]             table = await db.fetch_one(
# [LEGACY]                 "SHOW TABLES LIKE %s", ("if_ground_takeoff_monitor_state",)
# [LEGACY]             )
# [LEGACY]             if not table:
# [LEGACY]                 try:
# [LEGACY]                     await db.execute(TABLE_DDL)
# [LEGACY]                     table = await db.fetch_one(
# [LEGACY]                         "SHOW TABLES LIKE %s", ("if_ground_takeoff_monitor_state",)
# [LEGACY]                     )
# [LEGACY]                 except Exception:
# [LEGACY]                     pass
# [LEGACY]             if table:
# [LEGACY]                 self._table_ready = True
# [LEGACY]                 return True
# [LEGACY]             else:
# [LEGACY]                 if not self._warned_missing_table:
# [LEGACY]                     log.warning(
# [LEGACY]                         "Table 'if_ground_takeoff_monitor_state' does not exist in MySQL. "
# [LEGACY]                         "Using in-memory tracking until created. "
# [LEGACY]                         "Apply database/takeoff_window_monitor_mysql_schema.sql to persist across restarts."
# [LEGACY]                     )
# [LEGACY]                     self._warned_missing_table = True
# [LEGACY]                 return False
# [LEGACY]         except Exception:
# [LEGACY]             return False
# [LEGACY] 
# [LEGACY]     def _nearest_airport_icao(self, position: Any) -> Optional[str]:
# [LEGACY]         airports = getattr(getattr(self.bot, "flightdata", None), "airports_db", None)
# [LEGACY]         if not airports:
# [LEGACY]             return None
# [LEGACY]         try:
# [LEGACY]             lat = float(_get(position, "latitude"))
# [LEGACY]             lon = float(_get(position, "longitude"))
# [LEGACY]         except (TypeError, ValueError):
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         nearest_icao = None
# [LEGACY]         nearest_distance = float("inf")
# [LEGACY]         for icao, airport in airports.items():
# [LEGACY]             try:
# [LEGACY]                 distance = _distance_nm(
# [LEGACY]                     lat,
# [LEGACY]                     lon,
# [LEGACY]                     float(airport["latitude_deg"]),
# [LEGACY]                     float(airport["longitude_deg"]),
# [LEGACY]                 )
# [LEGACY]             except (KeyError, TypeError, ValueError):
# [LEGACY]                 continue
# [LEGACY]             if distance < nearest_distance:
# [LEGACY]                 nearest_distance = distance
# [LEGACY]                 nearest_icao = str(icao).upper()
# [LEGACY] 
# [LEGACY]         return nearest_icao if nearest_distance <= 25 else None
# [LEGACY] 
# [LEGACY]     async def _executive_crew_ids(self, if_user_ids: List[str]) -> Set[str]:
# [LEGACY]         if not if_user_ids or not GUILD_ID or not EXECUTIVE_ROLE_ID:
# [LEGACY]             return set()
# [LEGACY]         guild = self.bot.get_guild(GUILD_ID)
# [LEGACY]         if guild is None:
# [LEGACY]             try:
# [LEGACY]                 guild = await self.bot.fetch_guild(GUILD_ID)
# [LEGACY]             except Exception:
# [LEGACY]                 log.warning("Could not fetch guild %s for Executive check", GUILD_ID)
# [LEGACY]                 return set()
# [LEGACY]         role = guild.get_role(EXECUTIVE_ROLE_ID) if guild else None
# [LEGACY]         if not role:
# [LEGACY]             return set()
# [LEGACY] 
# [LEGACY]         executive_ids = set()
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         if not pilots_model:
# [LEGACY]             return set()
# [LEGACY] 
# [LEGACY]         for uid in if_user_ids:
# [LEGACY]             try:
# [LEGACY]                 pilot = await pilots_model.get_pilot_by_ifuserid(str(uid))
# [LEGACY]                 discord_id = str((pilot or {}).get("discordid") or "")
# [LEGACY]                 if not discord_id.isdigit():
# [LEGACY]                     continue
# [LEGACY]                 member = guild.get_member(int(discord_id))
# [LEGACY]                 if member is None:
# [LEGACY]                     try:
# [LEGACY]                         member = await guild.fetch_member(int(discord_id))
# [LEGACY]                     except discord.NotFound:
# [LEGACY]                         continue
# [LEGACY]                 if member and role in member.roles:
# [LEGACY]                     executive_ids.add(str(uid))
# [LEGACY]             except Exception:
# [LEGACY]                 log.exception("Error checking Executive role for IF user %s", uid)
# [LEGACY]         return executive_ids
# [LEGACY] 
# [LEGACY]     async def _get_state(self, schedule_id: str) -> Optional[Dict[str, Any]]:
# [LEGACY]         if self._table_ready:
# [LEGACY]             db = getattr(self.bot, "db_manager", None)
# [LEGACY]             if db is not None and getattr(db, "_pool", None) is not None:
# [LEGACY]                 try:
# [LEGACY]                     row = await db.fetch_one(
# [LEGACY]                         "SELECT * FROM if_ground_takeoff_monitor_state WHERE schedule_id = %s",
# [LEGACY]                         (schedule_id,),
# [LEGACY]                     )
# [LEGACY]                     if row:
# [LEGACY]                         return dict(row)
# [LEGACY]                 except Exception:
# [LEGACY]                     log.exception("Error querying if_ground_takeoff_monitor_state for %s", schedule_id)
# [LEGACY]         return self._memory_state.get(schedule_id)
# [LEGACY] 
# [LEGACY]     async def _save_state(self, state: Dict[str, Any]):
# [LEGACY]         schedule_id = state["schedule_id"]
# [LEGACY]         self._memory_state[schedule_id] = state
# [LEGACY] 
# [LEGACY]         if self._table_ready:
# [LEGACY]             db = getattr(self.bot, "db_manager", None)
# [LEGACY]             if db is not None and getattr(db, "_pool", None) is not None:
# [LEGACY]                 try:
# [LEGACY]                     await db.execute(
# [LEGACY]                         """
# [LEGACY]                         INSERT INTO if_ground_takeoff_monitor_state (
# [LEGACY]                             schedule_id, aircraft_id, registration, callsign,
# [LEGACY]                             origin_icao, destination_icao, parked_icao, crew_json,
# [LEGACY]                             assigned_since, takeoff_limit_hours, warning_sent,
# [LEGACY]                             warning_sent_at, unassigned, unassigned_at
# [LEGACY]                         ) VALUES (
# [LEGACY]                             %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
# [LEGACY]                         ) ON DUPLICATE KEY UPDATE
# [LEGACY]                             parked_icao = VALUES(parked_icao),
# [LEGACY]                             crew_json = VALUES(crew_json),
# [LEGACY]                             assigned_since = VALUES(assigned_since),
# [LEGACY]                             takeoff_limit_hours = VALUES(takeoff_limit_hours),
# [LEGACY]                             warning_sent = VALUES(warning_sent),
# [LEGACY]                             warning_sent_at = VALUES(warning_sent_at),
# [LEGACY]                             unassigned = VALUES(unassigned),
# [LEGACY]                             unassigned_at = VALUES(unassigned_at)
# [LEGACY]                         """,
# [LEGACY]                         (
# [LEGACY]                             state["schedule_id"],
# [LEGACY]                             state["aircraft_id"],
# [LEGACY]                             state["registration"],
# [LEGACY]                             state["callsign"],
# [LEGACY]                             state["origin_icao"],
# [LEGACY]                             state["destination_icao"],
# [LEGACY]                             state["parked_icao"],
# [LEGACY]                             state["crew_json"],
# [LEGACY]                             state["assigned_since"],
# [LEGACY]                             state["takeoff_limit_hours"],
# [LEGACY]                             1 if state.get("warning_sent") else 0,
# [LEGACY]                             state.get("warning_sent_at"),
# [LEGACY]                             1 if state.get("unassigned") else 0,
# [LEGACY]                             state.get("unassigned_at"),
# [LEGACY]                         ),
# [LEGACY]                     )
# [LEGACY]                 except Exception:
# [LEGACY]                     log.exception("Error saving if_ground_takeoff_monitor_state for %s", schedule_id)
# [LEGACY] 
# [LEGACY]     async def _delete_state(self, schedule_id: str):
# [LEGACY]         self._memory_state.pop(schedule_id, None)
# [LEGACY]         if self._table_ready:
# [LEGACY]             db = getattr(self.bot, "db_manager", None)
# [LEGACY]             if db is not None and getattr(db, "_pool", None) is not None:
# [LEGACY]                 try:
# [LEGACY]                     await db.execute(
# [LEGACY]                         "DELETE FROM if_ground_takeoff_monitor_state WHERE schedule_id = %s",
# [LEGACY]                         (schedule_id,),
# [LEGACY]                     )
# [LEGACY]                 except Exception:
# [LEGACY]                     log.exception("Error deleting if_ground_takeoff_monitor_state for %s", schedule_id)
# [LEGACY] 
# [LEGACY]     async def _send_warning_dm(
# [LEGACY]         self,
# [LEGACY]         registration: str,
# [LEGACY]         parked_icao: str,
# [LEGACY]         elapsed_hours: int,
# [LEGACY]         crew_ids: List[str],
# [LEGACY]         schedule_id: str,
# [LEGACY]     ) -> Tuple[List[str], List[str]]:
# [LEGACY]         delivered = []
# [LEGACY]         failed = []
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         for if_user_id in crew_ids:
# [LEGACY]             try:
# [LEGACY]                 pilot = await pilots_model.get_pilot_by_ifuserid(if_user_id) if pilots_model else None
# [LEGACY]             except Exception:
# [LEGACY]                 pilot = None
# [LEGACY]             discord_id = str((pilot or {}).get("discordid") or "")
# [LEGACY]             if not discord_id.isdigit():
# [LEGACY]                 failed.append(f"IF user `{if_user_id}`: no linked Discord account.")
# [LEGACY]                 continue
# [LEGACY]             try:
# [LEGACY]                 user = self.bot.get_user(int(discord_id))
# [LEGACY]                 if user is None:
# [LEGACY]                     user = await self.bot.fetch_user(int(discord_id))
# [LEGACY]                 await user.send(
# [LEGACY]                     f"⚠️ **Takeoff window alert**\n"
# [LEGACY]                     f"**{registration}** has been parked on the ground at **{parked_icao or 'an unknown airport'}** "
# [LEGACY]                     f"for {max(1, elapsed_hours)} hours. "
# [LEGACY]                     f"If it has not departed within the next 2 hours, this assignment will be unassigned."
# [LEGACY]                 )
# [LEGACY]                 delivered.append(f"<@{discord_id}> ({(pilot or {}).get('callsign') or 'Pilot'})")
# [LEGACY]             except Exception as exc:
# [LEGACY]                 log.warning("Could not DM takeoff warning to IF user %s (%s): %s", if_user_id, discord_id, exc)
# [LEGACY]                 failed.append(f"<@{discord_id}>: message could not be delivered.")
# [LEGACY]         return delivered, failed
# [LEGACY] 
# [LEGACY]     async def _send_unassign_dm(
# [LEGACY]         self,
# [LEGACY]         registration: str,
# [LEGACY]         callsign: str,
# [LEGACY]         origin_icao: str,
# [LEGACY]         destination_icao: str,
# [LEGACY]         parked_icao: str,
# [LEGACY]         limit_hours: int,
# [LEGACY]         if_user_id: str,
# [LEGACY]     ) -> Tuple[Optional[str], Optional[str]]:
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         try:
# [LEGACY]             pilot = await pilots_model.get_pilot_by_ifuserid(if_user_id) if pilots_model else None
# [LEGACY]         except Exception:
# [LEGACY]             pilot = None
# [LEGACY]         discord_id = str((pilot or {}).get("discordid") or "")
# [LEGACY]         if not discord_id.isdigit():
# [LEGACY]             return None, f"IF user `{if_user_id}`: no linked Discord account."
# [LEGACY]         try:
# [LEGACY]             user = self.bot.get_user(int(discord_id))
# [LEGACY]             if user is None:
# [LEGACY]                 user = await self.bot.fetch_user(int(discord_id))
# [LEGACY]             await user.send(
# [LEGACY]                 f"⚠️ **Takeoff window expired**\n"
# [LEGACY]                 f"Your assignment on **{registration} · {callsign}** ({origin_icao} → {destination_icao}) "
# [LEGACY]                 f"was unassigned because the aircraft remained parked at **{parked_icao or 'an unknown airport'}** "
# [LEGACY]                 f"for {limit_hours} hours without taking off."
# [LEGACY]             )
# [LEGACY]             return f"<@{discord_id}> ({(pilot or {}).get('callsign') or 'Pilot'})", None
# [LEGACY]         except Exception as exc:
# [LEGACY]             log.warning("Could not DM takeoff expired notice to IF user %s (%s): %s", if_user_id, discord_id, exc)
# [LEGACY]             return None, f"<@{discord_id}>: message could not be delivered."
# [LEGACY] 
# [LEGACY]     async def _report_dm_outcome(
# [LEGACY]         self,
# [LEGACY]         title: str,
# [LEGACY]         registration: str,
# [LEGACY]         callsign: str,
# [LEGACY]         origin: str,
# [LEGACY]         destination: str,
# [LEGACY]         limit_hours: int,
# [LEGACY]         delivered: List[str],
# [LEGACY]         failed: List[str],
# [LEGACY]     ):
# [LEGACY]         sections = [
# [LEGACY]             "**Delivered:**\n"
# [LEGACY]             + ("\n".join(f"• {r}" for r in delivered) if delivered else "• None")
# [LEGACY]         ]
# [LEGACY]         if failed:
# [LEGACY]             sections.append(
# [LEGACY]                 "**Not delivered:**\n" + "\n".join(f"• {r}" for r in failed)
# [LEGACY]             )
# [LEGACY]         content = (
# [LEGACY]             f"📨 **{title}**\n"
# [LEGACY]             f"**{registration} · {callsign}** ({origin} → {destination}) · {limit_hours}-hour takeoff limit\n"
# [LEGACY]             + "\n".join(sections)
# [LEGACY]         )
# [LEGACY]         await post_dm_report(self.bot, content, log, f"takeoff window {callsign}")
# [LEGACY] 
# [LEGACY]     @tasks.loop(minutes=POLL_INTERVAL_MINUTES)
# [LEGACY]     async def monitor_takeoff_windows(self):
# [LEGACY]         """Periodic background task that processes parked aircraft and enforces takeoff windows."""
# [LEGACY]         try:
# [LEGACY]             await self._run_cycle()
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Unexpected error in monitor_takeoff_windows cycle")
# [LEGACY] 
# [LEGACY]     @monitor_takeoff_windows.before_loop
# [LEGACY]     async def before_monitor_takeoff_windows(self):
# [LEGACY]         await self.bot.wait_until_ready()
# [LEGACY] 
# [LEGACY]     async def _run_cycle(self):
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if not manager or not hasattr(manager, "get_live_fleet"):
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         await self._ensure_table()
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             fleet_snapshot = await manager.get_live_fleet(ORG_ID, pilot_id=TOKEN_OWNER_ID)
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Could not obtain live fleet snapshot for takeoff window monitor")
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         active_tracked_schedule_ids = set()
# [LEGACY]         now = _utcnow()
# [LEGACY] 
# [LEGACY]         async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]             for ac in fleet_snapshot:
# [LEGACY]                 # Use live_fleet_state as the single source of truth for parked status
# [LEGACY]                 if not getattr(ac, "is_parked", False):
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 registration = str(getattr(ac, "registration", "") or "").strip().upper()
# [LEGACY]                 aircraft_id = str(getattr(ac, "aircraft_id", "") or "")
# [LEGACY]                 raw_schedules = getattr(ac, "schedules", []) or []
# [LEGACY] 
# [LEGACY]                 # Filter active schedules in sequence order
# [LEGACY]                 active_schedules = [
# [LEGACY]                     sch
# [LEGACY]                     for sch in sorted(raw_schedules, key=_sequence)
# [LEGACY]                     if _status(sch) not in UNAVAILABLE_STATUSES
# [LEGACY]                 ]
# [LEGACY]                 if not active_schedules:
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 # The first active schedule is the leg currently waiting to depart
# [LEGACY]                 first_leg = active_schedules[0]
# [LEGACY]                 schedule_id = str(_get(first_leg, "id") or "")
# [LEGACY]                 if not schedule_id:
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 crew = _crew_members(first_leg)
# [LEGACY]                 crew_ids = list(dict.fromkeys(filter(None, map(_crew_user_id, crew))))
# [LEGACY]                 if not crew_ids:
# [LEGACY]                     continue
# [LEGACY] 
# [LEGACY]                 active_tracked_schedule_ids.add(schedule_id)
# [LEGACY] 
# [LEGACY]                 callsign = str(_get(first_leg, "callsign") or "Unknown flight")
# [LEGACY]                 origin_icao = str(_get(first_leg, "origin_icao") or "").strip().upper()
# [LEGACY]                 destination_icao = str(_get(first_leg, "destination_icao") or "").strip().upper()
# [LEGACY] 
# [LEGACY]                 parked_icao = (
# [LEGACY]                     self._nearest_airport_icao(ac)
# [LEGACY]                     or origin_icao
# [LEGACY]                     or "unknown airport"
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]                 limit_hours = takeoff_window_hours(registration, parked_icao)
# [LEGACY]                 warning_window_hours = max(0, limit_hours - 2)
# [LEGACY] 
# [LEGACY]                 parked_at = _parse_utc(getattr(ac, "v3_updated_at", None))
# [LEGACY]                 state = await self._get_state(schedule_id)
# [LEGACY]                 current_crew_json = json.dumps(crew_ids)
# [LEGACY] 
# [LEGACY]                 if state is None:
# [LEGACY]                     # New assignment discovered on a parked aircraft
# [LEGACY]                     # The takeoff timer starts when first tracked while parked
# [LEGACY]                     assigned_since = now
# [LEGACY]                     state = {
# [LEGACY]                         "schedule_id": schedule_id,
# [LEGACY]                         "aircraft_id": aircraft_id,
# [LEGACY]                         "registration": registration,
# [LEGACY]                         "callsign": callsign,
# [LEGACY]                         "origin_icao": origin_icao,
# [LEGACY]                         "destination_icao": destination_icao,
# [LEGACY]                         "parked_icao": parked_icao,
# [LEGACY]                         "crew_json": current_crew_json,
# [LEGACY]                         "assigned_since": assigned_since,
# [LEGACY]                         "takeoff_limit_hours": limit_hours,
# [LEGACY]                         "warning_sent": 0,
# [LEGACY]                         "warning_sent_at": None,
# [LEGACY]                         "unassigned": 0,
# [LEGACY]                         "unassigned_at": None,
# [LEGACY]                     }
# [LEGACY]                     await self._save_state(state)
# [LEGACY]                     log.info(
# [LEGACY]                         "Tracking takeoff window for %s (%s, %s -> %s) parked at %s. Limit: %dh, assigned since %s.",
# [LEGACY]                         registration, callsign, origin_icao, destination_icao, parked_icao, limit_hours, assigned_since
# [LEGACY]                     )
# [LEGACY]                 else:
# [LEGACY]                     # If crew changed completely, reset assignment timer
# [LEGACY]                     prev_crew = set(json.loads(state.get("crew_json") or "[]"))
# [LEGACY]                     if prev_crew != set(crew_ids):
# [LEGACY]                         state["crew_json"] = current_crew_json
# [LEGACY]                         state["assigned_since"] = now
# [LEGACY]                         state["warning_sent"] = 0
# [LEGACY]                         state["warning_sent_at"] = None
# [LEGACY]                         state["unassigned"] = 0
# [LEGACY]                         state["unassigned_at"] = None
# [LEGACY]                         await self._save_state(state)
# [LEGACY] 
# [LEGACY]                 stored_assigned_since = _parse_utc(state["assigned_since"]) or now
# [LEGACY]                 # The takeoff window cannot start before the aircraft actually parked at this airport
# [LEGACY]                 if parked_at and parked_at <= now:
# [LEGACY]                     effective_assigned_since = max(stored_assigned_since, parked_at)
# [LEGACY]                 else:
# [LEGACY]                     effective_assigned_since = stored_assigned_since
# [LEGACY] 
# [LEGACY]                 elapsed = now - effective_assigned_since
# [LEGACY]                 elapsed_hours = int(elapsed.total_seconds() // 3600)
# [LEGACY] 
# [LEGACY]                 # 1. Warning Check (2 hours before limit)
# [LEGACY]                 if (
# [LEGACY]                     elapsed >= timedelta(hours=warning_window_hours)
# [LEGACY]                     and elapsed < timedelta(hours=limit_hours)
# [LEGACY]                     and not state.get("warning_sent")
# [LEGACY]                 ):
# [LEGACY]                     delivered, failed = await self._send_warning_dm(
# [LEGACY]                         registration,
# [LEGACY]                         parked_icao,
# [LEGACY]                         elapsed_hours,
# [LEGACY]                         crew_ids,
# [LEGACY]                         schedule_id,
# [LEGACY]                     )
# [LEGACY]                     state["warning_sent"] = 1
# [LEGACY]                     state["warning_sent_at"] = now
# [LEGACY]                     await self._save_state(state)
# [LEGACY]                     if delivered or failed:
# [LEGACY]                         await self._report_dm_outcome(
# [LEGACY]                             "Takeoff window 2-hour warning",
# [LEGACY]                             registration,
# [LEGACY]                             callsign,
# [LEGACY]                             origin_icao,
# [LEGACY]                             destination_icao,
# [LEGACY]                             limit_hours,
# [LEGACY]                             delivered,
# [LEGACY]                             failed,
# [LEGACY]                         )
# [LEGACY] 
# [LEGACY]                 # 2. Limit Expired Check -> Unassign non-Executive crew
# [LEGACY]                 elif (
# [LEGACY]                     elapsed >= timedelta(hours=limit_hours)
# [LEGACY]                     and not state.get("unassigned")
# [LEGACY]                 ):
# [LEGACY]                     executive_ids = await self._executive_crew_ids(crew_ids)
# [LEGACY]                     removable_ids = [uid for uid in crew_ids if uid not in executive_ids]
# [LEGACY]                     delivered_unassign = []
# [LEGACY]                     failed_unassign = []
# [LEGACY] 
# [LEGACY]                     if removable_ids:
# [LEGACY]                         for if_user_id in removable_ids:
# [LEGACY]                             try:
# [LEGACY]                                 await client.remove_crew(schedule_id, if_user_id)
# [LEGACY]                                 log.info(
# [LEGACY]                                     "Unassigned crew %s from %s schedule %s after %dh takeoff limit expired",
# [LEGACY]                                     if_user_id, registration, schedule_id, limit_hours
# [LEGACY]                                 )
# [LEGACY]                                 d, f = await self._send_unassign_dm(
# [LEGACY]                                     registration,
# [LEGACY]                                     callsign,
# [LEGACY]                                     origin_icao,
# [LEGACY]                                     destination_icao,
# [LEGACY]                                     parked_icao,
# [LEGACY]                                     limit_hours,
# [LEGACY]                                     if_user_id,
# [LEGACY]                                 )
# [LEGACY]                                 if d:
# [LEGACY]                                     delivered_unassign.append(d)
# [LEGACY]                                 if f:
# [LEGACY]                                     failed_unassign.append(f)
# [LEGACY]                             except Exception:
# [LEGACY]                                 log.exception(
# [LEGACY]                                     "Could not remove crew %s from schedule %s on %s",
# [LEGACY]                                     if_user_id, schedule_id, registration
# [LEGACY]                                 )
# [LEGACY]                                 failed_unassign.append(f"IF user `{if_user_id}`: removal call failed.")
# [LEGACY] 
# [LEGACY]                     state["unassigned"] = 1
# [LEGACY]                     state["unassigned_at"] = now
# [LEGACY]                     await self._save_state(state)
# [LEGACY] 
# [LEGACY]                     if delivered_unassign or failed_unassign:
# [LEGACY]                         await self._report_dm_outcome(
# [LEGACY]                             "Takeoff window expired — Crew unassigned",
# [LEGACY]                             registration,
# [LEGACY]                             callsign,
# [LEGACY]                             origin_icao,
# [LEGACY]                             destination_icao,
# [LEGACY]                             limit_hours,
# [LEGACY]                             delivered_unassign,
# [LEGACY]                             failed_unassign,
# [LEGACY]                         )
# [LEGACY] 
# [LEGACY]         # Cleanup: Remove tracked schedules that are no longer parked legs with crew
# [LEGACY]         # (e.g. took off, departed, completed, or crew manually removed)
# [LEGACY]         all_stored_ids = list(self._memory_state.keys())
# [LEGACY]         if self._table_ready:
# [LEGACY]             db = getattr(self.bot, "db_manager", None)
# [LEGACY]             if db is not None and getattr(db, "_pool", None) is not None:
# [LEGACY]                 try:
# [LEGACY]                     db_rows = await db.fetch_all("SELECT schedule_id FROM if_ground_takeoff_monitor_state")
# [LEGACY]                     all_stored_ids = list({row["schedule_id"] for row in db_rows or []} | set(all_stored_ids))
# [LEGACY]                 except Exception:
# [LEGACY]                     pass
# [LEGACY] 
# [LEGACY]         for sid in all_stored_ids:
# [LEGACY]             if sid not in active_tracked_schedule_ids:
# [LEGACY]                 await self._delete_state(sid)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def setup(bot: commands.Bot):
# [LEGACY]     await bot.add_cog(TakeoffWindowMonitor(bot))
