# Feature Routes Implementation Progress

## Status

The bot-side Feature Routes foundation is implemented. End-to-end publication
is blocked pending the CrewCenter route-data contract and deployment of the
separate `featured_routes` database schema.

## Checklist

- [x] Add a dedicated database model and persistent publication schema.
- [x] Wire the feature database and cog into bot setup and shutdown.
- [x] Add the scheduled publisher, staff review/manual commands, and persistent
      Dispatch interaction.
- [x] Add paginated route selection and DM delivery using existing link
      generation and pilot lookup services.
- [x] Document the external integration and deployment requirements.
- [ ] Implement the CrewCenter adapter after the developer supplies the
      actual date, airport, and Notes contract.
- [ ] Create the `featured_routes` MySQL database and apply the supplied SQL
      schema in the deployment environment.
- [ ] Validate daily publication and dispatch end-to-end after the integration
      and database are available.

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
