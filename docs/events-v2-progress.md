# Events v2 — Messenger Progress & Cutover Checklist

Staff manage events on the Oryxspace website ([`Ayush-Oryxspace-`](https://github.com/sunnyAYu/Ayush-Oryxspace-)). Everything is entered there and saved in the database. Oryxie reads it and does the Discord part. Design and payloads are documented there, in `docs/events-oryxspace-redesign.md` and `docs/events-outbox-payloads.md`.

## How it works

1. Every action on the website that needs a Discord message adds a row ("job") to `events_v2_discord_outbox`.
2. Every 15 seconds, `cogs/events_messenger.py` claims the jobs that are due, oldest first.
3. Before posting, it looks up the event again. Jobs for events that were cancelled or have departed are skipped and marked `cancelled` with the reason.
4. After posting, it saves the Discord IDs and marks the job `sent`. The website shows this on `/events/activity`.
5. A job that fails is tried again after 1, 2, 4 and 8 minutes. After the 5th attempt it is marked `failed` with the error.

Retries don't post twice: every message has its own nonce, and Discord ignores a repeat within a few minutes.

## Messages

| Job | What the bot does | Where |
| :--- | :--- | :--- |
| `week_publish` | Posts the schedule, makes a thread and pings Event Coordinators and Leaders | Staff channel |
| `week_update` | Edits the schedule. Posts it again if it was never posted or was deleted | Staff channel |
| `blank_schedule_reminder` | Warns CMO and MM that next week has no events | Staff channel |
| `claim_posted`, `claim_cancelled` | Posts who leads or left the event, and updates the schedule | Weekly thread |
| `event_time_updated` | Posts the new time, pings the leaders and updates the schedule | Weekly thread |
| `leader_limit_raised` | Says that more people can lead the event now, without a ping | Weekly thread |
| `extra_event_request` | Asks the CMO whether someone may lead more than 2 events in a week, with Approve and Decline buttons | DM to every CMO, or the staff channel if no DM arrives |
| `extra_event_answer` | Shows the answer in place of the buttons, and tells the person who asked | DM, or a ping in the weekly thread |
| `event_link_dm` | Sends a leader the link of the Discord event, once | DM, or a ping in the weekly thread |
| `discord_event_cancelled`, `discord_event_problem` | Says that a Discord event was cancelled without a leader, or can't be made | Weekly thread |
| `unclaimed_ping` | Asks for a leader, 30 hours before departure | Weekly thread |
| `lead_announce_reminder` | Asks the leaders to announce, 24 hours before departure | Weekly thread |
| `lead_1h_reminder` | Reminds the leaders, 1 hour before departure | Weekly thread |
| `activity_report` | Posts who led how many events last week, Monday 11:00 UTC | Staff channel |
| `thursday_reminder_dm` | Tells Coordinators without an event what is still free | DM |

Until a week is published there is no thread, so its claims go to the staff channel.

**Announcements are never posted by the bot.** Leaders copy the text from the website.

## Every minute

- **Discord events:** created 30 hours before departure if the event has a leader and a time, updated after changes, and cancelled when the event is cancelled or nobody led it for 15 minutes. A failure is tried again every 15 minutes.
- **Requests to the CMO:** closed when they can't be approved anymore, for example after departure or when the last spot is taken. The CMO role is checked again when a button is pressed. An approval saves the answer and the claim in one transaction.

## Settings

- **Off by default.** The messenger only runs when `EVENTS_V2_DB_NAME` is set. `EVENTS_V2_DB_USER` and `EVENTS_V2_DB_PASSWORD` are only needed if that database has its own user. The host is `DB_HOST`.
- Discord server and channel IDs come from the website's `/settings` page (`discord_settings`), and role IDs come with each job.
- The bot needs View Channel, Send Messages, Embed Links, Create Public Threads and Send Messages in Threads in the staff channel, Mention Everyone for role pings, and Create Events and Manage Events in the main server.

## Tasks

- [x] E3.1 (#329): `database/events_v2_model.py`
- [x] E3.2 (#330): `cogs/events_messenger.py`, `services/events_v2_messages.py`, `bot.py`
- [ ] E3.3 (#331): sandbox test and cutover, see below

## Sandbox test (E3.3)

Needs the sandbox database, a **test** Discord server and a test bot. Never use the live bot for this, because the old events cogs would run next to it.

- [ ] Fill in the Discord IDs of the test server on `/settings`
- [ ] Start the test bot with `EVENTS_V2_DB_NAME` set to the sandbox database
- [ ] Publish and republish a week
- [ ] Claim, disclaim and change the time of an event
- [ ] Ask for a 3rd event in one week. Approve one request and decline another one in the DM of the CMO
- [ ] Allow 2 leaders for an event
- [ ] Check the Discord event 30 hours before departure, its link in the DM, and the copied announcement
- [ ] Disclaim an event and check that its Discord event is cancelled after 15 minutes
- [ ] Cancel an event
- [ ] Check that every job on `/events/activity` is `sent`, and that nothing was posted twice

## Cutover (E3.3)

In this order. The bot must not run the old and the new system at the same time.

- [ ] CEO creates the `events_v2_*` tables in the production database
- [ ] Website: switch `EVENTS_DB_ALIAS` to production and fill in the live Discord IDs
- [ ] Remove these 7 extensions from `bot.py`: `events_announcement`, `event_activity_checks`, `event_claims`, `event_management`, `event_hosts`, `event_extra_requests`, `event_discord_events`. The issue speaks of 8 cogs; the announcement poster was already removed on 2027-01-02.
- [ ] Remove the `EVENTS_GOOGLE_SHEET_ID` and `EVENTS_COLUMN_*` settings. **Keep `EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE`:** the POTW/LOTW topics also use it.
- [ ] Set `EVENTS_V2_DB_NAME` to the production database and restart the bot
- [ ] Write the cutover date in `docs/events-team-summary.md` of the website repository

## Progress & Execution Log

### 2027-01-02 — E3.1 and E3.2

- **Created:** `database/events_v2_model.py`, `services/events_v2_messages.py`, `cogs/events_messenger.py`, this file.
- **Modified:** `bot.py` (second database connection and the new cog), `database/manager.py` (optional `user` and `password`), `.env.example`, `docs/changelog.md`, `docs/cogs/catalog.md`, `docs/repository-map.md`, `docs/development-guide.md`.
- **Decisions:** the bot reads the current event instead of the copy in the job, so late jobs never post old information. The IDs of claim messages aren't stored, so a new time is posted as a message instead of editing the old claim.
- **Tests:** the real website code created all 15 kinds of jobs and this cog posted them to a simulated Discord: retries, restarts while sending, two bots at once, downtime, deleted messages and size limits. The queries were checked against MySQL syntax. Not tested yet with a real MySQL database or a real Discord server.

### 2027-01-02 — Same rules as the current events cogs

- **Created:** `services/events_v2_rules.py`.
- **Modified:** `cogs/events_messenger.py`, `database/events_v2_model.py`, `services/events_v2_messages.py`, `docs/changelog.md`, `docs/cogs/catalog.md`, this file.
- **Changes:** removed announcement posting. Added CMO approvals with buttons, the leader limit, Discord events 30 hours before departure with the link by DM, and the hosting note below the schedule.
- **Decisions:** the bot decides itself when to create, change or cancel a Discord event, so the website no longer sends jobs for it. Old jobs of that kind are skipped. The leader limit and the details of the Discord event are saved as rows in the outbox, because the tables have no columns for them and adding columns is up to the CEO.
- **Tests:** 20 end-to-end tests with the real website code, this cog and a simulated Discord, including two answers at once, blocked DMs, a stop while saving and missing permissions. Not tested yet with a real MySQL database or a real Discord server.
- **Next:** the sandbox test above.
