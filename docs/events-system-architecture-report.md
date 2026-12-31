# Oryxie Events System Architecture Report

**Audience:** Ayush, Bumy, and the project team  
**Source reviewed:** Current Oryxie workspace code. No production service or database was accessed.

## Executive summary

The Events feature is a set of Discord Cogs backed by an Events service, a Google
Sheets client, a parser, and an `EventsModel` that persists schedules and workflow
state in MySQL. Discord commands and scheduled jobs enter through Cogs. The service
coordinates Discord and Google Sheets operations; the model performs database
queries through the shared `DatabaseManager`.

The code currently requires seven Events-related tables, including
`events_weekly_claim_sync`. The application checks for these tables at startup but
does not create or alter them. No Events-specific SQL schema file is present in the
workspace, so exact production column types and indexes have not been verified.

The synchronization queue provides persistent pending/complete state and error
recording, but it does not provide a revision, lease, or compare-and-set protection
for external edits. Consequently, the current code should not be described as
guaranteeing that it will never overwrite a newer manual edit to Google Sheets or
Discord.

## 1. Overall architecture

### How the parts fit together

`bot.py` constructs one `DatabaseManager`, one `EventsModel`, and one
`EventsService`, then loads the Events Cogs as Discord extensions. The Cogs use
Discord interactions and scheduled loops; they call the service/model rather than
embedding all business logic in command handlers.

```text
Discord users and scheduled jobs
                 |
       Events Discord Cogs
                 |
          EventsService
           /          \
          /            \
 EventsModel       GoogleSheetsEventsClient
      |                    |
 DatabaseManager      Google Sheets API
      |
   MySQL

 EventsService also uses discord.py to read/send/edit
 Discord messages, threads, and direct messages.
```

`services/events/parser.py` converts worksheet rows into `Event` records, handles
dates and Zulu times, and builds announcement text. `services/events/config.py`
loads channel, role, spreadsheet, and column settings. The CMO and Marketing
Manager role IDs are constants in that config module.

### Events Cogs

| Cog | Main responsibilities |
|---|---|
| `EventsAnnouncementCog` in `cogs/events_announcement.py` | Publishes the weekly announcement on Sunday at 16:00 UTC; catches up a recent missed publication after startup; checks for a blank upcoming schedule on Saturday at 16:00 UTC; repairs threads; retries synchronization and pending notifications; delivers due event reminders. |
| `EventClaimsCog` in `cogs/event_claims.py` | Provides `/claim_event` and `/cancel_event_claim`, including event/time selection and claim cancellation views. Enforces Staff-role claim access. Executives, Managers and the CMO can cancel any claim. |
| `EventManagementCog` in `cogs/event_management.py` | Provides `/set_event_time`, `/force_send_events`, and `/event_status`. Time changes require a Coordinator, Executive, or Manager; force-send and status require Executive or Manager. |
| `EventHostsCog` in `cogs/event_hosts.py` | Provides `/set-event-hosts`, with which the CMO chooses how many people can host an event. |
| `EventExtraRequestsCog` in `cogs/event_extra_requests.py` | Posts requests to lead more than 2 events in the weekly thread, with buttons for the CMO. |
| `EventScheduleAnnouncementCog` in `cogs/event_schedule_announcement.py` | Provides `/schedule-event-announcement`, with which a lead writes, edits or cancels the announcement of their event. `cogs/event_announcement_image.py` keeps its optional image in the weekly thread. |
| `EventAnnouncementPosterCog` in `cogs/event_announcement_poster.py` | Creates the Discord events of scheduled announcements, posts the announcements 24 hours before departure, and handles later changes. |
| `EventCoordinatorActivityCog` in `cogs/event_activity_checks.py` | Runs the weekly Coordinator activity check, processes replies to the bot's direct messages, and recovers pending activity notifications. |

`EventsService` in `services/events/event_service.py` coordinates weekly
publication, threads, claims, synchronization, blank-schedule reminders, and
one-hour reminders. `CoordinatorActivityService` in
`services/events/activity_service.py` handles activity-check eligibility, DMs,
responses, and timeout notifications.

### Component/API map

| Component | Communicates with | External interface and database tables |
|---|---|---|
| `EventsAnnouncementCog` | `EventsService` | Discord scheduler; publications, events, sync queue, blank-schedule reminder, claims/reminders during recovery |
| `EventClaimsCog` | `EventsService`, `EventsModel` | Discord interactions and threads; publications, events, claims, sync queue |
| `EventManagementCog` | `EventsService`, `EventsModel` | Discord interactions; publications, events, claims, sync queue, force-send audit |
| `EventHostsCog` | `EventsService`, `EventsModel` | Discord interactions and the weekly thread; events, claims, saved items in `events_blank_schedule_reminders` |
| `EventExtraRequestsCog` | `ExtraEventService`, `EventsService`, `EventsModel` | Discord interactions and the weekly thread; events, claims, saved items in `events_blank_schedule_reminders` |
| `EventScheduleAnnouncementCog` | `ScheduledAnnouncementService` | Discord interactions; claims, events, saved items in `events_blank_schedule_reminders` |
| `EventAnnouncementPosterCog` | `ScheduledAnnouncementService`, `EventsModel` | Discord scheduler, events channel and Discord events; claims, events, saved items in `events_blank_schedule_reminders` |
| `EventCoordinatorActivityCog` | `CoordinatorActivityService`, `EventsModel` | Discord DMs and staff channel; publications, events, claims, activity checks |
| `EventsService` | `EventsModel`, `GoogleSheetsEventsClient` | Discord channels/messages/threads; publication, event, claim, sync, and blank-reminder workflows |
| `CoordinatorActivityService` | `EventsModel` | Discord members, DMs, staff channel; activity-check records plus weekly publication/event/claim data |
| `GoogleSheetsEventsClient` | None | Google Sheets REST API using service-account credentials |
| `EventsModel` | `DatabaseManager` | All seven Events tables listed below |
| `DatabaseManager` | None | MySQL connection pool; individual queries and explicit transactions |
| `parser.py` | None | No network or database access; converts and formats schedule data |

The bot enables the Discord members and message-content intents. Member access
supports finding Coordinators; message content is used to process replies to
activity-check DMs.

## 2. Database tables

`EventsModel._REQUIRED_TABLES` in `database/events_model.py` names the seven tables
the current model requires. Tables are manually managed. `ensure_tables()` checks
table and selected column names using `INFORMATION_SCHEMA` reads; it contains no
`CREATE TABLE` or `ALTER TABLE` operation.

| Table | What it stores and why it exists | Main users and relationships |
|---|---|---|
| `events_weekly_publications` | One publication record per ISO week. The model stores week dates, channel/message/thread IDs, publication and thread statuses, publication time, Coordinator/Leader ping flags, last successful sheet snapshot time, event count, and an error field. It is the durable duplicate guard and the source of the saved announcement/thread IDs. | `EventsService`, announcement and management Cogs. Related to event and claim rows by `week_id`; force-send audit rows also record a `week_id`. |
| `events_weekly_events` | The persisted snapshot of each event read from Google Sheets: event ID, worksheet row reference, name, date, route, aircraft, time, Lead, description, and whether the row is active. The event ID is a SHA-256 digest of the worksheet row reference. When a new snapshot is saved, existing rows for the week are first marked inactive, then current rows are inserted or updated. Claims join to this table by week and event. | `EventsService`, `EventsModel`, claim and activity-check workflows. Related to a publication by `week_id`; claims refer to `(week_id, event_id)`. |
| `events_weekly_claims` | Claim history, including claimant, event, selected departure time, claim/cancellation state, and the Discord thread. It also stores claim-notification state and message IDs, cancellation-notice state, and the one-hour reminder time, status, attempts, message ID, and error. `active_claim` is the host's spot (1 to 5), or NULL after a cancellation. The unique key on week, event and `active_claim` keeps two people out of one spot. Cancellation changes the claim state and removes the person from the event's stored Lead; a later claim creates another claim-history row. | Claim and management Cogs, `EventsService`, and activity checks. Joins to weekly events/publications by week and event. Notification, cancellation, and reminder state belongs to this table; no separate reminder table is used for one-hour reminders. |
| `events_weekly_claim_sync` | Current code expects one durable synchronization record per week/event with `status` and `last_error`, as well as `week_id` and `event_id`. Claim, cancellation, and time-change database transactions insert or re-pend this record. The recovery worker selects pending records and marks successful work complete. No retry count, lease, revision, or per-destination progress is modeled here. | Written by `EventsModel` claim/time/cancellation methods; read and updated by `EventsService.reconcile_claim_synchronization()`. It relates to the event, publication, and claims by week/event. The model uses `ON DUPLICATE KEY UPDATE`, so the manually managed table needs a suitable unique key for `(week_id, event_id)`; current startup validation checks required columns, not that index. |
| `events_force_send_audit` | Records the week, initiating user, action, and timestamp for force-send/republish operations. | Written by `EventsModel.add_force_send_audit()` from the authorized force-send flow. It is an audit record keyed by week, not the publication itself. |
| `events_coordinator_activity_checks` | One activity-check record per Coordinator/week, including whether there was an opportunity, active claim count, DM state and message ID/time, response text/time, staff notification states/message IDs, timeout state/time, and errors. The model writes production activity rows with `is_test = 0` and excludes test-marked historical rows from production processing. | `CoordinatorActivityService` and `EventCoordinatorActivityCog`. It draws the week's publication, event, and claim history from the other tables. |
| `events_blank_schedule_reminders` | Also holds the saved items of `EventsModel` (keys starting with `A`, `H`, `L` or `R`, with JSON in `last_error`): scheduled announcements, host limits, extra-event requests and sent Thursday reminders. Otherwise: One durable check/reminder record per upcoming week, including status, check lease token/expiry, sent message ID, and last error. It prevents duplicate weekly reminders and distinguishes “not needed,” retryable checks, and uncertain delivery. | `EventsService.send_blank_schedule_reminder_if_due()` and `EventsAnnouncementCog`. It is keyed by week identifier, independent of claim rows. |

### Relationships in plain language

- A publication represents a particular week.
- That week has event snapshot rows.
- A claim points to one event in one week; the claims table keeps claim history.
- The sync queue tracks cross-system work per week/event.
- Activity-check rows evaluate Coordinator activity against a published week's
  events and claims.
- Blank-schedule reminders and force-send audits are week-level records.

The actual production schema and indexes are not included in this workspace's
Events files. The model assumes particular uniqueness and column behavior, but the
application's startup check does not validate all column types or indexes.

## 3. Google Sheets integration

`GoogleSheetsEventsClient` in `api/google_sheets_events.py` authenticates with a
Google service-account JSON file configured by
`EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE`. It requests the Google Sheets
`spreadsheets` scope, refreshes expired credentials, and sends authenticated HTTP
requests through `aiohttp`.

When fetching a week, the client retrieves spreadsheet tab titles, selects the
monthly worksheet(s) required by that Monday–Sunday week, and reads their cell
values. A week crossing a month boundary requires both month tabs.

`parse_sheet_tabs()` in `services/events/parser.py` identifies columns from
recognized headers or optional `EVENTS_COLUMN_*` overrides. It parses dates using
the worksheet's month/year and keeps only rows in the requested week that have an
event name and a valid date. Each row reference is recorded as a worksheet name
and row number, and its hash becomes the event ID.

For a claim/time synchronization, `update_event_cells()` reads the target
worksheet again. It checks that the saved row still has the expected event name
and date, resolves the Leader and Event Time columns, then sends a Google Sheets
`values:batchUpdate` request for the changed cells. It writes the Lead name and
display-formatted time such as `18:00Z`.

Claimant display names are cleaned in `EventsService` by taking the text before
the first `|` and trimming whitespace. For example, `Albin | Event Coordinator`
becomes `Albin`.

The bot does not watch Sheets for edits or subscribe to change notifications.
It fetches a weekly schedule when publication is due or an authorized manager
uses `/force_send_events`. Direct claim/time synchronization reads the specific
target row to validate it before writing. A manual spreadsheet change by itself
does not trigger an announcement.

## 4. Discord integration

The Cogs use `discord.py` for slash commands, scheduled tasks, messages, embeds,
threads, and direct messages.

### Weekly announcement and discussion thread

`EventsAnnouncementCog.sunday_publisher` is scheduled for Sunday at 16:00 UTC.
`active_week_start()` selects the upcoming Monday, and `build_announcement()`
formats the following Monday through Sunday. After the days, `HOSTING_NOTE` tells
staff how to lead a vacant event or host one on an empty day. The announcement ends with the
configured Event Coordinator and Event Leader role mentions, with an explicit
`AllowedMentions` scope.

`EventsService.publish_automatic()` records a publication attempt before sending.
After Discord returns a message, the service persists its message ID, publication
time, role-ping flags, and sheet snapshot time. `ensure_week_thread()` creates a
discussion thread from the announcement and stores its thread ID. A thread
reference is added to the announcement.

On startup, a recent missed Sunday run is caught up. The database publication
state prevents a second normal publication for a week. If a send may have
succeeded before the database was updated, the service searches recent channel
history for the matching weekly heading and attempts to recover the existing
message.

### Claims and cancellations

`/claim_event` is Staff-role restricted. It lists upcoming events with a free
host spot from the published schedule and may ask the Coordinator to choose a time where the
sheet contains more than one valid time. The claim is persisted before public
notification.

An event has 1 host spot unless the CMO chose another number with
`/set-event-hosts`. The limit is saved as an `H` item in
`events_blank_schedule_reminders` and checked inside the claim query, so there are
never more hosts than spots. The Lead text lists every host, separated by commas.

Everyone can claim 2 events a week by themself. These claims use
`coordinator_claim_slot` 1 and 2, and its unique key stops a third claim, also with
clicks at the same moment. Event Coordinators and Event Leaders can ask the CMO for
one more event through `EventExtraRequestsCog`. The request is an `L` item in
`events_blank_schedule_reminders`. An approval saves the answer and a claim in slot 3
or higher in one transaction, so it can't be used twice and doesn't take up one of the
2 normal slots.

Claim notifications are posted in the weekly thread. They mention the CMO role,
Marketing Manager role, and claimant, in that order, and include a burgundy claim
embed. If the event has no valid time, a separate request asks for one. The
mention message, embed, and missing-time request are tracked by message IDs and
recovery markers.

`/cancel_event_claim` lets a claimant cancel their own claim; Executives,
Managers and the CMO may cancel any claim. A cancellation removes that person from
the saved Lead and marks the claim inactive; other hosts stay. The service updates the announcement and Sheets and
posts a cancellation notice. If the claimant cancels their own claim, the
notification may ping the Event Coordinator; manager cancellation does not use
that same role mention.

### Time changes and reminders

`/set_event_time` is limited to Coordinators, Executives, and Managers. It
normalizes a valid Zulu time and updates every active claim of that event, because
the hosts fly together. `replace: True` is
required to intentionally replace a valid saved time. The service then updates
the corresponding announcement line, Sheets row, and claim embed.

If the departure is still in the future, the bot schedules a reminder one hour
before it. `EventsAnnouncementCog.reminder_worker` checks due reminders every
five seconds; the reminder mentions only the claimant.

### Manager controls and activity checks

`/force_send_events` is restricted to Executive and Manager roles and presents
an explicit confirmation. With no republish option, an existing week's
announcement is left alone. Republish edits the existing message, reuses the
thread, and disables role mentions. A deleted-message replacement is attempted
only when Discord confirms the saved message is missing. Attempts are recorded
in `events_force_send_audit`.

Every minute, `ping_unclaimed_events` looks for events of the active week that start
within 30 hours and have no host, and pings the Coordinator and Leader roles once in
the weekly thread. The thread is the only record of it, so the bot looks there after a
restart. `send_schedule_tip` runs after `/set_event_time` changed a time, and after the
claim message of an event that already has one.

`/event_status` reports current schedule, claims, publication IDs, channel
availability, last sheet retrieval time, and reminder counts.

`EventCoordinatorActivityCog` runs on Monday at 11:00 UTC for the previous
week. `CoordinatorActivityService` checks whether each eligible Coordinator had
an opportunity to claim an event, which means that a host spot was free. It counts
their active claims and the events where the sheet lists them as lead. It sends a
direct message when an opportunity existed but that count is zero, accepts the form
behind its button, a reply or a normal DM within 7 days, and posts staff-channel
status. The CMO and Marketing Manager roles are mentioned on response/timeout
notices; the initial status embed does not ping them. The texts are in
`services/events/activity_messages.py`.

After the check, one weekly report is posted in the staff channel. The bot finds it
again by its footer, so a restart doesn't post it twice. On Thursday from 11:00 UTC,
`remind_idle_coordinators` sends a DM to Coordinators without an event while events
are still free. It is saved before sending, so nobody gets it twice.

## 5. Synchronization and recovery

### Current synchronization flow

1. A claim, cancellation, or departure-time change updates MySQL.
2. The corresponding model method uses `DatabaseManager.execute_transaction_or_raise()`
   to write the state change and insert or re-pend a row in
   `events_weekly_claim_sync` in the same transaction.
3.    `EventsService.sync_announcement_event_lead()` checks that the queue row is
   pending, loads the current event/claim, cleans the Lead name, updates the
   event snapshot's Lead, writes the Leader/Time cells to Google Sheets, and
   edits the matching announcement lines. The queue is marked complete only after
   the external writes succeed; if one destination succeeds and a later one
   fails, retry may write the successful destination again.
4. If all steps succeed, the queue row is marked complete. On an exception, the
   error is recorded and the row remains pending.
5. `EventsService.initialize()` and the one-minute `recovery_worker` call
   `reconcile_claim_synchronization()` to retry eligible pending rows after
   startup and periodically.
6. `/set_event_time` also updates an existing claim embed. That embed edit is
   handled alongside the schedule sync and uses the saved claim message ID.

Claim notifications, cancellation notices, and one-hour reminders have their
own persisted status/message fields in `events_weekly_claims`. They are not the
same queue as the cross-system schedule synchronization.

### Duplicate handling and concurrency

Publication records use a week identifier and conditional status updates to
avoid a second ordinary weekly announcement. A message/thread ID is saved for
recovery. Claim and reminder notification code checks saved message IDs and
recent thread history before sending again. Blank-schedule reminders use a
database lease token and week record. Activity-check response and timeout
transitions are conditional database updates, so the response/timeout race is
resolved in MySQL rather than by a process-local flag.

For cross-system sync, the current code has an in-process `asyncio.Lock` keyed
by week and the queue's pending/complete state, but no database lease or
revision number. The lock serializes syncs for that week within one process;
it does not coordinate multiple bot processes. A worker can read an older
claim state, another update can re-pend the same queue row, and the first worker
can later mark that row complete. The current mechanism therefore does not
prove that concurrent updates are applied in revision order.

### New table requirement and existing-table alternative

The current code requires `events_weekly_claim_sync` and validates that it has
`week_id`, `event_id`, `status`, and `last_error`. The `ON DUPLICATE KEY UPDATE`
statements also assume an appropriate unique key for a week/event pair.
Production existence and indexes have not been verified.

The modeled columns in `events_weekly_claims`, `events_weekly_events`, and
`events_weekly_publications` do not safely replace this per-event queue:
claim notification/reminder/cancellation fields have separate meanings, event
rows contain the schedule snapshot but not retry ownership, and publication
errors/timestamps are week-wide. Reusing those unrelated columns would risk
breaking their current workflows. Avoiding a new table would require Bumy to
approve suitable synchronization metadata on an existing per-event row; this
would still require a schema change and a concurrency/version design.

### Newer external edits and conflict behavior

The Sheets writer checks event name and date before writing, which helps avoid
writing to a row that now clearly represents a different event. It does not
compare the current Leader or Event Time against a saved revision before
overwriting those cells. The announcement updater verifies the day and event's
static name/route/aircraft lines, but does not detect whether someone has
manually changed the target Time or Lead line since the last sync.

There is no persisted baseline or revision for either external system. Therefore
the current implementation cannot reliably distinguish a failed bot update
from a newer manual edit. **Do not treat “never overwrite newer Sheets/Discord
data” as a guaranteed behavior in the current design.** A conflict policy and
version/fingerprint or equivalent compare-before-write mechanism need approval
and design before this guarantee can be made.

The recovery query also filters pending sync records to events whose date is
today or later. A pending sync for a past event will not be selected by that
recovery query.

## 6. Practical example: one event from entry to cancellation

1. **Entry in Sheets:** A Coordinator enters an event in a monthly worksheet,
   with a date, name, route, aircraft, Leader, and Event Time. The worksheet
   title identifies its month and year.
2. **Publication:** At Sunday 16:00 UTC, the scheduler requests the upcoming
   Monday–Sunday worksheets. The parser identifies the event row, computes its
   row-based event ID, and saves the snapshot. The service posts the weekly
   announcement, records the returned Discord message ID, creates a discussion
   thread, and records the thread ID.
3. **Claim:** A Staff member uses `/claim_event`, selects the event, and chooses
   a valid time if required. The model inserts a claim and a pending sync record
   in one database transaction. The service writes the claimant's cleaned name
   to the Leader cell and updates the announcement's Lead line. The thread gets
   the scoped role/user mention and claim embed.
4. **Time added or changed:** An authorized Coordinator, Executive, or Manager
   uses `/set_event_time`. The active claim and reminder state are updated and
   synchronization is re-pended. Sheets and the announcement are updated; the
   claim embed is edited. If the selected time is still in the future, the
   one-hour reminder is scheduled.
5. **Cancellation:** The claimant (or an Executive/Manager) uses
   `/cancel_event_claim`. MySQL marks the claim cancelled and inactive, clears
   the event Lead, and queues synchronization. The service clears the Lead in
   Sheets and the announcement and posts a cancellation notice. The event can
   then be claimed again.
6. **Temporary API failure:** If the Sheets or Discord update fails, the
   synchronization record remains pending with an error. The recovery worker
   retries it after restart or on its next run. This recovery is persistent, but
   its current lack of revision/lease and external edit conflict detection means
   it is not safe to promise ordering across multiple processes or preservation
   of newer manual edits.

## 7. Deployment requirements

### MySQL

- Bumy must manage the required tables manually: the seven named in the
  database section.
- The current application specifically requires `events_weekly_claim_sync`
  with the four validated columns and a unique key supporting one record per
  week/event.
- The app checks schema presence at startup; it does not create or alter tables.
- No Events DDL is present in the workspace. The exact production columns,
  types, constraints, and indexes must be confirmed by Bumy before deployment.

### Google Sheets

- Configure `EVENTS_GOOGLE_SHEET_ID`.
- Configure `EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE` to point to a service-account
  JSON file stored outside the repository.
- Share the spreadsheet with that service account and grant Editor access;
  reads alone are insufficient for Leader/Event Time updates.
- Ensure the monthly worksheets, date/name columns, and optional
  `EVENTS_COLUMN_*` overrides agree with the sheet layout.

### Environment and Discord

- Configure the database connection through the existing `DB_*` environment
  settings and supply the Discord bot token through the existing bot
  configuration. Do not copy secret values into this report or Git.
- Configure the announcement channel and Event Coordinator, Event Leader,
  Staff, Executive, and Manager role IDs using the Events environment settings
  shown as placeholders in `.env.example`.
- Configure the activity-check channel and guild as needed.
- CMO and Marketing Manager notification role IDs are constants in
  `services/events/config.py`, not `.env` settings.
- The bot needs access to the announcement channel and threads, including
  reading message history, sending messages/embeds, creating and sending in
  threads, and retrieving/editing its saved messages. Role mentions must be
  permitted by the Discord server's role/bot permissions.
- Activity-check operation needs the configured Coordinator/Staff roles,
  member access, message-content access for DM replies, and the ability to DM
  users.
- Slash commands must be synchronized with Discord after deployment.

## 8. Current limitations and risks

### Implemented in source

- UTC weekly publication scheduling, recent missed-run catch-up, persistent
  publication/message/thread records, and explicit manager force-send flow.
- Monthly Google Sheets reading, parsing, and batch writes to Leader/Event Time.
- Claim, cancellation, time-setting, claim/cancellation notifications, and
  one-hour reminder state transitions.
- Blank-schedule reminder persistence with a lease and conservative handling
  of uncertain Discord delivery.
- Coordinator activity-check state, response handling, timeout checks, and
  database-backed response/timeout transitions.
- A persistent claim synchronization queue and startup/periodic retry paths.
- Read-only schema validation; no automatic Events DDL.

### Unverified or incomplete

- No live Discord, Google Sheets, or MySQL integration was exercised for this
  report. The production database schema and table existence were not checked.
- The current workspace has no Events-specific SQL schema file, so indexes and
  exact column types cannot be verified locally.
- `events_weekly_claim_sync` is an application requirement, but whether it
  exists in production is unverified.
- Cross-process sync ordering is not protected by a database lease or revision.
- The system does not reliably detect newer manual Leader/Time edits in Sheets
  or Lead/Time edits in Discord before updating those values.
- A worksheet row reference is based on tab and row number. Inserting or
  moving rows changes the derived event ID; name/date validation may reject a
  mismatched row, but does not provide a stable external event identity.
- If Discord confirms that a saved thread is missing, thread repair can clear
  the old ID and create a replacement thread; an original deleted thread cannot
  be reused.
- Automatic sync recovery excludes events dated before the current UTC date.
- The Events-specific test files were removed from the current workspace at the
  user's direction. A prior mocked test run passed before their removal; the
  current worktree has not been fully regression-tested, and no production
  behavior is certified.
- The one-minute recovery loop and local in-process locks are not substitutes
  for cross-process synchronization coordination.

## Decisions requiring Ayush's approval

1. Confirm with Bumy whether `events_weekly_claim_sync` exists and whether a
   new table is acceptable. If not, approve an additive synchronization design
   on the existing per-event table; no existing modeled columns are safe to
   repurpose.
2. Decide the conflict policy when Sheets or Discord Lead/Time differs from the
   bot's last saved state: stop and alert, or treat one system as authoritative.
3. Approve a revision/lease strategy for multiple bot processes and confirm the
   desired recovery behavior for past events.
4. Decide whether removing all Events test files is permanent; their absence
   leaves the current behavior without that regression coverage.
