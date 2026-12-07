"""Route-ready crew DM notifier consuming the shared LiveFleetService snapshot.

Eliminates duplicate organization schedule/aircraft polling and per-candidate
get_aircraft_position bursts by running strictly off the unified coordinator snapshot.
"""

from __future__ import annotations

import hashlib
import logging
import os

import discord
from discord.ext import commands

from cogs.airline_hubs import hubs_for_registration
from cogs.dm_logging import post_dm_report

log = logging.getLogger("oryxie.route_ready_notifications")

ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
TOKEN_OWNER_ID = 1
POLL_INTERVAL_MINUTES = 2
ARRIVED_STATUS = 11
UNAVAILABLE_STATUSES = {9, 11}
NEXT_LEG_READY_STATUSES = {1, 2, 3, 4, 8}
ROUTE_READY_TABLE_DDL = {
    "if_route_ready_schedule_state": """
        CREATE TABLE IF NOT EXISTS if_route_ready_schedule_state (
            schedule_id VARCHAR(64) NOT NULL PRIMARY KEY,
            last_status INT NOT NULL,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            COLLATE=utf8mb4_unicode_ci
    """,
    "if_route_ready_dm_events": """
        CREATE TABLE IF NOT EXISTS if_route_ready_dm_events (
            event_key CHAR(64) NOT NULL PRIMARY KEY,
            arrival_schedule_id VARCHAR(64) NOT NULL,
            next_schedule_id VARCHAR(64) NOT NULL,
            if_user_id VARCHAR(64) NOT NULL,
            discord_user_id VARCHAR(32) NOT NULL,
            delivery_status VARCHAR(16) NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_if_route_ready_arrival (arrival_schedule_id),
            INDEX idx_if_route_ready_next (next_schedule_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            COLLATE=utf8mb4_unicode_ci
    """,
}


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _status(schedule):
    try:
        return int(_get(schedule, "status"))
    except (TypeError, ValueError):
        return None


def _sequence(schedule):
    try:
        return int(_get(schedule, "sequence", 0))
    except (TypeError, ValueError):
        return 0


def _crew_user_ids(schedule):
    user_ids = []
    for member in (_get(schedule, "crew", []) or []):
        user_id = next(
            (
                _get(member, key)
                for key in ("userId", "user_id", "ifuserid", "id")
                if _get(member, key) not in (None, "")
            ),
            None,
        )
        if user_id is not None:
            normalized = str(user_id).strip()
            if normalized and normalized not in user_ids:
                user_ids.append(normalized)
    return user_ids


def _arrival_candidates(
    schedules,
    observed_statuses,
    retryable_arrival_ids=None,
):
    retryable_arrival_ids = {
        str(schedule_id) for schedule_id in retryable_arrival_ids or ()
    }
    by_aircraft = {}
    for schedule in schedules:
        aircraft_id = str(_get(schedule, "aircraft_id", "") or "")
        if aircraft_id:
            by_aircraft.setdefault(aircraft_id, []).append(schedule)

    candidates = []
    for aircraft_id, aircraft_schedules in by_aircraft.items():
        aircraft_schedules.sort(key=_sequence)
        for index, arrived in enumerate(aircraft_schedules[:-1]):
            route_id = str(_get(arrived, "id", "") or "")
            if (
                not route_id
                or _status(arrived) != ARRIVED_STATUS
                or (
                    observed_statuses.get(route_id) == ARRIVED_STATUS
                    and route_id not in retryable_arrival_ids
                )
            ):
                continue

            next_route = aircraft_schedules[index + 1]
            if (
                _get(next_route, "id") in (None, "")
                or _status(next_route) not in NEXT_LEG_READY_STATUSES
            ):
                continue

            destination = str(
                _get(arrived, "destination_icao", "") or ""
            ).strip().upper()
            origin = str(
                _get(next_route, "origin_icao", "") or ""
            ).strip().upper()
            if not destination or destination != origin:
                continue

            crew_ids = _crew_user_ids(next_route)
            if crew_ids:
                candidates.append((aircraft_id, arrived, next_route, crew_ids))

    return candidates


def _event_key(arrived_route_id, next_route_id, if_user_id):
    payload = "|".join(
        (str(arrived_route_id), str(next_route_id), str(if_user_id))
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class RouteReadyNotifications(commands.Cog):
    """Notify assigned next-leg crew when an aircraft lands at their departure airport."""

    CONSUMER_NAME = "route_ready_notifications"

    def __init__(self, bot):
        self.bot = bot
        self._tables_ready = False
        self._warned_no_tables = False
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
        """Coordinator callback executed with shared snapshot (0 IF v3 API calls)."""
        if not ORG_ID or fleet_snapshot is None:
            return
        db = getattr(self.bot, "db_manager", None)
        pilots_model = getattr(self.bot, "pilots_model", None)
        if db is None or pilots_model is None:
            return
        if not await self._ensure_tables(db):
            return

        try:
            schedules = list(getattr(fleet_snapshot, "all_schedules", []) or [])
            registrations = {
                str(ac.aircraft_id): str(ac.registration or "")
                for ac in fleet_snapshot
            }
            await self._process_schedules(
                db=db,
                pilots_model=pilots_model,
                schedules=schedules,
                registrations=registrations,
                fleet_snapshot=fleet_snapshot,
            )
        except Exception:
            log.exception("[ROUTE-READY] Processing route-ready notifications failed.")

    async def _ensure_tables(self, db) -> bool:
        if self._tables_ready:
            return True
        if getattr(db, "_pool", None) is None:
            return False
        try:
            for table_name in (
                "if_route_ready_schedule_state",
                "if_route_ready_dm_events",
            ):
                table = await db.fetch_one("SHOW TABLES LIKE %s", (table_name,))
                if not table:
                    try:
                        await db.execute(ROUTE_READY_TABLE_DDL[table_name])
                        table = await db.fetch_one("SHOW TABLES LIKE %s", (table_name,))
                    except Exception:
                        table = None
                    if not table:
                        if not self._warned_no_tables:
                            log.warning(
                                "[ROUTE-READY] Table %s missing and DB lacks CREATE permission; skipping notifications.",
                                table_name,
                            )
                            self._warned_no_tables = True
                        return False
            self._tables_ready = True
            return True
        except Exception:
            return False

    async def _process_schedules(
        self,
        db,
        pilots_model,
        schedules,
        registrations,
        fleet_snapshot=None,
    ):
        state_rows = await db.fetch_all(
            "SELECT schedule_id, last_status FROM if_route_ready_schedule_state"
        )
        observed_statuses = {
            str(row["schedule_id"]): int(row["last_status"])
            for row in state_rows or []
        }
        failed_event_rows = await db.fetch_all(
            "SELECT DISTINCT arrival_schedule_id "
            "FROM if_route_ready_dm_events "
            "WHERE delivery_status IN ('failed', 'failed_final')"
        )
        retryable_arrival_ids = {
            str(row["arrival_schedule_id"])
            for row in failed_event_rows or []
        }
        schedules_by_id = {
            str(_get(schedule, "id")): schedule
            for schedule in schedules
            if _get(schedule, "id") not in (None, "")
        }

        for route_id, schedule in schedules_by_id.items():
            current_status = _status(schedule)
            if current_status is None:
                continue

            old_status = observed_statuses.get(route_id)
            if old_status is None:
                await db.execute(
                    """
                    INSERT IGNORE INTO if_route_ready_schedule_state
                        (schedule_id, last_status)
                    VALUES (%s, %s)
                    """,
                    (route_id, current_status),
                )
                continue

            if current_status != ARRIVED_STATUS:
                await db.execute(
                    """
                    INSERT INTO if_route_ready_schedule_state
                        (schedule_id, last_status)
                    VALUES (%s, %s)
                    ON DUPLICATE KEY UPDATE last_status = VALUES(last_status)
                    """,
                    (route_id, current_status),
                )

        candidates = _arrival_candidates(
            schedules,
            observed_statuses,
            retryable_arrival_ids,
        )
        if not candidates:
            return

        positions = fleet_snapshot.to_positions_dict() if fleet_snapshot is not None else {}
        for aircraft_id, arrived, next_route, if_user_ids in candidates:
            ac_state = fleet_snapshot.get(aircraft_id) if fleet_snapshot is not None else None
            if ac_state is not None:
                if getattr(ac_state, "is_stopped", False) or getattr(ac_state, "is_actively_flying", False):
                    continue
                if not getattr(ac_state, "is_on_ground", True):
                    continue
            else:
                position = positions.get(aircraft_id)
                if position is None or not _get(position, "is_on_ground", False):
                    continue

            registration = str(registrations.get(aircraft_id, "") or aircraft_id)
            airport = str(_get(arrived, "destination_icao", "") or "the destination airport").strip().upper()
            next_callsign = str(_get(next_route, "callsign", "") or "your next scheduled flight")
            next_destination = str(_get(next_route, "destination_icao", "") or "unknown").strip().upper()
            next_schedule_id = str(_get(next_route, "id"))
            arrived_schedule_id = str(_get(arrived, "id"))
            hubs = hubs_for_registration(registration)
            takeoff_window_hours = 6 if airport in hubs else 12
            airport_type = "hub" if airport in hubs else "non-hub"
            attempted_delivery = False
            retry_pending = False
            delivered_recipients = []
            failed_recipients = []

            for if_user_id in if_user_ids:
                event_key = _event_key(arrived_schedule_id, next_schedule_id, if_user_id)
                existing_event = await db.fetch_one(
                    "SELECT delivery_status, discord_user_id "
                    "FROM if_route_ready_dm_events "
                    "WHERE event_key = %s",
                    (event_key,),
                )
                if existing_event:
                    existing_status = existing_event.get("delivery_status")
                    if existing_status == "delivered":
                        discord_user_id = str(existing_event.get("discord_user_id") or "")
                        delivered_recipients.append(
                            f"<@{discord_user_id}>" if discord_user_id else f"IF user `{if_user_id}`"
                        )
                        attempted_delivery = True
                        continue
                    if existing_status == "failed_final":
                        discord_user_id = str(existing_event.get("discord_user_id") or "")
                        failed_recipients.append(
                            f"<@{discord_user_id}>: prior DM attempts failed."
                            if discord_user_id
                            else f"IF user `{if_user_id}`: prior DM attempts failed."
                        )
                        attempted_delivery = True
                        continue
                    if existing_status != "failed":
                        attempted_delivery = True
                        continue
                    is_retry = True
                else:
                    is_retry = False

                delivery_status = "failed_final" if is_retry else "failed"
                discord_user_id = ""
                try:
                    pilot = await pilots_model.get_pilot_by_ifuserid(if_user_id)
                except Exception:
                    log.exception(
                        "[ROUTE-READY] Pilot lookup failed for IF user %s on schedule %s.",
                        if_user_id,
                        next_schedule_id,
                    )
                    failed_recipients.append(f"IF user `{if_user_id}`: pilot lookup failed.")
                else:
                    discord_user_id = str((pilot or {}).get("discordid") or "").strip()
                    if not discord_user_id.isdigit():
                        failed_recipients.append(f"IF user `{if_user_id}`: no valid Discord account is linked.")
                    else:
                        try:
                            user = self.bot.get_user(int(discord_user_id))
                            if user is None:
                                user = await self.bot.fetch_user(int(discord_user_id))
                            await user.send(
                                f"🛬 **Aircraft {registration} is ready for your next flight.**\n"
                                f"It is parked at **{airport}** for your scheduled flight "
                                f"**{next_callsign}**: {airport} → {next_destination}.\n"
                                f"Please take off within **{takeoff_window_hours} hours** "
                                f"({airport_type} airport)."
                            )
                            delivery_status = "delivered"
                            delivered_recipients.append(
                                f"<@{discord_user_id}> ({(pilot or {}).get('callsign') or 'Pilot'})"
                            )
                            log.info(
                                "[ROUTE-READY] Sent route-ready DM to pilot %s (%s) for %s (%s -> %s)",
                                if_user_id,
                                discord_user_id,
                                registration,
                                airport,
                                next_destination,
                            )
                        except discord.Forbidden as exc:
                            reason = (
                                "Discord says this account shares no server with the bot."
                                if getattr(exc, "code", None) == 50278
                                else "Discord rejected the DM; check privacy settings."
                            )
                            failed_recipients.append(
                                f"<@{discord_user_id}> ({(pilot or {}).get('callsign') or 'Pilot'}): {reason}"
                            )
                        except discord.HTTPException:
                            failed_recipients.append(
                                f"<@{discord_user_id}> ({(pilot or {}).get('callsign') or 'Pilot'}): Discord could not deliver the DM."
                            )
                        except Exception:
                            failed_recipients.append(
                                f"<@{discord_user_id}> ({(pilot or {}).get('callsign') or 'Pilot'}): unexpected error prevented DM delivery."
                            )
                try:
                    await db.execute(
                        """
                        INSERT INTO if_route_ready_dm_events
                            (event_key, arrival_schedule_id, next_schedule_id,
                             if_user_id, discord_user_id, delivery_status)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE
                            discord_user_id = VALUES(discord_user_id),
                            delivery_status = VALUES(delivery_status),
                            created_at = CURRENT_TIMESTAMP
                        """,
                        (
                            event_key,
                            arrived_schedule_id,
                            next_schedule_id,
                            if_user_id,
                            discord_user_id,
                            delivery_status,
                        ),
                    )
                except Exception:
                    log.exception("[ROUTE-READY] Could not save DM event for IF user %s", if_user_id)
                if delivery_status == "failed":
                    retry_pending = True
                else:
                    attempted_delivery = True

            report_posted = True
            if delivered_recipients or failed_recipients:
                report_posted = await self._send_dm_recipient_report(
                    registration=registration,
                    callsign=next_callsign,
                    origin=airport,
                    destination=next_destination,
                    takeoff_window_hours=takeoff_window_hours,
                    delivered_recipients=delivered_recipients,
                    failed_recipients=failed_recipients,
                )

            if report_posted and failed_recipients:
                await db.execute(
                    """
                    UPDATE if_route_ready_dm_events
                    SET delivery_status = 'failed_reported'
                    WHERE arrival_schedule_id = %s
                      AND delivery_status = 'failed_final'
                    """,
                    (arrived_schedule_id,),
                )

            if attempted_delivery and not retry_pending and report_posted:
                await db.execute(
                    """
                    INSERT INTO if_route_ready_schedule_state
                        (schedule_id, last_status)
                    VALUES (%s, %s)
                    ON DUPLICATE KEY UPDATE last_status = VALUES(last_status)
                    """,
                    (arrived_schedule_id, ARRIVED_STATUS),
                )

    async def _send_dm_recipient_report(
        self,
        registration,
        callsign,
        origin,
        destination,
        takeoff_window_hours,
        delivered_recipients,
        failed_recipients,
    ):
        sections = [
            "**Delivered:**\n"
            + ("\n".join(f"• {r}" for r in delivered_recipients) if delivered_recipients else "• None")
        ]
        if failed_recipients:
            sections.append(
                "**Not delivered:**\n" + "\n".join(f"• {r}" for r in failed_recipients)
            )

        return await post_dm_report(
            self.bot,
            (
                f"📨 **Route-ready DM report**\n"
                f"**{registration} · {callsign}** "
                f"({origin} → {destination}) · "
                f"{takeoff_window_hours}-hour takeoff window\n"
                + "\n".join(sections)
            ),
            log,
            f"route-ready flight {callsign}",
        )


async def setup(bot):
    await bot.add_cog(RouteReadyNotifications(bot))


# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] import hashlib
# [LEGACY] import logging
# [LEGACY] import os
# [LEGACY] 
# [LEGACY] import discord
# [LEGACY] from discord.ext import commands, tasks
# [LEGACY] 
# [LEGACY] from cogs.airline_hubs import hubs_for_registration
# [LEGACY] from cogs.dm_logging import post_dm_report
# [LEGACY] 
# [LEGACY] log = logging.getLogger(__name__)
# [LEGACY] 
# [LEGACY] ORG_ID = os.getenv("IF_ORGANIZATION_ID", "").strip()
# [LEGACY] TOKEN_OWNER_ID = 1
# [LEGACY] POLL_INTERVAL_MINUTES = 2
# [LEGACY] ARRIVED_STATUS = 11
# [LEGACY] UNAVAILABLE_STATUSES = {9, 11}
# [LEGACY] NEXT_LEG_READY_STATUSES = {1, 2, 3, 4, 8}
# [LEGACY] ROUTE_READY_TABLE_DDL = {
# [LEGACY]     "if_route_ready_schedule_state": """
# [LEGACY]         CREATE TABLE IF NOT EXISTS if_route_ready_schedule_state (
# [LEGACY]             schedule_id VARCHAR(64) NOT NULL PRIMARY KEY,
# [LEGACY]             last_status INT NOT NULL,
# [LEGACY]             updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
# [LEGACY]                 ON UPDATE CURRENT_TIMESTAMP
# [LEGACY]         ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
# [LEGACY]             COLLATE=utf8mb4_unicode_ci
# [LEGACY]     """,
# [LEGACY]     "if_route_ready_dm_events": """
# [LEGACY]         CREATE TABLE IF NOT EXISTS if_route_ready_dm_events (
# [LEGACY]             event_key CHAR(64) NOT NULL PRIMARY KEY,
# [LEGACY]             arrival_schedule_id VARCHAR(64) NOT NULL,
# [LEGACY]             next_schedule_id VARCHAR(64) NOT NULL,
# [LEGACY]             if_user_id VARCHAR(64) NOT NULL,
# [LEGACY]             discord_user_id VARCHAR(32) NOT NULL,
# [LEGACY]             delivery_status VARCHAR(16) NOT NULL,
# [LEGACY]             created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
# [LEGACY]             INDEX idx_if_route_ready_arrival (arrival_schedule_id),
# [LEGACY]             INDEX idx_if_route_ready_next (next_schedule_id)
# [LEGACY]         ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
# [LEGACY]             COLLATE=utf8mb4_unicode_ci
# [LEGACY]     """,
# [LEGACY] }
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _get(obj, key, default=None):
# [LEGACY]     return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _status(schedule):
# [LEGACY]     try:
# [LEGACY]         return int(_get(schedule, "status"))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _sequence(schedule):
# [LEGACY]     try:
# [LEGACY]         return int(_get(schedule, "sequence", 0))
# [LEGACY]     except (TypeError, ValueError):
# [LEGACY]         return 0
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _crew_user_ids(schedule):
# [LEGACY]     user_ids = []
# [LEGACY]     for member in (_get(schedule, "crew", []) or []):
# [LEGACY]         user_id = next(
# [LEGACY]             (
# [LEGACY]                 _get(member, key)
# [LEGACY]                 for key in ("userId", "user_id", "ifuserid", "id")
# [LEGACY]                 if _get(member, key) not in (None, "")
# [LEGACY]             ),
# [LEGACY]             None,
# [LEGACY]         )
# [LEGACY]         if user_id is not None:
# [LEGACY]             normalized = str(user_id).strip()
# [LEGACY]             if normalized and normalized not in user_ids:
# [LEGACY]                 user_ids.append(normalized)
# [LEGACY]     return user_ids
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _arrival_candidates(
# [LEGACY]     schedules,
# [LEGACY]     observed_statuses,
# [LEGACY]     retryable_arrival_ids=None,
# [LEGACY] ):
# [LEGACY]     retryable_arrival_ids = {
# [LEGACY]         str(schedule_id) for schedule_id in retryable_arrival_ids or ()
# [LEGACY]     }
# [LEGACY]     by_aircraft = {}
# [LEGACY]     for schedule in schedules:
# [LEGACY]         aircraft_id = str(_get(schedule, "aircraft_id", "") or "")
# [LEGACY]         if aircraft_id:
# [LEGACY]             by_aircraft.setdefault(aircraft_id, []).append(schedule)
# [LEGACY] 
# [LEGACY]     candidates = []
# [LEGACY]     for aircraft_id, aircraft_schedules in by_aircraft.items():
# [LEGACY]         aircraft_schedules.sort(key=_sequence)
# [LEGACY]         for index, arrived in enumerate(aircraft_schedules[:-1]):
# [LEGACY]             route_id = str(_get(arrived, "id", "") or "")
# [LEGACY]             if (
# [LEGACY]                 not route_id
# [LEGACY]                 or _status(arrived) != ARRIVED_STATUS
# [LEGACY]                 or (
# [LEGACY]                     observed_statuses.get(route_id) == ARRIVED_STATUS
# [LEGACY]                     and route_id not in retryable_arrival_ids
# [LEGACY]                 )
# [LEGACY]             ):
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             next_route = aircraft_schedules[index + 1]
# [LEGACY]             if (
# [LEGACY]                 _get(next_route, "id") in (None, "")
# [LEGACY]                 or _status(next_route) not in NEXT_LEG_READY_STATUSES
# [LEGACY]             ):
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             destination = str(
# [LEGACY]                 _get(arrived, "destination_icao", "") or ""
# [LEGACY]             ).strip().upper()
# [LEGACY]             origin = str(
# [LEGACY]                 _get(next_route, "origin_icao", "") or ""
# [LEGACY]             ).strip().upper()
# [LEGACY]             if not destination or destination != origin:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             crew_ids = _crew_user_ids(next_route)
# [LEGACY]             if crew_ids:
# [LEGACY]                 candidates.append((aircraft_id, arrived, next_route, crew_ids))
# [LEGACY] 
# [LEGACY]     return candidates
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _event_key(arrived_route_id, next_route_id, if_user_id):
# [LEGACY]     payload = "|".join(
# [LEGACY]         (str(arrived_route_id), str(next_route_id), str(if_user_id))
# [LEGACY]     )
# [LEGACY]     return hashlib.sha256(payload.encode("utf-8")).hexdigest()
# [LEGACY] 
# [LEGACY] 
# [LEGACY] class RouteReadyNotifications(commands.Cog):
# [LEGACY]     """Notify assigned next-leg crew when an aircraft lands at their departure airport."""
# [LEGACY] 
# [LEGACY]     def __init__(self, bot):
# [LEGACY]         self.bot = bot
# [LEGACY]         self._tables_ready = False
# [LEGACY]         self.poll_route_readiness.start()
# [LEGACY] 
# [LEGACY]     def cog_unload(self):
# [LEGACY]         self.poll_route_readiness.cancel()
# [LEGACY] 
# [LEGACY]     @tasks.loop(minutes=POLL_INTERVAL_MINUTES)
# [LEGACY]     async def poll_route_readiness(self):
# [LEGACY]         if not ORG_ID:
# [LEGACY]             log.error("IF_ORGANIZATION_ID is not configured; route-ready notifications are disabled.")
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         db = getattr(self.bot, "db_manager", None)
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         if manager is None or db is None or pilots_model is None:
# [LEGACY]             log.error("Route-ready notifications require Live API and database services.")
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             await self._ensure_tables(db)
# [LEGACY]             async with await manager.get_client(TOKEN_OWNER_ID) as client:
# [LEGACY]                 schedules = await self._get_organization_schedules(client)
# [LEGACY]                 aircraft = await client.list_organization_aircraft(ORG_ID)
# [LEGACY]                 registrations = {
# [LEGACY]                     str(_get(item, "id")): str(_get(item, "registration") or "")
# [LEGACY]                     for item in aircraft or []
# [LEGACY]                     if _get(item, "id") not in (None, "")
# [LEGACY]                 }
# [LEGACY]                 await self._process_schedules(
# [LEGACY]                     client,
# [LEGACY]                     db,
# [LEGACY]                     pilots_model,
# [LEGACY]                     schedules,
# [LEGACY]                     registrations,
# [LEGACY]                 )
# [LEGACY]         except Exception:
# [LEGACY]             log.exception("Route-ready notification polling failed.")
# [LEGACY] 
# [LEGACY]     @poll_route_readiness.before_loop
# [LEGACY]     async def before_poll_route_readiness(self):
# [LEGACY]         await self.bot.wait_until_ready()
# [LEGACY] 
# [LEGACY]     async def _ensure_tables(self, db):
# [LEGACY]         if self._tables_ready:
# [LEGACY]             return
# [LEGACY] 
# [LEGACY]         for table_name in (
# [LEGACY]             "if_route_ready_schedule_state",
# [LEGACY]             "if_route_ready_dm_events",
# [LEGACY]         ):
# [LEGACY]             table = await db.fetch_one("SHOW TABLES LIKE %s", (table_name,))
# [LEGACY]             if not table:
# [LEGACY]                 await db.execute(ROUTE_READY_TABLE_DDL[table_name])
# [LEGACY]                 table = await db.fetch_one("SHOW TABLES LIKE %s", (table_name,))
# [LEGACY]                 if not table:
# [LEGACY]                     raise RuntimeError(
# [LEGACY]                         f"Required route-ready table {table_name} is missing "
# [LEGACY]                         "and could not be created. Grant CREATE TABLE "
# [LEGACY]                         "permissions to the bot database account or apply "
# [LEGACY]                         "database/route_ready_notifications_mysql_schema.sql."
# [LEGACY]                     )
# [LEGACY]         self._tables_ready = True
# [LEGACY] 
# [LEGACY]     async def _get_organization_schedules(self, client):
# [LEGACY]         schedules = []
# [LEGACY]         page_number = 1
# [LEGACY]         total_pages = 1
# [LEGACY] 
# [LEGACY]         while page_number <= total_pages:
# [LEGACY]             page = await client.list_organization_schedules(
# [LEGACY]                 ORG_ID,
# [LEGACY]                 page=page_number,
# [LEGACY]                 page_size=100,
# [LEGACY]             )
# [LEGACY]             schedules.extend(page.items or [])
# [LEGACY]             total_pages = max(1, int(page.total_pages or 1))
# [LEGACY]             page_number += 1
# [LEGACY] 
# [LEGACY]         return schedules
# [LEGACY] 
# [LEGACY]     async def _process_schedules(
# [LEGACY]         self,
# [LEGACY]         client,
# [LEGACY]         db,
# [LEGACY]         pilots_model,
# [LEGACY]         schedules,
# [LEGACY]         registrations,
# [LEGACY]     ):
# [LEGACY]         state_rows = await db.fetch_all(
# [LEGACY]             "SELECT schedule_id, last_status FROM if_route_ready_schedule_state"
# [LEGACY]         )
# [LEGACY]         observed_statuses = {
# [LEGACY]             str(row["schedule_id"]): int(row["last_status"])
# [LEGACY]             for row in state_rows or []
# [LEGACY]         }
# [LEGACY]         failed_event_rows = await db.fetch_all(
# [LEGACY]             "SELECT DISTINCT arrival_schedule_id "
# [LEGACY]             "FROM if_route_ready_dm_events "
# [LEGACY]             "WHERE delivery_status IN ('failed', 'failed_final')"
# [LEGACY]         )
# [LEGACY]         retryable_arrival_ids = {
# [LEGACY]             str(row["arrival_schedule_id"])
# [LEGACY]             for row in failed_event_rows or []
# [LEGACY]         }
# [LEGACY]         schedules_by_id = {
# [LEGACY]             str(_get(schedule, "id")): schedule
# [LEGACY]             for schedule in schedules
# [LEGACY]             if _get(schedule, "id") not in (None, "")
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]         for route_id, schedule in schedules_by_id.items():
# [LEGACY]             current_status = _status(schedule)
# [LEGACY]             if current_status is None:
# [LEGACY]                 log.warning("Skipping schedule %s with an invalid status.", route_id)
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             old_status = observed_statuses.get(route_id)
# [LEGACY]             if old_status is None:
# [LEGACY]                 await db.execute(
# [LEGACY]                     """
# [LEGACY]                     INSERT IGNORE INTO if_route_ready_schedule_state
# [LEGACY]                         (schedule_id, last_status)
# [LEGACY]                     VALUES (%s, %s)
# [LEGACY]                     """,
# [LEGACY]                     (route_id, current_status),
# [LEGACY]                 )
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             if current_status != ARRIVED_STATUS:
# [LEGACY]                 await db.execute(
# [LEGACY]                     """
# [LEGACY]                     INSERT INTO if_route_ready_schedule_state
# [LEGACY]                         (schedule_id, last_status)
# [LEGACY]                     VALUES (%s, %s)
# [LEGACY]                     ON DUPLICATE KEY UPDATE last_status = VALUES(last_status)
# [LEGACY]                     """,
# [LEGACY]                     (route_id, current_status),
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]         candidates = _arrival_candidates(
# [LEGACY]             schedules,
# [LEGACY]             observed_statuses,
# [LEGACY]             retryable_arrival_ids,
# [LEGACY]         )
# [LEGACY]         positions = {}
# [LEGACY]         for aircraft_id, arrived, next_route, if_user_ids in candidates:
# [LEGACY]             position = positions.get(aircraft_id)
# [LEGACY]             if position is None:
# [LEGACY]                 position = await client.get_aircraft_position(aircraft_id)
# [LEGACY]                 positions[aircraft_id] = position
# [LEGACY]             if not _get(position, "is_on_ground", False):
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             registration = str(
# [LEGACY]                 registrations.get(aircraft_id, "")
# [LEGACY]                 or aircraft_id
# [LEGACY]             )
# [LEGACY]             airport = str(
# [LEGACY]                 _get(arrived, "destination_icao", "") or "the destination airport"
# [LEGACY]             ).strip().upper()
# [LEGACY]             next_callsign = str(
# [LEGACY]                 _get(next_route, "callsign", "") or "your next scheduled flight"
# [LEGACY]             )
# [LEGACY]             next_destination = str(
# [LEGACY]                 _get(next_route, "destination_icao", "") or "unknown"
# [LEGACY]             ).strip().upper()
# [LEGACY]             next_schedule_id = str(_get(next_route, "id"))
# [LEGACY]             arrived_schedule_id = str(_get(arrived, "id"))
# [LEGACY]             hubs = hubs_for_registration(registration)
# [LEGACY]             takeoff_window_hours = 6 if airport in hubs else 12
# [LEGACY]             airport_type = "hub" if airport in hubs else "non-hub"
# [LEGACY]             attempted_delivery = False
# [LEGACY]             retry_pending = False
# [LEGACY]             delivered_recipients = []
# [LEGACY]             failed_recipients = []
# [LEGACY] 
# [LEGACY]             for if_user_id in if_user_ids:
# [LEGACY]                 event_key = _event_key(
# [LEGACY]                     arrived_schedule_id,
# [LEGACY]                     next_schedule_id,
# [LEGACY]                     if_user_id,
# [LEGACY]                 )
# [LEGACY]                 existing_event = await db.fetch_one(
# [LEGACY]                     "SELECT delivery_status, discord_user_id "
# [LEGACY]                     "FROM if_route_ready_dm_events "
# [LEGACY]                     "WHERE event_key = %s",
# [LEGACY]                     (event_key,),
# [LEGACY]                 )
# [LEGACY]                 if existing_event:
# [LEGACY]                     existing_status = existing_event.get("delivery_status")
# [LEGACY]                     if existing_status == "delivered":
# [LEGACY]                         discord_user_id = str(
# [LEGACY]                             existing_event.get("discord_user_id") or ""
# [LEGACY]                         )
# [LEGACY]                         delivered_recipients.append(
# [LEGACY]                             f"<@{discord_user_id}>" if discord_user_id else
# [LEGACY]                             f"IF user `{if_user_id}`"
# [LEGACY]                         )
# [LEGACY]                         attempted_delivery = True
# [LEGACY]                         continue
# [LEGACY]                     if existing_status == "failed_final":
# [LEGACY]                         discord_user_id = str(
# [LEGACY]                             existing_event.get("discord_user_id") or ""
# [LEGACY]                         )
# [LEGACY]                         failed_recipients.append(
# [LEGACY]                             f"<@{discord_user_id}>: prior DM attempts failed."
# [LEGACY]                             if discord_user_id
# [LEGACY]                             else f"IF user `{if_user_id}`: prior DM attempts failed."
# [LEGACY]                         )
# [LEGACY]                         attempted_delivery = True
# [LEGACY]                         continue
# [LEGACY]                     if existing_status != "failed":
# [LEGACY]                         attempted_delivery = True
# [LEGACY]                         continue
# [LEGACY]                     is_retry = True
# [LEGACY]                 else:
# [LEGACY]                     is_retry = False
# [LEGACY] 
# [LEGACY]                 delivery_status = "failed_final" if is_retry else "failed"
# [LEGACY]                 discord_user_id = ""
# [LEGACY]                 try:
# [LEGACY]                     pilot = await pilots_model.get_pilot_by_ifuserid(if_user_id)
# [LEGACY]                 except Exception:
# [LEGACY]                     log.exception(
# [LEGACY]                         "Could not look up pilot %s for route-ready DM "
# [LEGACY]                         "on schedule %s.",
# [LEGACY]                         if_user_id,
# [LEGACY]                         next_schedule_id,
# [LEGACY]                     )
# [LEGACY]                     failed_recipients.append(
# [LEGACY]                         f"IF user `{if_user_id}`: pilot lookup failed."
# [LEGACY]                     )
# [LEGACY]                 else:
# [LEGACY]                     discord_user_id = str(
# [LEGACY]                         (pilot or {}).get("discordid") or ""
# [LEGACY]                     ).strip()
# [LEGACY]                     if not discord_user_id.isdigit():
# [LEGACY]                         log.warning(
# [LEGACY]                             "No Discord account is linked to Infinite Flight user %s "
# [LEGACY]                             "on next schedule %s.",
# [LEGACY]                             if_user_id,
# [LEGACY]                             next_schedule_id,
# [LEGACY]                         )
# [LEGACY]                         failed_recipients.append(
# [LEGACY]                             f"IF user `{if_user_id}`: no valid Discord account is linked."
# [LEGACY]                         )
# [LEGACY]                     else:
# [LEGACY]                         try:
# [LEGACY]                             user = self.bot.get_user(int(discord_user_id))
# [LEGACY]                             if user is None:
# [LEGACY]                                 user = await self.bot.fetch_user(int(discord_user_id))
# [LEGACY]                             await user.send(
# [LEGACY]                                 f"🛬 **Aircraft {registration} is ready for your next flight.**\n"
# [LEGACY]                                 f"It is parked at **{airport}** for your scheduled flight "
# [LEGACY]                                 f"**{next_callsign}**: {airport} → {next_destination}.\n"
# [LEGACY]                                 f"Please take off within **{takeoff_window_hours} hours** "
# [LEGACY]                                 f"({airport_type} airport)."
# [LEGACY]                             )
# [LEGACY]                             delivery_status = "delivered"
# [LEGACY]                             delivered_recipients.append(
# [LEGACY]                                 f"<@{discord_user_id}> "
# [LEGACY]                                 f"({(pilot or {}).get('callsign') or 'Pilot'})"
# [LEGACY]                             )
# [LEGACY]                             log.info(
# [LEGACY]                                 "Sent route-ready DM to pilot %s (%s) for %s on schedule %s; "
# [LEGACY]                                 "takeoff window is %s hours from %s.",
# [LEGACY]                                 if_user_id,
# [LEGACY]                                 discord_user_id,
# [LEGACY]                                 registration,
# [LEGACY]                                 next_schedule_id,
# [LEGACY]                                 takeoff_window_hours,
# [LEGACY]                                 airport,
# [LEGACY]                             )
# [LEGACY]                         except discord.Forbidden as exc:
# [LEGACY]                             if getattr(exc, "code", None) == 50278:
# [LEGACY]                                 reason = (
# [LEGACY]                                     "Discord says this account shares no server "
# [LEGACY]                                     "with the bot; verify the linked account and "
# [LEGACY]                                     "server membership."
# [LEGACY]                                 )
# [LEGACY]                                 log.warning(
# [LEGACY]                                     "Cannot DM route-ready pilot %s (%s) for %s: "
# [LEGACY]                                     "no mutual guild.",
# [LEGACY]                                     if_user_id,
# [LEGACY]                                     discord_user_id,
# [LEGACY]                                     registration,
# [LEGACY]                                 )
# [LEGACY]                             else:
# [LEGACY]                                 reason = (
# [LEGACY]                                     "Discord rejected the DM; check the linked "
# [LEGACY]                                     "account's privacy settings."
# [LEGACY]                                 )
# [LEGACY]                                 log.warning(
# [LEGACY]                                     "Discord rejected route-ready DM to pilot %s "
# [LEGACY]                                     "(%s), error code %s.",
# [LEGACY]                                     if_user_id,
# [LEGACY]                                     discord_user_id,
# [LEGACY]                                     getattr(exc, "code", "unknown"),
# [LEGACY]                                 )
# [LEGACY]                             failed_recipients.append(
# [LEGACY]                                 f"<@{discord_user_id}> "
# [LEGACY]                                 f"({(pilot or {}).get('callsign') or 'Pilot'}): "
# [LEGACY]                                 + reason
# [LEGACY]                             )
# [LEGACY]                         except discord.HTTPException:
# [LEGACY]                             failed_recipients.append(
# [LEGACY]                                 f"<@{discord_user_id}> "
# [LEGACY]                                 f"({(pilot or {}).get('callsign') or 'Pilot'}): "
# [LEGACY]                                 "Discord could not deliver the DM."
# [LEGACY]                             )
# [LEGACY]                             log.exception(
# [LEGACY]                                 "Discord failed to deliver route-ready DM to pilot %s.",
# [LEGACY]                                 if_user_id,
# [LEGACY]                             )
# [LEGACY]                         except Exception:
# [LEGACY]                             failed_recipients.append(
# [LEGACY]                                 f"<@{discord_user_id}> "
# [LEGACY]                                 f"({(pilot or {}).get('callsign') or 'Pilot'}): "
# [LEGACY]                                 "an unexpected error prevented DM delivery."
# [LEGACY]                             )
# [LEGACY]                             log.exception(
# [LEGACY]                                 "Unexpected error sending route-ready DM to pilot %s.",
# [LEGACY]                                 if_user_id,
# [LEGACY]                             )
# [LEGACY]                 try:
# [LEGACY]                     await db.execute(
# [LEGACY]                         """
# [LEGACY]                         INSERT INTO if_route_ready_dm_events
# [LEGACY]                             (event_key, arrival_schedule_id, next_schedule_id,
# [LEGACY]                              if_user_id, discord_user_id, delivery_status)
# [LEGACY]                         VALUES (%s, %s, %s, %s, %s, %s)
# [LEGACY]                         ON DUPLICATE KEY UPDATE
# [LEGACY]                             discord_user_id = VALUES(discord_user_id),
# [LEGACY]                             delivery_status = VALUES(delivery_status),
# [LEGACY]                             created_at = CURRENT_TIMESTAMP
# [LEGACY]                         """,
# [LEGACY]                         (
# [LEGACY]                             event_key,
# [LEGACY]                             arrived_schedule_id,
# [LEGACY]                             next_schedule_id,
# [LEGACY]                             if_user_id,
# [LEGACY]                             discord_user_id,
# [LEGACY]                             delivery_status,
# [LEGACY]                         ),
# [LEGACY]                     )
# [LEGACY]                 except Exception:
# [LEGACY]                     log.exception(
# [LEGACY]                         "Could not save route-ready DM event for IF user %s "
# [LEGACY]                         "on schedule %s.",
# [LEGACY]                         if_user_id,
# [LEGACY]                         next_schedule_id,
# [LEGACY]                     )
# [LEGACY]                 if delivery_status == "failed":
# [LEGACY]                     retry_pending = True
# [LEGACY]                 else:
# [LEGACY]                     attempted_delivery = True
# [LEGACY] 
# [LEGACY]             report_posted = True
# [LEGACY]             if delivered_recipients or failed_recipients:
# [LEGACY]                 report_posted = await self._send_dm_recipient_report(
# [LEGACY]                     registration=registration,
# [LEGACY]                     callsign=next_callsign,
# [LEGACY]                     origin=airport,
# [LEGACY]                     destination=next_destination,
# [LEGACY]                     takeoff_window_hours=takeoff_window_hours,
# [LEGACY]                     delivered_recipients=delivered_recipients,
# [LEGACY]                     failed_recipients=failed_recipients,
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             if report_posted and failed_recipients:
# [LEGACY]                 await db.execute(
# [LEGACY]                     """
# [LEGACY]                     UPDATE if_route_ready_dm_events
# [LEGACY]                     SET delivery_status = 'failed_reported'
# [LEGACY]                     WHERE arrival_schedule_id = %s
# [LEGACY]                       AND delivery_status = 'failed_final'
# [LEGACY]                     """,
# [LEGACY]                     (arrived_schedule_id,),
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]             if attempted_delivery and not retry_pending and report_posted:
# [LEGACY]                 await db.execute(
# [LEGACY]                     """
# [LEGACY]                     INSERT INTO if_route_ready_schedule_state
# [LEGACY]                         (schedule_id, last_status)
# [LEGACY]                     VALUES (%s, %s)
# [LEGACY]                     ON DUPLICATE KEY UPDATE last_status = VALUES(last_status)
# [LEGACY]                     """,
# [LEGACY]                     (arrived_schedule_id, ARRIVED_STATUS),
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]     async def _send_dm_recipient_report(
# [LEGACY]         self,
# [LEGACY]         registration,
# [LEGACY]         callsign,
# [LEGACY]         origin,
# [LEGACY]         destination,
# [LEGACY]         takeoff_window_hours,
# [LEGACY]         delivered_recipients,
# [LEGACY]         failed_recipients,
# [LEGACY]     ):
# [LEGACY]         sections = [
# [LEGACY]             "**Delivered:**\n"
# [LEGACY]             + (
# [LEGACY]                 "\n".join(f"• {recipient}" for recipient in delivered_recipients)
# [LEGACY]                 if delivered_recipients
# [LEGACY]                 else "• None"
# [LEGACY]             )
# [LEGACY]         ]
# [LEGACY]         if failed_recipients:
# [LEGACY]             sections.append(
# [LEGACY]                 "**Not delivered:**\n"
# [LEGACY]                 + "\n".join(f"• {recipient}" for recipient in failed_recipients)
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         return await post_dm_report(
# [LEGACY]             self.bot,
# [LEGACY]             (
# [LEGACY]                 f"📨 **Route-ready DM report**\n"
# [LEGACY]                 f"**{registration} · {callsign}** "
# [LEGACY]                 f"({origin} → {destination}) · "
# [LEGACY]                 f"{takeoff_window_hours}-hour takeoff window\n"
# [LEGACY]                 + "\n".join(sections)
# [LEGACY]             ),
# [LEGACY]             log,
# [LEGACY]             f"route-ready flight {callsign}",
# [LEGACY]         )
# [LEGACY] 
# [LEGACY] 
# [LEGACY] async def setup(bot):
# [LEGACY]     await bot.add_cog(RouteReadyNotifications(bot))
