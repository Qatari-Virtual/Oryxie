# OryxGate Integration Plan

> **Goal:** Migrate Oryxie's live fleet monitoring cogs to consume **OryxGate** (`GET /api/v1/health`, `GET /api/v1/fleet/live`, `GET /api/v1/fleet/stopped`) without firing Infinite Flight v2/v3 live-fleet polling requests from Oryxie, while preserving Oryxie's existing `if_live_manager` and `if_api_manager` for all other endpoints that still need to fire from Oryxie's side.

---

## Upstream Contract & Boundaries

- **OryxGate Supported Scope (`OryxGate/docs/developer-guide.md` + branch `origin/feat/takeoff-stopped-monitor-support` commit `e1274bf`):**
  - **System & Fleet:** `GET /api/v1/health`, `GET /api/v1/fleet/live` (optional `?status=STOPPED|IN_FLIGHT|ON_GROUND`), `GET /api/v1/fleet/stopped`
  - **Schedules & Aircraft:** `GET /api/v1/fleet/schedules`, `GET /api/v1/fleet/aircraft/{registration_or_id}`, `GET /api/v1/fleet/aircraft/{registration_or_id}/schedules`, `GET /api/v1/fleet/aircraft/{registration_or_id}/flights` *(added in `e1274bf`, cached 60s, optional takeoff safety check)*
  - **Crew Claim / Release:** `POST /api/v1/fleet/aircraft/{registration_or_id}/claim`, `POST /api/v1/fleet/aircraft/{registration_or_id}/release`
  - **Flights & Telemetry:** `GET /api/v1/flights/{flight_id}/route`, `GET /api/v1/flights/{flight_id}/flightplan`
  - **Pilots & History:** `GET /api/v1/pilots/{identifier}`, `GET /api/v1/pilots/{if_user_id}/flights`, `POST /api/v1/pilots/identify`
  - **CrewCenter / PIREPs:** `GET /api/v1/aircraft/catalog`, `POST /api/v1/pireps`
  - **State-Transition Events (`e1274bf` — pending merge to `main` & live verification):** `GET /api/v1/fleet/events` now emits `TAKEOFF`, `LANDING`, `STOPPED`, `STOPPED_TOD`, and `RESUMED` (no longer drops `STOPPED` transitions when `stopped_at_tod == false`). Keep Phase 5 integration gated until `feat/takeoff-stopped-monitor-support` is merged and verified in production.
- **New `LiveAircraftState` & Schedule Fields (`e1274bf`):**
  - `LiveAircraftState` now exposes: `is_hangared` (`visibility == 2`), `is_parked` (`ON_GROUND` and not hangared/maintenance/stopped), `v3_state` (`Unknown`, `OnGround`, `InFlight`, `Cancelled`, `Stopped`, `Maintenance`), `position_updated_at`, and `nearest_airport_icao` (note: **currently always `null` on `e1274bf`** because `app/api/v1/fleet.py` does not yet load/pass `airport_coords` into `fuse_fleet()`).
  - `ScheduleMetadata` / `OrganizationScheduleItem` now expose: `sequence`, `is_timeless`, `scheduled_departure_utc`, `actual_departure_utc`, `actual_arrival_utc`, and `updated_at`, sorted by `(aircraft_id, sequence)`.
  - `StoppedFlight` detection remembers last multiplayer `(session_id, flight_id)` in memory and surfaces `v3_state == "Stopped"` even on Pass 0 matches.
- **Polling & Caching Rules:**
  - Poll at `>= 20s` intervals (OryxGate caches live fleet for 20s and runs a 180s traffic-gated background warmer).
  - Never pass `force_refresh=true` in cog polling loops.
  - Log `meta.request_id` on `4xx`/`5xx` responses.
- **Stateless Observer Boundary:**
  - OryxGate computes fused fleet state and `stopped_at_tod` / `stopped_duration_seconds`.
  - Oryxie retains Discord DM waves, escalation timers, takeoff window timers, and MySQL state machines.
- **Co-existence Invariant:**
  - `if_live_manager` and `if_api_manager` remain initialized in `bot.py` for all non-migrated endpoints and write actions (`remove_crew`, `assign_crew`, ACARS, flight booking, etc.).

---

## Phase 1: `OryxGateManager`, `api/live_fleet_state.py` & `cogs/takeoff_window_monitor.py`

### Checklist
- [x] **1.1 Add `api/oryxgate_manager.py`**
  - Implement `OryxGateManager` with a single persistent `aiohttp.ClientSession` (`connect()` / `close()`), zero Discord imports.
  - Read `ORYXGATE_BASE_URL` (default `http://127.0.0.1:8003/api/v1`) and `ORYXGATE_API_TOKEN` from `.env`.
  - Implement typed exceptions (`OryxGateError`, `OryxGateAuthError`, `OryxGateUnavailableError`) logging `meta.request_id`.
  - Implement `get_health()`, `get_live_fleet(status: Optional[str] = None)`, and `get_stopped_fleet()`.
- [x] **1.2 Wire `oryxgate_manager` in `bot.py`**
  - Initialize in `setup_hook()` with safe startup degradation (log warning if token missing or `/health` unreachable; never crash bot startup).
  - Close session cleanly in `on_disconnect()`.
- [x] **1.3 Update `api/live_fleet_state.py`**
  - Add OryxGate payload adapter (`LiveAircraftState` / `LiveFleetSnapshot` mapping from `/api/v1/fleet/live` JSON):
    - `state == "ON_GROUND"` -> `is_parked=True`, `is_on_ground=True`, `is_stopped=False`, `is_actively_flying=False`
    - `state == "IN_FLIGHT"` -> `is_actively_flying=True`, `is_in_multiplayer=True`, `is_on_ground=False`
    - `state == "STOPPED"` -> `is_stopped=True`, `stopped_at_tod`, `stopped_since`, `stopped_duration_seconds`
    - Map `telemetry`, `pilot` (`last_pilot_id`, `last_pilot_username`), `multiplayer`, and `active_schedule`.
  - Route `LiveFleetService.get_live_fleet()` through OryxGate when `oryxgate_manager` is configured (with 0 direct IF v2/v3 calls), while keeping direct IF fallback optional/configurable.
- [x] **1.4 Update `cogs/takeoff_window_monitor.py`**
  - Read parked aircraft from OryxGate (`status="ON_GROUND"` / `LiveFleetService` backed by OryxGate) at `>= 20s` interval (`POLL_INTERVAL_MINUTES = 2`).
  - Bridge schema differences (`active_schedule` + `pilot.user_id` + local `if_ground_takeoff_monitor_state.assigned_since`).
  - Keep `if_live_manager` **only** for on-demand `client.remove_crew(schedule_id, if_user_id)` when a takeoff window actually expires.
- [x] **1.5 Verify Phase 1**
  - Verified syntax/compilation (`py_compile`) across `api/oryxgate_manager.py`, `api/live_fleet_state.py`, `api/if_live_manager.py`, `cogs/takeoff_window_monitor.py`, and `bot.py`, plus `LiveFleetSnapshot.from_oryxgate_payload()` smoke test (`SMOKE_OK 1 ON_GROUND`).
  - Note: `py -3.12 -m pytest -q` failed collection on pre-existing root `test_real_fleet_status.py` (`ImportError: cannot import name '_aircraft_status_text' from 'cogs.stopped_flight_monitor'`); running with `--ignore=test_real_fleet_status.py` collected 0 tests.

---

## Phase 1.2: `cogs/available_aircraft_cog.py` (Stopped First, On-Ground Only, Exclude In-Flight)

### Goal
Update `/available-aircraft` (`AvailabilityView`) so pilots see:
1. **First page(s): Stopped Flights (`STOPPED`)** — aircraft currently stopped in the air (e.g. AP+ holding at TOD) sourced from OryxGate (`GET /api/v1/fleet/stopped` / `LiveFleetSnapshot.get_stopped_aircraft()`), shown first for immediate awareness/recovery.
2. **Following page(s): On-Ground Aircraft Only (`ON_GROUND`) + Booking Availability** — only aircraft currently parked on the ground (sourced from OryxGate `GET /api/v1/fleet/live` / `LiveFleetSnapshot.get_parked_aircraft()`), paired with their claimable route & queue status (`green` -> `yellow` -> `red`).
3. **Excluded:** Any aircraft currently `IN_FLIGHT` is **not** shown in the list.

### Checklist
- [x] **1.2.1 Filter Fleet State via OryxGate in `cogs/available_aircraft_cog.py`**
  - Fetch `LiveFleetSnapshot` via `if_live_manager.get_live_fleet(...)` (routed through OryxGate, 0 extra IF position/flight calls) or `oryxgate_manager.get_stopped_fleet()` + `get_live_fleet(status="ON_GROUND")`.
  - Partition aircraft into:
    - `stopped_rows`: aircraft with `is_stopped == True` (with stopped duration, TOD indicator, last pilot, and active schedule).
    - `ground_rows`: aircraft with `is_parked == True` (`ON_GROUND`), enriched with booking availability (`_availability_row` using cached schedules).
    - Exclude all `is_actively_flying == True` (`IN_FLIGHT`) aircraft.
- [x] **1.2.2 Update `AvailabilityView` Pagination Order & Embeds**
  - Page 1 (and subsequent stopped pages if `> PAGE_SIZE`): **Stopped Flights** section (`🛑 Stopped Flights (Needs Pilot)`).
  - Subsequent pages: **On-Ground Availability** (`🟢 Ready now`, `🟡 1–2 ahead`, `🔴 3+ ahead`).
  - Ensure `Refresh` button re-fetches from OryxGate + cached schedules.
- [x] **1.2.3 Verify Phase 1.2**
  - Verified `py -3.12 -m py_compile` + `AvailabilityView` pagination smoke test (`AVAIL_OK ['stopped', 'green']`).

---

## Phase 2: `cogs/stopped_flight_monitor.py` & Related Flight Tracking

### Checklist
- [ ] **2.1 Automated Stopped-Flight Polling in `cogs/stopped_flight_monitor.py`**
  - Add a `@tasks.loop(seconds=60)` loop (with `try...except Exception` + `cog_unload()` cleanup) polling `oryxgate_manager.get_stopped_fleet()`.
  - Integrate with `StoppedFlightModel` (`if_stopped_flight_incidents`, `if_stopped_flight_dm_events`) to track incident lifecycle, pilot warning DMs, recovery waves, and staff channel alerts (`StoppedFlightClaimView`).
  - Keep `/announce-stopped-flight` (0 API calls) intact.
  - On `stopped_claim:<REG>` button click, verify the aircraft is still stopped via `GET /api/v1/fleet/aircraft/{reg}` and swap crew via `POST /api/v1/fleet/aircraft/{reg}/release` + `POST /api/v1/fleet/aircraft/{reg}/claim` (with `if_live_manager` fallback if needed).
- [ ] **2.2 Related Live Flight Cogs (`cogs/live_flights.py`, `cogs/flight_board_cog.py`)**
  - Re-enable `cogs/live_flights.py` using `GET /api/v1/fleet/live?status=IN_FLIGHT` + `GET /api/v1/flights/{flight_id}/route` and `/flightplan` (waypoints + route-progress `%`, 0 direct IF calls).
  - Migrate `cogs/flight_board_cog.py` to source departures/arrivals from `GET /api/v1/fleet/live` + `GET /api/v1/fleet/schedules`.
- [ ] **2.3 Verify Phase 2**
  - Run `pytest` and verify all tests pass.

---

## Phase 3: Booking, Dispatch & Assignment Cogs

- [ ] **3.1 `cogs/request_flight_cog.py` (`/request-flight`, `/current-assignments`)**
  - Use `GET /api/v1/fleet/schedules` for `/current-assignments`.
  - Use `GET /api/v1/fleet/aircraft/{reg}` + `GET /api/v1/fleet/aircraft/{reg}/schedules?unassigned_only=true` in `show_aircraft_route()`.
  - Use `POST /api/v1/fleet/aircraft/{reg}/claim` for single/existing schedule claims (keeping `IFLiveClient` only where multi-leg atomic chain/reorder is required).
- [ ] **3.2 `cogs/remove_assignment_cog.py` (`/remove-assignment`)**
  - List pilot's active schedules via `GET /api/v1/fleet/schedules` and unassign via `POST /api/v1/fleet/aircraft/{reg}/release`.
- [ ] **3.3 `cogs/christmas_operations.py` / `services/christmas_service.py` (Christmas Dispatch)**
  - Frame discovery: `GET /api/v1/fleet/live?status=ON_GROUND` + `OTHH` `<= 10 NM` distance calculator (`0` IF v3 position/flights calls).
  - Per-frame schedule check on selection: `GET /api/v1/fleet/aircraft/{reg}/schedules` (mirroring `RequestFlightCog` per-selection check).
  - Keep `IFLiveClient` for atomic 2-leg `create_schedule` + `reorder_schedules` on confirmation; re-enable `cogs.christmas_operations` in `bot.py`.

---

## Phase 4: PIREPs, Pilot Verification & Activity Cogs

- [ ] **4.1 PIREP & Telemetry Cogs (`cogs/fleet_pirep_cog.py`, `cogs/ascaris_cog.py`, `cogs/pirep_validator.py`, `cogs/pireps.py`)**
  - Use `GET /api/v1/pilots/{if_user_id}/flights` + `GET /api/v1/flights/{flight_id}/route` for flight duration detection and validation.
  - Use `GET /api/v1/aircraft/catalog` and `POST /api/v1/pireps` for CrewCenter PIREP submission where applicable.
- [ ] **4.2 Pilot Lookup & Activity (`cogs/member_verification.py`, `cogs/roster.py`, `cogs/activity_check.py`)**
  - Use `POST /api/v1/pilots/identify` and `GET /api/v1/pilots/{identifier}` for IFC/Discord/IF user ID resolution.
  - Use `GET /api/v1/pilots/{if_user_id}/flights?since=...` in `activity_check.py` to check recent flight activity.

---

## Phase 5: Event-Driven Notifications & Legacy Retirement (Future)

- [ ] **5.1 `cogs/route_ready_notifications.py` (and `cogs/pilot_reengagement_cog.py`)**
  - Re-enable `cogs/route_ready_notifications.py` once OryxGate `feat/takeoff-stopped-monitor-support` (`e1274bf`) is merged to `main` and `GET /api/v1/fleet/events` (`TAKEOFF`, `LANDING`, `STOPPED`, `STOPPED_TOD`, `RESUMED`) is verified in production. This also lets us retire the 2,295-row `if_route_ready_schedule_state` polling table (see [`docs/live-db-cleanup-proposal.md`](./live-db-cleanup-proposal.md)).
- [ ] **5.2 Retire Direct IF v2/v3 Polling Paths**
  - Gradually retire remaining direct IF v2/v3 read paths in `api/live_fleet_state.py` and cogs once all phases are verified in production.

---

## Progress & Execution Log

- **2026-12-08 (Planning):** Created initial integration plan in `docs/oryxgate-integration-plan.md` after reviewing OryxGate docs (`developer-guide.md`, `architecture.md`, `api-spec.md`, `fleet-fusion-engine.md`, `deployment-and-integration.md`, `app/models/fleet.py`) and Oryxie's live cogs.
- **2026-12-08 (Phase 1 Completed):**
  - Created `api/oryxgate_manager.py` (`OryxGateManager`, `OryxGateError`, `OryxGateAuthError`, `OryxGateNotFoundError`, `OryxGateRateLimitError`, `OryxGateUnavailableError`) with persistent `aiohttp.ClientSession`, `ORYXGATE_BASE_URL` (default `http://127.0.0.1:8003/api/v1`), `ORYXGATE_API_TOKEN`, `meta.request_id` error logging, and `get_health()`, `get_live_fleet()`, `get_stopped_fleet()`.
  - Wired `self.oryxgate_manager` into `bot.py` (`setup_hook()` with safe startup degradation, `on_disconnect()` cleanup).
  - Updated `api/if_live_manager.py` (`IFLiveManager.fleet_service`) to pass `bot.oryxgate_manager` to `LiveFleetService`.
  - Updated `api/live_fleet_state.py` with `LiveFleetSnapshot.from_oryxgate_payload()` and routed `LiveFleetService.get_live_fleet()` through OryxGate when `oryxgate_manager.is_configured` is True (20s local TTL, 0 IF v2/v3 calls), keeping all direct IF fallback and write endpoints intact.
  - Updated `cogs/takeoff_window_monitor.py` to fall back to `ac.active_schedule` + `ac.last_pilot_id` when `ac.schedules` is absent, and moved `manager.get_client(TOKEN_OWNER_ID)` lazily inside `if removable_ids:` so normal 2-minute poll cycles make 0 IF v3 calls.
  - Verification: `py -3.12 -m py_compile` + `LiveFleetSnapshot.from_oryxgate_payload()` smoke test passed (`SMOKE_OK 1 ON_GROUND`).
  - Next task: Phase 2 (`cogs/stopped_flight_monitor.py` automated polling via `GET /api/v1/fleet/stopped`).
- **2026-12-08 (Test Harness):**
  - Added admin-only `cogs/oryxgate_test_cog.py` (`/oryxgate-test`) supporting endpoint selection (`health`, `fleet_live`, `fleet_live_in_flight`, `fleet_live_on_ground`, `fleet_live_stopped`, `fleet_stopped`) and two modes (`raw` JSON / file attachment, and extensible `interpreter` embed via `LiveFleetSnapshot.from_oryxgate_payload()`).
  - Wired `OryxGateManager` and `cogs.oryxgate_test_cog` into `testbot.py`, and added `ORYXGATE_BASE_URL` / `ORYXGATE_API_TOKEN` to `.env`.
  - Verification: `py -3.12 -m py_compile` passed (`TEST_COG_OK`).
- **2026-12-09 (Planning Phase 1.2):** Added Phase 1.2 to `docs/oryxgate-integration-plan.md` for `cogs/available_aircraft_cog.py` (Page 1+ stopped flights, subsequent pages on-ground aircraft with booking availability, excluding all in-flight aircraft).
- **2026-12-09 (Phase 1.2 Completed):**
  - Updated `cogs/available_aircraft_cog.py` (`AvailableAircraftCog.collect_availability`, `AvailabilityView`, and `/available-aircraft` registration search) to partition live fleet via `manager.get_live_fleet()` (OryxGate-backed):
    - Page 1+ shows `STOPPED` aircraft (`🛑 Stopped Flights (Needs Pilot)`) with TOD/airborne status, `stopped_display_time`, callsign/route, and last pilot.
    - Following pages show `ON_GROUND` aircraft only with `green`/`yellow`/`red` booking availability; `IN_FLIGHT` aircraft are excluded from the list.
    - `/available-aircraft registration:<reg>` checks live state and explicitly reports when the aircraft is currently **in flight** or **stopped in the air**.
  - Verification: `py_compile` + `AvailabilityView` smoke test passed (`AVAIL_OK ['stopped', 'green']`).
- **2026-12-09 (Test Cog & PM2 Debug Logging):**
  - Added `"cogs.oryxgate_test_cog"` to `extensions` in `bot.py` and added `[ORYXGATE-DEBUG]` `INFO`-level startup diagnostics in `bot.py` (`setup_hook`).
  - Added extensive `[ORYXGATE-DEBUG]` `INFO`/`WARNING`/`EXCEPTION` logging in `cogs/oryxgate_test_cog.py` (`_log_runtime_wiring`, `_log_payload_summary`, command invocation/timing/error logs) so OryxGate connectivity, token configuration, `LiveFleetService` wiring, and raw/interpreted fleet counts are visible in PM2 logs.
- **2026-12-10 (New OryxGate Endpoints + Test Cog + Phase 1 Cogs Upgrade):**
  - Expanded `api/oryxgate_manager.py` (`OryxGateManager`) with all newly verified OryxGate endpoints from `OryxGate/docs/developer-guide.md`: `get_fleet_schedules`, `get_aircraft`, `get_aircraft_schedules`, `claim_aircraft`, `release_aircraft`, `get_flight_route`, `get_flight_plan`, `get_pilot`, `get_pilot_flights`, `identify_pilot`, `get_aircraft_catalog`, and `submit_pirep`.
  - Updated `cogs/oryxgate_test_cog.py` (`/oryxgate-test`) with choices, optional/required `target` parameter, `[ORYXGATE-DEBUG]` payload summaries, and interpreter embeds for all new read endpoints (`fleet_schedules`, `fleet_aircraft`, `fleet_aircraft_schedules`, `flight_route`, `flight_plan`, `pilot_lookup`, `pilot_flights`, `aircraft_catalog`).
  - Updated Phase 1.2 (`cogs/available_aircraft_cog.py`): `collect_availability` and `search_availability` now use `oryxgate_manager.get_fleet_schedules()` and `get_aircraft_schedules()` when OryxGate is configured (0 direct IF v3 calls), with string/int schedule status handling and IF v3 fallback preserved.
  - Updated Phase 1.4 (`cogs/takeoff_window_monitor.py`): `_run_cycle()` now fetches `oryxgate_manager.get_fleet_schedules()`, respects `is_assigned` / `crew` (preventing `last_pilot_id` false positives on unassigned `ON_GROUND` persistent aircraft), verifies actual takeoffs via `get_pilot_flights(since=...)` before expiring, and releases expired crew via `oryxgate_manager.release_aircraft(...)` (0 direct IF v3 calls).
  - Updated `docs/oryxgate-integration-plan.md` with the expanded endpoint scope and future Phases 2–5 roadmap.
- **2026-12-25 (OryxGate `e1274bf` Spec Sync):**
  - Updated Upstream Contract and Phase 5.1 to reflect OryxGate commit `e1274bf` on `origin/feat/takeoff-stopped-monitor-support`: `STOPPED` event emission, `GET /api/v1/fleet/aircraft/{registration_or_id}/flights`, new `LiveAircraftState` fields (`is_hangared`, `is_parked`, `v3_state`, `position_updated_at`, `nearest_airport_icao` — flagging missing `airport_coords` wiring), and full schedule timestamps + `(aircraft_id, sequence)` sorting.
  - Cross-linked [`docs/live-db-cleanup-proposal.md`](./live-db-cleanup-proposal.md) for the proposed `9 -> 3` `if_*` table simplification.
- **2026-12-31 (`ORYXIE-2` / `#291` & `ORYXIE-3` / `#292` Completed):**
  - Extended `api/oryxgate_manager.py` with `OryxGateConflictError` (`409`) and 9 endpoints (`get_fleet_events`, `get_aircraft_flights`, `get_monitors`, `get_monitor`, `ack_monitor`, `claim_monitor`, `release_monitor`, `get_alerts`, `ack_alert`).
  - Refactored `cogs/stopped_flight_monitor.py` and `cogs/takeoff_window_monitor.py` into thin Discord notifiers backed exclusively by `OryxGate` `/monitors` and `/alerts` (zero direct `if_*` SQL, zero direct `if_live_manager` calls).
  - Verification: `py -3.12 -m py_compile` (`0`) + inline async smoke test (`SMOKE_ALL_OK`). Ready to deploy **before** Bumy sets `MONITOR_ENABLED=true` in `OryxGate`.
- **2027-01-02 (Temporary 6-Hour Stopped-Flight Gate — Option 2 + Tracking Issues):**
  - Found that OryxGate's `_NEEDS_NOTIFICATION` in `app/repositories/monitors.py` checked only `(monitor_type = 'stopped' AND alert_message_id IS NULL)` with no elapsed-time check, causing recovery alerts to fire immediately instead of waiting **6 hours** from `timer_started_at`.
  - Added temporary `STOPPED_FLIGHT_MIN_HOURS = 6` guard in `cogs/stopped_flight_monitor.py` (`_sync_stopped_monitors()`), waiting until `now - timer_started_at >= 6h` before posting.
  - Updated stale 7h/8h/9h wording in `cogs/request_flight_cog.py` (`FLIGHT_RULES`) and aligned docs (`architecture.md`, `cogs/catalog.md`, `database/overview.md`, `live-operations-updates-plan.md`, `live-revamp-github-issues.md`, `live-db-cleanup-proposal.md`, `changelog.md`).
  - Created [`Qatari-Virtual/OryxGate#117`](https://github.com/Qatari-Virtual/OryxGate/issues/117) (Option 1: enforce `monitor_stopped_hours=6` centrally in OryxGate) and [`Qatari-Virtual/Oryxie#335`](https://github.com/Qatari-Virtual/Oryxie/issues/335) (remove temporary Oryxie gate once `#117` ships).
