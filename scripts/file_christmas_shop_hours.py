"""Safe PIREP filer for Christmas Operations 2026 shop bonus hours.

Defaults to --dry-run! Pass --confirm-live to actually submit PIREPs to Crew Center.
Enforces double idempotency via BOTH existing `pireps` DB rows and a local JSON ledger.

Usage:
    # Preview all payouts (no changes made)
    py -3.12 scripts/file_christmas_shop_hours.py

    # File live PIREPs to Crew Center (only after reviewing the dry-run!)
    py -3.12 scripts/file_christmas_shop_hours.py --confirm-live
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
os.chdir(REPO_ROOT)

from dotenv import load_dotenv

load_dotenv()

from api.crewcenter_manager import CrewCenterAPIManager
from database.christmas_model import ChristmasModel
from database.event_transaction_model import EventTransactionModel
from database.manager import DatabaseManager
from database.pireps_model import PirepsModel
from services.christmas_wrapped_service import (
    DEFAULT_EVENT_NAME,
    DEFAULT_EXCLUDED_TEST_CALLSIGNS,
    SHOP_HOURS_AIRCRAFT_ID,
    SHOP_HOURS_DEP_ARR,
    SHOP_HOURS_FLIGHT_NUM,
    ChristmasWrappedService,
)

LEDGER_PATH = REPO_ROOT / "scripts" / "christmas_2026_shop_pireps.json"


def load_ledger() -> Dict[str, Any]:
    if LEDGER_PATH.is_file():
        with open(LEDGER_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"flight_num": SHOP_HOURS_FLIGHT_NUM, "filed": {}}


def save_ledger(ledger: Dict[str, Any]) -> None:
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LEDGER_PATH, "w", encoding="utf-8") as f:
        json.dump(ledger, f, indent=2)


class _MiniBot:
    """Minimal dependency container matching what Models & CrewCenterAPIManager expect."""

    def __init__(self, db: DatabaseManager):
        self.db_manager = db
        self.christmas_model = ChristmasModel(db, event_name=DEFAULT_EVENT_NAME)
        self.event_transaction_model = EventTransactionModel(db)
        self.pireps_model = PirepsModel(db)


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="File Christmas 2026 shop bonus-hour PIREPs (dry-run by default)."
    )
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        help="Actually submit PIREPs to Crew Center API. Omit for dry-run preview.",
    )
    parser.add_argument(
        "--include-test",
        action="store_true",
        help="Include QRV002/QRV004 test hours (default: excluded).",
    )
    parser.add_argument(
        "--flight-num",
        type=str,
        default=SHOP_HOURS_FLIGHT_NUM,
        help=f"Flight number text (default: '{SHOP_HOURS_FLIGHT_NUM}').",
    )
    parser.add_argument(
        "--aircraft-id",
        type=int,
        default=SHOP_HOURS_AIRCRAFT_ID,
        help=f"Crew Center aircraft ID (default: {SHOP_HOURS_AIRCRAFT_ID} = ROTW).",
    )
    parser.add_argument(
        "--date",
        type=str,
        default=datetime.date.today().strftime("%Y-%m-%d"),
        help="PIREP date in YYYY-MM-DD format (default: today).",
    )
    args = parser.parse_args()

    db = DatabaseManager(None)
    await db.connect()
    try:
        bot = _MiniBot(db)
        excluded = set() if args.include_test else set(DEFAULT_EXCLUDED_TEST_CALLSIGNS)
        svc = ChristmasWrappedService(
            bot,
            event_name=DEFAULT_EVENT_NAME,
            excluded_test_callsigns=excluded,
        )
        bundle = await svc.build_wrapped_bundle(
            flight_num_for_shop_hours=args.flight_num,
            exclude_test_hours=not args.include_test,
        )
        existing_db_pireps = await bot.pireps_model.get_pireps_by_flightnum(args.flight_num)
        db_filed_by_pid = {int(r["pilotid"]): int(r["pirep_id"]) for r in existing_db_pireps if r.get("pilotid")}

        ledger = load_ledger()
        ledger_filed = ledger.get("filed") or {}

        candidates: List[Dict[str, Any]] = [
            p for p in bundle["pilots"] if p["bonus_hours"] > 0
        ]
        candidates.sort(key=lambda p: (-p["bonus_hours"], p["callsign"]))

        excluded_rows = [
            p for p in bundle["pilots"] if p.get("has_excluded_hour_test")
        ]

        mode = "LIVE SUBMISSION" if args.confirm_live else "DRY-RUN (no PIREPs filed)"
        print(f"=== CHRISTMAS 2026 SHOP HOURS PIREP FILER — {mode} ===")
        print(f"Flight Num:   '{args.flight_num}'")
        print(f"Route:        {SHOP_HOURS_DEP_ARR} -> {SHOP_HOURS_DEP_ARR}")
        print(f"Aircraft ID:  {args.aircraft_id} (ROTW)")
        print(f"Multiplier:   None")
        print(f"Date:         {args.date}")
        print(f"Existing DB PIREPs matching flight_num: {len(db_filed_by_pid)}")
        print("")

        if excluded_rows:
            print("--- EXCLUDED STAFF TEST HOURS ---")
            for p in excluded_rows:
                print(
                    f"  SKIP {p['callsign']} ({p['name']}): raw +{p['raw_bonus_hours']} hrs excluded (admin test purchases)"
                )
            print("")

        to_file: List[Dict[str, Any]] = []
        print(f"--- ELIGIBLE PILOTS ({len(candidates)}) ---")
        for i, p in enumerate(candidates, 1):
            pid_str = str(p["pilot_id"])
            hrs = int(p["bonus_hours"])
            flight_time = f"{hrs:02d}:00"
            if p["pilot_id"] in db_filed_by_pid:
                print(
                    f"  {i:>2}. [ALREADY IN DB #{db_filed_by_pid[p['pilot_id']]}] "
                    f"{p['callsign']} ({p['name']}) | +{hrs} hrs ({flight_time})"
                )
            elif pid_str in ledger_filed:
                print(
                    f"  {i:>2}. [ALREADY IN LEDGER #{ledger_filed[pid_str].get('pirep_id')}] "
                    f"{p['callsign']} ({p['name']}) | +{hrs} hrs ({flight_time})"
                )
            else:
                print(
                    f"  {i:>2}. [WILL FILE] {p['callsign']} ({p['name']}) "
                    f"| pilot_id={p['pilot_id']} | +{hrs} hrs ({flight_time})"
                )
                to_file.append(p)

        total_hrs = sum(int(p["bonus_hours"]) for p in to_file)
        print(f"\nTotal to file: {len(to_file)} pilot(s) | +{total_hrs} hrs")

        if not args.confirm_live:
            print("\nDry-run complete. Re-run with --confirm-live when ready to submit to Crew Center.")
            return

        if not to_file:
            print("\nNothing new to file.")
            return

        cc = CrewCenterAPIManager(bot)
        # Follow moved domain without losing POST method via 301 redirect (.xyz -> .com).
        if cc.base_url and "crew.qatarivirtual.xyz" in cc.base_url:
            cc.base_url = cc.base_url.replace("crew.qatarivirtual.xyz", "crew.qatarivirtual.com")
            print(f"Using moved Crew Center host: {cc.base_url}")
        await cc.connect()
        try:
            for p in to_file:
                hrs = int(p["bonus_hours"])
                flight_time = f"{hrs:02d}:00"
                print(f"Submitting {p['callsign']} (pilot_id={p['pilot_id']}) +{hrs} hrs ({flight_time})...")
                resp = await cc.submit_pirep(
                    pilot_id=int(p["pilot_id"]),
                    flight_num=args.flight_num,
                    departure=SHOP_HOURS_DEP_ARR,
                    arrival=SHOP_HOURS_DEP_ARR,
                    flight_time=flight_time,
                    date=args.date,
                    aircraft_id=int(args.aircraft_id),
                    fuel_used=0,
                    multiplier=None,
                )
                print(f"  Response status={resp.get('status') if isinstance(resp, dict) else resp}")
                if isinstance(resp, dict) and resp.get("status") == 0:
                    # Re-query DB to confirm the row ACTUALLY inserted and capture exact PIREP ID.
                    rows_after = await bot.pireps_model.get_pireps_by_flightnum(args.flight_num)
                    matched = [r for r in rows_after if int(r["pilotid"]) == int(p["pilot_id"])]
                    if not matched:
                        print(f"  ERROR -> API returned status=0 but NO DB row found for {p['callsign']}; NOT logged!")
                    else:
                        pirep_id = int(matched[-1]["pirep_id"])
                        ledger["filed"][str(p["pilot_id"])] = {
                            "callsign": p["callsign"],
                            "name": p["name"],
                            "hours": hrs,
                            "flight_time": flight_time,
                            "date": args.date,
                            "pirep_id": pirep_id,
                            "filed_at": datetime.datetime.now().isoformat(timespec="seconds"),
                        }
                        save_ledger(ledger)
                        print(f"  OK -> Verified DB PIREP #{pirep_id}")
                else:
                    print(f"  ERROR -> Failed for {p['callsign']}; NOT logged to ledger.")
                await asyncio.sleep(0.5)
        finally:
            await cc.close()

        print(f"\nDone! Ledger saved to {LEDGER_PATH}")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
