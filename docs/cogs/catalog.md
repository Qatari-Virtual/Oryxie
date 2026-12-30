# Cogs Catalog & Functional Boundaries

This catalog specifies the exact responsibilities, trigger commands, and boundaries for each Cog module in the Oryxie bot.

---

## 🗂️ Domain 1: Flight Operations & Dispatch

### `request_flight_cog.py` (`RequestFlightCog`)
- **Primary Responsibility**: Provides the `/request-flight` command interface for pilots to search and book scheduled flights, multi-leg flights, and cargo trips.
- **Commands**:
  - `/request-flight`: Interactive flight booking menu with aircraft selection, destination filters, and SimBrief dispatch integration.
  - Sub-categories: Passenger, Cargo (`A7BFA`), and historical/retired airframes (`A7BFC`).
- **Dependencies**: `FleetService`, `FlightService`, `RoutesModel`, `OwdRouteModel`, `PilotsModel`, `SimBriefService`.
- **Boundaries**: Handles UI dropdowns, modals, and embeds. Route assignment and validation must remain in `FleetService` / `RoutesModel`.

### `featured_routes.py` (`FeaturedRoutesCog`)
- **Primary Responsibility**: Publishes daily Feature Routes at 18:00 UTC and lets pilots dispatch a selected route.
- **Commands**: `/review` and `/featured_routes_publish` are restricted to the configured Executive and Manager roles and accept an optional UTC date; the persistent **Dispatch** button opens a paginated ephemeral route selector.
- **Dependencies**: `FeaturedRoutesModel`, `RoutesModel`, `PilotsModel`, `SimBriefService`.
- **Boundaries**: Feature publication SQL and route snapshots remain in `FeaturedRoutesModel`. The default CrewCenter adapter is explicitly unavailable until its real data contract is supplied, so the cog refuses to publish guessed data.

### `available_aircraft_cog.py` (`AvailableAircraftCog`)
- **Primary Responsibility**: Allows pilots and dispatchers to search available airframes and claimable routes across the fleet.
- **Commands**:
  - `/available-aircraft`: Search by registration (supports fuzzy and partial registrations like `FXQK` $\rightarrow$ `IF-FXQK`), or browse all claimable routes.
- **Dependencies**: `FleetService`, `PilotsModel`, `RoutesModel`.
- **Boundaries**: Presentation of fleet availability. Registration normalization is handled via `FleetService` and `airline_hubs.py`.

### `remove_assignment_cog.py` (`RemoveAssignmentCog`)
- **Primary Responsibility**: Cancellation and release of active flight assignments by pilots or staff.
- **Commands**:
  - `/remove-assignment`: Unassigns the pilot from their current reservation and returns the airframe to the open pool. The public confirmation goes to the booking channel, through `cogs/assignment_log.py`.
- **Dependencies**: `FleetService`, `RoutesModel`.

### `flight_generator_pdf.py` (`FlightGeneratorPDF`)
- **Primary Responsibility**: Generates downloadable PDF operational flight releases.
- **Commands**:
  - `/generate-flight-pdf`: Dispatches SimBrief OFP data and creates a formatted PDF document.
- **Dependencies**: `PDFService`, `SimBriefService`, `RouteMapService`.
- **Boundaries**: ReportLab compilation must be executed off the main event loop via `PDFService`.

### `checklist_cog.py` (`ChecklistCog`)
- **Primary Responsibility**: Aircraft checklist commands and PDF checklist exports.
- **Commands**:
  - `/checklist`: Displays step-by-step interactive checklists (Pre-flight, Taxi, Takeoff, Cruise, Descent, Landing, Shutdown).
  - `/checklist-pdf`: Generates a PDF checklist document.
- **Dependencies**: `ChecklistPDFService`, `assets/checklist_template.json`.

### `gate_assignment.py` (`GateAssignment`)
- **Primary Responsibility**: Automatic or manual gate and stand assignments at Doha Hamad International Airport (OTHH) and partner hubs.
- **Commands**:
  - `/assign-gate`: Assigns an authentic terminal/cargo stand based on aircraft type and size.
- **Dependencies**: `FlightData`.

### `flight_board_cog.py` & `flight_board_views.py` (`FlightBoardCog`)
- **Primary Responsibility**: Live Discord departure and arrival flight boards that refresh periodically.
- **Commands & Listeners**:
  - `/setup-flight-board`: Sets up a pinned flight board message in a designated channel.
  - Background task loop updating arrival/departure statuses.
- **Dependencies**: `FlightBoardService`, `FlightBoardModel`, `LiveFleetService`.

### `airline_hubs.py` (Helper Module)
- **Primary Responsibility**: Shared registry mapping aircraft registrations to partner airlines (Qatar Airways, Cathay Pacific, Iberia, British Airways, LATAM, JAL, Qantas, American Airlines) and their respective hub ICAOs.
- **Boundaries**: Configuration helper; does not register commands.

---

## 🛰️ Domain 2: Flight Tracking & Safety Monitoring

### `stopped_flight_monitor.py` (`StoppedFlightMonitor`)
- **Primary Responsibility**: Autonomous monitoring of airborne aircraft to detect stalled flights, holding at Top of Descent (TOD), or abandoned flights.
- **Key Logic**:
  - Tracks true flight route breadcrumbs from Infinite Flight API.
  - Sends 30-minute arrival warnings via DM to the assigned pilot.
  - Dispatches recovery wave notifications to eligible Fleet-role members if an incident persists.
  - Posts incident alerts to `STOPPED_FLIGHT_STAFF_CHANNEL_ID`.
- **Dependencies**: `LiveFleetService`, `StoppedFlightModel`, `dm_logging.py`, `airline_hubs.py`.

### `takeoff_window_monitor.py` (`TakeoffWindowMonitor`)
- **Primary Responsibility**: Enforces takeoff deadline rules after a flight is reserved:
  - **Hub Airport**: 6-hour takeoff window.
  - **Outstation Airport**: 12-hour takeoff window.
- **Key Logic**:
  - Background loop periodically scanning pending reservations.
  - Sends reminder DMs and automatically releases expired reservations to keep the fleet moving.
- **Dependencies**: `RoutesModel`, `PilotsModel`, `dm_logging.py`.

### `route_ready_notifications.py` (`RouteReadyNotifications`)
- **Primary Responsibility**: Notifies next-leg pilots when the incoming leg has completed and parked at the gate.
- **Key Logic**:
  - Detects aircraft arrival at the route origin.
  - Sends a direct message with flight details and the new takeoff window deadline.
  - Retries failed DMs after 5 minutes.
- **Dependencies**: `LiveFleetService`, `RoutesModel`, `dm_logging.py`.

### `live_flights.py` (`LiveFlights`)
- **Primary Responsibility**: Slash command to view real-time operations and current flights in Infinite Flight.
- **Commands**:
  - `/live-flights`: Lists currently active virtual airline flights with callsign, airframe, altitude, and ETA.
- **Dependencies**: `LiveFleetService`.

### `dm_logging.py` (Helper Module)
- **Primary Responsibility**: Centralized utility for posting automated DM delivery reports to `STOPPED_FLIGHT_DM_LOG_CHANNEL_ID` (`1562428318043602965`).
- **Boundaries**: Handles Discord message chunking (2000 character limit) and failure fallback.

---

## 👨‍✈️ Domain 3: Pilot & Community Management

### `roster.py` (`Roster`)
- **Primary Responsibility**: Roster lookup and Discord-to-Infinite Flight callsign synchronization.
- **Commands**:
  - `/roster`: View pilot profiles, callsigns, total hours, and status.
  - Syncs nickname changes with registered callsigns.
- **Dependencies**: `PilotsModel`.

### `rank_management.py` (`RankManagement`)
- **Primary Responsibility**: Tracks flight hour progression, validates qualifications, and automates rank promotions.
- **Commands**:
  - `/promote`: Staff command to advance pilot rank.
  - `/ranks`: Displays rank tier progression and airframe authorizations.
- **Dependencies**: `RankModel`, `PilotsModel`.

### `member_verification.py` (`MemberVerification`)
- **Primary Responsibility**: Onboarding workflow for incoming pilots and Infinite Flight Community (IFC) verification.
- **Commands & Listeners**:
  - `on_member_join`: Assigns non-verified role.
  - `/verify`: Checks IFC profile and assigns official pilot roles.
- **Dependencies**: `PilotsModel`.

### `activity_check.py` (`ActivityCheckCog`)
- **Primary Responsibility**: Automated auditing of pilot flight activity, trainee progression, and roster hygiene.
- **Commands**:
  - `/activity_check`: Supports scopes `Everyone`, `Fleet`, `Check Specific Pilot`, `Audit Active Pilots Missing Fleet Role`, and `Activity Check (Trainees)`.
- **Dependencies**: `PilotsModel`, `DatabaseManager`.

### `pilot_reengagement_cog.py` (`PilotReengagementCog`)
- **Primary Responsibility**: Automated campaigns re-engaging inactive pilots with personalized flight invitations.
- **Dependencies**: `ReengagementModel`, `dm_logging.py`.

### `callsign_finder.py` (`CallsignFinderCog`)
- **Primary Responsibility**: Identifies available callsigns within the QTR virtual numbering sequence.
- **Commands**:
  - `/find-callsign`: Searches vacant numbers and validates vanity callsign requests.
- **Dependencies**: `PilotsModel`.

### `leaderboard.py` (`LeaderboardCog`)
- **Primary Responsibility**: Gamified community rankings.
- **Commands**:
  - `/leaderboard`: Displays top pilots by flight hours, total landings, and monthly flight counts.
- **Dependencies**: `PirepsModel`, `PilotsModel`.

### `monthly_stats.py` (`MonthlyStatsCog`)
- **Primary Responsibility**: Aggregates VA-wide monthly metrics (total block hours, top routes, fuel consumption).
- **Commands**:
  - `/monthly-stats`: Generates an infographic embed of VA monthly achievements.
- **Dependencies**: `PirepsModel`.

---

## 📝 Domain 4: PIREPs & Telemetry

### `pireps.py` (`Pireps`)
- **Primary Responsibility**: Manual PIREP submission interface and staff review workflow.
- **Commands**:
  - `/file-pirep`: Modal-based flight report filing.
- **Dependencies**: `PirepsModel`, `PirepFilingService`.

### `pirep_validator.py` (`PirepValidator`)
- **Primary Responsibility**: Background or on-demand validation of flight telemetry against the Infinite Flight API to prevent fraudulent logbook entries.
- **Dependencies**: `PirepValidationService`, `InfiniteFlightAPIManager`.

### `fleet_pirep_cog.py` (`FleetPirepCog`)
- **Primary Responsibility**: Links submitted PIREPs directly to specific airframes, transitioning airframe location and operational status.
- **Dependencies**: `FleetService`, `PirepsModel`, `RoutesModel`.

### `ascaris_cog.py` (`AcarsCog`)
- **Primary Responsibility**: ACARS telemetry feed processing and real-time flight stage updates (Climb, Cruise, Descent, Touchdown).
- **Dependencies**: `LiveFleetService`.

---

## 🎯 Domain 5: Missions, Training & Events

### `mission.py` & `mission_dispatcher.py` (`Mission`, `MissionDispatcherCog`)
- **Primary Responsibility**: Curated mission challenges (e.g. VIP Transport, Relief Flights, Historic Routes).
- **Commands**:
  - `/mission`: View available missions and claim rewards.
  - Automated weekly/monthly mission dispatching.
- **Dependencies**: `MissionDB`, `AIService`.

### `special_events.py` (`SpecialEventsCog`)
- **Primary Responsibility**: Support for group flights, fly-ins, and anniversary celebrations.
- **Commands**:
  - `/event-flight`: Event briefing, slot booking, and route distribution.
- **Dependencies**: `EventTransactionModel`, `RoutesModel`.

### `event_schedule_announcement.py` (`EventScheduleAnnouncementCog`)
- **Primary Responsibility**: Lets the lead of a claimed event write its announcement and schedule it for 24 hours before departure.
- **Commands**:
  - `/schedule-event-announcement`: Shows a dropdown if the lead has several events, then a form for the text and an optional image, a private preview with a member list for each unclear @name, and a public confirmation that pings only the lead. For a saved announcement it offers Edit and Cancel.
- **Boundaries**: Only a member with an active claim can schedule, edit or cancel. The posting time always follows the departure time of the claim. The hosts of an event share one announcement, which stays as long as one of them leads the event. If someone else takes over completely, they write their own.
- **Dependencies**: `ScheduledAnnouncementService`, `EventsModel`, `assets/live_dispatch_center_config.json` (`events`).

### `event_hosts.py` (`EventHostsCog`)
- **Primary Responsibility**: Lets the CMO choose how many people can host an event of the published week.
- **Commands**: `/set-event-hosts` (CMO only): choose an event, then 1 to 5 hosts. It can't go below the number of people who already claimed the event.
- **Messages**: If the change opens a spot, one message without a ping goes to the weekly event thread.
- **Dependencies**: `EventsService`, `EventsModel`, `EventHosts`.

### `event_extra_requests.py` (`EventExtraRequestsCog`)
- **Primary Responsibility**: Lets Event Coordinators and Event Leaders ask the CMO to lead one more event than the 2 a week that everyone can claim.
- **Triggers**: The **Ask the CMO** button that `/claim_event` shows after a refused claim, and a loop every minute.
- **Buttons**: **Approve** and **Deny** (CMO only), **Cancel request** (only the person who asked). They keep working after a restart.
- **Behavior**: The request and its answer are posted in the weekly event thread. The claim and the approval are saved together, so one approval gives one event. The loop finishes what a crash stopped and closes requests that can't be approved anymore.
- **Dependencies**: `ExtraEventService`, `EventsService`, `EventsModel`.

### `event_announcement_poster.py` (`EventAnnouncementPosterCog`)
- **Primary Responsibility**: Creates the Discord event as soon as an announcement is saved with `/schedule-event-announcement`, and posts the announcement 24 hours before departure with a link to that event. Both are always made in the main server.
- **Background Task**: Checks every minute what is due. Each step is saved, and the bot looks for what it already made, so a crash doesn't cause a second post or event. A failed announcement is tried again every 15 minutes until departure.
- **Changes**: Edits also update the Discord event. If the departure moves, the posting time and the Discord event move along and the lead is told in the weekly thread. If the lead cancels, or the event leaves the sheet for 15 minutes, an unposted announcement and its Discord event are cancelled. After posting, the post and event stay, and the Event Coordinator and CMO are told in the staff channel.
- **Permissions**: Needs View Channel, Send Messages, Read Message History and Mention @everyone in the events channel, and Create Events in the server.
- **Dependencies**: `ScheduledAnnouncementService`, `EventsModel`, `EventsConfig`, `FlightData`, `assets/live_dispatch_center_config.json` (`events`).

### `potw_lotw_message.py` (`PotwLotwMessageCog`)
- **Primary Responsibility**: Posts the weekly Landing of the Week (LOTW) or Picture of the Week (POTW) announcement.
- **Commands**:
  - `/potw-lotw-message`: Manager and Executive roles choose the announcement type, enter a topic, and optionally override the destination channel.
- **Boundaries**: Defaults to the public channel of the chosen category, offers the weeks of the current month (plus next month's first week in the last 7 days), previews the announcement with its image, and posts only after confirmation. The post also starts the weekly round used by `PotwLotwVotingCog`.

### `potw_lotw_voting.py` (`PotwLotwVotingCog`)
- **Primary Responsibility**: Collects POTW/LOTW entries from the submissions forum, runs staff voting for the Top 3, then runs public voting and announces the winner. `PotwLotwTopicsCog` or `/potw-lotw-message` starts each weekly round.
- **Buttons**: Members choose POTW or LOTW on their own forum post. If they already have an entry in that category, they can delete the earlier post and enter this one instead, or delete this one. They can also remove their own entry, which deletes the post. Together this is possible once per competition per week. With more than 3 entries, the staff role is pinged and staff vote for up to 3 of them in a thread in the staff channel of the category. With 3 or fewer, no vote is needed, so the thread goes to the review channel and pings only the CMO and Marketing Manager. Both of them, and Manager and above, can remove an entry. Manager and above also pick the finalists if there is still a tie after 2 hours. In the public channel, each member has one vote per category and can move it or take it back. A single entry wins without voting.
- **No Entries**: If nobody entered, the bot tells staff, and posts a short message without pings in the public channel. Members aren't told if entries were removed.
- **Winner**: The post gives the x3 code and the time of the next topic. The bot moves the Champion Spotter (POTW) or Smooth Operator (LOTW) role from the previous holders to the winner. It also adds 5 hours to the winner's transfer hours (`pilots.transhours`). If the winner isn't linked to exactly one active pilot, it sends them a DM to open a ticket for the CMO, and asks staff in the thread to add them by hand.
- **Background Task**: Checks every minute what is due, based on the saved rounds. Every 30 minutes, and at startup, it looks for forum posts it missed.
- **Permissions**: Needs View Channel, Send Messages in Threads, Attach Files and Read Message History in the submissions forum, both staff channels and the review channel, plus Manage Threads in the submissions forum to delete posts for members, and Send Messages, Create Public Threads and permission to mention the staff role in the staff channels, and the CMO and Marketing Manager roles in the review channel. In both public channels it needs View Channel, Send Messages, Attach Files, Read Message History and permission to mention the Entertainment role. It needs Manage Roles, with its own role above both winner roles.
- **Dependencies**: `PotwLotwService`, `PotwLotwModel`, `services/staff_roles.py`, `assets/live_dispatch_center_config.json` (`potw_lotw`).

### `potw_lotw_topics.py` (`PotwLotwTopicsCog`)
- **Primary Responsibility**: Announces POTW and LOTW every Monday at 1200Z with the topics staff plan in a Google Sheet. Uses the same announcement and weekly round as `/potw-lotw-message`.
- **Sheet**: One tab per month, named like `March 2027`. A heading row has `Week starting`, `POTW topic`, `LOTW topic` and `Announced`, followed by a row for each Monday. A week belongs to the month of its Monday. The bot ticks `Announced`, but the saved rounds decide what was already announced.
- **Background Task**: On Sunday at 1200Z it pings the CMO and Marketing Manager in the topic reminder channel if a topic is missing, and once more on Monday if it is still missing. A topic added late is still announced until Thursday 1200Z. If an error lasts 30 minutes, it reports that in the same channel and keeps retrying.
- **Permissions**: The bot's Google service account must be an Editor of the sheet. In both public channels it needs View Channel, Send Messages, Attach Files, Read Message History and permission to mention the Entertainment role. In the reminder channel it needs View Channel, Send Messages, Read Message History and permission to mention both roles.
- **Dependencies**: `PhotoTopicsService`, `PotwLotwService`, `GoogleSheetsTopicsClient`, `EVENTS_GOOGLE_SERVICE_ACCOUNT_FILE`, `assets/live_dispatch_center_config.json` (`potw_lotw`).

### `riddles_cog.py` (`RiddlesCog`)
- **Primary Responsibility**: Runs the weekly entertainment riddle: posts it on Sunday 1800Z, takes private answers, and announces the results on Saturday 1800Z.
- **Commands**:
  - `/riddle-add`: Manager and above add a riddle to the queue.
  - `/riddle-queue`: Manager and above see queued riddles, their answers and expected posting times.
  - `/riddle-points`: Members see their own points and streak.
- **Background Task**: Checks every minute what is due, based on the saved riddles. A late riddle is still posted for up to 24 hours. An empty queue alerts the staff log channel.
- **Permissions**: Needs View Channel, Send Messages, Embed Links and Read Message History in the riddle channel. History is used to avoid duplicate posts after a restart.
- **Dependencies**: `RiddleService`, `RiddlesModel`, `PilotsModel`, `services/staff_roles.py`, `assets/live_dispatch_center_config.json` (`riddles`).

### `hajj_operations.py` (`HajjOperationsCog`)
- **Primary Responsibility**: Seasonal operations handling charter flights into Jeddah (OEJN) and Medina (OEMA).
- **Dependencies**: `assets/hajj_config.json`, `FlightService`.

### `training.py` & `cargo_training.py` (`TrainingCogV2`, `CargoTraining`)
- **Primary Responsibility**: Pilot flight training program, checkrides, and specialized cargo type rating certifications.
- **Dependencies**: `DatabaseManager`, Discord role assignments.

---

## 💰 Domain 6: Economy & Gamification

### `shop_cog.py` (`ShopCog`)
- **Primary Responsibility**: Virtual coin store where pilots spend earned flight currency.
- **Commands**:
  - `/shop`: Interactive store view.
  - `/buy`: Purchase custom roles, priority passes, and livery unlocks.
- **Dependencies**: `ShopModel`.

### `riddle_shop_cog.py` (`RiddleShopCog`)
- **Primary Responsibility**: Lets members spend riddle points on 5 Hours, 10 Hours, a 3x Multiplier or the Riddle Solver role. Separate from the Cookie shop in `shop_cog.py`.
- **Commands**:
  - `/riddle-shop-post`: Manager and above post the shop message once. After that, the bot keeps it up to date.
  - `/riddle-purchases`: Manager and above see purchases waiting for delivery.
- **Stock**: `shop_weekly_stock` limits how many of an item all members together can buy. Every newly posted riddle restocks the shop, and refunded items go back in stock. The stock is counted from the saved purchases.
- **Background Task**: Checks every minute whether the stock changed, and edits the one shop message.
- **Delivery**: The role is given automatically. Other items are posted to the staff log, where Manager and above mark them delivered, or cancel and refund them. The buyer gets a direct message about it.
- **Permissions**: Needs View Channel, Send Messages, Embed Links and Read Message History in the shop channel, and Manage Roles with the bot's role above Riddle Solver.
- **Dependencies**: `RiddleService`, `RiddlesModel`, `PilotsModel`, `services/staff_roles.py`, `assets/live_dispatch_center_config.json` (`riddles`).

### `gift_box.py` (`GiftBoxCog`)
- **Primary Responsibility**: Mystery reward box drops awarded after flight milestones or special achievements.
- **Dependencies**: `ShopModel`.

---

## 🛠️ Domain 7: Administration, Utilities & Integrations

### `api_access_reminder.py` (`ApiAccessReminder`)
- Every 10 minutes asks OryxGate which API Access logins are broken and DMs that admin a sign-in link (`API_ACCESS_URL`).
- One DM for each time a login breaks: `live_if_oauth_tokens.reauth_notified_at` is set on send and cleared once the login works again. A DM that fails is retried after a day. Never-finished logins are skipped.
- Needs the `reauth_notified_at` column (added by hand) and Oryxie's OryxGate token allowed to read login status (`IF_LOGIN_API_TOKENS`).

### `notification_cog.py` (`NotificationCog`)
- **Primary Responsibility**: Runs an internal `aiohttp` web server (default port `8081`) listening for webhooks from Oryxpace to send staff task updates via Discord DMs.
- **Endpoints**: `GET /health`, `POST /notify`.
- **Dependencies**: `dm_logging.py`.

### `ticket_system.py` (`TicketSystem`)
- **Primary Responsibility**: Private channel-based support ticketing for pilots needing staff assistance.
- **Commands & Listeners**: Support buttons, modal inquiries, ticket closure transcripts.

### `database_audit.py` (`DatabaseAuditCog`)
- **Primary Responsibility**: Health checks verifying database schema integrity, orphan records, and missing links.
- **Commands**: `/db-audit` (Staff only).
- **Dependencies**: `DatabaseManager`.

### `message_cleaner.py` (`MessageCleaner`)
- **Primary Responsibility**: Channel moderation cleanup command (`/clean`).

### `flight_poll_system.py` (`FlightPollSystem`)
- **Primary Responsibility**: Automated or manual community polling for route preferences.

### `embed_creator.py` (`EmbedCreator`)
- **Primary Responsibility**: Staff tool for formatting polished Discord announcements with embeds.

### `pingpong.py` (`PingPong`)
- **Primary Responsibility**: Heartbeat ping command measuring Discord API and database response latency.

### `utils.py` (`FlagTestUtils`)
- **Primary Responsibility**: Developer utilities and country flag / airport helper tests.
