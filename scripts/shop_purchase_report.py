"""Read-only report script for yearly shop purchases and bonus hours owed."""

import argparse
import asyncio
import csv
import datetime
import os
import re
import sys
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

# Ensure stdout/stderr can print emojis on Windows consoles.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv

load_dotenv()

from database.manager import DatabaseManager

HOUR_ITEM_RE = re.compile(r"\b(\d+)\s*hours?\b", re.IGNORECASE)


def parse_item_name(reason: str) -> Tuple[str, str]:
    """Return (kind, item_name) where kind is 'purchase' or 'refund'."""
    text = str(reason or "").strip()
    if text.startswith("Shop Purchase:"):
        return "purchase", text.split(":", 1)[1].strip()
    if text.startswith("Shop Refund:"):
        name = text.split(":", 1)[1].strip()
        # Strip trailing "(sold out)" suffix appended by ShopCog refund logic.
        name = re.sub(r"\s*\(sold out\)\s*$", "", name, flags=re.IGNORECASE).strip()
        return "refund", name
    return "other", text


def extract_bonus_hours(item_name: str) -> int:
    """Extract bonus hour quantity from an item name (e.g. '25 Hour Bonus' -> 25)."""
    if "hour" not in str(item_name or "").lower():
        return 0
    match = HOUR_ITEM_RE.search(str(item_name or ""))
    return int(match.group(1)) if match else 0


async def fetch_shop_transactions(
    db: DatabaseManager,
    year: int,
    event_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch all shop purchase and refund rows for the given calendar year."""
    start_dt = f"{year}-01-01 00:00:00"
    end_dt = f"{year + 1}-01-01 00:00:00"

    if event_name:
        query = """
            SELECT
                et.id,
                et.pilot_id,
                et.event_name,
                et.currency_name,
                et.amount,
                et.reason,
                et.transaction_date,
                p.callsign,
                p.name AS pilot_name,
                p.discordid,
                p.status AS pilot_status
            FROM event_transactions et
            LEFT JOIN pilots p ON et.pilot_id = p.id
            WHERE et.transaction_date >= %s
              AND et.transaction_date < %s
              AND et.event_name = %s
              AND (et.reason LIKE %s OR et.reason LIKE %s)
            ORDER BY et.transaction_date ASC, et.id ASC
        """
        args = (start_dt, end_dt, event_name, "Shop Purchase:%", "Shop Refund:%")
    else:
        query = """
            SELECT
                et.id,
                et.pilot_id,
                et.event_name,
                et.currency_name,
                et.amount,
                et.reason,
                et.transaction_date,
                p.callsign,
                p.name AS pilot_name,
                p.discordid,
                p.status AS pilot_status
            FROM event_transactions et
            LEFT JOIN pilots p ON et.pilot_id = p.id
            WHERE et.transaction_date >= %s
              AND et.transaction_date < %s
              AND (et.reason LIKE %s OR et.reason LIKE %s)
            ORDER BY et.transaction_date ASC, et.id ASC
        """
        args = (start_dt, end_dt, "Shop Purchase:%", "Shop Refund:%")

    return await db.fetch_all(query, args) or []


def build_report_data(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate raw transaction rows into summary, item, and per-pilot stats."""
    events_seen = sorted({str(r.get("event_name") or "") for r in rows if r.get("event_name")})
    currencies_seen = sorted({str(r.get("currency_name") or "") for r in rows if r.get("currency_name")})

    total_purchase_rows = 0
    total_refund_rows = 0
    item_stats: Dict[str, Dict[str, Any]] = {}
    pilots: Dict[int, Dict[str, Any]] = {}
    raw_entries: List[Dict[str, Any]] = []

    for r in rows:
        kind, item_name = parse_item_name(r.get("reason", ""))
        if kind == "other":
            continue

        pilot_id = int(r["pilot_id"])
        amount = int(r.get("amount") or 0)
        spent = -amount  # Purchases are negative, refunds are positive
        tx_date = r.get("transaction_date")
        tx_date_str = tx_date.strftime("%Y-%m-%d %H:%M:%S") if hasattr(tx_date, "strftime") else str(tx_date or "")
        unit_hours = extract_bonus_hours(item_name)
        signed_qty = 1 if kind == "purchase" else -1
        signed_hours = unit_hours * signed_qty

        if kind == "purchase":
            total_purchase_rows += 1
        else:
            total_refund_rows += 1

        if item_name not in item_stats:
            item_stats[item_name] = {
                "name": item_name,
                "unit_hours": unit_hours,
                "purchases": 0,
                "refunds": 0,
                "net_qty": 0,
                "net_spent": 0,
                "net_hours": 0,
                "buyers": set(),
            }
        ist = item_stats[item_name]
        if kind == "purchase":
            ist["purchases"] += 1
        else:
            ist["refunds"] += 1
        ist["net_qty"] += signed_qty
        ist["net_spent"] += spent
        ist["net_hours"] += signed_hours

        if pilot_id not in pilots:
            pilots[pilot_id] = {
                "pilot_id": pilot_id,
                "callsign": r.get("callsign") or f"ID#{pilot_id}",
                "pilot_name": r.get("pilot_name") or "Unknown",
                "discordid": str(r.get("discordid") or ""),
                "pilot_status": r.get("pilot_status"),
                "purchase_count": 0,
                "refund_count": 0,
                "net_items_count": 0,
                "net_spent": 0,
                "total_hours": 0,
                "items": defaultdict(int),
                "other_items": defaultdict(int),
                "hour_items": defaultdict(int),
                "first_purchase": tx_date_str,
                "last_purchase": tx_date_str,
            }

        p = pilots[pilot_id]
        if kind == "purchase":
            p["purchase_count"] += 1
        else:
            p["refund_count"] += 1
        p["net_items_count"] += signed_qty
        p["net_spent"] += spent
        p["total_hours"] += signed_hours
        p["items"][item_name] += signed_qty
        if unit_hours > 0:
            p["hour_items"][item_name] += signed_qty
        else:
            p["other_items"][item_name] += signed_qty
        if tx_date_str:
            if not p["first_purchase"] or tx_date_str < p["first_purchase"]:
                p["first_purchase"] = tx_date_str
            if not p["last_purchase"] or tx_date_str > p["last_purchase"]:
                p["last_purchase"] = tx_date_str

        raw_entries.append(
            {
                "tx_id": r.get("id"),
                "date": tx_date_str,
                "event_name": r.get("event_name"),
                "currency_name": r.get("currency_name"),
                "pilot_id": pilot_id,
                "callsign": p["callsign"],
                "pilot_name": p["pilot_name"],
                "discordid": p["discordid"],
                "pilot_status": p["pilot_status"],
                "kind": kind,
                "item_name": item_name,
                "amount": amount,
                "bonus_hours": signed_hours,
            }
        )

    # Compute unique net buyers per item (only count pilots with net_qty > 0 for that item).
    for p in pilots.values():
        for item_name, qty in p["items"].items():
            if qty > 0 and item_name in item_stats:
                item_stats[item_name]["buyers"].add(p["pilot_id"])

    active_buyers = [p for p in pilots.values() if p["net_items_count"] > 0]
    hour_recipients = [p for p in pilots.values() if p["total_hours"] > 0]
    other_recipients = [
        p for p in pilots.values() if any(qty > 0 for qty in p["other_items"].values())
    ]

    total_spent = sum(p["net_spent"] for p in pilots.values())
    total_hours = sum(p["total_hours"] for p in pilots.values())

    return {
        "events_seen": events_seen,
        "currencies_seen": currencies_seen,
        "total_purchase_rows": total_purchase_rows,
        "total_refund_rows": total_refund_rows,
        "net_purchases": total_purchase_rows - total_refund_rows,
        "unique_buyers": len(active_buyers),
        "unique_pilots_any_tx": len(pilots),
        "hour_recipients_count": len(hour_recipients),
        "other_recipients_count": len(other_recipients),
        "total_spent": total_spent,
        "total_hours": total_hours,
        "item_stats": sorted(
            item_stats.values(),
            key=lambda x: (-x["net_qty"], -x["net_spent"], x["name"]),
        ),
        "pilots": sorted(
            pilots.values(),
            key=lambda x: (-x["total_hours"], -x["net_spent"], str(x["callsign"])),
        ),
        "hour_recipients": sorted(
            hour_recipients,
            key=lambda x: (-x["total_hours"], str(x["callsign"])),
        ),
        "other_recipients": sorted(
            other_recipients,
            key=lambda x: str(x["callsign"]),
        ),
        "raw_entries": raw_entries,
    }


def format_item_map(item_map: Dict[str, int]) -> str:
    """Format item -> qty dictionary cleanly, excluding zero-net items."""
    parts = [f"{name} x{qty}" for name, qty in sorted(item_map.items()) if qty != 0]
    return ", ".join(parts) if parts else "-"


def format_report_text(year: int, event_filter: Optional[str], data: Dict[str, Any]) -> str:
    """Render a human-readable report suitable for terminal or file output."""
    lines: List[str] = []
    currency_label = ", ".join(data["currencies_seen"]) if data["currencies_seen"] else "Cookies"
    events_label = ", ".join(data["events_seen"]) if data["events_seen"] else (event_filter or "None")

    lines.append(f"=== SHOP PURCHASE REPORT ({year}) ===")
    lines.append(f"Events:              {events_label}")
    lines.append(f"Currency:            {currency_label}")
    lines.append(f"Purchase txns:       {data['total_purchase_rows']}")
    lines.append(f"Refund txns:         {data['total_refund_rows']}")
    lines.append(f"Net items purchased: {data['net_purchases']}")
    lines.append(f"Unique buyers:       {data['unique_buyers']}")
    lines.append(f"Pilots owed hours:   {data['hour_recipients_count']}")
    lines.append(f"Total {currency_label} spent: {data['total_spent']:,}")
    lines.append(f"Total bonus hours:   +{data['total_hours']:,} hrs")
    lines.append("")

    lines.append("--- ITEM BREAKDOWN ---")
    if not data["item_stats"]:
        lines.append("No purchases found.")
    else:
        for st in data["item_stats"]:
            refund_note = f" ({st['refunds']} refunded)" if st["refunds"] else ""
            hrs_note = f" | Total Hours: +{st['net_hours']}" if st["unit_hours"] > 0 else ""
            lines.append(
                f"  - {st['name']}: net qty {st['net_qty']}{refund_note} "
                f"| unique buyers: {len(st['buyers'])} "
                f"| spent: {st['net_spent']:,} {currency_label}{hrs_note}"
            )
    lines.append("")

    lines.append("--- HOUR BONUS PAYOUT CHECKLIST ---")
    if not data["hour_recipients"]:
        lines.append("No pilots purchased hour bonus items.")
    else:
        for idx, p in enumerate(data["hour_recipients"], start=1):
            status_tag = "" if p["pilot_status"] == 1 else f" [STATUS={p['pilot_status']}]"
            discord_tag = f"<@{p['discordid']}>" if p["discordid"] else "No Discord ID"
            lines.append(
                f"  {idx:>2}. {p['callsign']} ({p['pilot_name']}){status_tag} "
                f"| +{p['total_hours']} hrs | {discord_tag} "
                f"| Items: {format_item_map(p['hour_items'])}"
            )
    lines.append("")

    lines.append("--- NON-HOUR ITEM RECIPIENTS ---")
    if not data["other_recipients"]:
        lines.append("None.")
    else:
        for idx, p in enumerate(data["other_recipients"], start=1):
            status_tag = "" if p["pilot_status"] == 1 else f" [STATUS={p['pilot_status']}]"
            discord_tag = f"<@{p['discordid']}>" if p["discordid"] else "No Discord ID"
            lines.append(
                f"  {idx:>2}. {p['callsign']} ({p['pilot_name']}){status_tag} "
                f"| {discord_tag} | Items: {format_item_map(p['other_items'])}"
            )
    lines.append("")

    lines.append("--- ALL BUYERS FULL SUMMARY ---")
    if not data["pilots"]:
        lines.append("No buyers found.")
    else:
        for idx, p in enumerate(data["pilots"], start=1):
            status_tag = "" if p["pilot_status"] == 1 else f" [STATUS={p['pilot_status']}]"
            refund_tag = f" | Refunds: {p['refund_count']}" if p["refund_count"] else ""
            lines.append(
                f"  {idx:>2}. {p['callsign']} ({p['pilot_name']}){status_tag} "
                f"| Discord: {p['discordid'] or 'N/A'} "
                f"| Net Items: {p['net_items_count']}{refund_tag} "
                f"| Spent: {p['net_spent']:,} {currency_label} "
                f"| Hours Owed: +{p['total_hours']} "
                f"| Items: {format_item_map(p['items'])} "
                f"| Window: {p['first_purchase']} -> {p['last_purchase']}"
            )
    lines.append("")

    lines.append("--- TRANSACTION LOG (CHRONOLOGICAL) ---")
    for e in data["raw_entries"]:
        sign = "+" if e["bonus_hours"] > 0 else ""
        hrs_col = f" | {sign}{e['bonus_hours']} hrs" if e["bonus_hours"] else ""
        lines.append(
            f"  #{e['tx_id']} | {e['date']} | {e['callsign']} | {e['kind'].upper()} "
            f"| {e['item_name']} | {e['amount']:+,} {e['currency_name']}{hrs_col}"
        )

    return "\n".join(lines)


def write_csv_summary(path: str, data: Dict[str, Any]) -> None:
    """Export per-pilot purchase & bonus-hour summary to CSV."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "Callsign",
                "Pilot Name",
                "Pilot ID",
                "Discord ID",
                "Pilot Status",
                "Total Bonus Hours",
                "Hour Bonus Items",
                "Other Items",
                "Net Items Purchased",
                "Refund Count",
                "Net Cookies Spent",
                "First Purchase (DB Time)",
                "Last Purchase (DB Time)",
            ]
        )
        for p in data["pilots"]:
            writer.writerow(
                [
                    p["callsign"],
                    p["pilot_name"],
                    p["pilot_id"],
                    p["discordid"],
                    p["pilot_status"],
                    p["total_hours"],
                    format_item_map(p["hour_items"]),
                    format_item_map(p["other_items"]),
                    p["net_items_count"],
                    p["refund_count"],
                    p["net_spent"],
                    p["first_purchase"],
                    p["last_purchase"],
                ]
            )


async def run_report(year: int, event_name: Optional[str], csv_path: Optional[str], save_path: Optional[str]) -> None:
    db = DatabaseManager(None)
    await db.connect()
    try:
        rows = await fetch_shop_transactions(db, year=year, event_name=event_name)
    finally:
        await db.close()

    data = build_report_data(rows)
    report_text = format_report_text(year, event_name, data)
    print(report_text)

    if save_path:
        os.makedirs(os.path.dirname(os.path.abspath(save_path)), exist_ok=True)
        with open(save_path, "w", encoding="utf-8") as f:
            f.write(report_text + "\n")
        print(f"\nSaved text report to: {save_path}")

    if csv_path:
        write_csv_summary(csv_path, data)
        print(f"Saved CSV summary to: {csv_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate a read-only report of shop purchases and bonus hours owed."
    )
    parser.add_argument(
        "--year",
        type=int,
        default=datetime.date.today().year,
        help="Calendar year to report on (default: current year).",
    )
    parser.add_argument(
        "--event",
        type=str,
        default=None,
        help="Optional event_name filter (e.g., christmas_2026_live).",
    )
    parser.add_argument(
        "--csv",
        type=str,
        default=None,
        help="Optional path to export per-pilot CSV summary.",
    )
    parser.add_argument(
        "--save",
        type=str,
        default=None,
        help="Optional path to save the formatted text report.",
    )
    args = parser.parse_args()
    asyncio.run(run_report(args.year, args.event, args.csv, args.save))


if __name__ == "__main__":
    main()
