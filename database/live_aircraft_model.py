"""Database model for reading fleet registrations from the shared live_aircraft table."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

from .manager import DatabaseManager


class LiveAircraftModel:
    """Read-only model for live_aircraft joined with the aircraft catalog.

    Only rows with a populated ``if_organization_aircraft_id`` are treated as
    real organization fleet frames; legacy test/personal rows with NULL org IDs
    are intentionally ignored to preserve existing foreign-key references.
    """

    def __init__(self, db_manager: DatabaseManager):
        self.db = db_manager

    async def get_all_fleet_frames(self, *, only_with_org_id: bool = True) -> List[Dict[str, Any]]:
        """Return fleet frames from live_aircraft enriched with aircraft catalog metadata."""
        where_clause = "WHERE la.if_organization_aircraft_id IS NOT NULL AND TRIM(la.if_organization_aircraft_id) <> ''"
        if not only_with_org_id:
            where_clause = ""
        query = f"""
            SELECT
                la.id,
                la.aircraft_type_id,
                la.registration,
                la.if_aircraft_id,
                la.if_organization_aircraft_id,
                la.current_airport,
                la.home_base,
                la.status,
                a.icao AS catalog_icao,
                a.name AS catalog_name,
                a.liveryname AS catalog_livery,
                a.status AS catalog_status,
                a.ifaircraftid AS catalog_if_aircraft_id,
                a.ifliveryid AS catalog_if_livery_id
            FROM live_aircraft la
            LEFT JOIN aircraft a ON a.id = la.aircraft_type_id
            {where_clause}
            ORDER BY UPPER(TRIM(la.registration)) ASC
        """
        return await self.db.fetch_all(query)

    async def get_all_org_aircraft_ids(self) -> Set[str]:
        """Return lowercased IF organization aircraft UUIDs present in live_aircraft."""
        query = """
            SELECT if_organization_aircraft_id
            FROM live_aircraft
            WHERE if_organization_aircraft_id IS NOT NULL
              AND TRIM(if_organization_aircraft_id) <> ''
        """
        rows = await self.db.fetch_all(query)
        return {
            str(row.get("if_organization_aircraft_id") or "").strip().casefold()
            for row in (rows or [])
            if str(row.get("if_organization_aircraft_id") or "").strip()
        }

    async def get_frame_by_org_id(self, org_aircraft_id: str) -> Optional[Dict[str, Any]]:
        """Return a single fleet frame matching an IF organization aircraft UUID."""
        query = """
            SELECT
                la.id,
                la.aircraft_type_id,
                la.registration,
                la.if_aircraft_id,
                la.if_organization_aircraft_id,
                la.current_airport,
                la.home_base,
                la.status,
                a.icao AS catalog_icao,
                a.name AS catalog_name,
                a.liveryname AS catalog_livery,
                a.status AS catalog_status
            FROM live_aircraft la
            LEFT JOIN aircraft a ON a.id = la.aircraft_type_id
            WHERE LOWER(TRIM(la.if_organization_aircraft_id)) = LOWER(TRIM(%s))
            LIMIT 1
        """
        return await self.db.fetch_one(query, (str(org_aircraft_id or "").strip(),))
