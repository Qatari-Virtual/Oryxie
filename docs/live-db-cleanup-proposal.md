# Live Operations Database Cleanup — Team Proposal & Plain-English Guide

> **Status:** CEO Decision Proposal *(nothing in the database has been changed)*  
> **Direction:** **Centralize in `OryxGate`** — `OryxGate` is the **sole writer & enforcer** for operational tables; `Oryxie` handles **Discord DMs only**; `OryxOps` handles **Web UI only**.  
> **Audience:** CEO & team — **zero coding or database background needed**  
> **Date:** 2026-12-25  
> **Scope:** Only the **9 bot/guard monitoring tables (`if_*`)**.  
> **Not Touched:** Pilot hours, PIREPs, ranks, economy, `cargo_v2_*` (separate sandbox DB), and all 19 `live_*` tables stay 100% untouched.

---

## 1. The 30-Second Summary (TL;DR)

Think of **OryxGate** and **Oryxie** like an airport:

- **OryxGate** is the **radar tower**. It already knows *everything happening in real time*: which planes are flying, which are parked, which are stopped, which are hangared, who is assigned to each schedule, and when a flight took off or landed.
- **Oryxie** is the **operations desk**. It doesn't need its own copy of the radar. It only needs a small **notepad** for things OryxGate doesn't track: *"When did we start a 6-hour timer?", "Which Discord DMs did we already send?", and "Which Discord message is our alert?"*

**The problem today:** Before OryxGate existed, Oryxie had to build **9 separate notebooks** (`if_*` tables) to track everything itself. Now those notebooks overlap, repeat the same information, use outdated column names, and even store **2,295 rows** just to guess whether a flight landed.

**The proposal:** Shrink those **9 messy `if_*` tables down to 3 clean, easy-to-read tables** — **zero lost features, zero lost pilot data, zero risk to the website.**

| Metric | Today | Proposed (`OryxGate`-Owned) |
| :--- | :---: | :---: |
| Bot Live tables (`if_*`) | **9 tables** | **3 tables** (`2` owned by `OryxGate`, `1` by `Oryxie`) |
| Separate DM-log tables | **4 tables** | **1 table (`if_dm_events`, `Oryxie` only)** |
| Giant polling table (`if_route_ready_schedule_state`) | **2,295 rows** | **0 rows (removed)** |
| Misleading column names (`one_hour_sent` for a 6h alert!) | **4 wrong names** | **Removed — stopped flights auto-post one `Claim & Recover` alert** |
| Background timer/unassign workers | **2 competing (`Oryxie` + `OryxOps`)** | **1 single worker (`OryxGate` only)** |
| Impact on `live_*` / `cargo_v2_*` / pilot hours | — | **Zero (not touched)** |

---

## 2. How Everything Fits Together (Visual)

```mermaid
flowchart LR
    IF["Infinite Flight PublicApi v3\n(Planes, Schedules, Flights)"]
    Gate["OryxGate (Sole Brain & DB Writer)\n• Live fusion & /fleet/events\n• ONE timer & unassign worker\n• REST API: /monitors, /alerts, /claim, /release"]
    Bot["Oryxie Bot (Discord DMs Only)\n• Sends DMs & edits buttons\n• Owns ONLY if_dm_events"]
    Ops["OryxOps Web Portal (UI Only)\n• Zero if_* SQL\n• Calls OryxGate API"]
    GateDB[("OryxGate Tables\n1. if_schedule_monitor_state\n2. if_aircraft_alerts\n+ live_if_oauth_tokens")]
    BotDB[("Oryxie Table\n3. if_dm_events")]

    IF --> Gate
    Gate <--> GateDB
    Gate <-->|"REST API"| Bot
    Gate <-->|"REST API"| Ops
    Bot <--> BotDB
```

### Golden Rule: Who Owns What?

| Service | Owns These Tables | Responsibility |
| :--- | :--- | :--- |
| **`OryxGate`** *(Central Brain)* | • `live_if_oauth_tokens`<br>• `if_schedule_monitor_state`<br>• `if_aircraft_alerts` | Runs IF fusion, `/fleet/events`, and the **ONE** timer/unassign enforcement loop. Exposes REST endpoints so neither bot nor website writes SQL to monitor tables (`GET /monitors`, `GET /alerts`, `POST /monitors/{id}/ack`, `POST /monitors/{id}/release`). |
| **`Oryxie`** *(Discord Only)* | • **`if_dm_events` only** | Polls OryxGate → sends Discord DMs / edits alert buttons / tracks delivery & retries in `if_dm_events` → calls Gate `/ack`, `/claim`, or `/release`. Zero guard math, zero unassign loops. |
| **`OryxOps`** *(Web Only)* | • `live_*` & `cargo_v2_*` *(zero `if_*` SQL)* | Reads monitors/fleet from OryxGate → renders dashboards & admin guard console → calls Gate `POST /claim` (which starts the takeoff timer inside Gate) and `POST /release`. |

---

## 3. What We Have Today — All 9 `if_*` Tables Explained Simply

Row counts below are **real live counts** read from our MySQL database on **2026-12-25**.

| # | Current Table | Live Rows | Plain-English Job | Problem Today |
| :- | :--- | ---: | :--- | :--- |
| 1 | `if_stopped_flight_incidents` | **1,004** | Tracks flights stopped in the air (claim button, staff alert msg) | **Legacy wave columns!** Still has `one_hour_sent`, `two_hour_sent`, `three_hour_sent`, `four_hour_sent` even though the current code simply posts **one** recovery alert + `Claim & Recover` button. Also duplicates route/reg/callsign from OryxGate. |
| 2 | `if_stopped_flight_dm_events` | **269** | Records who received recovery DMs for a stopped flight | Separate notebook #1 just for DMs. |
| 3 | `if_aircraft_reengagement_logs` | **667** | Records who received "come fly this idle plane" DMs | Separate notebook #2 just for DMs. |
| 4 | `if_route_ready_dm_events` | **0** | Records who received "your plane just landed, ready to fly!" DMs | Separate notebook #3 just for DMs (currently empty!). |
| 5 | `if_live_flight_dm_trackers` | **681** | Tracks live-flight DM messages sent to pilots | Separate notebook #4 for DMs / tracked Discord messages. |
| 6 | `if_ground_takeoff_monitor_state` | **8** | Tracks 6h (hub) / 12h (outstation) takeoff deadlines for parked bookings | Very similar job to `if_stopped_flight_incidents` (both track one `schedule_id`'s timer & warning!). |
| 7 | `if_route_ready_schedule_state` | **2,295** | Stores `(schedule_id, last_status)` for every schedule ever seen | **Purely a workaround.** Exists only so Oryxie can compare *"was it flying 2 minutes ago and landed now?"* OryxGate's `/fleet/events` does this automatically! |
| 8 | `if_aircraft_status_logs` | **51** | Stores 1 short text line per plane (`status_text`) | Despite the word "logs", it only keeps **1 row per plane** — not history! |
| 9 | `if_aircraft_route_availability` | **52** | Stores `has_active_routes` + `alert_sent` per plane | Same 1-row-per-plane idea as #8, split into a second table for no reason! |

> [!TIP]
> **Notice why the database feels confusing to new developers:**  
> Someone asking *"Did we DM Ahmed today?"* currently has to check **4 different tables** with **4 different column layouts**.  
> Someone looking at `one_hour_sent = 1` assumes the pilot got warned after **1 hour**, when in reality the bot sent it at **6 hours**.

---

## 4. What About the 19 `live_*` Tables? (DO NOT TOUCH!)

Your database also has 19 tables starting with `live_*`. People sometimes mix them up with `if_*`, so let's make this 100% clear:

- **`live_if_oauth_tokens` (5 rows):** The Infinite Flight admin sign-in tokens that **OryxGate needs to work**. **MUST KEEP.**
- **`live_aircraft` (47), `live_flight_schedule` (982), `live_flight_bookings` (583):** Power the **web apps (`OryxOps` / `CrewCenter`)** with passenger counts, earnings, expenses, and reputation scores.
- **15 Economy / Career / Flying Group / Bidding tables:** `live_currency`, `live_currency_transactions`, `live_flying_groups`, `live_group_aircraft`, `live_group_pilots`, `live_career_paths`, `live_career_ranks`, `live_career_rank_aircraft`, `live_pilot_careers`, `live_bidding_sessions`, `live_bidding_applicants`, `live_schedule_waves`, `live_settings`, `live_transfers` (0 rows), `live_route_discovery` (0 rows).

**None of these 19 `live_*` tables are deleted, merged, or modified by this cleanup.**  
*(Side note for later: the website should read live aircraft position/state from OryxGate instead of copying it into `live_aircraft`, so the website and Discord bot always agree.)*

---

## 5. The Proposed Clean Design: 9 Tables → 3 Tables

Here are the **3 clean tables** that do everything all 9 tables do today — only clearer, smaller, and easier to understand.

*(All operational tables are written by **`OryxGate` only**; `Oryxie` writes **`if_dm_events` only**; `OryxOps` writes **zero `if_*` tables**.)*

### Table 1: `if_schedule_monitor_state`
**Replaces:** `if_ground_takeoff_monitor_state` + `if_stopped_flight_incidents`  
**Plain English:** *"One row per active flight booking we are currently watching on a timer."*

| Column | Example Value | Why We Need It |
| :--- | :--- | :--- |
| `schedule_id` *(PK)* | `7df12345-...` | Exact IF v3 schedule UUID (links straight to OryxGate) |
| `monitor_type` | `takeoff` or `stopped` | Tells us which timer rule applies |
| `aircraft_id` | `c1f1076b-...` | Aircraft UUID |
| `registration` | `A7-APC` | Easy for humans reading the DB / logs |
| `lifecycle` | `monitoring` / `warned` / `unassigned` / `claimed` / `resolved` | Clear status in plain English |
| `timer_started_at` | `2026-12-25 10:00:00` | Replaces both `assigned_since` and `stopped_since` |
| `parked_icao` | `OTHH` *(or `NULL` if stopped in air)* | Decides 6h hub vs. 12h outstation limit |
| `limit_hours` | `6` or `12` | The rule applied to this booking |
| `current_stage` *(removed — not needed!)* | — | Stopped flights simply auto-post **one** `🛑 Stopped Flight Recovery` alert with the `✈️ Claim & Recover` button (same as today's `stopped_flight_monitor.py`, just automatic — no Wave 1/2/3 DMs or 7h/8h/9h escalation). |
| `warning_sent_at` | `2026-12-25 15:30:00` | When the warning DM went out |
| `warning_attempts` | `1` or `2` | Prevents retrying failed ETA/warning DMs forever |
| `claim_user_id` | `9e2c...` *(or `NULL`)* | Who clicked the recovery claim button |
| `alert_channel_id` | `1562428318043602965` | Discord channel where the staff alert was posted |
| `alert_message_id` | `1589998887776665554` | Discord message we edit when claimed/resolved |
| `snapshot_json` *(optional)* | `{"callsign":"QRV101","route":"OTHH-EGLL","crew":[...]}` | Kept ONLY for the rare case after unassigning, so historical alerts still show who was flying |
| `updated_at` | `2026-12-25 16:00:12` | Auto-updated timestamp |

---

### Table 2: `if_dm_events`
**Replaces:** `if_stopped_flight_dm_events` + `if_route_ready_dm_events` + `if_aircraft_reengagement_logs` + `if_live_flight_dm_trackers`  
**Plain English:** *"One single notebook of every automated Live DM Oryxie sent (or tried to send)."*

| Column | Example Value | Why We Need It |
| :--- | :--- | :--- |
| `id` *(PK)* | `1042` | Unique row number |
| `event_type` | `route_ready` / `reengagement` / `takeoff_warning` / `live_tracker` | What kind of DM this was |
| `dedup_key` *(UNIQUE)* | `takeoff_warning:7df12345:2d65f573:1` | **Magic duplicate-blocker!** Guarantees the bot can never spam the same pilot twice for the same event |
| `schedule_id` | `7df12345-...` *(nullable)* | Links back to the flight (if applicable) |
| `aircraft_id` | `c1f1076b-...` | Links back to the plane |
| `registration` | `A7-APC` | Easy for humans reading the DB |
| `if_user_id` | `2d65f573-...` | Pilot's IF UUID |
| `discord_user_id` | `123456789012345678` | Pilot's Discord ID |
| `attempt` | `1` | Retry attempt (1, 2) |
| `channel_id` | `158000111222333444` | DM channel ID |
| `message_id` | `158000111222333999` | Discord message ID (lets us edit live-flight trackers!) |
| `delivery_status` | `sent` / `failed` / `snoozed` / `completed` | Clear outcome |
| `meta_json` *(optional)* | `{"flight_count_7d": 4, "route": "OTHH-LFPG"}` | Extra small details unique to one DM type |
| `created_at` | `2026-12-25 16:05:00` | When we logged it |

---

### Table 3: `if_aircraft_alerts`
**Replaces:** `if_aircraft_status_logs` (51 rows) + `if_aircraft_route_availability` (52 rows)  
**Plain English:** *"One tiny card per plane (~50 rows total) storing its latest status note and route-exhaustion alert flag."*

| Column | Example Value | Why We Need It |
| :--- | :--- | :--- |
| `aircraft_id` *(PK)* | `c1f1076b-...` | One row per plane |
| `registration` | `A7-APC` | Human-readable tail number |
| `status_text` | `Parked at OTHH (awaiting crew)` | Latest status label (from old `if_aircraft_status_logs`) |
| `has_active_routes` | `1` or `0` | Does this plane still have open schedules? |
| `route_alert_sent` | `0` or `1` | Did we already warn staff that it ran out of routes? |
| `updated_at` | `2026-12-25 16:05:00` | Last update time |

---

### Dropped Completely: `if_route_ready_schedule_state` (2,295 rows → 0!)
Why? Because **OryxGate's `GET /api/v1/fleet/events`** watches state transitions in memory and emits a `LANDING` event the moment a plane lands. Oryxie no longer needs to store 2,295 rows of `last_status` just to compare "was it flying 2 minutes ago?"

---

## 6. Real-World Walkthrough Examples (End-to-End)

These examples show **exactly** what happens step-by-step in real life — **Before** vs. **After**.

---

### Example 1: Pilot Books a Flight at `OTHH` and Doesn't Take Off (6-Hour Rule)

**Story:** Pilot Sarah books `A7-APE` (`OTHH → LFPG`, schedule `sch-100`). `OTHH` is a hub, so she has **6 hours** to take off.

- **10:00 UTC — OryxGate sees:** `A7-APE` is `is_parked: true`, `v3_state: "OnGround"`, `is_hangared: false`, `active_schedule.is_assigned: true`, `actual_departure_utc: null`.
- **Oryxie saves 1 row in `if_schedule_monitor_state`:**

| schedule_id | monitor_type | registration | lifecycle | timer_started_at | parked_icao | limit_hours | warning_sent_at |
| :--- | :--- | :--- | :--- | :--- | :--- | :---: | :--- |
| `sch-100` | `takeoff` | `A7-APE` | `monitoring` | `2026-12-25 10:00` | `OTHH` | `6` | `NULL` |

- **15:30 UTC — Reminder DM sent (30 min left):**
  - Oryxie updates `lifecycle = 'warned'`, `warning_sent_at = '2026-12-25 15:30'`.
  - Oryxie adds **1 row in `if_dm_events`**:
    - `event_type = 'takeoff_warning'`
    - `dedup_key = 'takeoff_warning:sch-100:sarah-uuid:1'`
    - `delivery_status = 'sent'`
- **16:00 UTC — 6 hours passed! Safety check before unassigning:**
  - Oryxie asks OryxGate: `GET /api/v1/pilots/sarah-uuid/flights` and `/api/v1/fleet/aircraft/A7-APE/flights`.
  - **Did she actually take off?** NO (`actual_departure_utc` is still `null`).
  - Oryxie calls `POST /api/v1/fleet/aircraft/A7-APE/release` and updates `lifecycle = 'unassigned'`.
- **What if the plane was in the hangar (`is_hangared: true`)?**
  - OryxGate tells us directly → **no row created, no timer started, no accidental unassign!**

---

### Example 2: Flight Stops in the Air at Top of Descent (`AP+` Hold)

**Story:** Pilot Ahmed flies `A7-APC` (`OTHH → EGLL`, schedule `sch-200`). He stops at Top of Descent and disconnects.

- **Today:**
  - `if_stopped_flight_incidents` still has confusing old columns `one_hour_sent`..`four_hour_sent`, while current `cogs/stopped_flight_monitor.py` actually just uses a **manual** `/announce-stopped-flight` command to post a `🛑 Stopped Flight Recovery · A7-APC` embed with **`✈️ Claim & Recover`**.
- **After cleanup (exact same simple flow, just automatic!):**
  - `OryxGate` detects `STOPPED` / `STOPPED_TOD` and creates **1 row in `if_schedule_monitor_state`** (persisting `timer_started_at = aircraft.stopped_since or now` and `limit_hours = 6` once `OryxGate#117` ships):

| schedule_id | monitor_type | registration | lifecycle | timer_started_at | claim_user_id | alert_message_id |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `sch-200` | `stopped` | `A7-APC` | `monitoring` | `2026-12-25 02:00` | `NULL` | `158999888777666` |

  - Once **6 hours** have elapsed since `timer_started_at` (and `alert_message_id IS NULL`), `Oryxie` **automatically posts the `🛑 Stopped Flight Recovery · A7-APC` embed + `✈️ Claim & Recover` button** (no staff `/announce-stopped-flight` needed, and no 7h/8h/9h waves), then calls `OryxGate` `/ack` to save `alert_message_id = '158999888777666'`. *(Temporary 6h gate is enforced in `Oryxie` until [`OryxGate#117`](https://github.com/Qatari-Virtual/OryxGate/issues/117) ships; tracked in [`Oryxie#335`](https://github.com/Qatari-Virtual/Oryxie/issues/335).)*
  - **If Pilot Omar clicks `✈️ Claim & Recover`:** `Oryxie` calls `OryxGate` `/claim` → swaps crew + sets `lifecycle = 'claimed'`, `claim_user_id = 'omar-uuid'` → edits Discord message `158999888777666` to `Claimed by QRV...` and disables the button.
  - **If Ahmed resumes or lands first:** `OryxGate` sets `lifecycle = 'resolved'` → `Oryxie` edits Discord message `158999888777666` to `Resolved / No Longer Stopped` and disables the button.

---

### Example 3: Aircraft Lands → "Your Next Leg Is Ready!" DM

**Story:** Flight 1 (`OTHH → LHR`) lands. Flight 2 (`LHR → OTHH`, schedule `sch-302`) is booked by Pilot Maya.

- **Today (heavy & bloated):**
  - Oryxie writes **every single schedule it ever sees** into `if_route_ready_schedule_state` (**2,295 rows!**) just to remember: *"2 minutes ago `sch-301` was `6 (InFlight)`, now it's `11 (Arrived)`."*
  - Then it logs Maya's DM into `if_route_ready_dm_events` (a separate empty table!).
- **After cleanup (lightweight!):**
  - OryxGate tracks the transition in memory and emits **`{ "event_type": "LANDING", "aircraft_id": "...", "registration": "A7-BAA" }`**.
  - **2,295-row polling table is completely GONE.**
  - Oryxie checks OryxGate for the next open schedule (`sch-302`), DMs Maya her 12h outstation window, and logs **1 row in `if_dm_events`**:
    - `event_type = 'route_ready'`
    - `dedup_key = 'route_ready:sch-302:maya-uuid'`
    - `delivery_status = 'sent'`

---

### Example 4: "Come Fly This Idle Aircraft!" Re-Engagement DM

**Story:** `A7-BCB` has been sitting ready with no pilot for days. Oryxie sends a friendly nudge to an inactive pilot (Ali).

- **Today:** Saved in its own table (`if_aircraft_reengagement_logs`, 667 rows).
- **After:** Saved in **`if_dm_events`** with `event_type = 'reengagement'` and `dedup_key = 'reengagement:A7-BCB:ali-uuid:2026-12-25'`.
- Cooldown check ("Did we nudge Ali in the last 7 days?") becomes one simple filter:
  ```sql
  SELECT 1 FROM if_dm_events
  WHERE event_type = 'reengagement'
    AND discord_user_id = %s
    AND created_at >= NOW() - INTERVAL 7 DAY
    AND delivery_status != 'failed'
  LIMIT 1;
  ```

---

### Example 5: Staff Asks *"Did the Bot DM Pilot Ahmed Today?"*

- **Today:** Check 4 separate tables (`if_stopped_flight_dm_events`, `if_aircraft_reengagement_logs`, `if_route_ready_dm_events`, `if_live_flight_dm_trackers`), each with slightly different column names (`sent_at` vs `created_at`, `discord_user_id` vs `if_user_id`).
- **After:** **1 single query** on `if_dm_events` shows **every** automated Live DM Ahmed received today, in chronological order!

```sql
SELECT event_type, registration, delivery_status, created_at
FROM if_dm_events
WHERE discord_user_id = %s
ORDER BY created_at DESC;
```

---

### Example 6: Aircraft Has No Routes Left & Needs a Status Label

- **Today:** Two tiny tables both using `aircraft_id` as the primary key:
  - `if_aircraft_status_logs` (51 rows) → `status_text`
  - `if_aircraft_route_availability` (52 rows) → `has_active_routes`, `alert_sent`
- **After:** **1 single table (`if_aircraft_alerts`, ~50 rows):**

| aircraft_id | registration | status_text | has_active_routes | route_alert_sent | updated_at |
| :--- | :--- | :--- | :---: | :---: | :--- |
| `c1f1076b-...` | `A7-APC` | `Parked at OTHH` | `1` | `0` | `2026-12-25 16:00` |
| `9b2a1122-...` | `A7-ADS` | `No open routes` | `0` | `1` | `2026-12-25 15:45` |

---

## 7. Small Prerequisite Needed in OryxGate

Before Oryxie can fully stop computing airport lookups locally:

- On OryxGate branch `origin/feat/takeoff-stopped-monitor-support` (commit `e1274bf`), **all 5 planned fixes are already implemented**, including:
  - Shared MySQL pool in `app/main.py` lifespan
  - `is_hangared`, `is_parked`, `v3_state`, `position_updated_at`, and `nearest_airport_icao` fields on `LiveAircraftState`
  - `STOPPED` event emission & remembered last multiplayer `(session_id, flight_id)`
  - Full schedule timestamps (`is_timeless`, `scheduled_departure_utc`, `actual_departure_utc`, `actual_arrival_utc`, `updated_at`) sorted by `(aircraft_id, sequence)`
  - `GET /api/v1/fleet/aircraft/{registration_or_id}/flights` (60s cache)
- **One tiny gap left in `e1274bf`:** `app/api/v1/fleet.py` does not yet load airport coordinates or pass `airport_coords` into `fuse_fleet()`, so `nearest_airport_icao` will always return `null` until that is wired in.
- **Step needed:** Merge `feat/takeoff-stopped-monitor-support` to OryxGate `main` and wire `airport_coords` if you want `nearest_airport_icao` computed once centrally in OryxGate.

---

## 8. Impact on `OryxOps` (5 Files) & Cross-Repo Decisions

We audited **`OryxOps`** (`dev` branch + `TASK-6.x` / `TASK-7.x` branches, backend code, and all `.md` docs) so the CEO has the full picture across all 3 repos (**OryxGate + Oryxie + OryxOps**).

### Good News First
- `OryxOps` does **not** touch 7 of the 9 `if_*` tables (`if_stopped_flight_dm_events`, `if_aircraft_reengagement_logs`, `if_route_ready_dm_events`, `if_live_flight_dm_trackers`, `if_route_ready_schedule_state`, `if_aircraft_status_logs`, `if_aircraft_route_availability`).
- `OryxOps`' `cargo_v2_*` (10 tables) live in a **separate sandbox DB** (`CA_DATABASE_URL`), completely unaffected.
- `OryxOps` heavily uses the 19 `live_*` tables — confirming none of those should be touched.

### What Changes in `OryxOps`
Instead of keeping direct SQLAlchemy access to `if_stopped_flight_incidents` and `if_ground_takeoff_monitor_state` (and running its own `guards.py` cron loop), `OryxOps` simply **reads and triggers actions through `OryxGate`**. The only 5 files affected:

| `OryxOps` File | Branch / Status | Change Needed |
| :--- | :--- | :--- |
| `backend/app/models/guard_alert.py` | On `dev` | Remove `StoppedFlightIncident` + `GroundTakeoffMonitorState` DB models (replace with API response schema from `OryxGate`) |
| `backend/app/services/guards.py` | On `dev` (PR #99) | Remove duplicate enforcement loop; read active monitors from `OryxGate` `/monitors` |
| `backend/app/services/dispatch.py` | On `dev` (PR #105) | Remove `_store_takeoff_deadline()`; `OryxGate` `POST /claim` starts the takeoff timer automatically |
| `backend/app/services/assignment.py` | On `dev` | Remove `close_takeoff_monitors()`; `OryxGate` `POST /release` closes it automatically |
| `backend/app/api/guards.py` | Unmerged `origin/83-task-68` | Proxy remind/force-release actions through `OryxGate` |
| `backend/tests/test_guards.py`, `test_takeoff_guard.py`, `test_guards_api.py` | On `dev` / `TASK-6.8` | Update mocks to call `OryxGate` instead of direct `if_*` SQL |

> [!WARNING]
> **Do NOT rename/drop `one_hour_sent`..`four_hour_sent` in MySQL until `OryxOps` stops querying `if_stopped_flight_incidents`!**  
> SQLAlchemy `select(StoppedFlightIncident)` selects every declared column in `guard_alert.py` — renaming them early would trigger MySQL `Unknown column` (`1054`) crashes in `OryxOps`.

### Infinite Flight 24-Hour **Flight Lock** (v26.6) — Important Note
- **What it is:** In IF **26.6**, if a pilot flies **20+ minutes** on a **non-scheduled** flight, leaves it on **AP+**, and toggles *Lock flight*, IF locks it for **24 hours** (default, up to 2 crew members allowed back).
- **Can admins override it?** **Yes — manually** on the IF Live website (Owners/Admins can remove locks, take over, or change/disable the org-wide lock duration in Organization Settings).
- **Can `OryxGate` auto-unlock it via PublicApi v3?** **No, not right now.** PublicApi v3 (`live-api-v3.txt`) has **no dedicated Flight Lock unlock/override endpoint** — only `PUT` / `DELETE /live/schedules/{scheduleId}/crew/{userId}`.
- **Impact on our VA:** Scheduled flights continue working normally via PublicApi v3 (which `OryxGate` already uses).

### Why Centralizing in `OryxGate` Fixes All 3 Conflicts Automatically

| Conflict Today | `Oryxie` | `OryxOps` | Fixed by `OryxGate`-Owned Design |
| :--- | :--- | :--- | :--- |
| **1. Stopped-flight behavior** | Manual `/announce-stopped-flight` + `Claim & Recover` | Auto-unassigns at `15m / 30m` | **1 auto-announce + `Claim & Recover` flow** in `OryxGate` (no waves, no 7h/8h/9h) |
| **2. `lifecycle` & `stopped_at_tod` filter** | Uses `monitoring` / etc. | Skips `stopped_at_tod == False` | **1 state machine** inside `OryxGate` |
| **3. Two competing background workers** | `StoppedFlightMonitor` + `TakeoffWindowMonitor` | `guards.py` loop | **1 worker** inside `OryxGate` only |

*(Note: `OryxGate` currently runs 1 worker on a small VPS shared with `app/identity/` SSO. The extra DB timer loop is only a few queries per minute, so load is minimal; restarts briefly pause both.)*

---

## 9. Safe Rollout Plan (Zero Data Loss, Zero Downtime)

> [!IMPORTANT]
> **Permission Rule (`AGENTS.md`):** Oryxie and AI coding agents **never** run `CREATE`, `ALTER`, or `DELETE` SQL statements. Every database schema change below must be approved and executed manually by the **CEO**.

1. **Step 1 — Merge & Verify OryxGate `e1274bf`:** Confirm `/fleet/live`, `/fleet/events`, and `/fleet/aircraft/{id}/flights` work in production (plus wire `airport_coords` for `nearest_airport_icao`).
2. **Step 2 — CEO Sign-Off:** Confirm the 3-table schema and auto-announce stopped-flight flow (Section 10).
3. **Step 3 — CEO Creates New Empty Tables:** `if_schedule_monitor_state`, `if_aircraft_alerts`, and `if_dm_events` (old tables stay untouched for now).
4. **Step 4 — Copy Existing Active Rows (CEO or migration script):** Backfill active timers/incidents and recent DM history so no pilot gets re-DMed or loses their cooldown.
5. **Step 5 — Build Monitor Engine in `OryxGate`:** Add the single timer/unassign worker + REST endpoints (`/monitors`, `/alerts`, `/monitors/{id}/ack`, `/monitors/{id}/release`), following `OryxGate`'s SDD flow (docs → tests → code).
6. **Step 6 — Switch `Oryxie` & `OryxOps`:**
   - `Oryxie`: keep only `if_dm_events`, remove local guard math & unassign loops, read/ack through `OryxGate`.
   - `OryxOps`: remove all `if_*` SQL and `guards.py` loop (5 files above), read/fire actions through `OryxGate`.
7. **Step 7 — Archive, Don't Immediately Delete:** Once stable for 1–2 weeks, CEO renames old tables (e.g. `*_old_2026`) before ever dropping them.

---

## 10. Decisions Needed from the CEO

Only **4 quick approvals** are needed to start:

- [ ] **Approve `OryxGate`-Owned Architecture (9 → 3 tables):**
  - `OryxGate` owns & updates **`if_schedule_monitor_state`** and **`if_aircraft_alerts`** + runs the **only** timer/unassign worker.
  - `Oryxie` owns & updates **`if_dm_events`** only (Discord DMs, delivery status, retries, alert `message_id`s).
  - `OryxOps` touches **zero `if_*` tables** (calls `OryxGate` REST API only).
  - Retire **`if_route_ready_schedule_state`** (2,295 rows) once `/fleet/events` is live.
- [x] **Stopped-Flight Flow Confirmed:** Same `🛑 Stopped Flight Recovery · {REG}` + **`✈️ Claim & Recover`** flow as current `cogs/stopped_flight_monitor.py`, posted **automatically after 6 hours stopped** when `OryxGate` detects `STOPPED` / `STOPPED_TOD` (no Wave 1/2/3 DMs, no 7h/8h/9h escalation; tracked in [`OryxGate#117`](https://github.com/Qatari-Virtual/OryxGate/issues/117) & [`Oryxie#335`](https://github.com/Qatari-Virtual/Oryxie/issues/335)).
- [x] **Skip Backfilling Old `if_live_flight_dm_trackers` (681 rows):** Confirmed — future live-tracker DMs use `if_dm_events` (`event_type='live_tracker'`).
- [ ] **Confirm `airport_coords` wiring in `OryxGate` `fleet.py`:** *(Recommended yes so `nearest_airport_icao` is computed centrally once.)*

*(IF 26.6 Flight Lock setting note: review org-wide default lock duration in Infinite Flight Live Organization Settings, since PublicApi v3 has no auto-unlock endpoint yet.)*

---

## 11. Quick FAQ (For Non-Technical Teammates)

**Q: Will pilots lose any flight hours, PIREPs, ranks, or coins?**  
No. Those live in completely separate tables (`pilots`, `pireps`, `ranks`, `live_currency`, etc.). This cleanup **only** touches internal reminder/timer notes (`if_*`).

**Q: Will the website (`OryxOps` / `CrewCenter` / Live Radar) break?**  
- **`live_*` & `cargo_v2_*`:** Zero changes, never touched.
- **`OryxOps` backend:** Still under development — removing 5 small direct-DB guard files and calling `OryxGate` makes it cleaner and permanently removes duplicate logic.

**Q: Will we lose history of old stopped-flight incidents or re-engagement DMs?**  
No. Before retiring old tables, we copy history into `if_dm_events` (or keep the old tables renamed as backups for 1–2 weeks).

**Q: Will this slow down `OryxGate` or the bot?**  
No. The single timer loop is only a few small queries per minute, and both `Oryxie` and `OryxOps` get faster because they stop running duplicate polling loops and drop the 2,295-row `if_route_ready_schedule_state` table.

**Q: Can our system override Infinite Flight's new 24-hour Flight Lock?**  
Not via API yet — PublicApi v3 has no unlock endpoint (only manual Owner/Admin override on the IF Live website). Normal scheduled flights continue working via PublicApi v3 crew endpoints.

**Q: Who actually changes the MySQL database?**  
Only the **CEO** runs `CREATE` / `ALTER` / `DROP` queries, per `AGENTS.md`. Services only read/write normal rows inside tables the CEO creates.
