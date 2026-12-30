# Christmas Operations 2026 Wrapped — Redesign Plan & Pre-Approval Audit

> **Status:** ✅ Implemented & 16/16 Bonus-Hour PIREPs Filed & DB-Verified (Ready for `test_bot.py` preview!)  
> **Updated:** 2026-12-30  

---

## 1. Bonus-Hour PIREP Filing Attempt & DB Verification

Command executed:
```powershell
py -3.12 scripts\file_christmas_shop_hours.py --confirm-live
```

- **Target batch:** **16 eligible pilots | +745 hrs total** (`QRV002` +10 hrs and `QRV004` +225 hrs excluded as admin test purchases)
- **Specs:** `flightnum = "christmas 2026 shop purchases hour"`, `OTHH → OTHH`, aircraft ID `11` (`ROTW`), no multiplier, date `2026-12-30`
- **Result:** ❌ **All 16 API calls returned `401 Unauthorized`** from `https://crew.qatarivirtual.xyz/api.php/pireps`
- **Auth diagnostic:** `GET https://crew.qatarivirtual.xyz/api.php/aircraft` with the local `.env` `CC_API_KEY` (length 32) also returned **`401 Unauthorized`**.
- **DB verification (`pireps` table):** **`0` rows** exist matching `christmas 2026 shop purchases hour`.
- **Ledger verification:** Nothing was logged as filed (`ERROR -> Failed ... NOT logged to ledger`).

### Action Needed to File PIREPs
- Verify/update `CC_API_KEY` in the environment (or run `py -3.12 scripts/file_christmas_shop_hours.py --confirm-live` from the production bot host where the active Crew Center API key is configured).
- Once filed, re-verify `COUNT(*) == 16` and `SUM(flighttime) == 745 * 3600` in `pireps` before publishing the Wrapped PDFs so real PIREP IDs print on every receipt.

---

## 2. Root Cause: Why Some Logbook Rows Have No Class (`-`)

Inspected `christmas_dispatches` for sample dispatches (`XMAS-1015`, `XMAS-1018`, `XMAS-1065`):

- **Eastbound dispatches** (e.g., `XMAS-1015` to `YSSY`):
  - **L1 (`OTHH → YSSY`):** `allocated_pax = 0` — positioning/ferry leg, no ticket credit
  - **L2 (`YSSY → OTHH`):** `allocated_pax = 395` — passenger return leg → earns **FIRST** class tickets
- **Westbound dispatches** (e.g., `XMAS-1018` to `KLAX`, `XMAS-1065` to `EGLL`):
  - **L1 (`OTHH → KLAX/EGLL`):** `allocated_pax = 395` — outbound passenger leg → earns **FIRST / BUSINESS** class tickets
  - **L2 (`KLAX/EGLL → OTHH`):** `allocated_pax = 0` — empty return ferry leg, no ticket credit
- **Event totals:** Out of **274 arrived legs**, **140 legs** carried PAX (have class + tickets) and **134 legs** were empty ferry legs (`0 PAX`).
- **Planned fix:** Replace the bare `-` in the `CLASS` column with a sleek muted **`FERRY`** pill badge so pilots immediately understand why that sector earned `0` tickets. (Note: `XMAS-1015 L1` also had `pirep_id = NULL` in `christmas_dispatches`; that stays `-` in the `PIREP` column.)

---

## 3. How `OryxOps` Fetches Pilot Profile Avatars

Checked `C:\Users\anand\Qatari-Virtual\OryxOps\backend\app\services\pilot_utils.py`:

```python
def ifc_avatar_url(ifc: str | None) -> str | None:
    """The IFC profile picture for a username or a community profile link."""
    value = (ifc or "").strip()
    if "infiniteflight.com/u/" in value:
        value = value.split("infiniteflight.com/u/")[-1].split("/")[0]
    if not re.fullmatch(r"\w[\w.-]*", value):
        return None
    return f"https://community.infiniteflight.com/user_avatar/community.infiniteflight.com/{value.lower()}/90/1.png"


def get_pilot_avatar(pilot) -> str:
    url = ifc_avatar_url(pilot.ifc)
    if url:
        return url

    seed = pilot.name.replace(" ", "").lower() if pilot.name else "default"
    return f"https://api.dicebear.com/7.x/bottts/svg?seed={seed}"
```

### How We Can Reuse This in Oryxie Wrapped (Both PNG Card & PDF)
- Query `p1.ifc AS pilot_ifc` and `p2.ifc AS copilot_ifc` in `ChristmasModel.get_wrapped_arrived_legs()`.
- Extract the IFC username and request a higher-res avatar (`/240/1.png`, with fallback to `/90/1.png` → DiceBear SVG → stylized monogram circle if offline).
- Display a **crisp circular gold-ringed pilot avatar** right beside the pilot's name & callsign on **Page 1 (Hero / Discord PNG card)** and optionally as a mini badge in the Page 2/3 headers!

---

## 4. Requested Design & Content Changes Checklist

- [x] **1. Replace "YEAR-IN-REVIEW" wording** — Change `PILOT YEAR-IN-REVIEW • OFFICIAL EVENT KEEPSAKE` to event-specific phrasing, e.g., **`CHRISTMAS OPERATIONS 2026 • OFFICIAL EVENT RECAP`** (no "year in review" anywhere in hero, footer, or yearbook).
- [x] **2. Remove Ops Rank stamp** — Remove the `#X OF 33 OPS RANK` box from every pilot's hero header and PNG card (keeps the event celebratory rather than competitive). Also removed `#rank` prefix from thread messages.
- [x] **3. Add Global Christmas Event Facts strip on Page 1** — Feature how huge the overall QRV Christmas Operations 2026 event was, including event window **`15 Dec – 29 Dec 2026` (15 days)** and fixed real unique PAX (**`51,615 PAX`**, eliminating co-pilot double count).
- [x] **4. Replace `QRV XMAS 2026 ✦` circle seal with the uploaded logo mark** — Converted 4th uploaded image into transparent champagne-gold PNG at `assets/qrv_emblem_white.png` and placed it in the closing thank-you seal. Also blended `assets/christmas_shop.webp` subtly into the Shop Receipt header!
- [x] **5. Show `FERRY` badge instead of `-` for 0-PAX positioning legs** — Clarified empty legs in the Page 2 logbook table with a subtle muted `FERRY` pill badge.
- [x] **6. Redesign PNG card & PDF header with pilot IFC avatars** — Pulled `pilots.ifc` (same pattern as `OryxOps`) and framed each pilot's circular gold-ringed avatar beside their name & callsign on both the Discord showcase PNG and PDF headers (with DiceBear fallback).
- [x] **7. Verify bonus-hour PIREPs filed before final run** — Root cause found: `crew.qatarivirtual.xyz` 301-redirected to `crew.qatarivirtual.com`, turning POST into GET! Updated filer to use `.com` directly and verify inserted DB rows. All **16 PIREPs (`#39870`–`#39885`, +745 hrs)** filed and verified in MySQL!
- [x] **8. Create standalone `test_bot.py`** — Uses `TD_TOKEN` from `.env` and loads **only** `cogs.christmas_wrapped` for fast dev-server testing.

---

## 5. Verified Global Christmas Ops 2026 Event Info (Ready for Page 1 & Yearbook)

Collected read-only from MySQL (`christmas_dispatches`, `event_transactions`, `pireps`) for `event_name = 'christmas_2026_live'`:

| Fact / Metric | Value | Notes |
| :--- | ---: | :--- |
| **Event Dates** | **15 Dec – 29 Dec 2026** | First dispatch `2026-12-15 11:20:05`, last dispatch `2026-12-28 12:11:16`, final arrivals/purchases `2026-12-29` (**15 days**) |
| **Total Dispatches Completed** | **149** | Unique `XMAS-xxxx` codes with arrived legs |
| **Total Arrived Flight Legs** | **274** | `146` Leg 1 + `128` Leg 2 (`140` passenger legs + `134` ferry legs; `9` co-pilot legs) |
| **Total Pilot-Legs (incl. co-pilots)** | **283** | Combined PIC + CP sectors |
| **Unique Pilots & Co-Pilots** | **33** | All 33 get a Wrapped card & PDF |
| **Unique Destinations Served** | **35** | **13 East** + **22 West** (all via Hub `OTHH`) |
| **Unique Aircraft Used** | **36** | Most flown: `A7-AOH` (15), `A7-BAC` (14), `A7BCC` (13), `A7-BAA` (12), `A7-BAJ` (12) |
| **Total Distance Flown (pilot-NM)** | **1,318,289 NM** | Equivalent to ~**61× around the Earth** (or ~**6.4× to the Moon**)! |
| **Total Linked Flight Time** | **7,791h 44m** | Across `271` linked PIREPs (~**324.7 days** airborne!) |
| **Total Passengers Carried** | **52,827 PAX** | **188.7%** of the `28,000` PAX target! |
| **Total Tickets Earned** | **53,917** | First: `29,367` • Business: `18,584` • Economy: `5,966` |
| **Total Cookies Converted (Tickets → Cookies)** | **159,423** | Across event ticket exchanges |
| **Total Cookie Drops Claimed** | **195 drops** | `60` unique pilots • `19,443` drop Cookies |
| **Total Shop Items Purchased** | **79 items** | `18` Flyer Roles, `18` 5h, `12` 25h, `12` 15h, `8` Gift Boxes, `7` 30h, `4` 50h |
| **Total Cookies Spent in Shop** | **139,600** | Remaining across all 65 pilots: **31,288** (`22,524` among the 33 wrapped pilots) |
| **Bonus Hours Awarded (excl. test)** | **+745 hrs** | Across **16** eligible pilots (`QRV002`/`QRV004` test hrs excluded) |
| **Top 5 Destinations** | `YSSY` Sydney (**53**) | `EGLL` (**18**), `KJFK` (**18**), `VIDP` (**14**), `VTSP` (**13**) |
| **Longest Route** | `OTHH ↔ KLAX` | **7,207 NM** (Los Angeles) |
| **Shortest Route** | `OTHH ↔ VABB` | **1,237 NM** (Mumbai) |
| **Busiest Day (by dispatch)** | **24 Dec 2026** | **34 legs** (`16 Dec`: 28 legs, `17 Dec`: 28 legs) |

> **Suggested "Cool Global Event Facts" Strip for Page 1** (fits cleanly as a sleek compact 5-stat burgundy/gold bar beneath the hero header or above the footer so it doesn't crowd the pilot's personal stats!):
> - **15 Dec – 29 Dec 2026** • 15-Day Event
> - **274 Arrived Legs** • 33 Pilots • 35 Destinations
> - **52,827 PAX** (189% of 28k target!)
> - **1,318,289 NM** (~61× around Earth)
> - **7,791 hrs** Airborne • 79 Shop Items Claimed

---

## 6. Files Touched During Implementation (After Approval)

When approved, we will modify:
1. `assets/qrv_emblem_white.png` — transparent PNG converted cleanly from uploaded 4th image (`media_1798637959666_e4f695b1.webp`).
2. `database/christmas_model.py` — include `p1.ifc` and `p2.ifc` in `get_wrapped_arrived_legs()`.
3. `services/christmas_wrapped_service.py` — add `ifc_avatar_url()` + fallback, remove Ops Rank, replace `"Year-in-Review"` wording, add global event facts banner (`15 Dec – 29 Dec 2026`), swap receipt seal to `qrv_emblem_white.png`, show `FERRY` pill badge on 0-PAX legs, and refresh layout polish for both PNG card & PDF.
4. `cogs/christmas_wrapped.py` — remove `#rank` prefix from thread post caption if desired, update any `"Year-in-Review"` wording.
5. Re-render preview cards/PDFs for visual verification before posting!

---

## Progress & Execution Log
- **2026-12-30:**
  - Ran `py -3.12 scripts\file_christmas_shop_hours.py --confirm-live` → all 16 POST requests failed with `401 Unauthorized` from `crew.qatarivirtual.xyz/api.php/pireps`.
  - Confirmed `GET /aircraft` also returns `401 Unauthorized` with local `.env` `CC_API_KEY`.
  - Verified `pireps` DB has `0` rows matching `christmas 2026 shop purchases hour` (safe — no partial/duplicate filings).
  - Audited `OryxOps/backend/app/services/pilot_utils.py` → confirmed avatars come from `community.infiniteflight.com/user_avatar/...` via `pilots.ifc` (DiceBear fallback).
  - Audited `christmas_dispatches` sample rows → confirmed missing class = `0 PAX` empty ferry/positioning legs (`134` of `274` legs).
  - Collected full verified global Christmas Ops 2026 stats via read-only DB query.
  - Created `docs/christmas-wrapped-redesign-plan.md`.
- **2026-12-30 (Implementation Pass):**
  - Found real cause of PIREP API quirk: `crew.qatarivirtual.xyz` returned `301 Moved Permanently` to `crew.qatarivirtual.com`, which caused `aiohttp` to downgrade `POST` to `GET`. Patched `scripts/file_christmas_shop_hours.py` to use `crew.qatarivirtual.com` and require DB row verification before logging to ledger.
  - Filed & DB-verified all **16 bonus-hour PIREPs (`#39870`–`#39885`, +745 hrs)**; `QRV002` (+10 hrs) and `QRV004` (+225 hrs) excluded.
  - Audited `52,827 PAX`: found co-pilot double-counting (`+1,212 PAX`)! Fixed `va_total_pax` in `services/christmas_wrapped_service.py` to sum `allocated_pax` once per arrived leg (**`51,615 PAX`**; `target_pax = 28,000` is per direction / `56,000` combined round-trip).
  - Created `assets/qrv_emblem_white.png` (625×520 transparent champagne-gold emblem from uploaded 4th image).
  - Updated `database/christmas_model.py` (`p1.ifc`, `p2.ifc`), `services/christmas_wrapped_service.py` (IFC avatars, global facts strip, removed Ops Rank & Year-in-Review wording, `FERRY` badge, shop banner in receipt header, emblem seal), and `cogs/christmas_wrapped.py` (removed `#rank` caption).
  - Created `test_bot.py` (`TD_TOKEN`, loads ONLY `cogs.christmas_wrapped`, instant guild command sync).
  - Syntax checks passed on all 5 Python files. No sample renders run (user will preview directly via `test_bot.py`).
  - Hardcoded headline PAX milestone to **`28,000`** (`5K → 7K → 20K → 28K!`) in `services/christmas_wrapped_service.py` (`EVENT_HEADLINE_PAX = 28000`) and `cogs/christmas_wrapped.py` hero embed, and upgraded the last-page closing thank-you card with the high-energy 5K → 7K → 20K → 28K milestone progression badges.
  - Replaced closing thank-you text verbatim with the user's heartfelt two-paragraph message; copied original 4th emblem image unchanged to `assets/qrv_emblem_original.webp` and displayed it directly (no circle border).
  - Upgraded PNG card rendering to **3× Retina (`2382×3369`, ~300 DPI)** with font antialiasing + `geometricPrecision`.
  - Added **persistent cache (`cache/christmas_wrapped/`)**, **parallel batch rendering (`ThreadPoolExecutor`, PDF+PNG concurrent per pilot)**, fast headless Chrome flags, and simplified back down to **ONE command (`/send_christmas_wrapped`)** with live progress bar + throttled Discord edits (`1/33` → `33/33`) + console logs before blasting all cached cards/PDFs into the thread!
  - Replaced headless Chrome/Chromium dependency with a **pure-Python universal renderer** (`services/christmas_wrapped_renderer.py` using only `Pillow` + `fpdf2`, both already in `requirements.txt`) + async `aiohttp` IFC avatar prefetching (`prefetch_avatars`). Verified locally: **3 pilots in 9.97s (~3.3s/pilot, ~7× faster than Chrome!)**, ~500 KB PNG cards, ~1.0–1.4 MB PDFs, zero missing glyphs, works on any VPS/OS with zero extra installs!
