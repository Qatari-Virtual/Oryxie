# Documentation Maintenance & Change Log

Tracks documentation syncs, cleanup proposals, and notable doc-vs-code/DB findings across **Oryxie**.

---

## 2027-01-02 — Events v2 Follows the Current Event Rules

- `cogs/events_messenger.py` no longer posts announcements. Leaders copy the text from the website.
- Leading more than 2 events in a week needs the CMO. They ask on the website, and the CMO gets a DM with Approve and Decline buttons.
- Discord events are created 30 hours before departure, only for events with a leader, and the leaders get the link in a DM.
- The weekly schedule has the hosting note. New file `services/events_v2_rules.py`. No database changes. Still off until `EVENTS_V2_DB_NAME` is set.

---

## 2027-01-02 — Restored 6-Hour Stopped-Flight Wait (Option 2) & Cross-Repo Issues

- **Root cause:** `OryxGate`'s `_NEEDS_NOTIFICATION` query (`app/repositories/monitors.py`) only checked `(monitor_type = 'stopped' AND alert_message_id IS NULL)` with no elapsed-time filter, so `StoppedFlightMonitor` posted recovery embeds immediately upon stop instead of waiting 6 hours.
- **Temporary fix in `Oryxie` (Option 2):** Added `STOPPED_FLIGHT_MIN_HOURS = 6` check against `timer_started_at` in `cogs/stopped_flight_monitor.py` before posting recovery alerts.
- **Copy & doc alignment:**
  - Updated `FLIGHT_RULES` in `cogs/request_flight_cog.py` to remove retired 7h/9h wave text and state the 6-hour single recovery claim rule.
  - Updated `docs/architecture.md`, `docs/cogs/catalog.md`, `docs/database/overview.md`, `docs/live-operations-updates-plan.md`, `docs/live-revamp-github-issues.md`, `docs/live-db-cleanup-proposal.md`, and `docs/oryxgate-integration-plan.md` to reflect the 6-hour wait and link tracking issues.
- **Tracking issues:**
  - [`Qatari-Virtual/OryxGate#117`](https://github.com/Qatari-Virtual/OryxGate/issues/117) — Enforce 6-hour wait centrally via `monitor_stopped_hours=6` (zero DB DDL).
  - [`Qatari-Virtual/Oryxie#335`](https://github.com/Qatari-Virtual/Oryxie/issues/335) — Remove temporary Oryxie client-side 6-hour guard once `OryxGate#117` is deployed.

---

## 2027-01-02 — Events v2 Messenger

- New cog `cogs/events_messenger.py` posts the event messages that the Oryxspace website asks for, with `database/events_v2_model.py` and `services/events_v2_messages.py`. It is off until `EVENTS_V2_DB_NAME` is set, and the current events cogs keep working.
- How it works, the test steps and the cutover checklist are in [`events-v2-progress.md`](./events-v2-progress.md). No database changes from the bot.

---

## 2027-01-02 — Automatic Discord Events Instead of Scheduled Announcements

- Removed `/schedule-event-announcement`, and the bot no longer posts event announcements. Hosts announce their events themselves.
- The bot creates the Discord event of every claimed event 30 hours before departure and sends its link to the hosts in a DM, to put in their announcement. Hosts can add the aircraft, server and other details with a button; these are only shown in the description of the Discord event.
- Announcements that were already scheduled aren't posted anymore. Their Discord events stay, and the hosts get the link.
- `cogs/event_discord_events.py` and `services/events/discord_events.py` replace `event_schedule_announcement.py`, `event_announcement_poster.py`, `event_announcement_image.py` and `scheduled_announcements.py`. No database changes.

---

## 2027-01-02 — POTW/LOTW Review Before Every Vote

- All POTW and LOTW entries first go to the review channel, also with more than 3. Only the CMO and Marketing Manager are pinged there. After **Approve All**, the staff vote (more than 3 entries) or the public vote starts. Nothing starts without an approval; there is one reminder after 2 hours (`review_reminder_minutes`).
- The note for staff about a week without entries also goes to the review channel.
- New round status `review` in `potw_lotw_rounds.status`, which is a text column, so no database change was needed.

---

## 2026-12-31 — Hosting Note in the Weekly Event Announcement

- The weekly event announcement now ends with how to lead a vacant event or host one on an empty day (`HOSTING_NOTE` in `services/events/parser.py`). The Event Coordinator and Event Leader pings stay below it.
- Announcements that are already posted only get it if they are republished.

---

## 2026-12-31 — Google Sheets API Guide

- Added [`Google_Sheet_api.md`](./Google_Sheet_api.md): all 17 endpoints and 74 `batchUpdate` actions of the Google Sheets API, which ones Oryxie uses, limits, errors, feature ideas and examples. No code changed.

---

## 2026-12-30 — POTW/LOTW Weeks Count Mondays

- The first Monday of a month now starts its "1st Week" in announcements, staff threads and notes, so 4-10 January 2027 is the 1st Week of January. Before, it was the 2nd, because week 1 was the week with the 1st.
- Only the shown name changed (`week_heading`). The saved `week_number` counts as before, so weeks that are already saved keep their number.

---

## 2026-12-30 — Removed `/potw-lotw-message`

- `PotwLotwTopicsCog` announces POTW and LOTW from the topics sheet, so the command was removed. `cogs/potw_lotw_message.py` keeps the text and images of the announcement and is no longer an extension.
- A topic that is still missing on Thursday 1200Z now means no POTW or LOTW that week.

---

## 2026-12-30 — New POTW and LOTW Images

- Replaced the images of the weekly announcements: `assets/potw.jpg`, and `assets/lotw.jpg` instead of `assets/lotw.png`.

---

## 2026-12-30 — Message for POTW/LOTW Weeks Without Entries

- If nobody enters POTW or LOTW, the bot now posts a short, funny message in the public channel when entries close, with the time of the next topic. Nobody is pinged, and the note for staff stays.
- It is skipped if entries were removed, because then "no POTW posted" wouldn't be true, and if the next topic is already due.

---

## 2026-12-30 — Separate Review Channel for Small POTW/LOTW Weeks

- With 3 or fewer entries there is no staff vote, so the POTW or LOTW thread now goes to the review channel (`staff_review_channel_id` in `assets/live_dispatch_center_config.json`) and pings only the CMO and Marketing Manager. Both roles can remove entries.
- With more than 3 entries nothing changes: the thread goes to the staff channel of the category and pings the staff role to choose the Top 3.

---

## 2026-12-29 — Fleet Confirmations Go to the Booking Channel

- When an assignment is removed, with the Dispatch Center button or `/remove-assignment`, the public confirmation now goes to the booking channel (`assignment_log_channel_id`), like bookings already did. Before, it was posted where the button was pressed.
- If the bot can't post in the booking channel, it no longer posts next to the panel instead. The pilot still gets the private answer, and the problem is logged.

---

## 2026-12-29 — Mentions and Images in Event Announcements

- `@name` in the form of `/schedule-event-announcement` becomes a real mention, because Discord doesn't offer mentions in forms. If the bot isn't sure who a name is, the preview has a member list to choose from. People who are mentioned get a ping, roles don't.
- The form has an optional image. The bot keeps it in the weekly thread until it posts the announcement, because Discord soon deletes files from forms. With an image, the bot also needs **Attach Files** in the events channel.
- A missing @everyone now goes under the heading instead of above it. `@ everyone` counts as @everyone, so it isn't added twice.
- `discord.py` 2.7 or newer is needed for the image field.

---

## 2026-12-29 — Scheduling Tip After a Claim

- Someone who claims an event that already has a departure time now also gets the scheduling tip in the weekly thread. Before, it only came after `/set_event_time`.
- `/schedule-event-announcement` now says that the bot creates the Discord event.

---

## 2026-12-29 — Riddle Shop Tells Buyers What Staff Did

- When staff press **Mark Delivered** or **Cancel and Refund**, the buyer gets a direct message. A refund shows how many points they got back.
- If the message can't be sent, the purchase message tells staff.

---

## 2026-12-29 — Unclaimed Event Ping and Scheduling Tip

- If nobody has claimed an event 30 hours before it starts, the bot pings the Event Coordinator and Event Leader roles once in the weekly thread. Events without a time count as 18:00Z.
- There is no ping if the sheet lists a lead, or if a claim was cancelled in the last 30 hours, because the cancellation has its own message. After the weekly announcement, the bot waits an hour first.
- When `/set_event_time` sets or changes a time, the bot tells the hosts in the weekly thread that they can use `/schedule-event-announcement`, unless an announcement is already scheduled.

---

## 2026-12-29 — Members Can Remove Their Own POTW/LOTW Entry

- **Remove Entry** on a forum post now also works for the member who made the post. After a private confirmation, the bot removes the entry and deletes the post.
- Members can do this once per competition per week, until entries close, and then enter one more post. **Delete Previous Post** counts as that one time. A removal by staff doesn't.
- Discord can't hide a button from other members, so they get a private message that it isn't their post.

---

## 2026-12-29 — Activity Check Report, Form and Reminder

- Every Monday the bot posts one report in the staff channel: who hosted how many events, streaks, and events without a host.
- The message to a Coordinator who didn't host shows the events that are still free, and has a **Send My Reason** button that opens a form. Answering with a normal message still works, as long as the check is the last thing the bot sent them.
- On Thursday from 11:00 UTC, Coordinators without an event get a reminder if events are still free. Everyone gets it at most once a week.
- Staff no longer get a separate "DM Sent" message, because "Waiting for their reply" says the same.
- An answer after the 7 days is saved, and the Coordinator is told to contact the CMO.

---

## 2026-12-29 — Coordinator Activity Check Fixes

- A Coordinator who is listed as lead in the Google Sheet now counts as active, also without a claim in the bot. Before, they still got the "you did not host" message.
- A normal direct message now counts as an answer, not only a Discord reply to the bot's message. The bot thanks them for it.
- The check knows that an event can have several hosts: a free second spot counts as a chance to claim.
- The check runs once on Monday instead of every minute. It is still tried again if it fails.

---

## 2026-12-29 — Asking to Lead More Events

- Everyone can now claim 2 events a week by themself. Before, only Event Coordinators had this limit. Anyone who already leads more keeps them.
- Event Coordinators and Event Leaders with 2 events get an **Ask the CMO** button in `/claim_event`. The request is posted in the weekly event thread, where only the CMO can approve or deny it. An approval counts for that one event.
- A request ends by itself if someone else takes the last spot, the event departs or it is removed from the schedule. The person can also cancel it.
- `/claim_event` now says exactly why an event can't be claimed.

---

## 2026-12-29 — Several Hosts per Event

- Added `/set-event-hosts`. The CMO chooses how many people can host an event, from 1 to 5. Every event starts with 1. If that opens a spot, the bot says so in the weekly thread without a ping.
- `/claim_event` shows an event until all its spots are taken. The weekly announcement, the Google Sheet and `/event_status` show every host.
- All hosts of an event have the same departure time and share one announcement. The announcement stays as long as one of them leads the event.
- The CMO can now cancel any claim, and the list in `/cancel_event_claim` shows names instead of IDs.
- Fixed: an update of the lead and time could stay stuck if the bot stopped halfway and the claim then changed.

---

## 2026-12-29 — Post Scheduled Event Announcements

- `/schedule-event-announcement` is now switched on. As soon as a lead schedules an announcement, the bot creates the Discord event in the main server. 24 hours before departure, it posts the announcement in the events channel with a link to that event.
- If the departure time changes, the posting time and the Discord event move along and the lead is told. If the lead cancels or the event leaves the sheet before the announcement is posted, the announcement and the Discord event are cancelled.
- The "Announcement time!" message is only sent to leads who didn't schedule an announcement.
- The Executive roles of the staff server and the main server now both work for the event commands, also if `EVENT_EXECUTIVE_ROLE_ID` isn't set.

---

## 2026-12-29 — Riddle Shop Stock and POTW/LOTW IDs

- The Riddle Shop now has weekly stock for everyone together: 5 × 5 Hours, 3 × 10 Hours and 2 × 3x Multiplier. The Riddle Solver role has no limit. A new riddle restocks the shop, and the bot edits the one shop message itself. No database changes are needed.
- The bot now finds the POTW/LOTW submissions forum and the Entertainment role by ID (`submissions_channel_id` and `entertainment_role_id` under `potw_lotw`), so renaming them no longer stops entries or pings.

---

## 2026-12-29 — Schedule Event Announcements

- Added `/schedule-event-announcement`. A lead writes the announcement of an event they claimed, checks a private preview, and schedules it for 24 hours before departure. Running it again lets them edit or cancel it.
- The command says it isn't set up yet until `events.announcement_channel_id` is filled in `assets/live_dispatch_center_config.json`.

---

## 2026-12-29 — Saved Items for Event Announcements

- `EventsModel` can now save scheduled announcements, the number of hosts per event and extra-event requests (`get_saved_item`, `find_saved_items`, `create_saved_item`, `change_saved_item`).
- They share the table `events_blank_schedule_reminders`, so no database changes are needed. The keys start with `A`, `H` or `L`, and the data is JSON in `last_error`.

---

## 2026-12-29 — Event Claim Checks

- Fixed `EventsService` logging a full error every 5 minutes for claims that were already announced. A post by the bot with the right claim ID now counts as delivered, even if its text has changed since.
- If a saved claim message really can't be verified, the bot logs one warning with the reason and leaves it alone until a restart.
- Claims now stay on their event when sheet rows move, or when an event is renamed or moved to another day. `keep_event_ids` gives events the IDs they were saved with. Only an event that is gone from the sheet loses its claim, and this is logged.
- A failed database read no longer updates the announcement as if nobody had claimed anything. The update stops with an error instead. An empty time cell in the sheet no longer clears a claim's departure time.
- Added a 24-hour "Announcement time!" message in the weekly thread, which pings the lead of each claimed event. No table changes are needed.
- Fixed the empty-sheet reminders 24, 12 and 1 hour before the weekly post. Their key was too long for `events_blank_schedule_reminders.week_id`, so they were never sent.
- `/event_status` shows the next event, when to announce it, and next week's events and post time.

---

## 2026-12-28 — API Access sign-in reminder

- Added `cogs/api_access_reminder.py`, `OryxGateManager.get_if_login_status`, three methods in `database/if_live_tokens_model.py`, `API_ACCESS_URL`, and a catalog entry. New column `live_if_oauth_tokens.reauth_notified_at`, to be added by hand before release.

---

## 2026-12-28 — POTW/LOTW Voting

- Added `cogs/potw_lotw_voting.py`, `database/potw_lotw_model.py` and `services/potw_lotw_service.py`, and documented `PotwLotwVotingCog` in [`docs/cogs/catalog.md`](./cogs/catalog.md). It covers entries, staff voting, public voting and the winner announcement.
- Added `cogs/potw_lotw_topics.py`, `services/photo_topics_service.py` and `api/google_sheets_topics.py`. They announce the weekly topics from a Google Sheet, using the service account of the weekly events.
- A member with two posts in one category can now choose which one to delete. This needs **Manage Threads** in the submissions forum.
- A single entry now wins without voting, and the winner gets the Champion Spotter or Smooth Operator role. This needs **Manage Roles**, with the bot's role above both.
- The bot adds the winner's 5 hours to `pilots.transhours` in the same transaction that closes the round. No table changes are needed. A winner without exactly one active pilot account gets a DM to open a ticket for the CMO.
- Fixed: a restart during public voting could turn off the new vote buttons while finishing the previous week.
- `/potw-lotw-message` now saves the weekly round, offers next month's first week near the end of a month, and finds the submissions forum.
- Added the riddle and photo voting models and services to the [database](./database/overview.md) and [services](./services/overview.md) overviews and the [repository map](./repository-map.md).
- Needs the three photo voting tables, which the CEO creates manually (Qatari-Virtual/Oryxie#308). Until they exist, the announcement is still posted, but no entries are collected.

---

## 2026-12-28 — Weekly Riddles

- Added `cogs/riddles_cog.py`, `cogs/riddle_shop_cog.py`, `cogs/cog_helpers.py`, `services/riddle_service.py`, `services/weekly_schedule.py`, `services/staff_roles.py` and `database/riddles_model.py`.
- Documented `RiddlesCog` and `RiddleShopCog` in [`docs/cogs/catalog.md`](./cogs/catalog.md).
- Needs the four riddle tables, which the CEO creates manually (Qatari-Virtual/Oryxie#303). Until they exist, the riddle schedule logs an error every 5 minutes and the riddle and shop commands reply that they aren't available. The rest of the bot is not affected.

---

## 2026-12-25 — Documentation Drift Sync & Live DB Cleanup Pitch Proposal

**Triggered by:** Full read-only audit of all `.md` files across `Oryxie` and `OryxGate`, plus inspection of live MySQL schemas/row counts and OryxGate branch `origin/feat/takeoff-stopped-monitor-support` (`e1274bf`).

### Files Created
- [`docs/live-db-cleanup-proposal.md`](./live-db-cleanup-proposal.md): Plain-English team pitch explaining how OryxGate replaces duplicated bot state and proposing a safe simplification of the 9 `if_*` Live monitoring tables down to 3 tables (`if_schedule_monitor_state`, `if_dm_events`, `if_aircraft_alerts`) while retiring `if_route_ready_schedule_state` (2,295 rows). Includes live row counts, 6 end-to-end examples, zero-downtime rollout plan, FAQ, and CEO decision checklist. *(Zero DB or Python changes made.)*
- [`docs/changelog.md`](./changelog.md): Created this documentation change log (no prior changelog file existed in the repo).

### Files Updated (Oryxie Documentation Drift Fixed)
- [`docs/database/overview.md`](./database/overview.md):
  - Fixed stale table and model names to match live MySQL and `database/*.py` (`if_stopped_flight_incidents`, `if_stopped_flight_dm_events`, `if_aircraft_status_logs`, `if_aircraft_route_availability`, `if_aircraft_reengagement_logs`, `live_if_oauth_tokens`, `featured_routes_model.py` / `featured_routes`, plus added `ChristmasModel` / `christmas_dispatches`).
  - Removed obsolete "separate `featured_routes` DB / `featured_routes_mysql_schema.sql`" section.
  - Updated schema migration rules to match `AGENTS.md` (CEO executes all DDL manually; no `.sql` schema files kept in repo).
  - Flagged the `if_stopped_flight_incidents` legacy column naming mismatch (`one_hour_sent`..`four_hour_sent` vs. 6h/7h/8h/9h rules).
- [`docs/oryxgate-integration-plan.md`](./oryxgate-integration-plan.md):
  - Updated Upstream Contract and Phase 5.1 to reflect OryxGate commit `e1274bf` on `origin/feat/takeoff-stopped-monitor-support`: `STOPPED` event emission, `GET /api/v1/fleet/aircraft/{registration_or_id}/flights`, new `LiveAircraftState` fields (`is_hangared`, `is_parked`, `v3_state`, `position_updated_at`, `nearest_airport_icao` — noting `airport_coords` is not yet wired in `fleet.py`), and full schedule timestamps sorted by `(aircraft_id, sequence)`.
  - Cross-linked `docs/live-db-cleanup-proposal.md`.
- [`docs/live-operations-updates-plan.md`](./live-operations-updates-plan.md):
  - Added note flagging that `if_stopped_flight_incidents` still uses legacy column names `one_hour_sent`, `two_hour_sent`, `three_hour_sent`, and `four_hour_sent` even though runtime thresholds are now **6h / 7h / 8h / 9h**.
- [`docs/repository-map.md`](./repository-map.md):
  - Removed non-existent `database/*.sql` schema filenames and updated `database/` model listings (`featured_routes_model.py`, `christmas_model.py`, `events_model.py`, `checkride_model.py`, real table names, and `database/migrations/001_events_schema_reference.sql` reference note).
- [`README.md`](../README.md):
  - Updated Feature Routes section to match current implementation (`cogs/featured_routes.py` constants, `featured_routes_model.py`, main MySQL DB, `/featured_routes_preview`, removed stale CrewCenter blocker paragraph and obsolete `featured_routes_config.py` / separate DB references).
  - Removed obsolete references to missing `database/*.sql` files in Route-Ready and Stopped-Flight setup notes and linked `AGENTS.md` + `docs/live-db-cleanup-proposal.md`.
- [`docs/README.md`](./README.md):
  - Added index links for `live-db-cleanup-proposal.md` and `changelog.md`.

### Noted (Not Edited — Lives in `OryxGate` Repo)
These documentation drifts were identified in `C:\Users\anand\Qatari-Virtual\OryxGate` and left untouched because only Oryxie docs were requested:
- `OryxGate/docs/developer-guide.md` still omits `e1274bf` additions (`STOPPED` event, `/aircraft/{id}/flights`, schedule timestamps, ground visibility fields).
- Several OryxGate docs (`architecture.md`, `fleet-fusion-engine.md`, `configuration-spec.md`, `verification-guide.md`, `tasks-and-sprints.md`) still mention IF v2 even though `upstream-integrations.md` notes v2 is deprecated in favor of PublicApi v3.
- `OryxGate/docs/roadmap.md` still shows Phases 3–6 unchecked.
- Also noted code gap on `e1274bf`: `app/api/v1/fleet.py` does not yet pass `airport_coords` into `fuse_fleet()`, so `nearest_airport_icao` currently returns `null`.

### Follow-Up Update (2026-12-25) — `OryxOps` Audit Added to Proposal
- Audited `C:\Users\anand\Qatari-Virtual\OryxOps` (`dev`, docs, backend code, and unmerged `origin/83-task-68` branch).
- Updated [`docs/live-db-cleanup-proposal.md`](./live-db-cleanup-proposal.md) with Section 8 (**Impact on `OryxOps` & Cross-Repo Decisions**):
  - Confirmed `OryxOps` only touches `if_stopped_flight_incidents` and `if_ground_takeoff_monitor_state` (none of the other 7 `if_*` tables; `cargo_v2_*` uses a separate sandbox DB).
  - Listed the exact **5 `OryxOps` backend files** (+ 3 test files) to update if Option A (9 → 3 tables) is approved while `OryxOps` is still in development.
  - Flagged the 3 cross-repo conflicts for CEO sign-off: `15m/30m` vs. `6h/7h/8h/9h` stopped-flight rules, `lifecycle` naming + `stopped_at_tod == False` filter, and preventing duplicate enforcement workers, plus the SQLAlchemy `one_hour_sent`..`four_hour_sent` crash warning.
  - Renumbered rollout, decisions, and FAQ sections (`9`–`11`).

### Follow-Up Update (2026-12-25) — Locked In `OryxGate`-Owned Direction & IF 26.6 Flight Lock Note
- Updated [`docs/live-db-cleanup-proposal.md`](./live-db-cleanup-proposal.md) for CEO sign-off:
  - Removed the "pick `Oryxie` or `OryxOps` worker" option — locked in **`OryxGate` as sole writer & timer/unassign enforcer** (`if_schedule_monitor_state`, `if_aircraft_alerts`), **`Oryxie` for Discord DMs only** (`if_dm_events`), and **`OryxOps` for Web UI only** (zero `if_*` SQL).
  - Added Infinite Flight **26.6 24-hour Flight Lock** findings (manual admin override on IF Live website; no dedicated unlock endpoint in PublicApi v3 yet; scheduled flights remain unaffected via v3 crew endpoints).
  - Simplified rollout steps and CEO decision checklist to **4 approvals**.

### Follow-Up Update (2026-12-25) — Draft Cross-Repo GitHub Issues Created
- After CEO approval of the `OryxGate`-owned architecture, created [`docs/live-revamp-github-issues.md`](./live-revamp-github-issues.md) with **17 draft GitHub Issues** across all scopes (`DB-1`–`DB-2`, `GATE-1`–`GATE-6`, `ORYXIE-1`–`ORYXIE-5`, `OPS-1`–`OPS-4`), formatted to each repo's conventions (SDD for `OryxGate`, Discord-only/DM-only for `Oryxie`, and `OryxOps/AGENTS.md` issue template for `OryxOps`).
- Awaiting user review & confirmation of the 3 items at the top of the doc before creating any issues on GitHub.

### Follow-Up Update (2026-12-25) — Removed Wave 1/2/3 Escalation from Draft Issues & Proposal
- Read current `cogs/stopped_flight_monitor.py` line-by-line and removed all Wave 1 / Wave 2 / Wave 3 / 7h / 8h / 9h escalation wording from [`docs/live-revamp-github-issues.md`](./live-revamp-github-issues.md) and [`docs/live-db-cleanup-proposal.md`](./live-db-cleanup-proposal.md).
- Aligned both docs to the **exact current UX** — automatically posting `🛑 Stopped Flight Recovery · {REG}` + **`✈️ Claim & Recover`** button when `OryxGate` detects `STOPPED` / `STOPPED_TOD` (no manual staff `/announce-stopped-flight` required), auto-closing on claim or resolve.
- Recorded user confirmations: skip backfilling 681 old `if_live_flight_dm_trackers` rows, default labels, unassigned, milestone **`Live Revamp v1`**. Still waiting for user's explicit go-ahead before creating any GitHub issues.

### Follow-Up Update (2026-12-25) — All 17 GitHub Issues Created Across All 3 Repos
- Created milestone **`Live Revamp v1`**, labels, and all **17 cross-linked issues** (unassigned) via GitHub CLI:
  - `Qatari-Virtual/OryxGate`: `#84` (`DB-1`), `#85`–`#90` (`GATE-1`–`GATE-6`), `#91` (`DB-2`)
  - `Qatari-Virtual/Oryxie`: `#290`–`#294` (`ORYXIE-1`–`ORYXIE-5`)
  - `Qatari-Virtual/OryxOps`: `#137`–`#140` (`OPS-1`–`OPS-4`)
- Updated [`docs/live-revamp-github-issues.md`](./live-revamp-github-issues.md) with the complete clickable live issue index.

### Implementation Update (2026-12-31) — `ORYXIE-2` (`#291`) & `ORYXIE-3` (`#292`) Completed on `dev`
- **Verified live `OryxGate` contract** (`main` @ `938253f`, PR #114) and MySQL (`if_schedule_monitor_state` & `if_aircraft_alerts` exist with `0` rows; `if_dm_events` not created yet).
- **Files modified:**
  - `api/oryxgate_manager.py` (`ORYXIE-2` / `#291`): Added `OryxGateConflictError` (HTTP `409`) and 9 typed methods matching `OryxGate`'s live routes: `get_fleet_events()`, `get_aircraft_flights()`, `get_monitors()`, `get_monitor()`, `ack_monitor()`, `claim_monitor()`, `release_monitor()`, `get_alerts()`, `ack_alert()`.
  - `cogs/stopped_flight_monitor.py` (`ORYXIE-3` / `#292`): Refactored to a thin Discord notifier backed by `OryxGate` (`GET /monitors`, `POST /monitors/{id}/ack`, `POST /monitors/{id}/claim`, `GET /alerts`, `POST /alerts/{id}/ack`). Auto-posts `Stopped Flight Recovery` embeds + `Claim & Recover` button (custom ID `stopped_claim:{REG}:{schedule_id}`, legacy `stopped_claim:{REG}` still supported), auto-closes on `claimed` / `resolved` / `unassigned`, keeps `/announce-stopped-flight` manual fallback, posts fleet status changes & route-exhaustion alerts from `/alerts`. Zero direct SQL and zero `if_live_manager` calls.
  - `cogs/takeoff_window_monitor.py` (`ORYXIE-3` / `#292`): Refactored to a thin Discord DM notifier backed by `OryxGate` (`GET /monitors?monitor_type=takeoff&needs_notification=true`, `POST /monitors/{id}/ack`, `GET /monitors?monitor_type=takeoff&lifecycle=unassigned`). Silently seeds already-unassigned historical rows on startup to prevent restart DM spam. Removed `TABLE_DDL`, `_ensure_table`, direct `if_ground_takeoff_monitor_state` SQL, local timer math, and direct `if_live_manager` calls.
- **Verification:** `py -3.12 -m py_compile` passed (`PY_COMPILE_EXIT=0`). Inline async smoke test covering all 9 `OryxGateManager` methods, `StoppedFlightMonitor` auto-announce/ack/auto-close/alerts/claim (`200` & `409`), and `TakeoffWindowMonitor` warning/ack/silent-seed/expiry passed (`SMOKE_ALL_OK`). Note: `pytest` is not installed in the system `py -3.12` environment.
- **Important note for Bumy:** Before turning on `MONITOR_ENABLED=true` in `OryxGate`, deploy this `Oryxie` change (so `Oryxie` stops competing on `if_ground_takeoff_monitor_state` / `if_aircraft_*`). Also note `OryxGate`'s monitor worker does not check Discord `EXECUTIVE_ROLE_ID` exemptions when auto-releasing expired takeoff bookings. `if_dm_events` (`ORYXIE-1` / `#290`) still needs to be created by the CEO.
