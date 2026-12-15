# Feature Routes Implementation Progress

## Status

The Feature Routes system is wired to the main MySQL database via
`DatabaseManager` (`self.bot.db_manager`), reading the existing `featured_routes`
table directly with no `CREATE`/`ALTER` statements or extra publication tables,
and is loaded in both `bot.py` and `testbot.py`.

## Checklist

- [x] Add a dedicated database model for reading `featured_routes` and resolving
      mainline + codeshare routes.
- [x] Wire the feature model and cog into `bot.py` and `testbot.py`.
- [x] Add the scheduled publisher, staff review/manual commands, and persistent
      Dispatch interaction.
- [x] Add paginated route selection and DM delivery using existing link
      generation and pilot lookup services.
- [x] Read scheduled airports and comma-separated `notes` directly from the
      `featured_routes` table in the main MySQL database (`DatabaseManager`).
- [x] Resolve mainline `QR` routes in both directions (`OTHH -> Airport` and
      `Airport -> OTHH`) across all airports scheduled for a date.
- [ ] Validate daily publication and dispatch end-to-end against a live Discord
      server and MySQL database.

## Progress & Execution Log

### Feature Routes foundation

- Created `database/featured_routes.py` with route resolution through the
  existing `RoutesModel`, emoji lookup, publication snapshots, and parameterized
  publication-state operations. Its default CrewCenter adapter fails
  explicitly because no source contract exists in this repository.
- Created `database/featured_routes_mysql_schema.sql`; it is intended for the
  separate `featured_routes` schema and is not auto-applied.
- Created `cogs/featured_routes.py` with the 18:00 UTC loop, persistent
  Dispatch button, ephemeral route dropdown pagination, Executive/Manager
  `/review` and `/featured_routes_publish` commands with optional UTC
  date/backfill, and
  SimBrief/FlightAware DM delivery.
- Added `cogs/featured_routes_config.py` for Feature Routes channel and staff
  role IDs. The channel and the separate Manager/Executive role IDs are
  configured there.
- Modified `database/manager.py`, `bot.py`, and `.env.example` to use the
  existing MySQL credentials with a separate database-name override, register
  the model/cog, and document the Feature Routes configuration.
- Updated the README and database, cog, and CrewCenter documentation with the
  feature behavior and integration blocker.
- Validated Python syntax/imports, route filtering and emoji lookup, the embed
  row format, 25-option pagination, the 18:00 UTC schedule, selected-route
  SimBrief/FlightAware parameters, and the published-date duplicate guard.
- Verified cog command registration and the persistent view lifecycle using a
  local Discord.py bot instance without connecting to Discord.
- Verified Executive and Manager role authorization through the Feature Routes
  code config; unrelated roles are denied.
- Ran `python -m pytest -q`: 14 existing tests passed. `git diff --check` passed.
- No production database, Discord, or CrewCenter service was accessed.
- Remaining: obtain and implement the CrewCenter date/airport/Notes
  contract, deploy the separate `featured_routes` database schema, then perform
  end-to-end Discord/database validation.

### Configuration follow-up

- Moved the Feature Routes announcement channel and staff role IDs out of
  `.env` and into `cogs/featured_routes_config.py`, per the project owner's
  instruction. Configured the supplied channel, Manager, and Executive role
  IDs there.
- Kept the CrewCenter adapter fail-closed: Notes is identified as the source
  for codeshare information, but its exact stored format and the source of the
  selected date/airport are still undocumented.
- Re-ran `python -m pytest -q -p no:cacheprovider` from the repository root:
  all 14 existing tests passed. A direct import and staff-role authorization
  smoke check passed, `git diff --check` passed, and no test files or pytest
  cache were created.
- Updated the config with the newly supplied channel and distinct Manager and
  Executive role IDs. Committed the implementation as `6b441fa`, merged the
  latest `origin/dev` without rewriting that commit, and pushed the combined
  branch to `origin/dev` as `ad0a143`.

### Main Database `featured_routes` Table Integration & `testbot.py` Wiring

- Removed `featured_route_publications` and `_ensure_publication_table` (`CREATE TABLE IF NOT EXISTS`)
  from `database/featured_routes.py` because the MySQL user has no `CREATE`/`ALTER` permissions.
- `cogs/featured_routes.py` now checks Discord channel history (`FRDATE=YYYY-MM-DD`) to prevent
  duplicate posts, and `_open_dispatch`, `/review`, and `/featured_routes_publish` resolve routes
  directly from `featured_routes` + `routes` via `FeaturedRoutesModel.get_routes_for_date`.
- Wired `DatabaseManager`, `RoutesModel`, `PilotsModel`, `FeaturedRoutesModel`, `SimBriefService`,
  and `cogs.featured_routes` into `testbot.py` (alongside `bot.py`, which already loads `cogs.featured_routes`).
- Verified with `py -3.12 -m py_compile bot.py testbot.py database/featured_routes.py cogs/featured_routes.py`
  and `py -3.12 -c "import bot, testbot, database.featured_routes, cogs.featured_routes; print('IMPORTS_OK')"` (exited 0).
- Updated `_is_staff` and slash-command decorators on `/featured_routes_preview` and
  `/featured_routes_publish` in `cogs/featured_routes.py` to require Discord
  Administrator permission (`guild_permissions.administrator` +
  `@app_commands.default_permissions(administrator=True)`).
- Updated `FEATURED_ROUTES_CHANNEL_ID` in `cogs/featured_routes_config.py` to
  `1580274661525028874`.
- Grouped aircraft per route in `database/featured_routes.py` (`aircraft_icaos`,
  `aircraft_names`) so embeds render one line per route (e.g., `A35K, B77W, B788`)
  while `FeaturedRouteSelectView` still offers per-aircraft Dispatch options.
- Replaced `build_featured_routes_embed` with `build_featured_routes_embeds` in
  `cogs/featured_routes.py` to split across multiple messages when Discord embed
  field/character limits are exceeded, keeping the persistent `Dispatch` button on
  the final message and `FRDATE=YYYY-MM-DD` on every embed footer.
- Updated `FeaturedRoutesModel.get_routes_for_date` in `database/featured_routes.py`
  to pick only the first `QR` flight number when a route's `fltnum` has multiple
  comma-separated values.
- Renamed `database/featured_routes.py` to `database/featured_routes_model.py`,
  deleted `database/featured_routes_mysql_schema.sql` and
  `cogs/featured_routes_config.py`, and moved the channel/role constants directly
  into `cogs/featured_routes.py`. Updated imports in `bot.py`, `testbot.py`, and
  `cogs/featured_routes.py`.
- Verified with `py -3.12 -m py_compile bot.py testbot.py database/featured_routes_model.py cogs/featured_routes.py`
  and `py -3.12 -c "import bot, testbot, database.featured_routes_model, cogs.featured_routes; print('IMPORTS_OK')"` (exited 0).
- Redesigned Featured Routes channel embed and Dispatch DM in `cogs/featured_routes.py`:
  - Grouped mainline routes by destination with country flag + city name from
    `FlightData.airports_db`, `⇄` outbound/return pairing, inline code aircraft
    chips, maroon/gold sidebar color, and `Happy flying! 🛫 · FRDATE=YYYY-MM-DD` footer.
  - Added expiry check in `_open_dispatch` after `next day 18:00 UTC`.
  - Replaced plain-text DM URLs with a `Flight Dispatched` embed + `Open SimBrief`
    and `FlightAware` URL link buttons.
  - Wired `FlightData()` in `testbot.py` so flags/city names render during local testing.
  - Updated heading to `## <:qatari:1094679033205227580> Featured Routes | YYYY-MM-DD`
    in `embed.description` (so Discord renders the custom emoji) and cleaned the
    footer to `Happy flying! 🛫`, updating `FEATURE_DATE_MARKER` and
    `_find_existing_message` to parse the date from the heading.
  - Set both channel and DM embeds to always use Qatar Airways maroon (`0x8A1538`).
  - Updated `_is_staff` and removed `@app_commands.default_permissions(administrator=True)`
    on `/featured_routes_preview` and `/featured_routes_publish` so `QRV001`–`QRV007`
    (via `PilotsModel.is_senior_management`) can see and run both commands.
  - Updated `daily_publisher` (18:00 UTC) to publish the next UTC day's
    `featured_routes` entry (`_utc_today() + timedelta(days=1)`), adjusted
    `_valid_until_timestamp` to `feature_date` at `18:00 UTC`, widened
    `_find_existing_message` history lookup to `feature_date - 1 day`, updated
    embed label to `Featured Date (UTC)`, and updated `/featured_routes_publish`
    default date to next UTC day when run at/after `18:00 UTC`.
  - Updated `FeaturedRoutesModel` in `database/featured_routes_model.py` to resolve
    codeshare emojis primarily by matching normalized `aircraft.liveryname`
    directly against emoji names in `codeshare_emoji_mapping.json` (no hardcoded
    alias table), falling back to flight-number prefix and finally `✈️` if unmapped.
  - Added a persistent `Flight Board` button (`frfb:...`) to the Featured Routes
    Dispatch DM in `cogs/featured_routes.py`, posting directly via
    `FlightBoardService.post_flight_board` (and wired `FlightBoardService` /
    `RouteMapService` in `testbot.py`).
  - Updated `FlightBoardService` (`services/flight_board_service.py`) to prepend
    matching airline emojis from `assets/codeshare_emoji_mapping.json` in the
    `Flight Number` field (omitting if unmapped), and updated
    `reconstruct_flight_data` in `cogs/flight_board_views.py` to strip leading
    custom emojis when parsing `Flight Number`.
- Excluded `CLASSIC` routes in `FeaturedRoutesModel.get_routes_for_date`, updated
  the embed description with `2x` mainline / `1.5x` codeshare multipliers and
  a Discord local-time takeoff cutoff timestamp (`next day 18:00 UTC`), and
  updated `FeaturedRouteSelectView` to show one option per flight number (with
  `FeaturedRouteAircraftSelectView` for multi-aircraft selection).
- Remaining: live Discord + MySQL testing via `py -3.12 testbot.py`.

### `/featured_routes_preview` Date-Picker Update

- Renamed `/review` to `/featured_routes_preview` in `cogs/featured_routes.py`.
- Added `FeaturedRoutesModel.get_available_dates(start_date, end_date)` in
  `database/featured_routes.py` to query `featured_routes` for existing rows
  within `[today - 5 days, today + 5 days]` (UTC).
- Added `FeaturedRoutesPreviewView` in `cogs/featured_routes.py` to show an
  ephemeral date dropdown (with airports per date) when `/featured_routes_preview`
  is run without a specific `feature_date`, updating the ephemeral embed on selection.
- Verified with `py -3.12 -m py_compile bot.py testbot.py database/featured_routes.py cogs/featured_routes.py`
  and `py -3.12 -c "import bot, testbot, database.featured_routes, cogs.featured_routes; print('IMPORTS_OK')"` (exited 0).
- Updated `_is_staff` and slash-command decorators on `/featured_routes_preview` and
  `/featured_routes_publish` in `cogs/featured_routes.py` to require Discord
  Administrator permission (`guild_permissions.administrator` +
  `@app_commands.default_permissions(administrator=True)`).
- Updated `FEATURED_ROUTES_CHANNEL_ID` in `cogs/featured_routes_config.py` to
  `1580274661525028874`.
- Grouped aircraft per route in `database/featured_routes.py` (`aircraft_icaos`,
  `aircraft_names`) so embeds render one line per route (e.g., `A35K, B77W, B788`)
  while `FeaturedRouteSelectView` still offers per-aircraft Dispatch options.
- Replaced `build_featured_routes_embed` with `build_featured_routes_embeds` in
  `cogs/featured_routes.py` to split across multiple messages when Discord embed
  field/character limits are exceeded, keeping the persistent `Dispatch` button on
  the final message and `FRDATE=YYYY-MM-DD` on every embed footer.
- Updated `FeaturedRoutesModel.get_routes_for_date` in `database/featured_routes.py`
  to pick only the first `QR` flight number when a route's `fltnum` has multiple
  comma-separated values.
- Renamed `database/featured_routes.py` to `database/featured_routes_model.py`,
  deleted `database/featured_routes_mysql_schema.sql` and
  `cogs/featured_routes_config.py`, and moved the channel/role constants directly
  into `cogs/featured_routes.py`. Updated imports in `bot.py`, `testbot.py`, and
  `cogs/featured_routes.py`.
- Verified with `py -3.12 -m py_compile bot.py testbot.py database/featured_routes_model.py cogs/featured_routes.py`
  and `py -3.12 -c "import bot, testbot, database.featured_routes_model, cogs.featured_routes; print('IMPORTS_OK')"` (exited 0).
- Redesigned Featured Routes channel embed and Dispatch DM in `cogs/featured_routes.py`:
  - Grouped mainline routes by destination with country flag + city name from
    `FlightData.airports_db`, `⇄` outbound/return pairing, inline code aircraft
    chips, maroon/gold sidebar color, and `Happy flying! 🛫 · FRDATE=YYYY-MM-DD` footer.
  - Added expiry check in `_open_dispatch` after `next day 18:00 UTC`.
  - Replaced plain-text DM URLs with a `Flight Dispatched` embed + `Open SimBrief`
    and `FlightAware` URL link buttons.
  - Wired `FlightData()` in `testbot.py` so flags/city names render during local testing.
  - Updated heading to `## <:qatari:1094679033205227580> Featured Routes | YYYY-MM-DD`
    in `embed.description` (so Discord renders the custom emoji) and cleaned the
    footer to `Happy flying! 🛫`, updating `FEATURE_DATE_MARKER` and
    `_find_existing_message` to parse the date from the heading.
  - Set both channel and DM embeds to always use Qatar Airways maroon (`0x8A1538`).
  - Updated `_is_staff` and removed `@app_commands.default_permissions(administrator=True)`
    on `/featured_routes_preview` and `/featured_routes_publish` so `QRV001`–`QRV007`
    (via `PilotsModel.is_senior_management`) can see and run both commands.
  - Updated `daily_publisher` (18:00 UTC) to publish the next UTC day's
    `featured_routes` entry (`_utc_today() + timedelta(days=1)`), adjusted
    `_valid_until_timestamp` to `feature_date` at `18:00 UTC`, widened
    `_find_existing_message` history lookup to `feature_date - 1 day`, updated
    embed label to `Featured Date (UTC)`, and updated `/featured_routes_publish`
    default date to next UTC day when run at/after `18:00 UTC`.
  - Updated `FeaturedRoutesModel` in `database/featured_routes_model.py` to resolve
    codeshare emojis primarily by matching normalized `aircraft.liveryname`
    directly against emoji names in `codeshare_emoji_mapping.json` (no hardcoded
    alias table), falling back to flight-number prefix and finally `✈️` if unmapped.
  - Added a persistent `Flight Board` button (`frfb:...`) to the Featured Routes
    Dispatch DM in `cogs/featured_routes.py`, posting directly via
    `FlightBoardService.post_flight_board` (and wired `FlightBoardService` /
    `RouteMapService` in `testbot.py`).
  - Updated `FlightBoardService` (`services/flight_board_service.py`) to prepend
    matching airline emojis from `assets/codeshare_emoji_mapping.json` in the
    `Flight Number` field (omitting if unmapped), and updated
    `reconstruct_flight_data` in `cogs/flight_board_views.py` to strip leading
    custom emojis when parsing `Flight Number`.
- Excluded `CLASSIC` routes in `FeaturedRoutesModel.get_routes_for_date`, updated
  the embed description with `2x` mainline / `1.5x` codeshare multipliers and
  a Discord local-time takeoff cutoff timestamp (`next day 18:00 UTC`), and
  updated `FeaturedRouteSelectView` to show one option per flight number (with
  `FeaturedRouteAircraftSelectView` for multi-aircraft selection).
