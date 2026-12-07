# IF Live v3 Revamp & Selective-Polling Progress Log

> **Target Branch:** `dev`
> **Constraints:** Zero MySQL schema changes; `# [LEGACY]` line-commented rollback blocks in rewritten modules/cogs; local atomic JSON + read-only MySQL restart hydration; heavy PM2 stdout telemetry; no new/executed test files per user instruction.

---

## Phase Checklist

### Phase 0 — PM2 Stdout & Runtime Cache Ignore
- [x] Add `sys.stdout` `StreamHandler` in `bot.py` so `[IF-V3]` / `[LIVE-STATE]` logs appear live in `pm2 logs`.
- [x] Ignore `cache/` in `.gitignore`.

### Phase 1 — Core API Engine (`api/`)
- [x] `api/if_live_manager.py`: Preserve legacy via `# [LEGACY]`, rewrite with persistent `aiohttp.ClientSession`, global sliding-window pacer (`<= 18 req/60s` total, `<= 12 req/60s` LOW background), `RequestPriority.HIGH` / `LOW`, `caller` context attribution, global `429` circuit breaker + disk cooldown sync, and PM2 telemetry ring buffer.
- [x] `api/live_fleet_state.py`: Preserve legacy via `# [LEGACY]`, rewrite with disk snapshot (`cache/live_fleet_snapshot.json` + temp-dir fallback), read-only MySQL hydration on boot, selective state-machine polling (1h ENROUTE v2 safety check, v2-drop immediate trigger, 0 background calls for `HANGARED`/`PARKED` Stopped Monitor checks, optimistic mutation updates, zero `(0.0, 0.0)` overwriting), and single unified coordinator loop.

### Phase 2 — Unified Coordinator & Monitor Cogs (`cogs/`)
- [x] Single background coordinator loop driving monitor consumers sequentially instead of competing `@tasks.loop(minutes=2)` bursts.
- [x] `cogs/stopped_flight_monitor.py`: Preserve legacy via `# [LEGACY]`, rewrite to consume unified coordinator snapshot (`0` background position calls for `PARKED`/`HANGARED`, cached demand history, `LANDED` -> `PARKED` handoff to Takeoff Monitor).
- [x] `cogs/takeoff_window_monitor.py`: Preserve legacy via `# [LEGACY]`, rewrite to consume unified snapshot, never fire `/position` for `IN_FLIGHT`/`STOPPED`, enforce `+1h` post-takeoff holdoff & arrival re-arming.
- [x] `cogs/route_ready_notifications.py`: Preserve legacy via `# [LEGACY]`, rewrite off private caches / direct org+position calls to consume unified snapshot.

### Phase 3 — Event & Interactive User Cogs (`cogs/` & `services/`)
- [x] `services/christmas_service.py` & `cogs/christmas_operations.py`: Preserve legacy via `# [LEGACY]`, fix `_sync_if_live_legs` (`0` position bursts), use `HIGH` priority writes + optimistic cache patching, throttle leg flight checks.
- [x] `cogs/request_flight_cog.py`: Preserve legacy via `# [LEGACY]`, consume `LiveFleetService`, remove redundant `force=True` reloads, `HIGH` priority booking.
- [x] `cogs/available_aircraft_cog.py`: Preserve legacy via `# [LEGACY]`, remove private caches, read from `LiveFleetService`.
- [x] `cogs/remove_assignment_cog.py`: Preserve legacy via `# [LEGACY]`, remove uncached org/schedule reads, route `remove_crew` on `HIGH` priority.
- [x] `cogs/fleet_pirep_cog.py` & `services/pirep_filing_service.py`: Preserve legacy via `# [LEGACY]`, `HIGH` priority for user `/live_fleet_pirep` checks + shared fleet/schedule snapshot.
- [x] `cogs/pilot_reengagement_cog.py`: Preserve legacy via `# [LEGACY]`, move `@tasks.loop(minutes=5)` onto unified `LiveFleetService` coordinator (`CONSUMER_NAME = "pilot_reengagement"`, 300s throttle), and route `request_flight_button` & `/dispatch-reengagement` via `RequestPriority.HIGH`.

---

## Progress & Execution Log

### 2026-12-07 — Phase 0 Completed
- Verified current git branch is `dev` via `.git/HEAD`.
- Modified `bot.py`: imported `sys` and attached `logging.StreamHandler(sys.stdout)` on `root_logger` alongside `RotatingFileHandler('discord.log')`.
- Modified `.gitignore`: added `cache/` ignore entry for local restart-recovery snapshots.

### 2026-12-08 — Phase 1 & Phase 2 Completed
- Rewrote `api/if_live_manager.py` (762 legacy lines preserved under `# [LEGACY] `): added shared persistent `aiohttp.ClientSession`, global sliding-window pacer (`GLOBAL_MAX_PER_MIN=18`, `LOW_MAX_PER_MIN=12`), `RequestPriority.HIGH`/`LOW`, `if_live_context` + stack caller attribution, global `429` circuit breaker + cooldown persistence hook, optimistic schedule mutation callbacks, and `[IF-V3]` / `[IF-V3-429]` / `[IF-V3-BUDGET]` PM2 telemetry.
- Rewrote `api/live_fleet_state.py` (1600 legacy lines preserved under `# [LEGACY] `): added atomic disk persistence (`cache/live_fleet_snapshot.json` + temp fallback), read-only MySQL hydration on boot, selective `get_aircraft_position` scheduler (1h `ENROUTE` safety check + v2-drop immediate trigger + `0` background calls for `HANGARED`/uncrewed `PARKED`), v2-first flight ID lookup, optimistic `apply_schedule_mutation`, and single `LiveFleetService._coordinator_loop`.
- Wired `bot.py` `on_ready()` to call `hydrate_on_startup()` + `start_coordinator()`.
- Rewrote `cogs/route_ready_notifications.py` (577 legacy lines preserved), `cogs/takeoff_window_monitor.py` (642 legacy lines preserved), and `cogs/stopped_flight_monitor.py` (4332 legacy lines preserved) to consume `LiveFleetService` coordinator snapshots without competing loops or per-aircraft `/position` polling on `PARKED`/`HANGARED` tails.
- Next task: Implement Phase 3 (Christmas Ops, `request_flight_cog.py`, `available_aircraft_cog.py`, `remove_assignment_cog.py`, `fleet_pirep_cog.py` + `services/pirep_filing_service.py`).

### 2026-12-08 — Phase 3 Completed (Full Revamp Implementation Finished)
- Fixed shared priority propagation in `api/live_fleet_state.py` (`_get_fleet_list` and `_get_organization_schedules` preserve interactive `RequestPriority.HIGH` contexts instead of downgrading caller priority to `LOW`).
- Revamped `cogs/available_aircraft_cog.py` (779 legacy lines preserved under `# [LEGACY] `) and `cogs/remove_assignment_cog.py` (1298 legacy lines preserved): removed private caches, read shared fleet/schedule snapshots on `RequestPriority.HIGH`, verified `remove_crew` mutations directly via returned `IFSchedule`.
- Revamped `services/pirep_filing_service.py` (1551 legacy lines preserved) & `cogs/fleet_pirep_cog.py` (1411 legacy lines preserved): added 45s completed-flights RAM cache + `total_duration_hhmm` field, routed `fetch_aircraft_completed_flights` & `/live_fleet_pirep` via `RequestPriority.HIGH`, made `frame_autocomplete` 0-burst on keystrokes when warm/disk fleet exists.
- Revamped `cogs/request_flight_cog.py` (3129 legacy lines preserved): replaced private fleet/schedule/cooldown caches & 3-at-a-time scan loop with shared `LiveFleetService` caches (`_get_organization_schedules` / `_get_fleet_list`), added fresh-snapshot fast-paths in `show_aircraft_route` & `ClaimRouteView.confirm`, routed all interactive reads/writes on `RequestPriority.HIGH`, and added `IFLiveRateLimitError` cooldown fallbacks.
- Revamped `services/christmas_service.py` (2080 legacy lines preserved) & `cogs/christmas_operations.py` (1868 legacy lines preserved):
  - Fixed `_sync_if_live_legs` to accept coordinator `snapshot` (or `_get_organization_schedules` fallback) with **0 `/position` calls**.
  - Updated `get_dispatchable_frames_at_hub` to read warm `LiveFleetSnapshot` first, prioritize OTHH-inferred frames, cap missing-position sequential probes (`MAX_ON_DEMAND_POS_PROBES=4`, `MAX_ON_DEMAND_HANGAR_PROBES=2`), extend `_hangar_location_cache` TTL to 6h, reject `(0.0, 0.0)` sentinel coords, and degrade cleanly on `IFLiveRateLimitError`.
  - Moved `ChristmasOperationsCog` off private `@tasks.loop(minutes=2)` onto unified `LiveFleetService` coordinator (`CONSUMER_NAME = "christmas_operations"`, 115s throttle) with read-only table probe fallback in `_ensure_table_once()`.
  - Routed `create_dispatch`, `claim_open_return_leg`, `fetch_leg_v3_completed_flights`, `/xmas-admin sync_now`, and `admin_cancel_dispatch` via `RequestPriority.HIGH`.
- Audited all 12 revamped files via `audit_revamp.ps1`: verified unique `CONSUMER_NAME` strings, 0 remaining `@tasks.loop` timers across live cogs, 0 `discord` imports in `api/` and `services/`, and verbatim `# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===` blocks in all 12 files.
- Additional repo-wide scan (`Select-String`) caught `cogs/pilot_reengagement_cog.py` as the final remaining `@tasks.loop` / `if_live_manager` caller; revamped onto unified coordinator (`CONSUMER_NAME = "pilot_reengagement"`, 300s throttle) + `RequestPriority.HIGH` claim/dispatch paths with 1023 `# [LEGACY]` lines preserved. Re-verified all 13 revamped files via `audit_revamp.ps1`.
- Fixed 3 cooldown check calls (`cooldown_remaining()` -> `cooldown_remaining_seconds()`) in `cogs/request_flight_cog.py` and `services/christmas_service.py` to match `IFLiveManager.cooldown_remaining_seconds()`.
- **Verification note:** Local Windows host has no Python runtime installed and user explicitly instructed not to create/run unit test files for live rate-limit paths. Static checks (`validate_python_static.ps1`, `audit_python_symbols.ps1`, `check_all_imports_resolve.ps1`, `check_cog_setup.ps1`, `check_cross_methods.ps1`) all passed across active code. Ready for live PM2 runtime verification (`py_compile` + `pm2 restart` + `pm2 logs` inspection).
