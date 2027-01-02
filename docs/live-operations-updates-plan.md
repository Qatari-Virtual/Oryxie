# Live Operations Updates 2026 — Implementation Plan & Handoff

> **Target Branch:** `dev`  
> **Status:** Implementation Complete  
> **Date:** 2026-11-30  

---

## 1. Scope & Confirmed Operational Requirements

| Requirement | Previous State | Target State | Status | Key Affected Files |
| :--- | :--- | :--- | :---: | :--- |
| **1. Max Active Flight Booking Limit** | Pilots can have unflown outbound flights on at most **2** aircraft (`MAX_BOOKED_AIRCRAFT = 2`). | Increase limit to **3** aircraft per pilot (`MAX_BOOKED_AIRCRAFT = 3`). | Completed | `cogs/request_flight_cog.py`, `cogs/stopped_flight_monitor.py`, `assets/christmas_2026_config.json` |
| **2. Stopped Flight In-Air Grace Period** | Aircraft stopped in the air are unassigned and posted to public recovery after **1 hour** (`timedelta(hours=1)`). | Increase grace period to **6 hours** (`timedelta(hours=6)`) to match the hub takeoff rule. | Completed | `cogs/stopped_flight_monitor.py`, `cogs/request_flight_cog.py` |
| **3. Plane Schedule Booking Cap & Choices (Solution 1)** | When a schedule has multiple round trips, either all were booked at once or forced to 3 RTs. | Dynamically offer selectable options for **1 RT (2 legs)**, **2 RTs (4 legs)**, or **3 RTs (6 legs)** (capped at 3 RTs / 6 legs). | Completed | `cogs/request_flight_cog.py` (`_build_connected_route_chains`, `RouteStartSelect`, `show_route_confirmation`, `ClaimRouteView`) |
| **4. Redesigned Dispatch Briefing via DM** | Flight assignment details, route list, SimBrief links, and rules were posted publicly in the channel. | Deliver redesigned dispatch info directly to **DMs** (and co-pilot): Aircraft header, then each leg followed by its SimBrief and FlightAware links, then Schedule note, then Rules. | Completed | `cogs/request_flight_cog.py` (`_flightaware_assignment_link`, `_route_leg_blocks`, `ClaimRouteView.confirm`) |

---

## 2. Technical Architecture & Design Decisions

### A. Active Booking Limit (2 $\rightarrow$ 3)
- `MAX_BOOKED_AIRCRAFT` in `cogs/request_flight_cog.py` updated to `3`.
- User-facing warning embeds and interaction rejection strings dynamically reflect `{MAX_BOOKED_AIRCRAFT}` (3).
- In `cogs/stopped_flight_monitor.py`, the recovery embed copy is updated from "normal two-aircraft limit" to "normal three-aircraft limit".
- In `assets/christmas_2026_config.json`, `"max_active_dispatches_per_pilot"` set to `3`.

### B. Stopped Flight Grace Period (1h $\rightarrow$ 6h)
- In `StoppedFlightMonitor._process_schedule()`:
  - First unassignment and public recovery offer threshold moved from `timedelta(hours=1)` to `timedelta(hours=6)`.
  - Follow-up waves spaced out: Wave 2 DMs at 7 hours, Wave 3 DMs at 8 hours, Staff alert at 9 hours.
  - All text notices, report tags, and embed descriptions updated to state "stopped in the air for 6 hours" and "Resume flight within 6 hours to prevent recovery unassignment".
  - `FLIGHT_RULES` in `cogs/request_flight_cog.py` updated to state 6 hours.
  - > [!NOTE]
    > **Database Column Naming Mismatch:** In MySQL, `if_stopped_flight_incidents` still uses the legacy column names `one_hour_sent`, `two_hour_sent`, `three_hour_sent`, and `four_hour_sent` to track the **6h / 7h / 8h / 9h** wave flags. Renaming/replacing these with a single `current_stage` column is proposed for CEO review in [`docs/live-db-cleanup-proposal.md`](./live-db-cleanup-proposal.md).

### C. Schedule Booking Cap & Dynamic RT Choices ? Solution 1 (Max 3 Round Trips / 6 Legs)
- In `_build_connected_route_chains(schedules, start_index, hub_icao, max_round_trips=3, max_routes=6)`:
  - Generates a list of valid chains `[chain_1_rt, chain_2_rt, chain_3_rt]` as each round trip completes (`destination in hubs`, `destination == start_origin`, or returning every 2 connected legs).
  - Stops collecting after `max_round_trips=3` or `max_routes=6`.
  - For backward compatibility, `_build_connected_route_chain()` wraps `_build_connected_route_chains()` returning the longest chain.
- In `RouteStartSelect`:
  - Each valid chain from `_build_connected_route_chains()` is presented as an explicit option in the dropdown.
  - Options are labeled with `[1 RT]`, `[2 RT]`, or `[3 RT]` tags, leg counts, and return hub descriptions.
  - Value encodes `{start_index}:{len(routes)}` ensuring distinct, unambiguous selection.
- In `show_route_confirmation()` & `ClaimRouteView.confirm()`:
  - Validates that the selected route list exactly matches one of the valid chains returned by `_build_connected_route_chains()`.
  - Ensures robust assignment matching and leaves remaining schedule legs open in Infinite Flight.

### D. Redesigned Dispatch Delivery via DMs with FlightAware Links
- Added `_flightaware_assignment_link(bot, route)` reusing `bot.simbrief_service.generate_flightaware_link(origin, destination)` (mirroring `cogs/flight_board_cog.py`).
- Added `_route_leg_blocks(bot, aircraft, pilot, routes)` formatting each route leg directly with its associated SimBrief and FlightAware links:
  - **Aircraft as it is:** Pilot callsign, co-pilot (if assigned), aircraft registration, model, and airline hub.
  - **First route leg:** Description + SimBrief link + FlightAware link.
  - **Second route leg (if booked):** Description + SimBrief link + FlightAware link.
  - **(Subsequent legs if booked):** Description + SimBrief link + FlightAware link.
  - **Schedule text:** `Schedule: {schedule_order_note}`
  - **Rules:** `**Rules**\n{FLIGHT_RULES}`
- Sent directly to the requesting pilot's DMs (and co-pilot DMs if present).
- Channel receives a concise confirmation without dumping links or embeds.

---

## 3. Checklist of Tasks

- [x] **Task 1: Active Booking Limit (2 $\rightarrow$ 3)**
  - [x] Update `MAX_BOOKED_AIRCRAFT = 3` in `cogs/request_flight_cog.py`.
  - [x] Update user-facing error and embed strings in `request_flight_cog.py` and `stopped_flight_monitor.py`.
  - [x] Update `assets/christmas_2026_config.json`.
- [x] **Task 2: Stopped Flight Grace Period (1h $\rightarrow$ 6h)**
  - [x] Update threshold to `timedelta(hours=6)` in `cogs/stopped_flight_monitor.py`.
  - [x] Adjust wave timings (7h, 8h, 9h) and alert messages.
  - [x] Update `FLIGHT_RULES` in `cogs/request_flight_cog.py`.
  - [x] Audit all stopped flight copy across cogs to eliminate outdated 1-hour strings.
- [x] **Task 3: Schedule Route Cap (Max 3 Round Trips / 6 Legs)**
  - [x] Update `_build_connected_route_chain()` with `max_round_trips=3` and `max_routes=6`.
  - [x] Update `ClaimRouteView.confirm()` assignment loop bounds.
  - [x] Ensure remaining schedule legs are untouched and available.
- [x] **Task 4: Dispatch Info Redesign & Delivery to DMs**
  - [x] Initialize FlightAware route link generation via `bot.simbrief_service.generate_flightaware_link()`.
  - [x] Format each leg block with its SimBrief link and FlightAware link.
  - [x] Structure message: Aircraft header $\rightarrow$ Legs with links $\rightarrow$ Schedule text $\rightarrow$ Rules.
  - [x] Route dispatch briefing to `interaction.user.send()` and co-pilot DM.
  - [x] Post clean confirmation in channel/interaction response with closed-DM fallback.
- [x] **Task 5: Verification & Cleanliness**
  - [x] Preserved test file isolation (zero test files modified per user request).
  - [x] Zero scratch files left on disk.
  - [x] Verified compilation with `py_compile` on modified cogs (0 errors).

---

## 4. Progress & Execution Log

- **2026-11-30 — Implementation Completed on `dev`:**
  - **Files modified:**
    - [`cogs/request_flight_cog.py`](../cogs/request_flight_cog.py):
      - Increased `MAX_BOOKED_AIRCRAFT` to 3.
      - Updated `FLIGHT_RULES` text.
      - Updated `_build_connected_route_chain()` with `max_round_trips=3` and `max_routes=6` logic.
      - Added `_flightaware_assignment_link()` and `_route_leg_blocks()`.
      - Redesigned `dispatch_message` layout in `ClaimRouteView.confirm()` with per-leg SimBrief and FlightAware links.
      - Delivered dispatch briefing to DMs.
    - [`cogs/stopped_flight_monitor.py`](../cogs/stopped_flight_monitor.py):
      - Updated incident processing thresholds from 1h/2h/3h/4h to 6h/7h/8h/9h.
      - Updated all notice strings, report tags, and recovery embed descriptions to reflect 6 hours and 3 aircraft limits.
    - [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json):
      - Updated `"max_active_dispatches_per_pilot"` to 3.
    - [`docs/live-operations-updates-plan.md`](../docs/live-operations-updates-plan.md):
      - Documented all changes, decisions, and handoff tracking.
  - **2026-11-30 ? Solution 1 Implemented on `dev`:**
    - [`cogs/request_flight_cog.py`](../cogs/request_flight_cog.py):
      - Implemented `_build_connected_route_chains()` returning all completed round trip milestones up to 3 round trips (6 legs).
      - Updated `RouteStartSelect` to offer distinct dropdown choices for 1 RT, 2 RTs, and 3 RTs with `[X RT]` tags and `{start_index}:{leg_count}` values.
      - Updated `show_aircraft_route()`, `show_route_confirmation()`, and `ClaimRouteView.confirm()` to handle multi-choice chains.
      - Verified with `py_compile` (0 errors). Zero test files or scratch files touched.
  - **2026-12-01 — Bug Fix & PM2 Debug Logging on `dev`:**
    - **Root Cause of `"There was an error while assigning the flight"`:**
      - In `cogs/request_flight_cog.py` (`ClaimRouteView.confirm()`), lines 1514 and 1639 referenced an undefined variable `current_routes` instead of `matched_chain`, raising `NameError: name 'current_routes' is not defined` before any route could be assigned.
      - Additionally, 3-RT (6-leg) dispatch DMs with SimBrief + FlightAware links can exceed Discord's 2000-character message limit; added `_send_dm_chunks()` to split long briefings safely.
    - **Files modified:**
      - [`cogs/request_flight_cog.py`](../cogs/request_flight_cog.py):
        - Replaced `current_routes` with `matched_chain` in `ClaimRouteView.confirm()`.
        - Added `_send_dm_chunks()` for DM delivery of long multi-leg briefings.
        - Added `_debug_log()` (prints timestamped `[DEBUG]`/`[ERROR]` + full tracebacks to stdout with `flush=True` for `pm2 logs`, and also logs via `logging`) across `/request-flight`, `show_aircraft_route`, `RouteStartSelect.callback`, `show_route_confirmation`, `get_schedules`, and `ClaimRouteView.confirm`.
      - [`cogs/stopped_flight_monitor.py`](../cogs/stopped_flight_monitor.py):
        - Added `_debug_log()` for `pm2 logs` visibility across `_process_schedule` (6h/7h/8h/9h thresholds), `_unassign_and_alert`, and `claim_stopped_flight`.
        - Initialized `executive_ids = None` in `_process_schedule` before the `available` branch to prevent a potential `UnboundLocalError` on retry.
    - **Test files:** Zero test files touched or created per user instruction.
  - **2026-12-25 — Doc Alignment Note:**
    - Flagged the `if_stopped_flight_incidents` legacy column names (`one_hour_sent`..`four_hour_sent`) vs. the active **6h / 7h / 8h / 9h** runtime thresholds, and linked [`docs/live-db-cleanup-proposal.md`](./live-db-cleanup-proposal.md).
  - **2027-01-02 — 6-Hour Stopped-Flight Gate Restored (Option 2 + Tracking Issues):**
    - The 7h/8h/9h wave escalation remains retired; stopped flights post **one** `🛑 Stopped Flight Recovery · {REG}` alert with `✈️ Claim & Recover` after **6 hours** stopped.
    - Added temporary `STOPPED_FLIGHT_MIN_HOURS = 6` check against `timer_started_at` in `cogs/stopped_flight_monitor.py` because OryxGate's `_NEEDS_NOTIFICATION` currently omits a time check for `stopped` monitors.
    - Removed obsolete 7h/9h wave lines from `FLIGHT_RULES` in `cogs/request_flight_cog.py`.
    - Tracking issues: [`Qatari-Virtual/OryxGate#117`](https://github.com/Qatari-Virtual/OryxGate/issues/117) (enforce `monitor_stopped_hours=6` in OryxGate) and [`Qatari-Virtual/Oryxie#335`](https://github.com/Qatari-Virtual/Oryxie/issues/335) (remove temporary Oryxie gate once `#117` ships).
