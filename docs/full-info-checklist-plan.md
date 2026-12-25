# Full Info Checklist — Design & Discussion

> **Status**: Draft / Discussion  
> **Scope**: `cogs/checklist_cog.py`, `services/checklist_pdf_service.py`, `assets/checklist_template.json`

## 1. Current State

Today, `/checklist generate` requires **3 inputs**:
- `aircraft` (e.g., `B77W`)
- `load` (takeoff load percentage, e.g., `78`)
- `direction` (`east` or `west`)

Because of those inputs, [checklist_pdf_service.py](file:///c:/Users/anand/Qatari-Virtual/Oryxie/services/checklist_pdf_service.py) currently **filters out** most of the aircraft's data:
- **Takeoff Data**: Only shows the single `load_range` matching `load` (`flaps`, `n1`, `vr`, `va`).
- **Cruise Altitude & Step Climbs**: Only shows `direction` (`east` or `west`) and step climbs below `load`.
- **Flap Retraction**: Filtered down to the single takeoff flap selected for `load`.
- **Landing Data Table**: Only shows rows where `load_range[1] <= load`.
- **Missing / Not Shown**: The other direction's cruise profile, all other load ranges for takeoff & landing, and full aircraft metadata/limits (if desired).

---

## 2. Goal

Create a **Full Info Checklist** that displays **all available information** for the selected aircraft (and optionally flight context), instead of requiring/filtering by just `load%` and `direction`.

---

## 3. Proposed Sections to Show (All Info)

### A. Aircraft Overview / Header
- Full aircraft name & ICAO code
- Engine start sequence & engine stable %
- Any aircraft-specific NOTAMs (`flap_notam`, `landing_notam`)

### B. Takeoff Performance Table (All Load Ranges)
Instead of a single `TAKEOFF N1 TARGET` / `VR` / `V-LIFT` line, show a table covering **every** `load_range` in `takeoff_data`:
| Load Range | Flaps | N1 Target | VR | V-Lift (Va) |
| :--- | :--- | :--- | :--- | :--- |
| *all ranges* | *flaps* | *n1* | *vr* | *va* |

### C. Cruise & Step Climb Profiles (Both Directions)
Show **both** Eastbound and Westbound cruise altitudes side by side or in two small tables:
- Load Range → Eastbound Altitude | Westbound Altitude

### D. Climb & Speed Profile
- Initial climb VS (`0–5,000 ft`)
- `5,000–15,000 ft` VS
- `15,000–24,000 ft` VS
- `24,000 ft–Cruise` VS
- Initial speed, speed above 10,000 ft, Mach transition altitude, cruise Mach

### E. Full Flap Schedules
- Complete **Flap Retraction Schedule** (below 10k & above 10k) without filtering out any flap settings.
- Complete **Flap Deployment Schedule** (above 10k & below 10k), preserving aircraft notes (e.g., B38M Flap 40 short runway note).

### F. Descent Speed Profile
- All phases from `descent_speed_profile`.

### G. Landing Data Table (All Load Ranges)
Show **every** `load_range` in `landing_data`:
| Load Range | Flaps | Vapp | Vflare |
| :--- | :--- | :--- | :--- |
| *all ranges* | *flaps* | *vapp* | *vflare* |

### H. Standard Operational Checklist Items
Keep the standard interactive checkbox items (`SPAWN IN`, `FLIGHT BRIEFING`, `BEFORE PUSHBACK`, `ENGINE STARTUP`, `BEFORE TAXI`, `BEFORE ENTERING RUNWAY`, `TAKE OFF INFO`, `CLIMB`, `CRUISE`, `DESCENDING`, `AFTER LANDING`, `SHUTDOWN`).

---

## 4. Command / UX Options

1. **New subcommand**: `/checklist full aircraft:<code`>  
   - Keeps `/checklist generate` unchanged for pilots who still want the filtered version.
2. **Make `load` and `direction` optional** on `/checklist generate`  
   - If omitted, generate the Full Info checklist automatically.
3. **Always show all info** in `/checklist generate`  
   - Simplifies the command to just `aircraft` (breaking change if pilots rely on the filtered version).

---

## 5. Open Discussion Questions

Before we design the exact PDF layout and implement anything:

1. **Command option**: Do you prefer a new `/checklist full` command, making `load`/`direction` optional on `/checklist generate`, or replacing `/checklist generate`?
2. **Extra fields**: Beyond what's already in `assets/aircrafts.json`, is there any other info you want in the Full Info checklist (e.g., departure/arrival airport, flight number, route, fuel, cruising level, callsign, METAR, etc.)?
3. **Checkboxes**: Should the Full Info checklist still keep clickable PDF checkboxes, or is it more of a reference sheet (or both)?
4. **Layout**: Are you okay with it spanning 2–3 clean A4 pages so tables aren't cramped?
5. **Template**: Should we create a separate template (e.g., `assets/checklist_full_template.json`) or extend [checklist_template.json](file:///c:/Users/anand/Qatari-Virtual/Oryxie/assets/checklist_template.json)?

---

## Progress & Execution Log

- **2026-12-25**: Reviewed [checklist_cog.py](file:///c:/Users/anand/Qatari-Virtual/Oryxie/cogs/checklist_cog.py), [checklist_pdf_service.py](file:///c:/Users/anand/Qatari-Virtual/Oryxie/services/checklist_pdf_service.py), and [checklist_template.json](file:///c:/Users/anand/Qatari-Virtual/Oryxie/assets/checklist_template.json). Created this discussion doc to align on requirements before making any code changes.
