# Database Architecture & Models

Oryxie uses MySQL as its primary persistent relational datastore, managed asynchronously via `aiomysql`.

---

## 🏗️ Architecture & Connection Lifecycle

All database operations are centralized through `DatabaseManager` (`database/manager.py`).

```mermaid
graph TD
    Cog[Discord Cog] --> Service[Service]
    Service --> Model[Database Model Class\ne.g. PilotsModel]
    Model --> DBMgr[DatabaseManager]
    DBMgr --> Pool[(aiomysql Connection Pool\n1-10 Connections)]
    Pool --> MySQL[(MySQL Server)]
```

### Connection Pool Configuration
- **Driver**: `aiomysql` with `aiomysql.DictCursor` (returns query rows as Python dicts).
- **Pool Size**: Minimum 1, Maximum 10 connections.
- **Autocommit**: Enabled (`autocommit=True`).
- **Encoding**: `utf8mb4`.

### Self-Healing & Retry Mechanism
In `database/manager.py`, `_execute_query()` implements an automatic 2-attempt retry loop:
1. Verifies if the connection pool is open; reconnects if dead.
2. Catches transient MySQL disconnections or socket resets.
3. Automatically acquires a fresh connection from the pool and retries the query once before propagating an exception.

---

## 🗄️ Database Models

Models in `database/` inherit or receive `DatabaseManager` and encapsulate all table-specific queries:

| Model Class | Source File | Managed Tables / Entities | Purpose |
| :--- | :--- | :--- | :--- |
| `PilotsModel` | `database/pilots_model.py` | `pilots` | Pilot records, Discord IDs, IFC usernames, callsigns, active states |
| `PirepsModel` | `database/pireps_model.py` | `pireps` | Flight logs, block times, status, landing rates |
| `RoutesModel` | `database/routes_model.py` | `routes` | Scheduled routes, origins, destinations, flight numbers, aircraft |
| `OwdRouteModel` | `database/Owd_route_model.py` | `owd_routes` | One-Way / World Discovery special flight routes |
| `FlightBoardModel` | `database/flight_board_model.py` | `flight_board` | Active Discord flight board message IDs and channels |
| `StoppedFlightModel`| `database/stopped_flight_model.py` | `if_stopped_flight_incidents`, `if_stopped_flight_dm_events`, `if_aircraft_status_logs`, `if_aircraft_route_availability` | Stalled airborne flight incidents, warnings, recovery waves, aircraft status text, and route-availability flags |
| `ReengagementModel` | `database/reengagement_model.py` | `if_aircraft_reengagement_logs` | Inactive pilot re-engagement outreach history |
| `ShopModel` | `database/shop_model.py` | `shop_items`, `user_inventory`, `coins` | Virtual economy, store items, purchases |
| `MissionDB` | `database/mission_module.py` | `missions`, `user_missions` | VA missions and pilot completion logs |
| `EventTransactionModel` | `database/event_transaction_model.py` | `event_transactions` | Special event attendance and rewards |
| `FeaturedRoutesModel` | `database/featured_routes_model.py` | `featured_routes` | Reads scheduled Feature Routes airports and codeshare notes directly from the main MySQL database |
| `ChristmasModel` | `database/christmas_model.py` | `christmas_dispatches` | Christmas Operations 2026 dispatch legs and PIREP approval tracking |
| `RiddlesModel` | `database/riddles_model.py` | `riddles_pool`, `riddle_submissions`, `riddle_points_ledger`, `riddle_shop_purchases` | Weekly riddles, answers, riddle points and Riddle Shop purchases |
| `PotwLotwModel` | `database/potw_lotw_model.py` | `potw_lotw_rounds`, `potw_lotw_submissions`, `potw_lotw_votes` | Weekly photo rounds, entries, and staff and public votes |
| `RankModel` / `AircraftModel` | `database/va_data_model.py` | `ranks`, `aircraft_requirements`, `multipliers` | VA hierarchy, aircraft rank locks, point multipliers |
| `IFLiveTokensModel` | `database/if_live_tokens_model.py` | `live_if_oauth_tokens` | Infinite Flight OAuth2 refresh & access tokens (shared pool with OryxGate) |
| `FlightData` | `database/flight_data.py` | In-memory CSV/JSON | Airport coordinates, runways, and airframe data |

---

## 🛡️ Database Rules & Standards

1. **Parameterize Every Query**:
   - Never concatenate user input directly into SQL strings. Always use `%s` placeholders and pass argument tuples to prevent SQL injection.
   ```python
   # Correct
   query = "SELECT * FROM pilots WHERE callsign = %s AND status = %s"
   args = (callsign, 1)
   return await self.db.fetch_one(query, args)
   ```
2. **No Direct SQL in Cogs or Services**:
   - Every SQL statement must reside in a Model class inside `database/`.
3. **CEO-Managed DDL & No Schema Files in Repo**:
   - Per [`AGENTS.md`](../../AGENTS.md), Oryxie does **not** run `CREATE`, `ALTER`, or `DELETE` DDL statements, and no new SQL database or `.sql` schema files should be added inside the repository.
   - All schema changes (including the proposed Live table cleanup in [`docs/live-db-cleanup-proposal.md`](../live-db-cleanup-proposal.md)) are reviewed and executed manually by the CEO on the single shared MySQL database.
4. **Live Operations Table Notes**:
   - `if_stopped_flight_incidents` is a legacy table whose columns (`one_hour_sent`, `two_hour_sent`, `three_hour_sent`, `four_hour_sent`) reflect the retired 1h–4h / 6h–9h wave flow. Current stopped-flight tracking lives in OryxGate-owned `if_schedule_monitor_state` (`timer_started_at`, `limit_hours`) and posts a single recovery alert after **6 hours** stopped (no 7h/8h/9h waves; see `Qatari-Virtual/OryxGate#117` and `Qatari-Virtual/Oryxie#335`). See [`docs/live-db-cleanup-proposal.md`](../live-db-cleanup-proposal.md) for the full cleanup proposal.
   - `live_if_oauth_tokens` and all other `live_*` tables belong to the shared OryxGate / web platform (`OryxOps` / `CrewCenter`). Do not remove or repurpose them as part of Oryxie monitor cleanups.

### Feature Routes table

`FeaturedRoutesModel` (`database/featured_routes_model.py`) reads directly from
the `featured_routes` table in the **main MySQL database** via the shared
`DatabaseManager` pool (no separate `featured_routes` database, no
`featured_routes_mysql_schema.sql`, and no separate publication-tracking table).
Duplicate-post protection is handled using Discord channel history.
