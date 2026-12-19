"""Setup script to populate Christmas 2026 shop items and banner image in MySQL."""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv

load_dotenv()

from database.manager import DatabaseManager

SHOP_NAME = "Christmas 2026"
IMAGE_PATH = "assets/christmas_shop.webp"

ITEMS = [
    {
        "name": "🍪 Exchange Tickets → Cookies",
        "price": 0,
        "stock": -1,
        "description": "Convert your First, Business, or Economy Christmas Tickets into Cookies 🍪 to spend in the Shop.",
    },
    {
        "name": "5 Hour Bonus",
        "price": 400,
        "stock": 18,
        "description": "Get +5 hours added to your Crew Center account.",
    },
    {
        "name": "Christmas Flyer Role",
        "price": 600,
        "stock": -1,
        "description": "Exclusive role showing your participation in QRV Christmas Operations 2026! (Requires at least 1 completed Christmas flight or co-pilot flight.)",
    },
    {
        "name": "15 Hour Bonus",
        "price": 1100,
        "stock": 12,
        "description": "Get +15 hours added to your Crew Center account.",
    },
    {
        "name": "25 Hour Bonus",
        "price": 1800,
        "stock": 9,
        "description": "Get +25 hours added to your Crew Center account.",
    },
    {
        "name": "30 Hour Bonus",
        "price": 2400,
        "stock": 7,
        "description": "Get +30 hours added to your Crew Center account.",
    },
    {
        "name": "3x Multiplier",
        "price": 3800,
        "stock": 5,
        "description": "3x Multiplier usable on any eligible flight. Staff will provide activation details within 24 hours of purchase.",
    },
    {
        "name": "50 Hour Bonus",
        "price": 4500,
        "stock": 4,
        "description": "A massive +50 hours added to your Crew Center account.",
    },
    {
        "name": "SPECIAL GIFT BOX 🎁",
        "price": 6500,
        "stock": 2,
        "description": "A festive surprise Gift Box opened on Christmas! Contains exclusive rewards revealed on opening.",
    },
]


async def main() -> None:
    db = DatabaseManager(None)
    await db.connect()

    await db.execute(
        "UPDATE shops SET image_url = %s WHERE shop_name = %s",
        (IMAGE_PATH, SHOP_NAME),
    )

    existing = await db.fetch_all(
        "SELECT id, name FROM shop_items WHERE shop_name = %s",
        (SHOP_NAME,),
    )
    existing_names = {str(r["name"]).strip().lower() for r in existing}

    inserted = 0
    for item in ITEMS:
        if item["name"].strip().lower() in existing_names:
            continue
        await db.execute(
            """
            INSERT INTO shop_items (shop_name, name, description, price, stock)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (SHOP_NAME, item["name"], item["description"], item["price"], item["stock"]),
        )
        inserted += 1

    rows = await db.fetch_all(
        "SELECT id, name, price, stock FROM shop_items WHERE shop_name = %s ORDER BY price ASC, id ASC",
        (SHOP_NAME,),
    )
    print(f"Updated image_url='{IMAGE_PATH}', inserted {inserted} new items. Current items ({len(rows)}):")
    for r in rows:
        print(f"  ID {r['id']}: {r['name']} | Price: {r['price']} | Stock: {r['stock']}")

    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
