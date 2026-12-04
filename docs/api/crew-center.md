# CrewCenter API Integration

Oryxie connects directly with Qatari Virtual's PHP-based **CrewCenter** web portal to submit flight reports (PIREPs), synchronize pilot rosters, and fetch official operational statistics.

The current `CrewCenterAPIManager` implements PIREP submission and aircraft
lookup, but no staff route-selection endpoint. Although `RoutesModel` reads
scheduled routes from the existing MySQL database, the repository does not
define how CrewCenter stores the Feature Routes date, selected airport, or
Notes value. The Feature Routes cog therefore uses an unavailable CrewCenter
adapter until the actual data contract is provided; it does not infer a
staff selection from unrelated PIREP or route fields.

---

## 🌐 Configuration

Defined in `.env`:
```env
CC_API_KEY=your_crewcenter_api_key
CC_API_BASE_URL=https://crewcenter.yourva.com/api
```

---

## 🛠️ API Manager: `CrewCenterAPIManager` (`api/crewcenter_manager.py`)

### Responsibilities
1. **Pilot Information**:
   - `get_pilot(callsign_or_id)`: Fetches pilot profile, flight hours, current rank, and status.
2. **Automated PIREP Filing**:
   - `file_pirep(payload)`: Posts completed flight data (departure, arrival, aircraft, flight time, fuel burned, landing rate) to the CrewCenter backend.
3. **Session Management**:
   - Maintains an asynchronous HTTP session (`aiohttp.ClientSession`) with automatic keep-alive and graceful reconnects.
4. **Error Handling**:
   - Automatically handles non-200 HTTP responses, JSON serialization errors, and authentication failures.

---

## 🔄 Interaction with Services

`CrewCenterAPIManager` is **never called directly by Cogs**. Instead, the workflow flows through `PirepFilingService`:

```mermaid
sequenceDiagram
    participant Cog as Pireps / FleetPirepCog
    participant Svc as PirepFilingService
    participant Val as PirepValidationService
    participant CC as CrewCenterAPIManager
    participant DB as PirepsModel

    Cog->>Svc: process_pirep(flight_data)
    Svc->>Val: validate_pirep(flight_data)
    Val-->>Svc: validation_result (passed)
    Svc->>CC: file_pirep(payload)
    CC-->>Svc: {"status": "success", "pirep_id": 1234}
    Svc->>DB: record_pirep(pirep_id, status)
    Svc-->>Cog: Filing outcome embed data
```
