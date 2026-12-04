# Oryxie, the Qatari Virtual Bot Setup Guide

> 📚 **Technical Documentation Hub**: Explore the complete architecture, directory breakdown, boundaries, and API guides in [docs/](./docs/README.md).
> 🤖 **AI Agents**: Please read [AGENTS.md](./AGENTS.md) for repo-specific rules, layer boundaries, and coding standards before making changes.

---

## 1. Install Required Tools

- **Visual Studio Code (VSC)**  
  Download and install:  
  https://code.visualstudio.com/download

- **Python**  
  Download and install:  
  https://www.python.org/downloads/

- **Git**  
  Download and install:  
  https://git-scm.com/downloads/win

---

## 2. Create a GitHub Account

Sign up for a free account:  
https://github.com/signup

---

## 3. Set Up Visual Studio Code with GitHub

- Open **Visual Studio Code**
- Sign in with your GitHub account (bottom-left corner or via Command Palette)

---

## 4. Clone the Project

1. Create a folder on your computer where you want to keep the project.
2. Open a terminal (or use VSC terminal) and run:

```bash
git clone https://github.com/Bumyy/Oryxie.git
```

3. Open the folder in VSC.

---

## 5. Branch Setup & Working with Git

- In VSC’s left panel, click **Source Control** (git icon).
- Under **Repositories**, find the repo named `Oryxie`.
- On the top right of the Source Control tab, click the branch selector (default is `main`).
- Switch to the `dev` branch — **this is where you will be working**.
- `main` is reserved for production.

---

## 6. Editing and Committing Changes

- Go to the **Explorer** tab to browse and edit files.
- Open and modify a file, e.g., `cogs/pingpong.py`.
- Go back to **Source Control** to see your changes.
- Click the **+ (plus)** icon next to the changed files to stage them.
- Write a descriptive **commit message** in the message box.
- Click the **checkmark (✓ Commit)** above to commit your changes and push them to GitHub (Sync Changes).
- Your changes will now be visible to the whole team.

---

## 7. Environment Variable Setup

- In the Explorer tab, **copy** the `.env.example` file and **paste** it in the same folder.
- Rename the copied file to `.env` (remove `.example`).
- This `.env` file will store your **Discord bot token** and **development server Guild ID**.

---

## 8. Create a Development Discord Bot

- Go to Discord Developer Portal:
  [https://discord.com/developers/applications](https://discord.com/developers/applications)
- Create a new Application.
- Navigate to the **Bot** tab on the left.
- Scroll down and click **Reset Token** (or **Copy Token** if available).
- Paste the token into your `.env` file:

```
DISCORD_TOKEN=YOUR_BOT_TOKEN_HERE
```

- Under **OAuth2 > URL Generator**, generate an invite link for your bot with the necessary permissions.
- Invite the bot to the **Qatari Staff** test server (we test bots there, not on the main server).

---

## 9. Get the Guild ID

- Ask Bumy for the **Guild ID** of the test server.
- Paste it into your `.env` file like this:

```
GUILD_ID=YOUR_TEST_SERVER_ID_HERE
```

---

## 10. Running the Bot

- Make sure you have Python dependencies installed:

```bash
pip install -r requirements.txt
```

- Run the bot:

```bash
python bot.py
```

- The bot will connect to Discord and sync slash commands in the test guild.

---

## Route-Ready Pilot DMs

The bot sends a direct message to assigned next-leg pilots after it detects that
the aircraft has landed and is parked at the next route's origin. The message
includes the route and takeoff deadline: **6 hours at an airline hub** or
**12 hours at a non-hub airport**. The route-ready cog is loaded automatically.

Before enabling this feature in a deployment, apply
[`database/route_ready_notifications_mysql_schema.sql`](./database/route_ready_notifications_mysql_schema.sql)
to the bot database. Route-ready messages require the pilot's Discord account
to be linked and their DMs to be open.
Failed route-ready DMs are retried after five minutes while the aircraft remains
parked and the next-leg assignment is still present. If a previous bot version
recorded the arrival before delivery succeeded, pending failures are still
retried after this update is deployed.

Stopped-flight, route-ready, and Oryxpace task-notification DMs are reported to
channel `1562428318043602965`, including delivery status and recipient. If the
bot cannot post to that channel, the failure is written to bot logs. Other bot
messages posted in channels or as interaction responses are not DMs and are not
included in these reports.

The 30-minute arrival warning is attempted at most twice: once when the pilot
is within range, then once more after five minutes if delivery failed and the
aircraft is still within 30 minutes of arrival. The retry report is marked as
the final attempt. The pilot's Discord account must be linked to their Infinite
Flight user ID in the pilot database. Pilot identity lookups prioritize the
linked Discord ID over the nickname, and a linked active pilot's stored
callsign is synchronized from a valid Discord nickname change unless that
callsign already belongs to another pilot. This preserves the Discord and
Infinite Flight account links when callsigns change; it does not create a
missing account link.

Stopped-flight recovery-wave reports include the number of Fleet-role members
found, linked active pilot records, recent-activity matches, and failed activity
checks, and eligible pilots selected. Recovery offers go to all eligible,
non-bot Fleet-role pilots with active linked pilot records and recent flight
activity; pilots who already received an offer for that incident are skipped.
Failed recovery-wave and crew-removal DMs are retried once after five minutes;
if the retry fails, no further attempt is made for that pilot in that
notification.

Route-exhaustion alerts also include an estimated demand label based on Infinite
Flight aircraft flight-history records: **High Demand** means at least 3
timestamped flight records in the last 7 days; otherwise it is **Low Demand**.
Records without usable timestamps are reported as **Demand unknown** rather
than being incorrectly counted as zero.

For an existing database, apply
[`database/stopped_flight_monitor_mysql_schema.sql`](./database/stopped_flight_monitor_mysql_schema.sql)
before enabling stopped-flight monitoring. If the incidents table was created
before ETA warning retries were added, run
[`database/migrate_stopped_flight_eta_warning_columns.sql`](./database/migrate_stopped_flight_eta_warning_columns.sql)
once against the bot database, then restart the bot. The migration requires an
account with `ALTER TABLE` permission. DM delivery reports, aircraft status
messages, stopped-flight staff alerts, and route-exhaustion/demand alerts post
to staff channel `1562428318043602965` by default. Monitoring messages can use
different channels when their corresponding channel ID environment variables
are set; DM delivery reports always go to `1562428318043602965`. Route-exhaustion
alerts mention a role only when `ROUTE_EXHAUSTION_ROLE_ID` is configured.

Use `/available-aircraft` without a registration to browse claimable routes, or
pass a registration to search the full fleet. Registration search ignores
spaces and punctuation, recognizes common short forms (for example `FXQK` for
`IF-FXQK`), and suggests close matches. You can also search using a full
registration such as `A7BFC`. A matched aircraft with no claimable route is
reported as such.

The `/request-flight` menu has a **Cargo** category for A7BFA (777F). Cargo
bookings allow up to two connected legs at a time, without requiring a hub
return; another cargo booking is available after the currently assigned legs
are complete. **Retired** shows A7BFC (777F) and posts a public tribute instead
of assigning the retired aircraft.

## Feature Routes

The `FeaturedRoutesCog` is scheduled for 18:00 UTC and provides Executive- and
Manager-only `/review` and `/featured_routes_publish` commands. Configure the
staff role IDs and announcement channel in
[`cogs/featured_routes_config.py`](./cogs/featured_routes_config.py); these
Feature Routes IDs are not read from `.env`. Both commands accept an optional
`YYYY-MM-DD` date (UTC); this lets staff manually backfill a missed publication.
Published route snapshots
include a persistent **Dispatch** button; it opens an ephemeral selector
(paginated at Discord's 25-option limit) and sends SimBrief and FlightAware
links to the selecting pilot's DMs. The publisher checks both persistent
publication state and same-day channel history to avoid duplicate posts.

Set `FEATURED_ROUTES_CHANNEL_ID` in the code config and grant the bot View
Channel, Send Messages, Read Message History, and Embed Links permissions there.
Create the `featured_routes` MySQL database using the existing database host,
user, and password, then apply
[`database/featured_routes_mysql_schema.sql`](./database/featured_routes_mysql_schema.sql).
The bot does not create the database or apply this schema automatically.

**CrewCenter route data is still an integration blocker.** The current
`CrewCenterAPIManager` implements PIREP submission and aircraft lookup, not
retrieval of staff-entered Feature Routes date, airport, or Notes values.
`RoutesModel` can resolve scheduled route records, but this repository does not
define how those staff inputs are stored or linked to them. The adapter in
`database/featured_routes.py` therefore raises a clear unavailable-integration
error rather than publishing guessed data. The CrewCenter data contract must
specify the date, airport name/ICAO and its direction, the exact Notes syntax,
and how a codeshare flight number maps to a route record. The current route
lookup uses the selected airport as the destination, through the existing
`RoutesModel` arrival lookup; confirm that direction when supplying the
contract.

## Weekly Google Sheets Events

The events system is implemented as separate cogs and reads the configured
Google Sheet only when the weekly announcement is due or an authorised manager
confirms `/force_send_events`. Spreadsheet edits do not trigger announcement
updates.

### Google Sheets setup

1. Create a Google Cloud service account and enable the Google Sheets API for
   its project.
2. Save its JSON key outside this repository. Do not commit the key or paste it
   into Discord.
3. Share the QRV Events spreadsheet with the service account's `client_email`
   as a Viewer.
4. Set `EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE` in the bot's local `.env` to the
   JSON key path. Set `EVENTS_GOOGLE_SHEET_ID` to the ID in the spreadsheet URL.
5. The bot locates month tabs by names such as `November 2026` and
   `December 2026`. It supports both a header row containing `Date` and
   `Event Name`, and the QRV monthly layout where `Event Name`, `Route`,
   `Aircraft`, `Leader`, and `Event Time` start in column C and the day number
   is in column B (even if B's header is blank). The date may be a day number
   within that month tab or a full date. Rows with a blank event name are
   ignored; blank optional fields do not prevent an event from being included.
   If required, set `EVENTS_COLUMN_DATE`,
   `EVENTS_COLUMN_NAME`, `EVENTS_COLUMN_ROUTE`, `EVENTS_COLUMN_AIRCRAFT`,
   `EVENTS_COLUMN_LEAD`, `EVENTS_COLUMN_TIME`, and
   `EVENTS_COLUMN_DESCRIPTION` to spreadsheet column letters to override header
   detection.

The bot reads the start of an event time only when it can identify a Zulu time
such as `1800Z` or `18:00Z`; it accepts either case for `Z`. A time range such as
`0900Z - 1900Z` is displayed as written in the announcement and uses `0900Z`
for the departure reminder. Text such as `leader choice` is not treated as a
time, and does not schedule a reminder.

### Database and Discord setup

Events tables are managed manually by the database administrator. Create and
update the required tables and columns before deploying the bot; at startup,
the Events subsystem checks that the required schema exists and reports missing
tables or columns. The bot does not create or alter Events tables.

The bot needs View Channel, Send Messages, Read Message History, Embed Links,
Create Public Threads, and Send Messages in Threads in the announcement channel.
It must also be allowed to mention the configured Coordinator and Leader roles
and the configured claim-notification users. The IDs are set centrally through
the `EVENT_*_ID` variables in `.env`; example values are listed in
[`.env.example`](./.env.example).

Available commands:

- `/claim_event` is restricted to the configured Staff role.
- `/cancel_event_claim` lets Staff cancel their own active claim; Executive and
  Manager can cancel any active claim. Cancellation releases the event and
  stops pending claim notifications and reminders, then posts a recoverable
  public cancellation notice in the existing weekly thread.
- If an event has no valid departure time, its claim report asks the Event
  Coordinator to confirm one. `/set_event_time` is available to the Coordinator,
  Executive, and Manager; it accepts `HHMMZ` or `HH:MMZ`. An existing time can
  only be changed by explicitly setting `replace: True`. A valid future
  departure time schedules the one-hour reminder.
- `/force_send_events` and `/event_status` are restricted to Executive or
  Manager. Force-send requires an ephemeral confirmation. If the week is
  already published, the default is to refuse; `republish: True` explicitly
  updates the existing message, reuses its thread, and does not repeat role
  pings.

The automatic job publishes the upcoming Monday-to-Sunday schedule on Sunday at
16:00 UTC. Publication IDs, event snapshots, claims, reminders, and force-send
audit records are stored in MySQL. A restart recovery worker catches up a missed
publication while that schedule remains relevant and resumes pending reminders.

---

## Summary

- Clone repo → Switch to `dev` branch
- Set up `.env` with your bot token & guild ID
- Edit code in `cogs/` folder
- Stage, commit, and push your changes via Git
- Run the bot locally for testing

---

If you get stuck or need help, just ask! Happy coding 🚀
