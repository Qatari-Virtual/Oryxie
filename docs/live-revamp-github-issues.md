# Live Operations Revamp — GitHub Issues Tracker (All 3 Repos)

> **Status:** **CREATED ON GITHUB (2026-12-25)** — all **17 issues**, labels, and **`Live Revamp v1`** milestone are live across all 3 repos (unassigned).  
> **Architecture:** `OryxGate` is the **sole writer & timer/unassign enforcer** (`if_schedule_monitor_state`, `if_aircraft_alerts`); `Oryxie` handles **Discord DMs only** (`if_dm_events`); `OryxOps` handles **Web UI only** (zero `if_*` SQL).  
> **Repositories:**
> - [`Qatari-Virtual/OryxGate`](https://github.com/Qatari-Virtual/OryxGate) (`DB-1`, `GATE-1` – `GATE-6`, `DB-2`)
> - [`Qatari-Virtual/Oryxie`](https://github.com/Qatari-Virtual/Oryxie) (`ORYXIE-1` – `ORYXIE-5`)
> - [`Qatari-Virtual/OryxOps`](https://github.com/Qatari-Virtual/OryxOps) (`OPS-1` – `OPS-4`)
> **Source Proposal:** [`docs/live-db-cleanup-proposal.md`](./live-db-cleanup-proposal.md)

## Live GitHub Issue Index

| Key | Repo | Issue |
| :--- | :--- | :--- |
| `DB-1` | `OryxGate` | [#84 — Create 3 clean `if_*` tables and backfill active state (CEO Manual DDL)](https://github.com/Qatari-Virtual/OryxGate/issues/84) |
| `GATE-1` | `OryxGate` | [#85 — Merge `feat/takeoff-stopped-monitor-support` (`e1274bf`) & wire `airport_coords`](https://github.com/Qatari-Virtual/OryxGate/issues/85) |
| `GATE-2` | `OryxGate` | [#86 — Update specs for Gate-owned monitor state machine (`docs/`)](https://github.com/Qatari-Virtual/OryxGate/issues/86) |
| `GATE-3` | `OryxGate` | [#87 — Add DB models & repositories for `if_schedule_monitor_state` and `if_aircraft_alerts`](https://github.com/Qatari-Virtual/OryxGate/issues/87) |
| `GATE-4` | `OryxGate` | [#88 — Build unified background monitor & unassign enforcement worker](https://github.com/Qatari-Virtual/OryxGate/issues/88) |
| `GATE-5` | `OryxGate` | [#89 — Expose `/api/v1/monitors` and `/api/v1/alerts` REST endpoints](https://github.com/Qatari-Virtual/OryxGate/issues/89) |
| `GATE-6` | `OryxGate` | [#90 — Live verification and OryxGate doc-drift cleanup](https://github.com/Qatari-Virtual/OryxGate/issues/90) |
| `DB-2` | `OryxGate` | [#91 — Archive & retire old `if_*` tables after production cutover (CEO Manual DDL)](https://github.com/Qatari-Virtual/OryxGate/issues/91) |
| `ORYXIE-1` | `Oryxie` | [#290 — Add `DmEventsModel` for unified `if_dm_events` table](https://github.com/Qatari-Virtual/Oryxie/issues/290) |
| `ORYXIE-2` | `Oryxie` | [#291 — Extend `OryxGateManager` with monitor, alert & event methods](https://github.com/Qatari-Virtual/Oryxie/issues/291) |
| `ORYXIE-3` | `Oryxie` | [#292 — Refactor `StoppedFlightMonitor` & `TakeoffWindowMonitor` to thin Discord notifiers](https://github.com/Qatari-Virtual/Oryxie/issues/292) |
| `ORYXIE-4` | `Oryxie` | [#293 — Migrate `RouteReadyNotifications` & `PilotReengagementCog` to `/fleet/events` + `if_dm_events`](https://github.com/Qatari-Virtual/Oryxie/issues/293) |
| `ORYXIE-5` | `Oryxie` | [#294 — Retire legacy monitor models & sync Oryxie docs](https://github.com/Qatari-Virtual/Oryxie/issues/294) |
| `OPS-1` | `OryxOps` | [#137 — Extend `OryxGateClient` with monitor & alert endpoints](https://github.com/Qatari-Virtual/OryxOps/issues/137) |
| `OPS-2` | `OryxOps` | [#138 — Remove direct `if_*` SQL models & duplicate guard worker](https://github.com/Qatari-Virtual/OryxOps/issues/138) |
| `OPS-3` | `OryxOps` | [#139 — Reconcile `TASK-6.8` guard alerts API to proxy OryxGate](https://github.com/Qatari-Virtual/OryxOps/issues/139) |
| `OPS-4` | `OryxOps` | [#140 — Sync OryxOps docs & verify zero `if_*` SQL coupling](https://github.com/Qatari-Virtual/OryxOps/issues/140) |

---

## Confirmed Settings (Ready — Waiting for "Go Ahead" to Create Issues)

- **Stopped-flight behavior:** **Same `Claim & Recover` flow as current `cogs/stopped_flight_monitor.py`, posted automatically after **6 hours** stopped** (no Wave 1 / Wave 2 / Wave 3 DMs, no 7h/8h/9h escalation). `OryxGate` detects `STOPPED` / `STOPPED_TOD` and persists `timer_started_at` → once **6 hours** have elapsed, `Oryxie` automatically posts the `🛑 Stopped Flight Recovery · {REG}` embed with the **`✈️ Claim & Recover`** button → pilot clicks claim (via `OryxGate`) OR `Oryxie` auto-closes the embed if resumed/landed. *(Temporary Option 2 6h gate lives in `Oryxie` until [`OryxGate#117`](https://github.com/Qatari-Virtual/OryxGate/issues/117) ships; cleanup tracked in [`Oryxie#335`](https://github.com/Qatari-Virtual/Oryxie/issues/335). Keep `/announce-stopped-flight` only as a manual fallback.)*
- **Takeoff window rule:** Keep **6h hub / 12h outstation** (unchanged) for parked assigned bookings.
- **`if_live_flight_dm_trackers` (681 old rows):** **Skip backfilling** old rows. *(Future live-tracker DMs use `if_dm_events` with `event_type = 'live_tracker'`.)*
- **Labels:** `live-revamp` + repo area (`database`, `ceo-action`, `backend`, `api`, `cogs`, `docs`, `cleanup`, `enhancement`).
- **Assignees:** Leave **unassigned**.
- **Milestone:** **`Live Revamp v1`** on all 3 repos.

*(Note: All DDL is executed manually by the CEO per `Oryxie/AGENTS.md`. No `.sql` schema files will be added inside `Oryxie`.)*

---

## Dependency Graph

```mermaid
flowchart TD
    DB1["DB-1 (CEO): Create 3 clean tables\n+ backfill active rows"]
    G1["GATE-1: Merge e1274bf +\nwire airport_coords"]
    G2["GATE-2: Spec & boundary docs\nfor Gate-owned monitors"]
    G3["GATE-3: DB models & repos\nfor 2 Gate tables"]
    G4["GATE-4: Single monitor & unassign\nworker + claim/release hooks"]
    G5["GATE-5: REST endpoints\n/monitors & /alerts"]
    G6["GATE-6: Live verification &\nOryxGate doc-drift cleanup"]

    O1["ORYXIE-1: DmEventsModel\n(if_dm_events only)"]
    O2["ORYXIE-2: OryxGateManager\nmonitor/alert/event methods"]
    O3["ORYXIE-3: Stopped & Takeoff cogs\n-> thin Discord notifiers"]
    O4["ORYXIE-4: Route-Ready & Re-engagement\n-> /fleet/events + if_dm_events"]
    O5["ORYXIE-5: Remove legacy SQL &\ncutover verification"]

    P1["OPS-1: OryxGateClient\nmonitor/alert methods"]
    P2["OPS-2: Remove if_* SQL models\n& duplicate guards.py loop"]
    P3["OPS-3: Reconcile TASK-6.8\n/api/v1/guards/* proxy"]
    P4["OPS-4: Docs sync & zero\nif_* SQL verification"]

    DB2["DB-2 (CEO): Archive old 7-9 if_*\ntables after 1-2 weeks stable"]

    G1 --> G2 --> G3 --> G4 --> G5 --> G6
    DB1 --> G3
    DB1 --> O1

    G5 --> O2 --> O3 --> O5
    O1 --> O3
    G1 --> O4
    G5 --> O4
    O1 --> O4
    O4 --> O5

    G5 --> P1 --> P2 --> P3 --> P4
    O5 --> DB2
    P4 --> DB2
```

---

## Database / CEO Manual Tasks (No Automated DDL)

### `DB-1` — Create 3 Clean `if_*` Tables & Backfill Active State *(Manual — CEO)*
- **Repo to post issue in:** `Qatari-Virtual/OryxGate` (labels: `live-revamp`, `database`, `ceo-action`)
- **Why:** Prepare the new simplified schema **without** dropping or altering any existing table yet (zero downtime, zero risk to `live_*`, `cargo_v2_*`, or current bots/apps).
- **Tables to create manually (exact column types finalized by CEO):**
  1. **`if_schedule_monitor_state`** *(owned by `OryxGate`)*:
     - `schedule_id` (PK, `VARCHAR(64)`), `monitor_type` (`'takeoff'` | `'stopped'`), `aircraft_id`, `registration`, `lifecycle` (`monitoring` | `warned` | `claimed` | `unassigned` | `resolved`), `timer_started_at`, `parked_icao`, `limit_hours`, `warning_sent_at`, `warning_attempts`, `claim_user_id`, `alert_channel_id`, `alert_message_id`, `snapshot_json`, `updated_at`.
     - *(Replaces `one_hour_sent`..`four_hour_sent` completely — stopped flights simply auto-post one recovery alert with `Claim & Recover`, no wave columns needed!)*
  2. **`if_aircraft_alerts`** *(owned by `OryxGate`)*:
     - `aircraft_id` (PK, `VARCHAR(64)`), `registration`, `status_text`, `has_active_routes` (`TINYINT(1)`), `route_alert_sent` (`TINYINT(1)`), `updated_at`.
  3. **`if_dm_events`** *(owned by `Oryxie`)*:
     - `id` (PK, `BIGINT AUTO_INCREMENT`), `event_type` (`route_ready` | `reengagement` | `takeoff_warning` | `live_tracker`), `dedup_key` (UNIQUE, `VARCHAR(128)`), `schedule_id`, `aircraft_id`, `registration`, `if_user_id`, `discord_user_id`, `attempt`, `channel_id`, `message_id`, `delivery_status` (`sent` | `failed` | `snoozed` | `completed`), `meta_json`, `created_at`.
- **Do NOT touch:** All 19 `live_*` tables (including `live_if_oauth_tokens`), all 10 `cargo_v2_*` tables (separate sandbox DB), and existing `if_*` tables (kept alive until cutover).
- **Backfill checklist:**
  - [ ] Copy active (open) rows from `if_ground_takeoff_monitor_state` (`unassigned = 0`) → `if_schedule_monitor_state` (`monitor_type = 'takeoff'`).
  - [ ] Copy active rows from `if_stopped_flight_incidents` (`lifecycle NOT IN ('completed','resolved')`) → `if_schedule_monitor_state` (`monitor_type = 'stopped'`).
  - [ ] Copy rows from `if_aircraft_status_logs` + `if_aircraft_route_availability` → `if_aircraft_alerts`.
  - [ ] Copy recent cooldown rows only from `if_aircraft_reengagement_logs` → `if_dm_events`. (**Skip** the 681 old rows in `if_live_flight_dm_trackers`.)
- **Permissions:** Grant `OryxGate` DB user `SELECT, INSERT, UPDATE` on `if_schedule_monitor_state` & `if_aircraft_alerts`; grant `Oryxie` DB user `SELECT, INSERT, UPDATE` on `if_dm_events`.
- **Acceptance Criteria:**
  - [ ] All 3 tables exist in MySQL with agreed indexes (`UNIQUE(dedup_key)` on `if_dm_events`, index on `(monitor_type, lifecycle)` on `if_schedule_monitor_state`).
  - [ ] Active timers and recent DM cooldowns are backfilled.
  - [ ] Zero changes made to `live_*`, `cargo_v2_*`, or existing `if_*` tables.

---

### `DB-2` — Archive & Retire Old `if_*` Tables After Production Cutover *(Manual — CEO)*
- **Repo to post issue in:** `Qatari-Virtual/OryxGate` (labels: `live-revamp`, `database`, `ceo-action`)
- **Depends on:** `ORYXIE-5`, `OPS-4` (plus 1–2 weeks of stable production run).
- **Scope:**
  - Rename (do **not** immediately `DROP`) legacy tables with `_old_2026` suffix after confirming zero active queries:
    - `if_stopped_flight_incidents`
    - `if_ground_takeoff_monitor_state`
    - `if_stopped_flight_dm_events`
    - `if_aircraft_reengagement_logs`
    - `if_route_ready_dm_events`
    - `if_live_flight_dm_trackers`
    - `if_route_ready_schedule_state` *(2,295 rows)*
    - `if_aircraft_status_logs`
    - `if_aircraft_route_availability`
  - Keep backups for agreed retention window before final drop.
- **Acceptance Criteria:**
  - [ ] Confirmed zero SQL errors in `OryxGate`, `Oryxie`, and `OryxOps` logs for 1–2 weeks prior.
  - [ ] `live_*` and `cargo_v2_*` untouched.
  - [ ] Old tables renamed to `*_old_2026` (recoverable backup).

---

## Repo 1: `Qatari-Virtual/OryxGate` (`6` Implementation Issues)

*(Follows `OryxGate/AGENTS.md` SDD Iron Law: **Docs → Tests → Code**.)*

---

### `GATE-1` — Merge `feat/takeoff-stopped-monitor-support` (`e1274bf`) & Wire `airport_coords`
- **Labels:** `live-revamp`, `fleet`, `enhancement`
- **Overview:** Merge commit `e1274bf` into `main` and close the one remaining gap where `app/api/v1/fleet.py` does not load or pass `airport_coords` into `LiveFleetService.fuse_fleet()`, causing `nearest_airport_icao` to always return `null`.
- **Files Affected:**
  - `app/api/v1/fleet.py`
  - `app/services/fleet_fusion.py` *(verify reuse)*
  - Airport dataset loader (reuse static ICAO → `(lat, lon)` asset)
  - `tests/e2e/test_fleet_api.py`
  - `tests/unit/test_fleet_fusion.py`
- **Acceptance Criteria:**
  - [ ] Branch `feat/takeoff-stopped-monitor-support` (`e1274bf`) merged to `main`.
  - [ ] `airport_coords` loaded once at startup/cache and passed into `fuse_fleet()`.
  - [ ] `nearest_airport_icao` returns ICAO within 25 NM for `ON_GROUND` aircraft and `null` when airborne or invalid (Null Island filtered).
  - [ ] Unit + E2E tests pass (`pytest`, `ruff`, `mypy`).

---

### `GATE-2` — Update Specs for Gate-Owned Monitor State Machine (`docs/`)
- **Labels:** `live-revamp`, `docs`, `architecture`
- **Depends on:** `GATE-1`
- **Overview:** Per SDD (`Docs First`), update `OryxGate` specifications to record the Phase 6/7 transition from "stateless observer" to **sole owner/writer of `if_schedule_monitor_state` and `if_aircraft_alerts`**, while keeping Discord DMs (`if_dm_events`) strictly inside `Oryxie`.
- **Files Affected:**
  - `AGENTS.md` *(record monitor state exception alongside `app/identity/`)*
  - `docs/architecture.md`
  - `docs/fleet-fusion-engine.md` *(Section 6 ownership table)*
  - `docs/api-spec.md` *(add REST contracts for `/monitors`, `/alerts`, `/ack`, `/release`, `/claim`)*
  - `docs/upstream-integrations.md` *(document `if_schedule_monitor_state` & `if_aircraft_alerts` schemas)*
- **Key Contract to Lock In:**
  - **Stopped flights (6-hour wait, single auto-announce, NO waves / NO 7h-8h-9h escalation):** As soon as `OryxGate` detects `STOPPED` or `STOPPED_TOD`, create/keep one `monitor_type = 'stopped'` row (`lifecycle = 'monitoring'`, `timer_started_at = aircraft.stopped_since or now`, `limit_hours = monitor_stopped_hours` default `6`). After **6 hours** stopped, `needs_notification=true` becomes eligible (`Qatari-Virtual/OryxGate#117`). When claimed → `'claimed'`; when resumed/landed → `'resolved'`. `Oryxie` posts the `🛑 Stopped Flight Recovery · {REG}` embed + `✈️ Claim & Recover` button automatically and edits it closed on claim/resolve.
  - **Unified `lifecycle` enum:** `monitoring`, `warned`, `claimed`, `unassigned`, `resolved`
  - **Takeoff window:** `6h` at hub airports (`OTHH` + partner hubs config) / `12h` at outstations; never start timer on `is_hangared == true` or `v3_state == 'Maintenance'`
  - **Infinite Flight 26.6 Flight Lock note:** Document that PublicApi v3 has no lock-override endpoint; automated release applies to scheduled flights via `DELETE /live/schedules/{scheduleId}/crew/{userId}`
- **Acceptance Criteria:**
  - [ ] All 5 docs updated and internally consistent.
  - [ ] Full request/response JSON schemas, auth scopes (`read` / `write`), error codes (`404` / `409`), and env vars documented in `docs/api-spec.md`.

---

### `GATE-3` — Add Monitor & Aircraft Alert DB Models and Repositories (+ Tests)
- **Labels:** `live-revamp`, `database`, `backend`
- **Depends on:** `DB-1`, `GATE-2`
- **Overview:** Implement typed Pydantic models and parameterized `aiomysql` repository classes for `if_schedule_monitor_state` and `if_aircraft_alerts` reusing the shared `app.state.db` pool introduced in `e1274bf`.
- **Files Affected:**
  - `app/models/monitors.py` *(new)*
  - `app/repositories/monitors.py` *(or `app/models/` following existing `oauth.py` convention)*
  - `tests/integration/test_monitors_repo.py` *(new)*
- **Acceptance Criteria:**
  - [ ] 100% parameterized queries (`%s`), zero DDL (`CREATE`/`ALTER`/`DROP`) in app code.
  - [ ] UTC-normalized datetimes on all timestamp fields.
  - [ ] Atomic conditional updates for claim/ack/stage transitions (prevents race conditions).
  - [ ] Integration tests cover upsert, stage progression, claim lock conflict, ack, close/resolve, and DB disconnect handling.

---

### `GATE-4` — Build Unified Background Monitor & Unassign Enforcement Worker (+ Tests)
- **Labels:** `live-revamp`, `backend`, `enhancement`
- **Depends on:** `GATE-3`
- **Overview:** Implement the **single** background monitor loop inside `OryxGate` lifespan (preserving the 1-worker invariant) that owns takeoff-deadline checks, stopped-flight incident tracking (`monitoring` → `claimed` / `resolved`), auto-unassignments for expired takeoff deadlines, and aircraft route-availability/status tracking.
- **Files Affected:**
  - `app/services/monitor_worker.py` *(new)*
  - `app/main.py` *(start/stop worker cleanly in `lifespan()`)*
  - `app/config.py` *(configurable intervals, hub list, takeoff hours, stopped stage hours, enable flag)*
  - `app/api/v1/fleet.py` *(hook `POST /claim` to upsert `takeoff` monitor row; hook `POST /release` to close open monitor row atomically)*
  - `tests/unit/test_monitor_worker.py` *(new)*
- **Safety Rules:**
  - Skip `is_hangared == true`, `v3_state == 'Maintenance'`, and schedules with `actual_departure_utc` already set.
  - Before auto-releasing an expired takeoff booking, verify BOTH `GET /users/{id}/flights` (pilot) AND `GET /live/aircraft/{id}/flights` (aircraft, cached 60s). Abort release cleanly on any upstream error (retry next cycle).
  - Handle **both** `STOPPED` and `STOPPED_TOD` aircraft (never skip `stopped_at_tod == False`).
  - Keep `if_aircraft_alerts` updated (`status_text`, `has_active_routes`, reset `route_alert_sent = 0` when routes reappear).
  - Wrap loop cycles in `try...except Exception` with structured logging so transient errors never kill the worker.
- **Acceptance Criteria:**
  - [ ] Single background loop runs at configured interval (e.g. `>= 60s`), cleanly cancelled on shutdown.
  - [ ] `POST /fleet/aircraft/{id}/claim` automatically creates/updates the `takeoff` row in `if_schedule_monitor_state`.
  - [ ] `POST /fleet/aircraft/{id}/release` automatically marks the open monitor row closed (`unassigned`/`resolved`).
  - [ ] Unit tests cover: hub 6h vs outstation 12h, hangared/maintenance skip, `actual_departure_utc` guard, upstream-error retry, stopped create/resolve lifecycle (both `STOPPED` and `STOPPED_TOD`), and route-availability alert reset.

---

### `GATE-5` — Expose Monitor & Alert REST Endpoints (+ E2E Tests)
- **Labels:** `live-revamp`, `api`, `backend`
- **Depends on:** `GATE-4`
- **Endpoints to Implement:**
  - `GET /api/v1/monitors` (`read`) — Query active/recent rows from `if_schedule_monitor_state` (filters: `monitor_type`, `lifecycle`, `registration_or_id`, `needs_notification`, `limit`).
  - `GET /api/v1/monitors/{schedule_id}` (`read`) — Single monitor detail.
  - `POST /api/v1/monitors/{schedule_id}/ack` (`write`) — Record `warning_sent_at` / `warning_attempts`, `alert_channel_id`, and `alert_message_id` after `Oryxie` posts/edits a Discord alert or warning DM.
  - `POST /api/v1/monitors/{schedule_id}/claim` (`write`) — Atomically claim a stopped/recovery incident (`claim_user_id`, `lifecycle = 'claimed'`) and perform IF v3 release+claim swap.
  - `POST /api/v1/monitors/{schedule_id}/release` (`write`) — Release IF v3 crew and mark monitor `unassigned`.
  - `GET /api/v1/alerts` (`read`) — List `if_aircraft_alerts` (optional `needs_route_alert=true`).
  - `POST /api/v1/alerts/{aircraft_id}/ack` (`write`) — Mark `route_alert_sent = 1`.
- **Files Affected:**
  - `app/api/v1/monitors.py` *(new)*
  - `app/api/v1/__init__.py` *(register router)*
  - `tests/e2e/test_monitors_api.py` *(new)*
- **Acceptance Criteria:**
  - [ ] Standard JSON envelope (`success`, `data`, `meta.request_id`).
  - [ ] `401` / `403` scope enforcement, `404` for unknown `schedule_id`/`aircraft_id`, `409` on claim conflicts.
  - [ ] All E2E tests pass (`pytest`, `ruff`, `mypy`).

---

### `GATE-6` — Live Verification & `OryxGate` Doc-Drift Cleanup
- **Labels:** `live-revamp`, `docs`, `qa`
- **Depends on:** `GATE-5`
- **Overview:** Fix the pre-existing `OryxGate` doc drift found during the Dec 25 audit and verify the full monitor flow against real fleet data.
- **Files Affected:**
  - `docs/developer-guide.md` *(add `e1274bf` fields, `STOPPED` event, `/aircraft/{id}/flights`, schedule timestamps, plus new `/monitors` & `/alerts` endpoints)*
  - `docs/architecture.md`, `docs/fleet-fusion-engine.md`, `docs/configuration-spec.md`, `docs/verification-guide.md`, `docs/tasks-and-sprints.md` *(replace stale "IF v2" wording with PublicApi v3 where appropriate)*
  - `docs/roadmap.md` *(check off completed Phases 3–6)*
- **Acceptance Criteria:**
  - [ ] Zero contradictory IF v2 / outdated endpoint claims across `OryxGate/docs/`.
  - [ ] `GET /api/v1/monitors`, `/alerts`, and `/fleet/events` verified against live staging/prod fleet.

---

## Repo 2: `Qatari-Virtual/Oryxie` (`5` Issues)

*(Role: **Discord DMs & UI only**. Owns **only `if_dm_events`**. Zero local guard math or unassign cron loops.)*

---

### `ORYXIE-1` — Add `DmEventsModel` for Unified `if_dm_events` Table
- **Labels:** `live-revamp`, `database`, `backend`
- **Depends on:** `DB-1`
- **Overview:** Create `database/dm_events_model.py` encapsulating all parameterized SQL queries against `if_dm_events` (replacing DM/tracker writes spread across `if_stopped_flight_dm_events`, `if_route_ready_dm_events`, `if_aircraft_reengagement_logs`, and `if_live_flight_dm_trackers`).
- **Files Affected:**
  - `database/dm_events_model.py` *(new)*
  - `bot.py` *(instantiate `self.dm_events_model` in `setup_hook()`)*
  - `testbot.py` *(if needed for local verification)*
- **Key Methods:**
  - `record_event(...)` (using `dedup_key` uniqueness to block duplicate DMs)
  - `has_event(dedup_key)`
  - `is_pilot_on_cooldown(event_type, discord_user_id, days)`
  - `get_pending_retries(event_type, max_attempts=2)`
  - `update_delivery_status(dedup_key, status, message_id=None, channel_id=None)`
  - `get_events_for_pilot(discord_user_id, limit=25)`
- **Acceptance Criteria:**
  - [ ] 100% parameterized queries (`%s`), zero DDL in code.
  - [ ] Handles `event_type` values: `route_ready`, `reengagement`, `takeoff_warning`, `live_tracker`.
  - [ ] `py_compile` & existing `pytest` suite pass.

---

### `ORYXIE-2` — Extend `OryxGateManager` with Monitor, Alert & Event Endpoints
- **Labels:** `live-revamp`, `api`, `oryxgate`
- **Depends on:** `GATE-5`
- **Overview:** Add typed async client methods in `api/oryxgate_manager.py` for the new `OryxGate` monitor, alert, event, and aircraft-flights endpoints.
- **Files Affected:**
  - `api/oryxgate_manager.py`
  - `cogs/oryxgate_test_cog.py` *(optional debug command choices for inspecting `/monitors`, `/alerts`, `/fleet/events`)*
- **Methods to Add:**
  - `get_fleet_events(since=None, event_type=None, limit=100)`
  - `get_aircraft_flights(registration_or_id, page=None, page_size=None)`
  - `get_monitors(monitor_type=None, lifecycle=None, needs_notification=None, limit=100)`
  - `get_monitor(schedule_id)`
  - `ack_monitor(schedule_id, payload)`
  - `claim_monitor(schedule_id, pilot_if_user_id, ...)`
  - `release_monitor(schedule_id, reason=None)`
  - `get_alerts(needs_route_alert=None)`
  - `ack_alert(aircraft_id)`
- **Acceptance Criteria:**
  - [ ] Reuses existing persistent `aiohttp.ClientSession` (no ad-hoc sessions, zero Discord imports).
  - [ ] Logs `meta.request_id` on `4xx`/`5xx` and raises typed `OryxGate*` exceptions.

---

### `ORYXIE-3` — Refactor `StoppedFlightMonitor` & `TakeoffWindowMonitor` to Thin Discord Notifiers
- **Labels:** `live-revamp`, `cogs`, `enhancement`
- **Depends on:** `ORYXIE-1`, `ORYXIE-2`
- **Overview:** Strip local timer math, unassign logic, and `if_stopped_flight_incidents` / `if_ground_takeoff_monitor_state` SQL out of both monitor cogs. Both cogs become clean Discord presentation/DM layers driven by `OryxGate` `/monitors`.
- **Files Affected:**
  - `cogs/stopped_flight_monitor.py`
  - `cogs/takeoff_window_monitor.py`
  - `cogs/dm_logging.py` *(verify reuse)*
- **Behavior:**
  - Poll `oryxgate_manager.get_monitors(...)` inside safe `try...except Exception` `@tasks.loop` (cancel in `cog_unload()`).
  - **Stopped flights (6-hour wait, single auto-announce):** When a `monitor_type='stopped'` row has `lifecycle='monitoring'`, `alert_message_id IS NULL`, and at least **6 hours** elapsed since `timer_started_at`, automatically post the `🛑 Stopped Flight Recovery · {REG}` embed + **`✈️ Claim & Recover`** button in `STOPPED_FLIGHT_RECOVERY_CHANNEL_ID` (no manual staff `/announce-stopped-flight` required) and call `ack_monitor()` to save `alert_channel_id` & `alert_message_id`. When `lifecycle` changes to `resolved` or `claimed`, edit that message to disable the button (`Resolved / No Longer Stopped` or `Claimed by {callsign}`). Keep `/announce-stopped-flight` as an optional manual fallback. *(Note: Temporary client-side 6h check is active in `Oryxie` until [`OryxGate#117`](https://github.com/Qatari-Virtual/OryxGate/issues/117) ships; tracked in [`Oryxie#335`](https://github.com/Qatari-Virtual/Oryxie/issues/335).)*
  - **Takeoff warnings:** Send/retry pilot reminder DMs (logging to `if_dm_events`) and call `ack_monitor()` to record `warning_sent_at` & `warning_attempts`.
  - On `stopped_claim:<REG>` button click, call `oryxgate_manager.claim_monitor(...)` (no direct IF v3 calls!) and edit the alert message.
- **Acceptance Criteria:**
  - [ ] Zero SQL queries to `if_stopped_flight_incidents`, `if_stopped_flight_dm_events`, or `if_ground_takeoff_monitor_state`.
  - [ ] Zero direct `if_live_manager` unassign/claim/polling calls in either cog.
  - [ ] Duplicate DMs blocked via `dedup_key` in `if_dm_events`.
  - [ ] Verified on `testbot.py` end-to-end (auto-posted stopped alert + `Claim & Recover` button + auto-close on resolve, takeoff warning DM + retry on closed DM).

---

### `ORYXIE-4` — Migrate `RouteReadyNotifications` & `PilotReengagementCog` to `/fleet/events` + `if_dm_events`
- **Labels:** `live-revamp`, `cogs`, `enhancement`
- **Depends on:** `GATE-1`, `GATE-5`, `ORYXIE-1`, `ORYXIE-2`
- **Overview:** Replace the 2,295-row `if_route_ready_schedule_state` polling workaround with `OryxGate` `GET /api/v1/fleet/events` (`LANDING`), move re-engagement & route-ready DM tracking to `if_dm_events`, and drive aircraft route-exhaustion alerts from `OryxGate` `/alerts`.
- **Files Affected:**
  - `cogs/route_ready_notifications.py`
  - `cogs/pilot_reengagement_cog.py`
  - `cogs/live_flights.py` *(if active live-tracker DMs use `if_live_flight_dm_trackers`, log via `DmEventsModel` with `event_type='live_tracker'`)*
  - `docs/oryxgate-integration-plan.md` *(update Phase 2 & Phase 5 status)*
- **Acceptance Criteria:**
  - [ ] `RouteReadyNotifications` tracks a UTC cursor against `GET /api/v1/fleet/events?since=...&event_type=LANDING` (zero reads/writes to `if_route_ready_schedule_state` or `if_route_ready_dm_events`).
  - [ ] `PilotReengagementCog` uses `DmEventsModel` (`event_type='reengagement'`) for 7-day cooldown and DM logging.
  - [ ] Aircraft no-route alerts read `GET /api/v1/alerts?needs_route_alert=true` and call `POST /api/v1/alerts/{aircraft_id}/ack` after posting.
  - [ ] Zero direct IF v2/v3 calls remain in these cogs.

---

### `ORYXIE-5` — Retire Legacy Monitor Models & Sync `Oryxie` Docs
- **Labels:** `live-revamp`, `cleanup`, `docs`
- **Depends on:** `ORYXIE-3`, `ORYXIE-4`
- **Overview:** Clean out dead queries referencing retired `if_*` tables from `Oryxie` models once verified on production, confirm `live_if_oauth_tokens` stays intact, and update docs.
- **Files Affected:**
  - `database/stopped_flight_model.py` *(archive/remove retired table queries; remove any unused DDL helper constants)*
  - `database/reengagement_model.py` *(keep inactive-pilot query if still used, routed through `if_dm_events` — or consolidate into `DmEventsModel`)*
  - `bot.py` *(clean up unused model bindings)*
  - `docs/database/overview.md`, `docs/oryxgate-integration-plan.md`, `docs/repository-map.md`, `docs/changelog.md`
- **Acceptance Criteria:**
  - [ ] Repository grep confirms zero remaining runtime references to retired `if_*` tables (`if_route_ready_schedule_state`, `if_stopped_flight_dm_events`, `if_aircraft_reengagement_logs`, `if_route_ready_dm_events`, `if_aircraft_status_logs`, `if_aircraft_route_availability`, `if_stopped_flight_incidents`, `if_ground_takeoff_monitor_state`, `if_live_flight_dm_trackers`).
  - [ ] `database/if_live_tokens_model.py` (`live_if_oauth_tokens`) untouched.
  - [ ] Docs and `changelog.md` updated.

---

## Repo 3: `Qatari-Virtual/OryxOps` (`4` Issues — `OryxOps/AGENTS.md` Template)

*(Role: **Web Portal Only**. Zero `if_*` SQL. `live_*` and `cargo_v2_*` stay 100% untouched.)*

---

### `OPS-1`: Extend `OryxGateClient` with Monitor & Alert Endpoints
- **Labels:** `live-revamp`, `backend`, `enhancement`

## Overview & Operational Context
`OryxGate` is becoming the sole owner and writer of operational guard state (`if_schedule_monitor_state`, `if_aircraft_alerts`) and the single background timer/unassign worker. `OryxOps` needs typed proxy methods in `OryxGateClient` so its backend can display monitors and trigger actions without touching `if_*` MySQL tables directly.

## Specifications & Requirements
- **Proxy Methods (`backend/app/services/oryxgate.py`):**
  - `get_monitors(monitor_type=None, lifecycle=None, limit=100)` → `GET /api/v1/monitors`
  - `get_monitor(schedule_id)` → `GET /api/v1/monitors/{schedule_id}`
  - `claim_monitor(schedule_id, pilot_if_user_id, ...)` → `POST /api/v1/monitors/{schedule_id}/claim`
  - `release_monitor(schedule_id, reason=None)` → `POST /api/v1/monitors/{schedule_id}/release`
  - `ack_monitor(schedule_id, payload)` → `POST /api/v1/monitors/{schedule_id}/ack`
  - `get_alerts(needs_route_alert=None)` → `GET /api/v1/alerts`
  - `get_aircraft_flights(registration_or_id)` → `GET /api/v1/fleet/aircraft/{registration_or_id}/flights`
- **Boundary Compliance:**
  - Parse standard OryxGate `success` / `data` / `error` / `meta.request_id` envelope.
  - Zero direct Infinite Flight API calls.

## Dependencies
- `GATE-5`

## Files Affected
- `backend/app/services/oryxgate.py`
- `backend/app/schemas/telemetry.py` *(or new `backend/app/schemas/monitors.py`)*
- `backend/tests/test_oryxgate.py`

## Acceptance Criteria (AC)
- [ ] All 7 typed proxy methods implemented with timeout/error mapping matching existing `OryxGateClient` conventions.
- [ ] Unit tests cover happy paths, `404`/`409` envelopes, and timeout/unavailable handling.
- [ ] `pytest` passes with zero errors.

---

### `OPS-2`: Remove Direct `if_*` SQL Models & Duplicate Guard Worker
- **Labels:** `live-revamp`, `backend`, `cleanup`

## Overview & Operational Context
`OryxOps` currently maps `if_stopped_flight_incidents` and `if_ground_takeoff_monitor_state` directly via SQLAlchemy and runs its own `guards.py` loop (`15m / 30m` stopped rules, skipping `stopped_at_tod == False`), which conflicts with our current stopped-flight recovery flow and blocks the `9 -> 3` `if_*` DB cleanup. Because `OryxGate` now owns both tables and runs the single enforcement worker, remove all direct `if_*` SQL and the duplicate worker from `OryxOps`.

## Specifications & Requirements
- **Remove SQLAlchemy Models:** Replace `StoppedFlightIncident` and `GroundTakeoffMonitorState` in `guard_alert.py` with plain dataclasses/Pydantic schemas populated from `OryxGate` `/monitors`.
- **Remove Duplicate Worker:** Delete/retire `enforce_stopped_at_tod_guard` & `enforce_takeoff_deadline_guard` loops in `guards.py` (and remove any startup scheduler call in `main.py`).
- **Booking & Release Flow:**
  - Remove `_store_takeoff_deadline()` from `dispatch.py` (`OryxGate` `POST /claim` starts the takeoff timer automatically).
  - Remove `close_takeoff_monitors()` from `assignment.py` (`OryxGate` `POST /release` closes it automatically).
- **Preserve:** All `live_*` models (`live_models.py`) and `cargo_v2_*` models (`cargo_models.py`) remain untouched.

## Dependencies
- `OPS-1`, `GATE-5`

## Files Affected
- `backend/app/models/guard_alert.py`
- `backend/app/services/guards.py`
- `backend/app/services/dispatch.py`
- `backend/app/services/assignment.py`
- `backend/app/main.py` *(verify no background guard worker left running)*
- `backend/tests/test_guards.py`
- `backend/tests/test_takeoff_guard.py`

## Acceptance Criteria (AC)
- [ ] Zero SQLAlchemy models or SQL queries reference `if_stopped_flight_incidents` or `if_ground_takeoff_monitor_state` anywhere on `dev`.
- [ ] No duplicate guard enforcement background loop starts with FastAPI.
- [ ] `POST /api/v1/bookings` still returns `takeoff_deadline_at` computed from config/OryxGate response and releases cleanly on rollback.
- [ ] `pytest` passes with updated mocks targeting `OryxGateClient`.

---

### `OPS-3`: Reconcile `TASK-6.8` Guard Alerts API (`backend/app/api/guards.py`) to Proxy `OryxGate`
- **Labels:** `live-revamp`, `backend`, `api`

## Overview & Operational Context
Unmerged branch `origin/83-task-68-guard-alerts-discord-reminder-force-release-api` queries `if_stopped_flight_incidents` and `if_ground_takeoff_monitor_state` directly for reminder cooldowns (`eta_warning_last_attempt_at` / `warning_sent_at`) and force-release. Reconcile it onto `dev` using `OryxGateClient` so the staff Guard & Takeover Console (`/admin/track`) has zero `if_*` SQL coupling.

## Specifications & Requirements
- **`GET /api/v1/guards/alerts`:** Fetch active `stopped` & `takeoff` monitors from `OryxGate` `GET /api/v1/monitors` and map to `GuardAlertOut`.
- **`POST /api/v1/guards/{id}/remind`:** Enforce cooldown using `OryxGate` monitor `warning_sent_at`, trigger Discord webhook reminder, and call `OryxGate` `POST /api/v1/monitors/{schedule_id}/ack`.
- **`POST /api/v1/guards/{id}/force-release`:** Call `OryxGate` `POST /api/v1/monitors/{schedule_id}/release` and clear local `live_aircraft` / `live_flight_bookings` claim state in `OryxOps`.
- **Brand & Theme:** No UI emoji/icon changes required; API response shape stays compatible with `frontend/src/types/ops.ts` (`GuardAlert`).

## Dependencies
- `OPS-2`

## Files Affected
- `backend/app/api/guards.py`
- `backend/tests/test_guards_api.py`

## Acceptance Criteria (AC)
- [ ] `backend/app/api/guards.py` has zero imports of `StoppedFlightIncident` or `GroundTakeoffMonitorState`.
- [ ] Cooldown, webhook failure handling, and force-release tests pass cleanly.
- [ ] Existing `frontend/src/types/ops.ts` / `guardsApi.ts` contract preserved (or updated cleanly if fields renamed).

---

### `OPS-4`: Sync `OryxOps` Docs & Verify Zero `if_*` SQL Coupling
- **Labels:** `live-revamp`, `docs`, `qa`

## Overview & Operational Context
Update `OryxOps` architectural docs to reflect that `OryxGate` now owns `if_schedule_monitor_state`, `if_aircraft_alerts`, and all timer/unassign enforcement, and confirm no stray references to legacy `if_*` tables remain.

## Specifications & Requirements
- Update `AGENTS.md` (Section E: OryxGate vs Direct DB Boundary — remove `if_stopped_flight_incidents` and `if_ground_takeoff_monitor_state` from direct DB list).
- Update `docs/oryxgate-api-contract.md` with `/monitors`, `/alerts`, `/fleet/aircraft/{id}/flights`, and `e1274bf` fields (`STOPPED` event, `is_hangared`, `is_parked`, `v3_state`, `nearest_airport_icao`, schedule timestamps).
- Update `docs/pilot-operations-domain.md` (remove `if_ground_takeoff_monitor_state` direct write note & old `15m/30m` stopped-flight diagram if superseded by `OryxGate`'s unified rule).

## Dependencies
- `OPS-3`

## Files Affected
- `AGENTS.md`
- `docs/oryxgate-api-contract.md`
- `docs/pilot-operations-domain.md`

## Acceptance Criteria (AC)
- [ ] Repo-wide grep confirms zero code references to `if_stopped_flight_*`, `if_ground_takeoff_*`, or other retired `if_*` tables.
- [ ] `pytest`, `npx tsc --noEmit`, and `npm test` pass with zero errors.
- [ ] Docs match production `OryxGate` contract.
