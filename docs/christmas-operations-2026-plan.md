# 🎄 QRV Christmas Operations 2026 — Master Handoff & Implementation Plan

> **Target Branch:** `dev`  
> **Current State:**  
> - MySQL table `christmas_dispatches` is **created and live** in production/dev DB.  
> - Phase 1 is **feature-complete** and updated with the **3-Class Ticket System**, **Mockup 3 ("Departure Board") Live Board**, **`📝 PIREPs` button + IF PublicApi v3 flow** (in channel `1578097344463896636`), **`📖 Guide` button**, **`3x` Lift / `2x` Non-Lift multipliers**, **`v4` 3-class `1920×750` Reward Ticket PNGs** (direct text + PNG DMs), **DM dispatch briefings** (`request_flight_cog` format), and **hangar-aware targeted `OTHH` aircraft lookup**.

---

## 1. Confirmed Decisions & Operational Rules (Current)

| Item | Final Decision |
| :--- | :--- |
| **Central Hub & Target** | Central hub **`OTHH`** (Hamad International), **5,000 PAX** goal (`East Collection → OTHH → West Distribution`) |
| **West 90% Eligibility Rule** | West dispatch allowed only if `(othh_pool - othh_reserved) >= ceil(0.90 * capacity)` |
| **Max Active Dispatches / Pilot** | **3** concurrent dispatches per pilot (`max_active_dispatches_per_pilot = 3`) |
| **Fleet Eligibility** | **Qatar Airways passenger frames only** (exclude `A7-BFA` cargo, `A7BFC` retired, `B772`, and partner liveries in [`cogs/airline_hubs.py`](../cogs/airline_hubs.py)); includes both **parked** and **hangared (`HANGARED` / `is_fleet_active_slot=False`)** frames at `OTHH` |
| **Dispatch Flow Order** | **1. Select Frame parked or hangared at `OTHH` → 2. Select `EAST` or `WEST` → 3. Filter airports matching (`routes` + `route_aircraft` `OTHH → Dest`) ∩ (Selected East/West list) → 4. Optional Co-pilot → 5. Confirm & DM Briefing** (`SimBrief` + `FlightAware` + rules sent to Pilot & Co-pilot DMs) |
| **Pilot Responsibility Rule** | The dispatching pilot is responsible for bringing the aircraft back to `OTHH`; if unable to finish the return leg, they inform staff to reassign (`Claim Open Return Leg` button removed) |
| **Board & Ticket Update Timing** | **Updates only when the CrewCenter PIREP (`pirep_id`) is approved (`status = 1`)** by staff; credited pilot(s) then receive a **direct text DM + full-size `v4` Reward Ticket PNG** |
| **PIREP Filing (`📝 PIREPs` Button)** | **`/cpsc` removed** — pilots click **`📝 PIREPs`** on the Live Board, which starts a public, user-pinged flow in channel **`1578097344463896636`** using IF PublicApi v3 `fetch_aircraft_completed_flights` (latest 4 flights, `actualArrivalUtc` date, `UserSelect` Co-pilot selector, 8s timeout + v2/manual fallback) |
| **CrewCenter PIREP Payload** | `flightnum`: **`{registration} CHMS {dispatch_code} L{leg_number}`** (e.g., `A7-APC CHMS XMAS-0001 L1`), `aircraft_id`: **`11`**, `multi`: **per-pilot `3x` (`300000`) for active org Lift pilots, `2x` (`200000`) for Non-Lift pilots** |
| **3-Class Ticket Rewards & Cookie Rates** | **1 Ticket per PAX** on passenger-carrying legs (`East Leg 2`, `West Leg 1`); **0 Tickets** on empty ferry/return legs. Classified by total CrewCenter PIREP flight time (`pireps.flighttime / multi / 60`):<br>• 🥇 **First Class** (`>= 12:00` / `720+ min`): **`ChristmasTickets_First`** (**`3:1`** Cookies)<br>• 🥈 **Business Class** (`06:00–11:59` / `360–719 min`): **`ChristmasTickets_Business`** (**`2:1`** Cookies)<br>• 🥉 **Economy Class** (`< 06:00` / `< 360 min`): **`ChristmasTickets_Economy`** (**`1:1`** Cookies) |
| **Fresh Event Launch** | Queries strictly use the 3 new `ChristmasTickets_*` currencies under `event_name = "christmas_2026"`, ignoring legacy `ChristmasTickets` test rows |
| **Dual-Pilot / 50-50 Split** | Pre-booked co-pilot OR mid-flight `StoppedFlightMonitor` recovery splits **Tickets 50/50** and **VA flight hours 50/50** (odd `1` ticket goes to `pilot_id`) |
| **Takeoff Window & Schedule Priority** | Keep [`TakeoffWindowMonitor`](../cogs/takeoff_window_monitor.py) (`6h` at `OTHH`, `12h` at outstations); block frames with crewed normal schedules ahead; insert Christmas legs ahead of uncrewed schedules |
| **Channels** | Live Board: **`1575539152961798369`** • PIREPs Flow: **`1578097344463896636`** • Logs: `CANDY_LOGS_CHANNEL_ID` • Phase 2 Cookie Drops: `GENERAL_CHAT_CHANNEL_ID` |
| **Live Board Buttons** | `🛫 Dispatch Flight` · `📝 PIREPs` · `🎟️ My Tickets` · `📋 My Dispatches` · `📖 Guide` *(auto-chunked ephemeral guide)* |

---

## 2. Core Build Scope (Phase 1 vs. Phase 2)

### Phase 1 (Implemented & Verified)
1. **Live Operations Board (Mockup 3 — "Departure Board")** in channel `1575539152961798369` with 5 persistent buttons (`🛫 Dispatch Flight`, `📝 PIREPs`, `🎟️ My Tickets`, `📋 My Dispatches`, `📖 Guide`).
2. **Dispatcher (`🛫 Dispatch Flight`)**: Targeted 2-bulk-call + warm-snapshot `OTHH` lookup (supporting parked & hangared frames), 2-leg IF Live scheduling, and `request_flight_cog`-style DM briefings (`SimBrief` + `FlightAware` + rules).
3. **PIREP Flow (`📝 PIREPs` → Channel `1578097344463896636`)**: IF PublicApi v3 completed flights selector + `UserSelect` Co-pilot selector + `3x` Lift / `2x` Non-Lift CrewCenter submission.
4. **3-Class Ticket & `v4` PNG Rewards**: 2-min PIREP approval poller classifying flights (`First 3:1` / `Business 2:1` / `Economy 1:1`), crediting `ChristmasTickets_*`, and sending direct text + full-size `1920×750` `v4` Reward Ticket PNGs (bright yellow-gold First, QRV velvet burgundy Business, sapphire blue Economy, `Christmas Operation 2026` `.webp` banner, `APPROVED` stamp, no `"Capt."` prefix).

### Phase 2 (Deferred — Do Not Wire Yet)
- Ticket → Cookie exchange UI (`exchange_tickets_to_cookies(..., ticket_class=...)` helper ready in `ChristmasService` with `3:1` / `2:1` / `1:1` rates).
- Re-enabling [`cogs/special_events.py`](../cogs/special_events.py) (Cookie Dropper) & [`cogs/shop_cog.py`](../cogs/shop_cog.py) (Christmas Shop).

---

## 3. Fixed Airports & Qatar Airways Capacities

### East Collection Airports (`13`)
| ICAO | City | ICAO | City |
| :--- | :--- | :--- | :--- |
| `WSSS` | Singapore | `YMML` | Melbourne |
| `VTBS` | Bangkok | `YBBN` | Brisbane |
| `VTSP` | Phuket | `VABB` | Mumbai |
| `RJAA` | Tokyo Narita | `VIDP` | Delhi |
| `RKSI` | Seoul Incheon | `VOBL` | Bengaluru |
| `YSSY` | Sydney | `VHHH` | Hong Kong |
| | | `RPLL` | Manila |

### West Distribution Airports (`19`)
| ICAO | City | ICAO | City | ICAO | City |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `KJFK` | New York | `KORD` | Chicago | `EGLL` | London Heathrow |
| `KMIA` | Miami | `KIAD` | Washington Dulles | `LFPG` | Paris CDG |
| `KLAX` | Los Angeles | `KBOS` | Boston | `LEMD` | Madrid |
| `KSFO` | San Francisco | `CYUL` | Montreal | `LEBL` | Barcelona |
| `KIAH` | Houston | `CYYZ` | Toronto | `LIRF` | Rome |
| `KDFW` | Dallas/Fort Worth | `SKBO` | Bogotá | | |
| `KATL` | Atlanta | `SBGR` | São Paulo | | |

### Approved Fleet Capacities (Max QR Passenger Configuration)
Derived from Qatar Airways fleet data (`A321` confirmed at **`182`**; `B772`, `A7-BFA` cargo, `A7BFC` retired, and partner liveries excluded):

| ICAO | Aircraft | Max PAX | Eligible Frames (`assets/fleet_frames.json`) |
| :--- | :--- | :---: | :--- |
| `A388` | Airbus A380-800 | **517** | `A7-APC`, `A7-APD`, `A7-APE` |
| `B77W` | Boeing 777-300ER | **412** | `A7-BAE`, `A7-BAG`, `A7-BAF`, `A7-BAJ`, `A7-BAH`, `A7-BAA`, `A7-BAC`, `A7-BAI`, `A7-BAB` |
| `A35K` | Airbus A350-1000 | **395** | `A7-ANN`, `A7-ANG`, `A7-AOB`, `A7-AOA`, `A7-AOH` |
| `A333` | Airbus A330-300 | **305** | `A7-AED`, `A7-AEE` |
| `A359` | Airbus A350-900 | **283** | `A7-ALR`, `A7-DAC`, `A7-DAB`, `A7-DAA` |
| `B77L` | Boeing 777-200LR | **276** | `A7-BBA`, `A7-BBB` |
| `B788` / `B787` | Boeing 787-8 | **267** | `A7-BCA`, `A7-BCC`, `A7-BCB`, `A7-BCD` |
| `A21N` | Airbus A321neo | **236** | *(if QR frame added)* |
| `A321` | Airbus A321-200 | **182** | `A7-ADS` |
| `A320` | Airbus A320-200 | **144** | *(if QR frame added)* |

### Live Route DB Findings (Verified Against MySQL `routes` & `route_aircraft`)
- **Check outbound `OTHH → Dest` only** (do not require return route in `route_aircraft`, because `SKBO` has `OTHH → SKBO` `QR783` with `0` return rows in `route_aircraft`).
- **Expected empty matches (by design per user rule):**
  - `B77L` (`A7-BBA`, `A7-BBB`) only operates West (`KDFW`, `SKBO`, `SBGR`) → selecting `EAST` sends *"This aircraft does not operate to any selected Eastern airports for Christmas."*
  - `A333` (`A7-AED`, `A7-AEE`) and `A321` (`A7-ADS`) currently have `0` routes among these 30 airports in `route_aircraft` (and will display that message cleanly).
- **Important DB mapping gotcha:** In CrewCenter's `aircraft` table (`status = 1`):
  - `Boeing 787-8` (`id=3`) uses `icao = 'B787'` (while `fleet_frames.json` uses `'B788'`).
  - `Airbus A350-1000` has **two** rows (`id=323, icao='A35K'` and `id=331, icao='XXXX'`).
  - Therefore, match frames to `aircraft.id` via [`FleetService.match_aircraft_by_if_id`](../services/fleet_service.py#L43-L48) (`ifaircraftid` / `ifliveryid`) **and/or** normalized ICAO (`B788` ↔ `B787`) + Qatar Airways livery filter, rather than naive `icao = frame.icao` equality.

---

## 4. Database Schema & Model Notes

### Implemented Table: `christmas_dispatches` (15 Columns, Live in MySQL)
Two rows per dispatch (`leg_number = 1` and `leg_number = 2`) sharing `dispatch_code` (`XMAS-0001`):

| Column | Type | Notes |
| :--- | :--- | :--- |
| `id` | `BIGINT AUTO_INCREMENT PK` | Row ID |
| `dispatch_code` | `VARCHAR(24) NOT NULL` | Shared by Leg 1 & Leg 2 (`XMAS-0001`) |
| `event_name` | `VARCHAR(50) NOT NULL` | Default `'christmas_2026'` |
| `leg_number` | `TINYINT NOT NULL` | `1` or `2` (`UNIQUE(dispatch_code, leg_number)`) |
| `registration` | `VARCHAR(32) NOT NULL` | e.g. `A7-APC` |
| `origin_icao` | `VARCHAR(8) NOT NULL` | Leg 1: `OTHH`, Leg 2: Dest |
| `destination_icao` | `VARCHAR(8) NOT NULL` | Leg 1: Dest, Leg 2: `OTHH` |
| `schedule_id` | `VARCHAR(64) NOT NULL UNIQUE` | 1 IF Live schedule UUID per row |
| `pilot_id` | `INT NULL` | Takeoff / Captain on this leg (`NULL` if `OPEN`) |
| `copilot_id` | `INT NULL` | Co-pilot / landing pilot on this leg |
| `allocated_pax` | `INT NOT NULL DEFAULT 0` | `0` on empty leg; PAX on carrying leg (`origin='OTHH'` = West, `destination='OTHH'` = East) |
| `status` | `VARCHAR(24) NOT NULL` | `DISPATCHED`, `OPEN`, `ARRIVED`, `CANCELLED` |
| `pax_credited` | `TINYINT(1) NOT NULL DEFAULT 0` | `1` only after PIREP is approved (`status = 1`) and pool/tickets credited |
| `pirep_id` | `INT NULL` | CrewCenter `pireps.id` linked by `/cpsc` |
| `created_at` | `DATETIME NOT NULL` | Dispatch timestamp |

### ⚠️ Important Model Adjustment for Decision #2 (PIREP-Gated Updates)
In [`database/christmas_model.py`](../database/christmas_model.py), `get_pool_summary()` currently counts `reserved` where `status IN ('DISPATCHED', 'OPEN') AND pax_credited = 0`.
Because the Live Board & pool now wait until **CrewCenter PIREP approval (`status = 1`)**:
- When a leg lands in IF Live (`ARRIVED = 11`) **before** the PIREP is approved, its reservation **must remain locked** (`pax_credited = 0`) so Doha isn't double-booked while the PIREP is pending!
- Either:
  1. Update `get_pool_summary()` in [`ChristmasModel`](../database/christmas_model.py#L220-L243) so `east_reserved` / `west_reserved` checks `status != 'CANCELLED' AND pax_credited = 0` (covering `DISPATCHED`, `OPEN`, and `ARRIVED` while `pirep` is still pending!), **OR**
  2. Keep `christmas_dispatches.status` as `DISPATCHED` (or `PIREP_PENDING`) until the CrewCenter PIREP reaches `status = 1`, then call `mark_leg_arrived()` + `claim_pax_credit()` together.
*(Option 1: `status != 'CANCELLED' AND pax_credited = 0` is cleaner because `christmas_dispatches.status` can still reflect `ARRIVED` once the plane physically lands while `pax_credited = 0` keeps the PAX reserved until staff approve the PIREP!)*

### Reused Tables (Zero Alterations)
- **`event_transactions`** ([`EventTransactionModel`](../database/event_transaction_model.py)):
  - Add strict `event_name = 'christmas_2026'` methods (`get_strict_balance`, `get_strict_top_holders`) so 2025 Cookie rows never leak into 2026 balances.
  - Currencies: `ChristmasTickets` (Phase 1) and `Cookies` (Phase 2).
- **`pireps`**, **`pilots`**, **`routes`**, **`route_aircraft`**, **`aircraft`**.

---

## 5. Exact Dispatch & Boarding Pass Flow

1. **Pilot clicks `🛫 Dispatch Flight`** on the Live Operations Board (Channel `1575539152961798369`).
2. **Pilot Validation:**
   - Look up pilot via `PilotsModel.get_pilot_by_discord_id` (`pilot_id`, `ifuserid`, `callsign`).
   - Check active Christmas dispatches for this pilot `< 2` (count distinct active `dispatch_code`s where `pilot_id` or `copilot_id` is assigned) and check IF Live global `booked_aircraft_ids` if desired.
3. **Step 1 — Select Frame (Parked at `OTHH`):**
   - Call `LiveFleetService.get_live_fleet()`.
   - Filter to **Qatar Airways passenger frames** (`assets/fleet_frames.json` minus `A7-BFA`, `A7BFC`, and partner frames) where:
     - `is_on_ground` / `is_parked` is `True` and distance to `OTHH` is `<= 10 NM`.
     - No active `christmas_dispatches` lock on that `registration`.
     - No crewed non-terminal normal IF Live schedules ahead of it.
   - Show ephemeral dropdown with registration + model + seat capacity (e.g. `A7-APC · Airbus A380-800 · 517 PAX`).
4. **Step 2 — Select Operation (`🟢 East Collection` or `🔵 West Distribution`):**
   - Check pool summary (`ChristmasModel.get_pool_summary(5000)`):
     - **If `WEST`:** Check `othh_available >= ceil(0.90 * capacity)`. If failed, reject immediately with current `othh_available` vs required minimum and recommend `East Collection`. Otherwise `allocated_pax = min(capacity, othh_available)`.
     - **If `EAST`:** Check `east_available > 0`. Otherwise reject (`Target reached / all remaining East PAX already dispatched`). `allocated_pax = min(capacity, east_available)`.
5. **Step 3 — Route Database Intersection:**
   - Query `routes` + `route_aircraft` for `r.dep = 'OTHH'` matching the selected aircraft and intersecting with `EAST_AIRPORTS` (13) or `WEST_AIRPORTS` (19).
   - **If empty:** Send ephemeral error (e.g. *"❌ `A7-BBA` (`B77L`) does not operate to any designated Eastern Christmas airports in our route database."*).
   - Otherwise, let pilot select destination airport from the matched options (plus optional **Set Co-pilot** button/modal).
6. **Step 4 — Atomic Creation & Option B Delivery:**
   - Acquire `asyncio.Lock` → re-verify pool & frame availability → create Leg 1 (`OTHH → Dest`) and Leg 2 (`Dest → OTHH`) via `IFLiveClient.create_schedule()` + `assign_crew()` (+ OryxGate schedule reorder ahead of uncrewed schedules) → call `ChristmasModel.create_dispatch_pair()`. (If IF Live fails, delete partial schedule and abort.)
   - Dispatch & Open Return claims return text briefing + SimBrief dispatch links (`SimBriefService`) + `/cpsc` reminder (no PNG generated at dispatch). Upon `/cpsc` PIREP approval (`status = 1`), `BoardingPassService.render_boarding_pass()` renders per-pilot **v7 `1920 × 750` PIREP-Approved Reward Ticket PNGs** (`APPROVED` stamp + `+TICKETS` reward pill) via `asyncio.to_thread` and sends them via Discord DM.

---

## 6. `/cpsc` Flow & Finalized PIREP Specification

### How `/cpsc` Will Work
1. Pilot lands a Christmas leg (`Leg 1` or `Leg 2`) and runs `/cpsc` (optional `copilot` parameter, or pre-filled from `christmas_dispatches.copilot_id` / `StoppedFlightMonitor` recovery).
2. Bot lists the pilot's active/landed Christmas legs that don't have a `pirep_id` yet (`pirep_id IS NULL`), and fetches recent flights from Infinite Flight API (`PirepFilingService.fetch_if_flights`) matching `(origin_icao, destination_icao)` to auto-detect duration.
3. Pilot confirms → bot applies the fixed Christmas multiplier (**`3x` / `300000`**, configurable via `pirep_multiplier` with zero IF Live v3 lift lookups) and submits to CrewCenter via `CrewCenterAPIManager.submit_pirep()` (`POST /pireps`, `aircraft_id = 11`, `flightnum = "{reg} CHMS {dispatch_code} L{leg}"`, `status = 0` Pending) — splitting hours 50/50 if dual-pilot (calling `submit_pirep` once per pilot like `submit_fleet_pirep`).
4. **Linking `pirep_id` (Option A):** Since `CrewCenterAPIManager.submit_pirep()` typically returns `{"status": 0, "result": null}`, right after `POST /pireps` succeeds, query `SELECT id FROM pireps WHERE pilotid = %s AND flightnum = %s AND departure = %s AND arrival = %s ORDER BY id DESC LIMIT 1` for `pilot_id` and save via `ChristmasModel.link_pirep(schedule_id, pirep_id)`.
5. **Approval Poller (in 2-min background loop):**
   - Query `christmas_dispatches` where `pirep_id IS NOT NULL AND pax_credited = 0 AND status != 'CANCELLED'`.
   - Check `pireps.status` for `pirep_id`:
     - **If `status == 1` (Approved):**
       - Call `ChristmasModel.mark_leg_arrived(schedule_id)` + (if `allocated_pax > 0`) `ChristmasModel.claim_pax_credit(schedule_id)`.
       - Award `allocated_pax` `ChristmasTickets` in `event_transactions` (`100%` to `pilot_id`, or `50/50` split with `ceil` to `pilot_id` and `floor` to `copilot_id`).
       - Log to `CANDY_LOGS_CHANNEL_ID`, edit the pinned Live Operations Board (`1575539152961798369`), and DM each credited pilot their v7 PIREP-Approved Reward Ticket PNG + Ticket balance notice (handling `discord.Forbidden` / closed DMs gracefully).
     - **If `status == 2` (Rejected):**
       - Clear `pirep_id = NULL` on that leg (so pilot can fix & re-run `/cpsc`) and notify pilot/log.

### Finalized `/cpsc` PIREP Spec & Codebase Notes
1. **`flightnum` Format:** **`{registration} CHMS {dispatch_code} L{leg_number}`** — e.g. **`A7-APC CHMS XMAS-0001 L1`** / **`A7-APC CHMS XMAS-0001 L2`**.
   - `pireps.flightnum` is `TEXT` (no DB length limit), and ~24 chars stays well within Discord's 100-char `custom_id` / thread-title limits.
   - Contains **no `:`** (required by [`PirepRetryView`](../cogs/pirep_validator.py#L40-L53) `.split(":")`) and **no `,`** (required by [`validate_flight_number()`](../services/pirep_validation_service.py#L866-L874)).
   - Including `L1`/`L2` keeps outbound and return legs immediately distinguishable in CrewCenter, Discord validation threads, and SQL lookups.
2. **`aircraft_id = 11`:** Matches [`PirepFilingService.submit_fleet_pirep()`](../services/pirep_filing_service.py#L556-L635) so pilots of any VA rank can fly eligible Qatar Airways passenger frames without CrewCenter rank-lock rejections.
3. **Multiplier (`multi`):** Fixed **`3x` (`300000`)** on every Christmas flight via `ChristmasService.get_christmas_multiplier()` + `assets/christmas_2026_config.json` (`pirep_multiplier: "300000"`, `pirep_multiplier_label: "3x"`), with zero IF Live v3 org-members API calls.
4. **Dual-Pilot Crediting (`Option A`):** No schema change needed on `christmas_dispatches` (`pirep_id` stays a single column tracking `pilot_id`'s PIREP). When staff approve `pilot_id`'s linked PIREP (`status = 1`), the leg's PAX pool update and 50/50 Ticket payout trigger automatically; Pilot 2's separate PIREP still flows through CrewCenter independently for their 50% VA flight hours. *(Note: `/cpsc` should guard that `pilot_id` exists whenever `copilot_id` is present, or link whichever pilot's PIREP is submitted first if an edge case ever lacks `pilot_id`.)*
5. **Safety warning for Phase 2 (`cogs/special_events.py`):** [`get_cookie_multiplier()`](../cogs/special_events.py#L26-L35) checks `if "CHMS" in normalized:`. Keep `SpecialEventsCog.pirep_checker` **disabled** permanently so putting `CHMS` in `/cpsc` flight numbers never triggers legacy 2025 per-minute Cookie payouts!
6. **Route validator note (`cogs/pirep_validator.py` / `services/pirep_validation_service.py`):** `check_route_database()` checks `pirep['flightnum']` against `routes.fltnum` (`QR...`), so add clean Christmas recognition (`CHMS XMAS-XXXX L1/L2` verified against `christmas_dispatches`) in `PirepValidationService` during implementation.

---

## 7. Background Sync & Edge-Case Handling (2-Min `@tasks.loop`)

1. **IF Live `ARRIVED` (`11`) & Mid-Flight Crew Recovery:**
   - When IF Live marks a tracked leg `ARRIVED` (`11`), check IF Live `schedule.crew` and `if_stopped_flight_incidents` (`StoppedFlightMonitor`) to detect if a second pilot recovered/landed the leg, and persist `copilot_id` via `ChristmasModel.mark_leg_arrived(schedule_id, copilot_id=...)` (keeping `pax_credited = 0` until `/cpsc` PIREP `status = 1`!).
2. **Ground Unassignment / `TakeoffWindowMonitor` Timeout:**
   - If a leg loses its crew on IF Live before departing (`actual_departure_utc` is empty):
     - **If Leg 1 never departed:** Delete both schedules on IF Live (`delete_schedule`) and call `ChristmasModel.mark_dispatch_cancelled(dispatch_code)` → frees reserved PAX immediately.
     - **If Leg 1 already departed/arrived and Leg 2 lost crew:** Keep Leg 2 on IF Live and call `ChristmasModel.reopen_leg(leg2_schedule_id)` (`status = 'OPEN'`) so another pilot can claim the return flight via the Live Board's **`🔄 Claim Open Return Leg`** button.
3. **PIREP Approval Poller:**
   - Polls `pireps.status` for any linked `pirep_id` with `pax_credited = 0` and triggers `claim_pax_credit()` + Ticket payout + Live Board refresh on `status = 1`.

---

## 8. Implementation Checklist for Next Session

- [x] Finalize `/cpsc` `flightnum` format (`A7-APC CHMS XMAS-0001 L1` / `L2`), `aircraft_id` (`11`), multiplier (auto-detect `1.5x`/`2x` via IF Live active lifts, swappable for new multiplier later), and dual-pilot credit timing (`Option A`).
- [x] Update `ChristmasModel.get_pool_summary()` in [`database/christmas_model.py`](../database/christmas_model.py) so `reserved` checks `status != 'CANCELLED' AND pax_credited = 0`.
- [x] Update [`database/event_transaction_model.py`](../database/event_transaction_model.py) with strict `event_name` isolation (`christmas_2026`).
- [x] Create `assets/christmas_2026_config.json` with all 13 East + 19 West airports, capacities, channel `1575539152961798369`, and branding placeholders.
- [x] Create `services/christmas_service.py` (dispatch, route intersection, 90% gate, IF Live 2-leg booking, `/cpsc` submission & approval sync, Ticket awards + 50/50 split, stubbed `exchange_tickets_to_cookies`).
- [x] Create `services/boarding_pass_service.py` & migrate finalized v7 `1920x750` Option B PIREP-Approved Reward Ticket PNG renderer (`cogs/xmas_bp_preview_cog.py` kept locally).
- [x] Create `cogs/christmas_operations.py` (Live Board + persistent buttons, `/cpsc`, `/xmas-admin`, 2-min sync loop, Option B DM-on-approval Reward Ticket delivery).
- [x] Add Christmas flight recognition (`CHMS XMAS-XXXX L1/L2` verified against `christmas_dispatches`) in [`services/pirep_validation_service.py`](../services/pirep_validation_service.py).
- [x] Wire into [`bot.py`](../bot.py) (`setup_hook` + `extensions` tuple).
- [ ] User verifies end-to-end on test bot (no new test files created per user request).

---

## 9. Progress & Execution Log

> **Rule:** Every session working on Christmas Operations 2026 must append completed tasks, files touched, test outcomes, and next steps here (and check off Section 8 items) so a new conversation always has full history.

### Session 1 — Planning & `/cpsc` Specification Finalized (2026-11-26)
- **Already in repo before Session 1:**
  - Live MySQL table `christmas_dispatches` created.
  - [`database/christmas_model.py`](../database/christmas_model.py) (`ChristmasModel`) implemented (note: `get_pool_summary()` still needs the `status != 'CANCELLED' AND pax_credited = 0` update in Section 8).
- **Decisions finalized in Session 1:**
  - `/cpsc` `flightnum` format: **`{registration} CHMS {dispatch_code} L{leg_number}`** (e.g., `A7-APC CHMS XMAS-0001 L1` / `L2`) — avoids `:` (breaks `PirepRetryView` `custom_id` `.split(":")`) and `,` (breaks `validate_flight_number()`).
  - CrewCenter `aircraft_id`: **`11`** (matching `submit_fleet_pirep`, prevents rank-lock rejection).
  - CrewCenter `multi`: **Auto-detected per pilot** (`150000` = `1.5x` / `200000` = `2x` via IF Live active lifts, isolated behind helper/config so a custom Christmas multiplier can replace it later).
  - Dual-pilot crediting: **Option A** (keep single `pirep_id INT NULL` linking `pilot_id`'s PIREP; once `status = 1`, mark arrived, credit PAX pool, and split `ChristmasTickets` 50/50).
  - Persistent progress-logging rule added to [`AGENTS.md`](../AGENTS.md) (Rule 6).
- **Files modified in Session 1:** [`docs/christmas-operations-2026-plan.md`](./christmas-operations-2026-plan.md), [`AGENTS.md`](../AGENTS.md).
- **Phase 1 code status:** Not started yet — ready for next session to implement Section 8 checklist items (`ChristmasModel.get_pool_summary()` fix, `EventTransactionModel` strict methods, config JSON, `ChristmasService`, `BoardingPassService`, `ChristmasOperationsCog`, validator recognition, `bot.py` wiring, and `pytest` tests).

### Session 2 — Phase 1 Core Implementation (2026-11-26)
- **Files created:**
  - [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json): 13 East + 19 West airports, QR passenger capacities (`A388`=517 down to `A320`=144), `B787`↔`B788` alias, `live_board_channel_id = 1575539152961798369`, `pirep_aircraft_id = 11`, `multiplier_override = null`, and `ui_branding` placeholders (including `boarding_pass` palette).
  - [`services/boarding_pass_service.py`](../services/boarding_pass_service.py) (`BoardingPassService.render_boarding_pass`): async wrapper running Pillow `_render_sync` via `asyncio.to_thread` to render PNG boarding passes (kept cleanly decoupled so the boarding-pass design session can refine graphics/layout without changing callers).
  - [`services/christmas_service.py`](../services/christmas_service.py) (`ChristmasService`): QR passenger frame eligibility (excluding `A7BFA`/`A7-BFA`, `A7BFC`, partner liveries, `B772`, and non-`A7` frames without Qatar livery), `OTHH` 10 NM parking + uncrewed-schedule checks, West 90% gate (`ceil(0.90 * capacity)`), DB aircraft ID resolution (`B788`↔`B787`, `A35K` rows `323` & `331`), atomic 2-leg IF Live schedule creation + `reorder_schedules` + `assign_crew` with rollback on failure, Open Return Leg claiming, `/cpsc` auto-duration + dual-pilot 50/50 split + auto-lift multiplier + Option A `pirep_id` linking, 2-min sync (`ARRIVED` + `StoppedFlightModel` recovery detection, pre-takeoff Leg 1 cancel / Leg 2 reopen, PIREP approval & rejection polling, atomic `ChristmasTickets` payout), and Phase 2 `exchange_tickets_to_cookies` stub.
  - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py) (`ChristmasOperationsCog`, `ChristmasLiveBoardView`, dispatch views, `CpscConfirmView`, `/cpsc`, `/xmas-admin`): Live Operations Board pinned embed + 4 persistent buttons, 4-step ephemeral dispatch UI + co-pilot modal, `/cpsc` filing UI + manual HH:MM fallback modal, `/xmas-admin` commands (`refresh_board`, `status`, `sync_now`, `cancel_dispatch`, `adjust_tickets`), and 2-min `@tasks.loop` with `ensure_table()` and `CANDY_LOGS_CHANNEL_ID` logging.
- **Files modified:**
  - [`database/christmas_model.py`](../database/christmas_model.py): Updated `get_pool_summary()` to reserve `status != 'CANCELLED' AND pax_credited = 0` (covering `ARRIVED` pending PIREP approval); added `count_active_dispatches_for_pilot`, `get_active_dispatches_for_pilot`, `get_unfiled_legs_for_pilot`, `get_pending_pirep_legs`, `mark_empty_leg_processed`, `clear_pirep_link`, `update_leg_copilot`, `set_leg_pilot_if_missing`, `get_leg_by_dispatch_and_number`, and `get_board_stats`.
  - [`database/event_transaction_model.py`](../database/event_transaction_model.py): Added strict `event_name` + `currency_name` isolated methods (`get_strict_balance`, `get_strict_top_holders`, `check_strict_duplicate`, `add_strict_transaction`, `get_strict_records`).
  - [`database/pilots_model.py`](../database/pilots_model.py): Added `get_active_pilot_by_ifuserid`.
  - [`database/pireps_model.py`](../database/pireps_model.py): Added `find_latest_pirep_id` and `get_pireps_statuses`.
  - [`database/routes_model.py`](../database/routes_model.py): Added `find_routes_from_origin_to_destinations_for_aircraft`.
  - [`services/pirep_validation_service.py`](../services/pirep_validation_service.py): Added `_is_valid_christmas_flight` recognition in `check_route_database` and `check_route_exists` for `{reg} CHMS {dispatch_code} L{1|2}` verified against `christmas_dispatches`.
  - [`bot.py`](../bot.py): Instantiated `christmas_model`, `boarding_pass_service`, and `christmas_service` in `setup_hook()`, and added `"cogs.christmas_operations"` to `extensions`.
- **Notes & Verification Status:**
  - Temporary test file `tests/test_christmas_operations.py` was removed per user request (`don't make test files please`).
  - `py -m py_compile` passed (exit code `0`) across all 10 Phase 1 modules.
  - `py -3.12` import & config JSON check passed (`OK`, 13 East + 19 West airports).
  - Inline `py -3.12` Phase 1 smoke check passed (`SMOKE_OK 56819` PNG bytes rendered + formatting/eligibility/split assertions).
  - Existing pytest suite (`py -3.12 -m pytest --ignore=tests/test_live_fleet_integration.py`) passed: **151 passed** (excluded `tests/test_live_fleet_integration.py` which calls the live Infinite Flight API and hit an upstream HTTP 429 rate limit during an earlier run).
  - **Pending:** Live test-bot end-to-end verification and migrating the approved Boarding Pass visual design from Session 3's [`cogs/xmas_bp_preview_cog.py`](../cogs/xmas_bp_preview_cog.py) into [`services/boarding_pass_service.py`](../services/boarding_pass_service.py).

### Session 3 — Boarding Pass Visual Design & Test Harness (2026-11-26 & 2026-11-27)

> Scope: Design-only session. Focus: Boarding Pass PNG graphics and live preview test cog.

- **Design decisions updated per pilot review:**
  - **Resolution:** Full HD **1920 × 720 px** crisp single-card layout (no blur/compression).
  - **Single Leg format:** Single flight leg per boarding pass (`Origin ➔ Destination`) instead of a 2-leg summary.
  - **Fields included:**
    - Header: White Qatar Virtual logo + `CHRISTMAS OPERATIONS 2026` + `XMAS-XXXX` dispatch code.
    - Route: Origin & Destination (City + big ICAO) + route database flight number (e.g. `QR818`).
    - Lower info columns: Aircraft & Registration (`A7-APC` / `Airbus A380-800`), Passengers (`517 PAX`), Date (`27 NOV 2026`), and Flight Crew (`CPT ...` + optional `F/O ...` if co-pilot assigned).
    - Footer: Simulation disclaimer.
  - **Fields dropped per user direction:** No tear-off stub, no barcodes/QR codes, no operation badges (East/West), no ticket reward numbers, no pilot ranks, no departure window timestamps.
  - **Discord delivery:** Sent as a clean, raw image attachment with markdown text (no embed box).
  - **Desktop test runner:** Created `Run_Test_Bot.bat` on Desktop for one-click testbot launch.
- **Files created/modified:**
  - [`cogs/xmas_bp_preview_cog.py`](../cogs/xmas_bp_preview_cog.py): Redesigned to 1920x720 HD single-leg layout with `/preview_boarding_pass` and `/preview_boarding_pass_duo`.
  - `C:\Users\giann\OneDrive\Desktop\Run_Test_Bot.bat`: Created for easy local launching.
- **Verification:**
  - Offline test render succeeded (`test_hd_bp.png`).
- **Next step:** Run `Run_Test_Bot.bat`, test in Discord, and confirm any further graphic tweaks.

### Session 4 — Reference-Matched Luxury Boarding Pass v5.1 (2026-11-27)

> Scope: Visual polish in `cogs/xmas_bp_preview_cog.py` to match the pilot-supplied festive reference design at HD resolution before migrating to `services/boarding_pass_service.py`.

- **Visual & Layout Refinements:**
  - **Canvas:** HD **1920 × 750 px RGBA** with 2x supersampled anti-aliased rounded corners (`CORNER_R = 28`) and dashed gold perforation at `STUB_X = 1400`.
  - **Atmosphere & Artwork:** NumPy radial velvet crimson-burgundy gradient, subtle watermark crystalline snowflakes, glowing golden header divider halo, jagged shaded holly clusters with 3D crimson berries, layered spruce pine boughs, 3D spherical-shaded glossy red & gold baubles with fluted caps/strings, glowing metallic-gold Christmas tree, curved stardust bokeh, and metallic gradient `QRV` lettering.
  - **Layout Fixes vs. v4:** Eliminated flat opaque header box that clipped top pine branches; fixed Pillow `textbbox` baseline offset so city names sit cleanly beneath ICAOs with zero overlap; added `_fit_font` overflow guards for long aircraft/city/crew names; isolated stardust coordinates away from header text and footer disclaimer; kept `DATE | GATE (XMAS 25) | SEAT (1A) | PASSENGERS` alignment and conditional `CO-PILOT` rendering; switched stub to vertical rounded barcode strip (left) + gold Christmas tree (mid-right) + symmetric `21×21` rounded QR block (bottom-right).
  - **Performance:** Added `_build_static_template()` thread-safe `lru_cache(maxsize=1)` so subsequent renders complete in ~0.32s after first-run template build.
- **Files modified / cleaned:**
  - [`cogs/xmas_bp_preview_cog.py`](../cogs/xmas_bp_preview_cog.py): Implemented v5.1 HD renderer (`render_boarding_pass`) and preview commands (`/preview_boarding_pass`, `/preview_boarding_pass_duo`).
  - Removed obsolete root scratch PNGs (`preview_v3_*.png`, `testbot_preview_*.png`, `test_hd_bp.png`, `v4_*.png`).
- **Verification:**
  - Offline dual-scenario render check succeeded (`506 KB` solo `OTHH -> WSSS`, `511 KB` duo `OTHH -> KJFK`; `0.32s` cached render) and visually inspected (`v5_east_solo.png`, `v5_west_duo.png` artifacts).
- **Next step:** Pilot tests live via `Run_Test_Bot.bat` in Discord; once approved, migrate `render_boarding_pass` into [`services/boarding_pass_service.py`](../services/boarding_pass_service.py) and update [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json).

### Session 5 — Route & PAX Hero Highlight Redesign v6 (2026-11-28)

> Scope: Visual hierarchy redesign in [`cogs/xmas_bp_preview_cog.py`](../cogs/xmas_bp_preview_cog.py) after pilot review of v5.1.

- **Changes implemented per pilot feedback:**
  - **Removed fields:** Cleared `GATE` (`XMAS 25`) and `SEAT` (`1A`) completely.
  - **Tier 1 Hero Showcase (`y = 186..364`):**
    - Left spotlight card (`ROUTE`): 84pt bold `OTHH ━━▶ WSSS` with drop shadow, golden vector arrow, and crisp city names below.
    - Right highlight card (`PASSENGERS`): double metallic-gold frame with warm amber bloom halo, featuring up to 84pt metallic gradient count + baseline-locked `PAX` unit (`_draw_gold_gradient_text` generalized for both `QRV` and `PAX`).
  - **Tier 2 (`y = 396`) & Tier 3 (`y = 522`) aligned grid:**
    - Tier 2: `DISPATCH CODE` | `FLIGHT` | `AIRCRAFT` | `REGISTRATION` (flush with `PASSENGERS` left edge).
    - Tier 3: `PILOT IN COMMAND` | conditional `CO-PILOT` (aligned under `AIRCRAFT`) | `DATE` (aligned under `REGISTRATION` & `PASSENGERS`).
  - **Cardstock Opacity Fix:** Composited semi-transparent hero panels via an isolated RGBA overlay and applied `card_mask` cleanly at output so interior panels remain rich opaque claret-burgundy rather than bleeding transparency.
- **Verification:**
  - `py_compile` passed cleanly on [`cogs/xmas_bp_preview_cog.py`](../cogs/xmas_bp_preview_cog.py).
  - Offline dual-scenario render check succeeded (`503 KB` solo `OTHH -> WSSS`, `506 KB` duo `OTHH -> KJFK`; `0.20s` cached render) and visually inspected (`v6_east_solo.png`, `v6_west_duo.png` artifacts).
- **Next step:** Pilot tests v6 in Discord via `Run_Test_Bot.bat`; once approved, migrate final design into [`services/boarding_pass_service.py`](../services/boarding_pass_service.py) and [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json).

### Session 6 — Option B PIREP-Approved Reward Ticket v7 (2026-11-28)

> Scope: Preview-cog design update for **Option B** (ticket DM sent only after `/cpsc` CrewCenter PIREP `status = 1` approval, functioning as a PIREP-Approved Christmas Flight Reward Ticket). No Phase 1 production files modified yet.

- **Changes implemented in [`cogs/xmas_bp_preview_cog.py`](../cogs/xmas_bp_preview_cog.py):**
  - **Approved Aviation Stamp (`_draw_approved_stamp`):** Added a 2x-supersampled tilted (`+7.5°`) metallic emerald stamp (`PIREP VERIFIED / APPROVED / CREWCENTER · QRV 2026`) with subtle inked distress texture and soft drop shadow in the open upper-right header space (`cx=1182, cy=80`), keeping `QRV CHRISTMAS OPERATIONS 2026`, the header rule holly, `ROUTE`, `PASSENGERS`, and crew names unobstructed.
  - **`tickets_earned` Parameter & Reward Badge (`_draw_ticket_reward_pill`):** Added optional `tickets_earned: int | None = None` to [`render_boarding_pass`](../cogs/xmas_bp_preview_cog.py) (defaults to `allocated_pax`; supports 50/50 dual-pilot splits like `206` from `412 PAX` and includes `earned_tickets` in `payload_key` for per-pilot barcode/QR entropy). Integrated an emerald-and-gold pill with a vector notched golden ticket icon (`+517 TICKETS` / `+206 TICKETS`) cleanly inside the lower half of the `PASSENGERS` highlight card (`Tier 1: y = 184..378`, shifting Tier 2 `406`, divider `504`, Tier 3 `530`, footer `674`).
  - **Slash Previews Updated:** Updated [`/preview_boarding_pass`](../cogs/xmas_bp_preview_cog.py) with optional `tickets_earned` input and updated [`/preview_boarding_pass_duo`](../cogs/xmas_bp_preview_cog.py) to showcase a 50/50 split (`412 PAX` · `+206 ChristmasTickets`) so both solo and dual-crew approved tickets can be tested in Discord via `Run_Test_Bot.bat`.
- **Verification:**
  - `py -3 -m py_compile` passed cleanly on [`cogs/xmas_bp_preview_cog.py`](../cogs/xmas_bp_preview_cog.py) and [`testbot.py`](../testbot.py).
  - Verified `discord.ext.commands` app command registration (`['preview_boarding_pass', 'preview_boarding_pass_duo']`).
  - Offline dual-scenario render check succeeded (`544 KB` solo `OTHH -> WSSS` w/ `+517 TICKETS`, `548 KB` 50/50 duo `OTHH -> KJFK` w/ `412 PAX` & `+206 TICKETS`; `0.45s` cached render) and visually inspected (`v7_east_solo.png`, `v7_west_duo.png` artifacts).
- **Next step:** Pilot previews both `/preview_boarding_pass` and `/preview_boarding_pass_duo` in Discord via `Run_Test_Bot.bat`; once approved, migrate Option B rendering and DM-on-approval delivery into Phase 1 ([`services/boarding_pass_service.py`](../services/boarding_pass_service.py), [`services/christmas_service.py`](../services/christmas_service.py), [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json)).

### Session 7 — Option B Completion & v7 Reward Ticket Migration (2026-11-28)
- **Scope completed:** Migrated finalized v7 `1920x750` Option B PIREP-Approved Reward Ticket graphics from [`cogs/xmas_bp_preview_cog.py`](../cogs/xmas_bp_preview_cog.py) into Phase 1 production services/cogs, removed boarding pass rendering from dispatch/open-return claim, and wired DM delivery upon CrewCenter PIREP `status = 1` approval. [`cogs/xmas_bp_preview_cog.py`](../cogs/xmas_bp_preview_cog.py) was preserved untouched on local disk and no test files were created.
- **Files modified:**
  - [`services/boarding_pass_service.py`](../services/boarding_pass_service.py): Replaced placeholder generator with full v7 `1920x750 RGBA` renderer (`render_reward_ticket_png`, cached `_build_static_template` via `@functools.lru_cache(maxsize=2)` and `_BASE_LOCK`, tilted emerald `_draw_approved_stamp`, `_draw_ticket_reward_pill`, velvet gradient, 3D baubles, gold tree, barcode/QR). Kept `BoardingPassService.render_boarding_pass(pass_data)` running off the event loop via `asyncio.to_thread` with zero `discord` imports.
  - [`services/christmas_service.py`](../services/christmas_service.py):
    - Removed `_render_boarding_pass(...)` calls and `"boarding_pass_png"` keys from `create_dispatch` and `claim_open_return_leg` (dispatch and return claim now return flight briefing, SimBrief link(s), and `/cpsc` instructions only).
    - Added `AIRCRAFT_DISPLAY_NAMES`, `_resolve_city_name`, `_resolve_aircraft_display_name`, `_format_ticket_date`, and `_build_reward_ticket_dms`; initialized `"dm_notifications": []` in `run_sync_cycle()`.
    - Updated `_poll_pending_pireps` so approved (`status == 1`) PAX legs render per-pilot v7 PNGs (`tickets_earned = p1_tickets` / `p2_tickets` on 50/50 dual-pilot split), read strict `ChristmasTickets` balances, and queue DM payloads in `summary["dm_notifications"]`.
  - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py):
    - Removed attachment handling in `DispatchConfirmView.confirm_btn` and `OpenReturnSelectView._on_select`; updated confirmation & `/cpsc` notices to inform pilots that Reward Ticket PNGs and Tickets arrive via DM after PIREP approval.
    - Added `ChristmasOperationsCog._send_reward_dms` (sends congrats text + embed + `christmas_ticket_{code}_L{n}.png`, catching `discord.Forbidden` and `discord.HTTPException` cleanly) and shared `_dispatch_sync_outputs` helper invoked by both `sync_loop` and `admin_sync_now`.
  - [`docs/christmas-operations-2026-plan.md`](./christmas-operations-2026-plan.md): Updated top status, Sections 1, 5, 6, 8 checklist, and Session 7 execution log.
- **Verification (executed after Session 7 `.py` edits):**
  - `py -3.12 -m py_compile bot.py database/christmas_model.py database/event_transaction_model.py database/pilots_model.py database/pireps_model.py database/routes_model.py services/christmas_service.py services/boarding_pass_service.py services/pirep_validation_service.py cogs/christmas_operations.py` → exit code `0`.
  - Inline v7 render smoke check (`BoardingPassService.render_boarding_pass`, solo & dual-pilot 50/50 split) → `RENDER_OK 556425 561837 (1920, 750)`.
  - Inline Option B PIREP-approval DM check (`_poll_pending_pireps` w/ `283 PAX` split `142`/`141` + `ChristmasOperationsCog._send_reward_dms` incl. `discord.Forbidden` guard) → `OPTION_B_FLOW_OK 142 141 562527`.
  - Inline Option B dispatch & claim check (`create_dispatch` + `claim_open_return_leg` assert `'boarding_pass_png' not in res` & `render_boarding_pass.await_count == 0`) → `DISPATCH_OPTION_B_OK XMAS-0009 517`.
  - `py -3.12 -m pytest --ignore=tests/test_live_fleet_integration.py` → **`151 passed`** (`24.97s`; excluded `tests/test_live_fleet_integration.py`).

### Session 8 — Remove IF Live v3 Lift Multiplier Check & Set Fixed `3x` (`300000`) (2026-11-28)
- **Scope completed:** Removed the IF Live v3 org-members lift lookup (`_get_org_lifts_cache` / `_resolve_pilot_lift_multiplier`) from `/cpsc` PIREP submission and locked every Christmas flight to CrewCenter's **`3x` (`300000`)** multiplier.
- **Files modified:**
  - [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json): Replaced `"multiplier_override": null` with `"pirep_multiplier": "300000"` and `"pirep_multiplier_label": "3x"`.
  - [`services/christmas_service.py`](../services/christmas_service.py): Removed `FLEET_LIFT_MULTIPLIER` / `FLEET_NON_LIFT_MULTIPLIER` imports and `IF Live` lift calls; added `DEFAULT_CHRISTMAS_MULTIPLIER = "300000"`, `DEFAULT_CHRISTMAS_MULTIPLIER_LABEL = "3x"`, `MULTIPLIER_LABELS`, and [`get_christmas_multiplier`](../services/christmas_service.py#L909-L926); updated `submit_cpsc_pirep` to submit `"300000"` for both Pilot 1 and Pilot 2 without any IF Live v3 call.
  - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py): Updated `CpscConfirmView.build_embed` to display **`3x`** (`service.get_christmas_multiplier()["multiplier_label"]`) instead of `Auto (1.5x / 2x Active Lift)`.
  - [`docs/christmas-operations-2026-plan.md`](./christmas-operations-2026-plan.md): Updated Sections 1, 6, and appended Session 8 log.
- **Verification (executed after all Session 8 edits):**
  - `py -3.12 -m py_compile services/christmas_service.py cogs/christmas_operations.py` → exit code `0`.
  - Inline `/cpsc` `3x` multiplier & confirm-embed check (dual-pilot submission w/ `if_live_manager=None`, `pirep_filing_service=None`) → `CPSC_3X_OK 3x 300000`.
  - `py -3.12 -m pytest --ignore=tests/test_live_fleet_integration.py` → **`151 passed`** (`80.01s`; excluded `tests/test_live_fleet_integration.py`).
- **Next remaining task:** User & team decide live testing approach (IF Live v3 sandbox/org coordination) and run end-to-end verification in Discord, then proceed to Phase 2 (Cookie Drops + Shop UI & Ticket → Cookie exchange rate).

### Session 9 — PublicApi v3 Fixes (`/dispatch` & `/live_fleet_pirep`) & Token/Rate-Limit Hardening (2026-11-28)
- **Root causes resolved:**
  1. **Christmas `/dispatch` button (`a8a7733`)**: [`ChristmasService.get_dispatchable_frames_at_hub`](../services/christmas_service.py) iterated raw [`IFAircraft`](../api/if_live_manager.py) items lacking position, ground/parked flags, and schedules instead of [`LiveAircraftState`](../api/live_fleet_state.py) objects from `snapshot.aircraft_by_id`; [`FleetService._aircraft_id`](../services/fleet_service.py) checked `.aircraft_id` (org UUID on `LiveAircraftState`) instead of `content_aircraft_id`; and button handlers in [`cogs/christmas_operations.py`](../cogs/christmas_operations.py) lacked `try...except` guards.
  2. **`/live_fleet_pirep` (`604c537`) & shared v3 token reliability**: `/live/organizations/{orgId}/members` fails `403` when the `pilot_id = 1` OAuth token in `live_if_oauth_tokens` lacks `live:members.read` (and `_refresh_token` cannot add unconsented scopes without re-authorization); [`live_fleet_pirep`](../cogs/fleet_pirep_cog.py) awaited an unbounded IF Live fetch before `send_modal()` risking Discord's 3-second deadline; [`IFLiveManager.get_client`](../api/if_live_manager.py) refreshed rotating `refresh_token` grants without an `asyncio.Lock`; [`IFLiveClient._request`](../api/if_live_manager.py) ignored `Retry-After` headers on `429`; and [`LiveFleetService._get_v3_positions`](../api/live_fleet_state.py) burst parallel `/position` calls without a `429` circuit-breaker or `<1h` cache preservation while `_get_organization_members_unlocked` kept retrying `403` every 30s.
- **Files modified:**
  - [`api/if_live_manager.py`](../api/if_live_manager.py): Added `IFLiveClient._parse_retry_after` (`Retry-After` header + body fallback), safe JSON error parsing in `_request`, timeless-safe `_build_if_schedule`, `force_consent=False` (`prompt=consent`) on `build_authorize_url` / `begin_authorization`, and `self._token_lock` + `_is_token_expiring` in `IFLiveManager.get_client`.
  - [`api/live_fleet_state.py`](../api/live_fleet_state.py): Added `asyncio.Semaphore(4)`, `IFLiveRateLimitError` circuit-breaker, and `MAX_CACHE_EXPIRY_SECONDS` (1h) timestamp tracking in `_get_v3_positions`; added `TTL_ORGANIZATION_MEMBERS` (15m) `_members_forbidden_until` cooldown in `_get_organization_members_unlocked` (cleared in `_record_org_members_locked`) without blocking explicit `get_organization_members_lifts` calls.
  - [`services/fleet_service.py`](../services/fleet_service.py): Updated `FleetService._aircraft_id` to prefer `content_aircraft_id` over `aircraft_id`.
  - [`services/christmas_service.py`](../services/christmas_service.py): Updated `get_dispatchable_frames_at_hub` to catch `IFLiveError`, read `snapshot.aircraft_by_id.values()` safely, run `enrich_fleet`, and preserve `if_org_aircraft_id` and `content_aircraft_id`.
  - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py): Wrapped `handle_dispatch_click`, `handle_claim_open_click`, `handle_my_tickets_click`, and `handle_my_dispatches_click` in `try...except Exception:` with logging and ephemeral `followup.send` errors.
  - [`cogs/fleet_pirep_cog.py`](../cogs/fleet_pirep_cog.py): Reused fresh `if_live_manager.fleet_service._fleet_list` cache in `_get_live_fleet_frames`, added `_get_live_fleet_frames_fast` (`1.5s` / `2.0s` `asyncio.wait_for` budget), and added explicit re-authorization guidance in `⚠️ Lift Lookup Notice` on `403` / `live:members.read` errors.
  - [`tests/test_fleet_service.py`](../tests/test_fleet_service.py), [`tests/test_live_fleet_state.py`](../tests/test_live_fleet_state.py), [`tests/test_fleet_lifts_pirep.py`](../tests/test_fleet_lifts_pirep.py): Added 8 unit/regression tests covering `content_aircraft_id` enrichment, v3 position `429` cache preservation & burst halt, org-members `403` cooldown vs explicit lifts lookup, `Retry-After` parsing, concurrent token-refresh locking, `/live_fleet_pirep` timeout fallback & `403` notice, and `ChristmasService.get_dispatchable_frames_at_hub`.
- **Verification (executed after all Session 9 code/test edits):**
  - `py -3.12 -m pytest --ignore=tests/test_live_fleet_integration.py` → **`159 passed, 1 warning in 35.13s`** (excluded `tests/test_live_fleet_integration.py`, which targets live DB/IF API).
- **Next remaining task:** Coordinate with CEO/admin to verify IF Pro + Org Owner/Admin status on the `pilot_id = 1` Infinite Flight account, confirm production `~/bot/.env` does not pin an outdated `IF_SCOPES` without `live:members.read`, perform one-time OAuth2 PKCE re-authorization for `pilot_id = 1` so the stored token in `live_if_oauth_tokens` includes `live:members.read` (and `live:schedules.write`), and deploy `dev` changes via `main` when ready.


### Session 10 — Live Board Embed Redesign (Mockup C: "Command Center Dark") & Custom Emoji Progress Bar (2026-11-30)
- **Scope completed:** Redesigned the pinned Live Board embed (`_build_board_embed`) in `cogs/christmas_operations.py` based on user-approved Mockup C ("Command Center Dark"). Implemented custom Discord emoji progress bars (`bar_emojis` with 6-piece smooth segments and 2-piece fallback) with graceful fallback to high-contrast unicode bars. Updated pinned message matching to ensure smooth in-place updating of existing boards across title changes.
- **Files modified:**
  - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py):
    - Extended `_progress_bar(pct, length=12, emojis=None)` to construct seamless 6-piece smooth emoji progress bars (`left_filled`, `left_empty`, `mid_filled`, `mid_empty`, `right_filled`, `right_empty`), 2-piece emoji bars, or unicode block fallback.
    - Redesigned `_build_board_embed` to adopt Mockup C layout: `# XX.X%` H1 header with `**AIRLIFT COMPLETE**`, seamless progress bar, inline metric summary (`TARGET` / `DELIVERED` / `REMAINING`), 3 inline phase cards (`🔵 Phase 1: Collection`, `🟡 Hub: Transit (OTHH)`, `🟢 Phase 2: Delivered West`), quote-styled fleet status, and tabular Squadron Leaderboard (`#1 🥇 **QRV...** — \`XX Tickets\``).
    - Hardened `refresh_live_board` pin scanning to match board title variations case-insensitively (`CHRISTMAS` / `COMMAND BOARD`).
  - [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json):
    - Set `"board_title": "⚡ CHRISTMAS OPS 2026 // COMMAND BOARD"` and `"board_color_hex": "#5865F2"`.
    - Added empty `"bar_emojis"` template under `ui_branding` ready for server custom emoji IDs.
- **Verification:**
  - `py -3.12 -m py_compile cogs/christmas_operations.py` → exit code `0`.
  - In-memory embed builder validation: verified 6-piece emoji assembly, unicode fallback, field count (6 fields), and all field formats → `ALL_EMBED_TESTS_PASSED`.
  - Full pytest test suite: `py -3.12 -m pytest --ignore=tests/test_live_fleet_integration.py` → **`297 passed, 1 warning in 63.69s`**.


### Session 11 — Live Board Embed Redesign (Christmas QRV Theme + `:qata:` Dynamic Emoji + Tickets/Cookies Info) (2026-12-02)
- **Scope completed:** Updated `_build_board_embed` in `cogs/christmas_operations.py` and `ui_branding` in `assets/christmas_2026_config.json` to implement the user's Christmas-themed QRV Live Operations Board design while retaining real MySQL DB stats (`get_pool_summary()`), custom `bar_emojis` progress bar support, and persistent dispatch buttons.
- **Files modified:**
  - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py):
    - Added dynamic `:qata:` custom emoji lookup via `discord.utils.get(bot_emojis, name="qata")` with `"✈️"` fallback.
    - Updated `_build_board_embed` with: Christmas maroon (`#8A1538`), Overall Airlift Goal, East Collection (`→ OTHH`), OTHH Transfer Pool, West Delivered (`OTHH →`), How to Operate & Live Fleet, Christmas Tickets & Cookies (`1 Passenger = 1 Christmas Ticket`, empty positioning/return note, Cookie Dropper & Christmas Shop), Top Ticket Holders leaderboard, thumbnail/banner support, and footer `"🎄 QRV Christmas Operations 2026 • Every Passenger Counts! ✈️ • Last synced ..."`.
  - [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json):
    - Set `"board_title": "🎄 QRV CHRISTMAS OPERATIONS 2026"` and `"board_color_hex": "#8A1538"`.
- **Verification:**
  - `py -3.12 -m py_compile cogs/christmas_operations.py` → exit code `0`.
  - In-memory embed smoke test (`_build_board_embed` with mocked `:qata:` emoji and fallback) → `GPT_BOARD_EMBED_OK 7`.


---

### Session 12 — Planned Feature: Live Board `📝 PIREPs` Button + Channel `1578097344463896636` v3 Flow (Pending User Review) (2026-12-05)
- **Status:** Planned & documented for user review — **no code changes made yet**.
- **User Goal:** Add a new **`📝 PIREPs`** button to `ChristmasLiveBoardView` on the Live Board. When a pilot taps it, the bot starts a public, user-pinged PIREP filing flow in dedicated channel **`1578097344463896636`** modeled after [`cogs/fleet_pirep_cog.py`](../cogs/fleet_pirep_cog.py) (`/live_fleet_pirep`).

#### Planned Architecture & Flow
1. **Config (`assets/christmas_2026_config.json`):**
   - Add `"pirep_channel_id": 1578097344463896636` so the target PIREP channel is configurable.
2. **Live Board Button (`cogs/christmas_operations.py` → `ChristmasLiveBoardView`):**
   - Add persistent button `label="📝 PIREPs"`, `style=discord.ButtonStyle.secondary` (or `primary`), `custom_id="xmas_board:pireps"`.
   - On click:
     1. `await interaction.response.defer(ephemeral=True, thinking=True)` (respects Discord's 3-second rule).
     2. Validate the caller pilot (`resolve_pilot_by_discord_id`) and check for unfiled Captain legs (`get_unfiled_legs_for_pilot`) **before** posting in `1578097344463896636`, so invalid clicks stay ephemeral and do not spam the PIREP channel.
     3. Resolve target channel `1578097344463896636`, post a public pinged starter message (`{interaction.user.mention} 🔄 Fetching your Christmas leg & Infinite Flight history...`), and reply ephemerally on the Live Board with a jump link (`✅ Started your PIREP flow in <#1578097344463896636> → [Jump to message](...)`).
3. **Public Flow in Channel `1578097344463896636` (Mirroring `cogs/fleet_pirep_cog.py`):**
   - **Initiator-only Lock:** Every view/button/dropdown/modal in the public channel message enforces `interaction.user.id == owner_discord_id` (returning an ephemeral error to other users).
   - **Step 1 — Leg Selection (only if `> 1` unfiled Captain legs):** Edits the starter message with `CpscLegSelectView` so the pilot picks which Christmas leg to file. If only 1 unfiled leg exists, skips straight to Step 2.
   - **Step 2 — IF PublicApi v3 Flight History (`fetch_aircraft_completed_flights`):**
     - Uses `leg["if_org_aircraft_id"]` to call `PirepFilingService.fetch_aircraft_completed_flights(if_org_aircraft_id, limit=4, page_size=10)` (`GET /live/aircraft/{aircraftId}/flights`).
     - If completed (`status == 1`) flights are found, edits the message with **`ChristmasFlightSelectionView`** (mirroring `FleetFlightSelectionView`): shows up to 4 recent flights (`DEP → ARR`, `actualArrivalUtc` date, `flightTimeMinutes` as `HH:MM`, detected IF crew, highlighting any route matching the booked leg) with `Flight 1`..`Flight 4` buttons + **`📝 Manual Entry`** button.
     - If v3 returns no flights or errors, falls back cleanly to IF API v2 `detect_leg_duration` or **`Manual Entry`**.
   - **Step 3 — Review & Confirm (`CpscConfirmView`, upgraded to match `FleetPirepConfirmView`):**
     - Shows Flight Number (`CHMS XMAS-XXXX L1/L2`), Route, `flight_date` (from `actualArrivalUtc`, fallback today UTC), Duration + 50/50 split preview, **3x (`300000`)** multiplier, and expected `ChristmasTickets` on approval.
     - Includes a **Co-Pilot (`discord.ui.UserSelect`)** dropdown + **`🧹 Clear Co-Pilot`** button (auto-populated from dispatch co-pilot / recovery co-pilot / v3 `flight["crew"]` via `resolve_pilots_from_if_crew`), **`✏️ Edit Duration / Date`** button, **`⬅️ Back to Flights`** button, and **`✅ Submit PIREP`** button (with `asyncio.Lock` double-submit guard).
   - **Step 4 — Submission:**
     - Calls `ChristmasService.submit_cpsc_pirep(..., flight_date=...)` (updating `submit_cpsc_pirep` to accept optional `flight_date`), disables the view, updates the message in `1578097344463896636` with the final PIREP summary, and refreshes the Live Board.
   - **Unified `/cpsc`:** Both the `📝 PIREPs` button and `/cpsc` share the same v3 flight-selection & confirmation helpers.

- **2026-12-05 — Implementation Completed on `dev`:**
  - Removed `/cpsc` slash command (`cpsc_command`) and updated user-facing copy to reference **`📝 PIREPs`** on the Live Board.
  - **Files modified:**
    - [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json): Added `"pirep_channel_id": 1578097344463896636`.
    - [`services/christmas_service.py`](../services/christmas_service.py): Added `fetch_leg_v3_completed_flights()` and `resolve_copilot_from_v3_crew()`; updated `submit_cpsc_pirep()` to support optional `flight_date` (`YYYY-MM-DD`) and `clear_copilot`.
    - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py): Added `📝 PIREPs` persistent button (`xmas_board:pireps`) to `ChristmasLiveBoardView`, `handle_pireps_click()`, `_start_leg_pirep_flow()`, `ChristmasFlightSelectionView`, `UserSelect` Co-Pilot selector + `Clear Co-Pilot` + `Back to Flights` + `flight_date` + `asyncio.Lock` on `CpscConfirmView`, and `flight_date` input on `CpscDurationModal`.
  - **Verification:**
    - `py -3.12 -m py_compile services/christmas_service.py cogs/christmas_operations.py` → exit code `0`.
    - In-memory smoke test (`cpsc` removed, `xmas_board:pireps` present, `handle_pireps_click` → channel `1578097344463896636` → `ChristmasFlightSelectionView` → `CpscConfirmView`) → `XMAS_PIREPS_FLOW_OK`.


### Session 13 — Interactive Button Speedup & `request_flight_cog`-Style DM Dispatch Briefings (2026-12-05)
- **Scope completed:** Eliminated 60–90s interactive button stalls caused by `429` retry sleeps and `_lock` contention in `LiveFleetService`, added an 8s timeout on `📝 PIREPs` v3 history fetch, and implemented `cogs/request_flight_cog.py`-style DM dispatch briefings (with SimBrief + FlightAware links, rules, co-pilot DM, and closed-DM fallback) for Christmas dispatches and claimed open return legs.
- **Files modified:**
  - [`api/if_live_manager.py`](../api/if_live_manager.py): Added `max_retries` parameter to `IFLiveClient._request()` and `get_aircraft_position()`.
  - [`api/live_fleet_state.py`](../api/live_fleet_state.py): Passed `max_retries=1` in `_get_v3_positions()` so `429` immediately preserves `<1h` cached positions instead of sleeping 30–60s; added `allow_stale_if_locked` and `max_stale_seconds` to `get_live_fleet()` so interactive UI reads do not block behind background refresh locks.
  - [`services/christmas_service.py`](../services/christmas_service.py): Updated `get_dispatchable_frames_at_hub()` to call `get_live_fleet(org_id, allow_stale_if_locked=True, max_stale_seconds=120.0)`; added `_build_flightaware_link()` and returned `flightaware_leg1`/`flightaware_leg2` in `create_dispatch()` and `flightaware_link` in `claim_open_return_leg()`.
  - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py): Added `_send_dm_chunks()`, `_format_christmas_leg_block()`, `_build_christmas_dispatch_dm()`, and `_build_christmas_return_dm()`; updated `DispatchConfirmView.confirm_btn` and `OpenReturnSelectView._on_select` to send dispatch briefings via DM (to Pilot + Co-pilot) with closed-DM fallback; wrapped `fetch_leg_v3_completed_flights` in `asyncio.wait_for(..., timeout=8.0)`.
- **Verification:**
  - `py -3.12 -m py_compile api/if_live_manager.py api/live_fleet_state.py services/christmas_service.py cogs/christmas_operations.py` → exit code `0`.
  - In-memory smoke test (`get_live_fleet` stale-while-locked & `max_stale_seconds=120.0`, `_build_christmas_dispatch_dm`, `_build_christmas_return_dm`, `_send_dm_chunks`) → `SPEED_AND_DM_SMOKE_OK`.

- **2026-12-05 (Revert of API retry/cache changes):**
  - Reverted `max_retries=1` in `_get_v3_positions()`, `allow_stale_if_locked`/`max_stale_seconds` in `get_live_fleet()`, and `max_retries` kwarg in `IFLiveClient._request`/`get_aircraft_position` because aborting `_get_v3_positions` on the first `429` left cold-start aircraft positions empty (`is_on_ground=False` → 0 aircraft detected at `OTHH`).
  - Kept the `request_flight_cog`-style DM dispatch briefings and FlightAware links.

### Session 14 — OryxGate Integration for Christmas Operations (2026-12-10)
- **Scope completed:** Migrated Christmas Operations read/claim/sync paths to OryxGate while preserving `IFLiveClient` for atomic 2-leg creation (`create_schedule`, `reorder_schedules`, `delete_schedule`), added `RequestFlightCog`-style per-frame schedule verification on selection, and re-enabled `cogs.christmas_operations` in `bot.py`.
- **Files modified:**
  - [`services/christmas_service.py`](../services/christmas_service.py):
    - Updated `_schedule_status()` to handle OryxGate string statuses (`"Scheduled"`, `"InFlight"`, `"Arrived"`, `"Cancelled"`, `"Completed"`) alongside `ScheduledFlightStatus` ints.
    - Updated `get_dispatchable_frames_at_hub()` to query `oryxgate.get_live_fleet(status="ON_GROUND")` + `OTHH` `<= 10 NM` `_haversine_nm` calculator + `FleetService.enrich_fleet()` + QR passenger eligibility (0 direct IF v3 calls).
    - Added `check_frame_schedule_availability()` (60s per-aircraft cache + lock) using `oryxgate.get_aircraft_schedules()` to verify no crewed non-terminal schedules exist when a pilot selects a frame.
    - Updated `claim_open_return_leg()` to claim/rollback via `oryxgate.claim_aircraft()` / `release_aircraft()`.
    - Updated `detect_recent_if_flight_duration()` to check `oryxgate.get_pilot_flights()` before falling back to IF v2.
    - Updated `_sync_if_live_legs()` to fetch `oryxgate.get_fleet_schedules(include_inactive=True)` so `Arrived`/`Cancelled` legs are tracked accurately.
  - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py): Updated `FrameSelectView._on_select()` to defer and run `check_frame_schedule_availability()` before proceeding to Step 2 (`OperationSelectView`).
  - [`bot.py`](../bot.py): Re-enabled `"cogs.christmas_operations"` in `extensions`.


---

### Session 16 — Planned Feature: 3-Class ChristmasTickets (First / Business / Economy) & Class-Themed Ticket PNGs (Pending User Review) (2026-12-14)
- **Status:** Planned & documented for user review — **no code changes made yet**.
- **User Goal:** Introduce 3 cabin classes of ChristmasTickets based on route duration, with tiered Cookie Shop exchange rates and 3 distinct Ticket PNG designs:

| Ticket Class | Route Duration | Cookie Shop Exchange Rate | DB `currency_name` (in `event_transactions`) | Ticket PNG Theme |
| :--- | :--- | :--- | :--- | :--- |
| **First Class** | `12 hr+` (`>= 720 min`) | **3 : 1** (1 Ticket = 3 Cookies) | `ChristmasTickets_First` *(proposed)* | Royal Gold & Obsidian/Burgundy (`FIRST CLASS`, `3:1 COOKIE RATE` badge) |
| **Business Class** | `6 hr – 12 hr` (`360–719 min`) | **2 : 1** (1 Ticket = 2 Cookies) | `ChristmasTickets_Business` *(proposed)* | QRV Maroon & Platinum Silver (`BUSINESS CLASS`, `2:1 COOKIE RATE` badge) |
| **Economy Class** | `< 6 hr` (`< 360 min`) | **1 : 1** (1 Ticket = 1 Cookie) | `ChristmasTickets_Economy` *(proposed)* | Festive Emerald & Crisp White (`ECONOMY CLASS`, `1:1 COOKIE RATE` badge) |

#### Planned Architecture (Zero DB Schema Changes)
1. **Persistence (`database/event_transaction_model.py`):**
   - Reuse existing `event_transactions` table (`event_name = 'christmas_2026'`) with 3 `currency_name` keys (no `ALTER`/`CREATE` needed per `AGENTS.md`).
   - Add helper methods to fetch per-class balances, combined total / Cookie-equivalent leaderboard, and class-tagged transactions.
2. **Duration & Class Classification (`services/christmas_service.py`):**
   - Determine ticket class from the route's flight duration (`>= 12h` → First, `6h–12h` → Business, `< 6h` → Economy) when issuing rewards on PIREP approval (`_poll_pending_pireps`).
   - Pass `ticket_class` and `exchange_rate_label` (`3:1`, `2:1`, `1:1`) into `_render_boarding_pass(...)` and DM copy.
3. **Ticket PNG Redesign (`services/boarding_pass_service.py`):**
   - Parameterize `_build_static_template(logo_path, ticket_class)` and cache 3 class-themed templates (`FIRST`, `BUSINESS`, `ECONOMY`) with distinct background/accent palettes, cabin class header pill, and Cookie exchange rate badge.
4. **UI Updates (`cogs/christmas_operations.py` & `assets/christmas_2026_config.json`):**
   - Store class thresholds and Cookie exchange rates in `assets/christmas_2026_config.json`.
   - Update **`🎟️ My Tickets`** embed and Live Board leaderboard to show First / Business / Economy ticket counts + total Cookie value.

#### Open Questions for User Before Implementation
1. **Duration source:** Should `< 6h` / `6–12h` / `12h+` be determined from the **actual CrewCenter PIREP flight time** (`pireps.flighttime`, using total crew flight time if dual-pilot 50/50 split), or a **fixed per-route/aircraft scheduled duration**?
2. **Boundary inclusivity:** Confirm exact boundaries — is `12:00` exactly **First Class** (`>= 12h`), and `06:00` exactly **Business Class** (`>= 6h and < 12h`), with `< 06:00` as **Economy Class**?
3. **Leaderboard & `My Tickets` ranking:** Should the Live Board leaderboard rank pilots by **Total Tickets** or **Total Cookie Value** (`First*3 + Business*2 + Economy*1`)?
4. **Existing test/earned `ChristmasTickets`:** If any pilot already has legacy `ChristmasTickets` rows in `event_transactions` from testing, should they count as **Economy (1:1)** or be ignored/reset?
5. **Ticket PNG visual preferences:** Are you happy with **Gold/Obsidian** (First), **QRV Maroon/Platinum** (Business), and **Festive Emerald/Teal** (Economy) keeping our `1920×750` v7 layout, or do you want specific colors/text on each class card?

- **2026-12-14 — Implementation Completed on `dev`:**
  - **Files created / modified:**
    - [`assets/christmas_operation_2026_banner.webp`](../assets/christmas_operation_2026_banner.webp): Bundled the custom `Christmas Operation 2026` header banner.
    - [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json): Added `ticket_classes` (`FIRST` `>=720m` `3:1` `ChristmasTickets_First`, `BUSINESS` `>=360m` `2:1` `ChristmasTickets_Business`, `ECONOMY` `<360m` `1:1` `ChristmasTickets_Economy`) and `ui_branding.boarding_pass.banner_path`.
    - [`database/event_transaction_model.py`](../database/event_transaction_model.py): Added `get_strict_balances_by_currencies()`, `get_strict_multi_currency_top_holders()`, `check_strict_duplicate_any()`, and `get_strict_records_any()` (strictly ignoring legacy `ChristmasTickets` test rows).
    - [`services/boarding_pass_service.py`](../services/boarding_pass_service.py): Implemented `v4` 3-class themes (`FIRST` bright yellow-gold, `BUSINESS` QRV velvet burgundy, `ECONOMY` royal sapphire blue), white-stripped `Christmas Operation 2026` banner in the center header, restored `APPROVED` stamp, Route-card class/rate pill, and removed `"Capt."` prefix from `PILOT IN COMMAND`.
    - [`services/christmas_service.py`](../services/christmas_service.py): Added `classify_ticket_by_duration()` & `_extract_pirep_total_minutes()`, updated `_poll_pending_pireps()` & `_build_reward_ticket_dms()` to credit/render by PIREP flight duration, and updated `get_pool_summary()`, `get_pilot_ticket_summary()`, `admin_adjust_tickets()`, and `exchange_tickets_to_cookies()`.
    - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py): Updated `_send_reward_dms()`, `_build_board_embed()` rewards field, and `handle_my_tickets_click()` (per-class balances + Cookie Value leaderboard).
  - **Verification:**
    - `py -3.12 -m py_compile database/event_transaction_model.py services/boarding_pass_service.py services/christmas_service.py cogs/christmas_operations.py` → exit code `0`.
    - End-to-end 3-class smoke test (all 3 PNG renders at `1920×750`, boundary checks `720`/`719`/`360`/`359`, `_poll_pending_pireps` crediting `ChristmasTickets_Business`, and `handle_my_tickets_click`) → `FULL_3CLASS_SMOKE_OK`.


### Session 17 — Added `📖 Guide` Button (Auto-Chunked Ephemeral Guide) & Removed `🔄 Claim Open Return Leg` Button (2026-12-14)
- **Scope completed:** Replaced the `🔄 Claim Open Return Leg` button on `ChristmasLiveBoardView` with **`📖 Guide`** (`custom_id="xmas_board:guide"`).
- **Files modified:**
  - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py):
    - Extracted shared `_split_message_chunks(content, limit=1950)` used by both `_send_dm_chunks()` and `handle_guide_click()`.
    - Added `CHRISTMAS_GUIDE_TEXT` covering the 18-day 5,000 PAX airlift concept, selected East/West airports note, Live Board breakdown, leg-by-leg ticket rules, pilot responsibility rule (return aircraft to `OTHH` or inform staff), 3-class Ticket/Cookie rates, button guide, and DM/support note.
    - Updated `ChristmasLiveBoardView` to remove `claim_open_button` and add `guide_button` (`📖 Guide`), wired to `handle_guide_click()` sending auto-chunked `ephemeral=True` follow-up messages.
- **Verification:**
  - `py -3.12 -m py_compile cogs/christmas_operations.py` → exit code `0`.
  - In-memory smoke test (`xmas_board:claim_open` removed, `xmas_board:guide` present, `CHRISTMAS_GUIDE_TEXT` split into 2 ephemeral chunks ≤ 1950 chars) → `GUIDE_SMOKE_OK`.


### Session 18 — Mockup 3 ("Departure Board") Live Board, Remove `18-Day`, & `3x` Lift / `2x` Non-Lift Multipliers (2026-12-14)
- **Scope completed:**
  1. **Live Board Redesign (Mockup 3 — "Departure Board"):** Updated `_build_board_embed()` in [`cogs/christmas_operations.py`](../cogs/christmas_operations.py) with clean `🎯 Overall Airlift Goal`, quote-styled `✈️ Airlift Pipeline`, and `🎟️ Rewards & Cookie Rates` fields using relevant emojis only.
  2. **Removed `18-Day` references:** Removed `18-Day` from the Live Board and Guide.
  3. **Per-Pilot Lift Multipliers (`3x` Lift / `2x` Non-Lift):**
     - [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json): Set `pirep_multiplier: "200000"` (`2x`) and `pirep_lift_multiplier: "300000"` (`3x`).
     - [`services/christmas_service.py`](../services/christmas_service.py): Added `resolve_christmas_pilot_multiplier()` reusing `pirep_filing_service._get_org_lifts_cache()` & `_resolve_pilot_lift_multiplier()` so active Lift pilots submit `3x` (`300000`) and Non-Lift pilots submit `2x` (`200000`) in `submit_cpsc_pirep()`.
- **Verification:**
  - `py -3.12 -m py_compile services/christmas_service.py cogs/christmas_operations.py` → exit code `0`.
  - In-memory smoke test (dual-pilot `3x` vs `2x` CrewCenter submission + Mockup 3 embed + no `18-Day`) → `MOCKUP3_AND_2X3X_SMOKE_OK`.


### Session 19 — Fix `flighttime` Seconds Parsing, Co-Pilot Embed Updates, & Direct Text+PNG Reward DMs (2026-12-14)
- **Scope completed:**
  1. **Fixed `pireps.flighttime` seconds parsing (`services/christmas_service.py`):** Updated `_extract_pirep_total_minutes()` to divide CrewCenter's `flighttime` (stored in multiplied seconds) by `multi` (when `1 < multi <= 10`) and by `60.0` so short/medium routes (`VABB`, `VTBS`) classify accurately as Economy (`<6h`) / Business (`6–12h`) instead of all defaulting to First Class.
  2. **Fixed Co-Pilot embed updates (`cogs/christmas_operations.py`):** Added `await interaction.response.defer()` before DB lookups in both `DispatchCopilotModal.on_submit()` and `CpscConfirmView.copilot_select()`, then edited the original message (`edit_original_response` / `interaction.message.edit`) so Discord's 3-second deadline never drops the embed update.
  3. **Direct Text + PNG Reward DMs (`cogs/christmas_operations.py`):** Updated `_send_reward_dms()` to send a direct text message (`content`) with the `1920×750` Reward Ticket PNG attached directly (`files=files`, no `embed`) so Discord renders the ticket full-size.
- **Verification:**
  - `py -3.12 -m py_compile services/christmas_service.py cogs/christmas_operations.py` → exit code `0`.
  - In-memory smoke test (CrewCenter `37800/3 -> Economy`, `68400/3 -> Business`, `148500/3 -> First`, `DispatchCopilotModal` & `CpscConfirmView.copilot_select` defer+edit, and direct text+PNG DM) → `ALL_3_FIXES_SMOKE_OK`.


### Session 20 — Route-Duration (Seconds-Based) Ticket Classification (2026-12-14)
- **Scope completed:** Switched 3-class ticket classification (`FIRST` / `BUSINESS` / `ECONOMY`) from CrewCenter PIREP `flighttime` to the scheduled route's `routes.duration` (stored in seconds in MySQL).
- **Files modified:**
  - [`services/christmas_service.py`](../services/christmas_service.py):
    - Added `classify_ticket_by_seconds(duration_seconds)` (`>= 43200s` → First `3:1`, `>= 21600s` → Business `2:1`, `< 21600s` → Economy `1:1`).
    - Added `_resolve_route_ticket_class(origin_icao, dest_icao, pirep_row, dual_pilot)` querying `routes_model.find_route_by_icao(origin, dest)` (with reverse `(dest, origin)` fallback if missing, and `_extract_pirep_total_minutes` fallback if no DB route duration exists).
    - Updated `_poll_pending_pireps()` to classify tickets via `_resolve_route_ticket_class()`.
- **Verification:**
  - `python -m py_compile services/christmas_service.py` → exit code `0`.
  - Inline route-seconds classification check (`classify_ticket_by_seconds(43200/43199/21600/21599)` and `_resolve_route_ticket_class('OTHH'->'KJFK', 'OTHH'->'EGLL', 'VABB'->'OTHH' w/ reverse fallback)`) → `ROUTE_SECONDS_OK`.
  - `pytest --ignore=tests/test_live_fleet_integration.py` hit an unrelated collection error in root `test_real_fleet_status.py` (`ImportError: cannot import name '_aircraft_status_text' from 'cogs.stopped_flight_monitor'`).


### Session 21 — Show Locked OTHH Frames With Staff-Clear Notice & Live Board `🇶🇦` Flag (2026-12-14)
- **Scope completed:**
  1. **Show locked OTHH frames in `/dispatch` (`services/christmas_service.py`):** Kept `christmas_dispatches`-locked registrations visible in `get_dispatchable_frames_at_hub()` (and `_filter_snapshot_frames_at_hub()`), and added an active-dispatch check at the start of `check_frame_schedule_availability()` so selecting a locked frame returns `"<REG> already has a dispatched flight booked (<CODE>). Contact staff to clear it."`.
  2. **Live Board Qatar Flag (`cogs/christmas_operations.py`):** Updated `_build_board_embed()` OTHH Hub line to use `🇶🇦` (`> 🇶🇦 **{hub} Hub:** ...`).
- **Verification:**
  - `python -m py_compile services/christmas_service.py cogs/christmas_operations.py` → exit code `0`.
  - Inline check (`check_frame_schedule_availability('id1', 'A7-AOH')` with active `XMAS-0001`) → `DISPATCH_LOCK_MSG_OK`.


### Session 22 — Hangared-at-OTHH Detection in OryxGate Dispatch Path (2026-12-14)
- **Scope completed:** Added hangared-aircraft hub detection to `get_dispatchable_frames_at_hub()` in [`services/christmas_service.py`](../services/christmas_service.py) so `ON_GROUND` frames without live coordinates (`latitude`/`longitude = None`) are checked via `active_schedule`, `oryxgate.get_aircraft_schedules(..., include_inactive=True)` (`_infer_hub_from_schedules`), and `IFLiveClient.list_aircraft_flights` fallback (all 5-minute cached in `_hangar_location_cache`).
- **Verification:**
  - `python -m py_compile services/christmas_service.py` → exit code `0`.
  - Inline check (`_is_hangared_frame_at_hub` for `OTHH` arrived schedule and `KJFK` origin schedule) → `HANGAR_OTHH_OK`.


### Session 23 — Activate 2026-Branded Cookie Dropper (`cogs/special_events.py`) (2026-12-14)
- **Scope completed:**
  - Updated [`cogs/special_events.py`](../cogs/special_events.py): Switched `EVENT_NAME` to `"christmas_2026"`, kept festive red embed color (`0xc41e3a`) with 2026 footer via shared `build_cookie_drop_embed()`, migrated all Cookie drop/balance/admin DB calls to strict `event_transaction_model` methods (`check_strict_duplicate`, `add_strict_transaction`, `get_strict_balance`, `get_strict_top_holders`, `get_strict_records`), and removed `pirep_checker` / `poll_pireps` so legacy 2025 `CHMS` PIREP payouts cannot run.
  - Wired `"cogs.special_events"` into [`bot.py`](../bot.py) `extensions` (no `shop_cog.py` changes yet).
- **Verification:**
  - `python -m py_compile cogs/special_events.py bot.py` → exit code `0`.
  - Inline check (`EVENT_NAME == 'christmas_2026'`, maroon `0x8A1538`, `pirep_checker` removed) → `COOKIE_DROPPER_2026_OK`.


### Session 24 — Clean Live Event Switch (`christmas_2026_live`), Manual Dispatch (`/xmas-admin manual_dispatch`), & Ayush Help Notice (2026-12-15)
- **Scope completed:**
  1. **Zero-SQL Clean Event Start (`christmas_2026_live`):**
     - [`database/christmas_model.py`](../database/christmas_model.py): Switched `DEFAULT_EVENT_NAME` to `"christmas_2026_live"` and removed `WHERE event_name = %s` in `generate_next_dispatch_code()` so `XMAS-XXXX` increments globally without colliding with prior test codes.
     - [`assets/christmas_2026_config.json`](../assets/christmas_2026_config.json): Set `"event_name": "christmas_2026_live"`.
     - [`cogs/special_events.py`](../cogs/special_events.py): Set `"EVENT_NAME": "christmas_2026_live"`.
  2. **Staff Manual Dispatch Override:**
     - [`services/christmas_service.py`](../services/christmas_service.py): Added `manual_create_dispatch(pilot, registration, operation, destination_icao, copilot=None)` supporting OryxGate + IF Live org-aircraft fallback so staff can dispatch any valid QR passenger frame even if it doesn't appear in `/dispatch`.
     - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py): Added `/xmas-admin manual_dispatch` (with crew DM briefing delivery, `CANDY_LOGS_CHANNEL_ID` logging, and Live Board refresh).
  3. **Highlighted Ayush Dispatch Help Notice:**
     - [`cogs/christmas_operations.py`](../cogs/christmas_operations.py): Added highlighted `> ⚠️ **Dispatch Issue?** ... Contact **Ayush** for a **manual dispatch**.` notice to `_build_board_embed()` and `handle_dispatch_click()`.
- **Verification:**
  - `python -m py_compile database/christmas_model.py services/christmas_service.py cogs/christmas_operations.py cogs/special_events.py` → exit code `0`.
  - Inline check (`christmas_2026_live` config/model/cog + `manual_create_dispatch` / `admin_manual_dispatch`) → `LIVE_RESET_AND_MANUAL_DISPATCH_OK`.
- **Update (Hide locked frames):** Restored `_strip_reg(reg) in locked_regs` exclusion in `get_dispatchable_frames_at_hub()` and `_filter_snapshot_frames_at_hub()` so frames with an active dispatch do not appear in the `Dispatch Flight` dropdown (while keeping the race-condition guard in `check_frame_schedule_availability()`).
- **Update (Route filter & empty dispatch message):** Added `_filter_frames_with_christmas_routes()` in [`services/christmas_service.py`](../services/christmas_service.py) so aircraft types without any Christmas East/West routes (e.g. `A321`) are hidden in Step 1; updated the empty-frames message in [`cogs/christmas_operations.py`](../cogs/christmas_operations.py) to explain all aircraft are booked/not at `OTHH`, staff permission to ferry back, and checking the Live Website / contacting Ayush for manual dispatch.
- **Update (Festive IF Live briefing):** Updated `IFScheduleRequest.briefing` in `create_dispatch()` to festive Christmas Special Event messages for Leg 1 and Leg 2.
- **Update (Fix `manual_create_dispatch` `livery_content_id` lookup):** Updated `manual_create_dispatch()` to read `livery_content_id` from OryxGate `get_aircraft()` and match via `fleet_service.match_aircraft_by_if_id()` / `ifaircraftid` + `ifliveryid` (fixing `A7-BAJ (Unknown) does not have a configured passenger capacity`).
- **Update (`assets/fleet_frames.json` fallback):** Added `_load_fleet_frames()` fallback in both `get_dispatchable_frames_at_hub()` and `manual_create_dispatch()` so frames whose new `livery_content_id` is not yet in MySQL `aircraft` (e.g. `A7-BAJ` → `B77W`, `412 PAX`) still resolve cleanly (`A7_BAJ_RESOLVED_OK B77W 412`).
- **Update (Remove false `sched is None` auto-cancel):** Removed `sched is None` auto-cancellation in [`services/christmas_service.py`](../services/christmas_service.py) (`create_dispatch` and `_sync_if_live_legs`) so cached OryxGate schedule omissions never cancel active dispatches; removed OTHH Xmas notice from [`cogs/stopped_flight_monitor.py`](../cogs/stopped_flight_monitor.py).


### Session 25 — Phase 2: Ticket → Cookie Exchanger, Flyer Role Flight Gate, & Hide Cookie Values (2026-12-18)
- **Scope completed:**
  1. **Christmas Flyer Role Gate & 2026 Shop Isolation ([`cogs/shop_cog.py`](../cogs/shop_cog.py), [`database/christmas_model.py`](../database/christmas_model.py), [`bot.py`](../bot.py)):**
     - Added `ChristmasModel.has_pilot_flown_christmas(pilot_id)` checking at least 1 non-cancelled Christmas leg (`pilot_id` or `copilot_id`) with `pax_credited = 1` or `pirep_id IS NOT NULL`.
     - Updated `ShopCog` (`ConfirmPurchaseView`) to isolate 2026 Christmas shops onto `christmas_service._event_name()` (`Cookies`) and enforce `has_pilot_flown_christmas` before allowing `Christmas Flyer Role` purchases.
     - Enabled `"cogs.shop_cog"` in [`bot.py`](../bot.py).
  2. **Ticket → Cookie Exchanger UI ([`cogs/christmas_operations.py`](../cogs/christmas_operations.py)):**
     - Added `🍪 Exchange Tickets` (`xmas_board:exchange_tickets`) to `ChristmasLiveBoardView`, `TicketExchangeView` (per-class buttons `First 3:1`, `Business 2:1`, `Economy 1:1`), and `TicketExchangeModal` wired to `ChristmasService.exchange_tickets_to_cookies()`.
  3. **Removed Cookie / Rate Exposures from Christmas Ops ([`cogs/christmas_operations.py`](../cogs/christmas_operations.py), [`services/boarding_pass_service.py`](../services/boarding_pass_service.py)):**
     - Removed Cookie values and `3:1`/`2:1`/`1:1` Cookie rates from Reward DMs, `🎟️ My Tickets` (embed + leaderboard), `_build_board_embed`, `CHRISTMAS_GUIDE_TEXT`, and the Reward Ticket PNG Route pill.
- **Verification:**
  - `python -m py_compile bot.py database/christmas_model.py services/boarding_pass_service.py cogs/shop_cog.py cogs/christmas_operations.py` → exit code `0`.
  - Inline check (`_build_board_embed` has no Cookie text, `exchange_tickets_button` present) → `PHASE2_SHOP_AND_EXCHANGER_OK`.
