import json
import logging
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from database.manager import DatabaseManager
from database.routes_model import RoutesModel

logger = logging.getLogger(__name__)


class FeaturedRoutesDataError(RuntimeError):
    """Raised when confirmed source data cannot be resolved safely."""


@dataclass(frozen=True)
class FeatureRouteSelection:
    feature_date: date
    airports: Tuple[str, ...]
    codeshare_flight_numbers: Tuple[str, ...] = ()


@dataclass(frozen=True)
class FeaturedRoute:
    category: str
    airline_code: str
    airline_emoji: str
    flight_number: str
    origin_icao: str
    destination_icao: str
    flight_time_seconds: Optional[int]
    aircraft_icaos: Tuple[str, ...] = ()
    aircraft_names: Tuple[str, ...] = ()

    def to_dict(self) -> Dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict) -> "FeaturedRoute":
        return cls(**data)


class FeaturedRoutesModel:
    """Reads scheduled airports and codeshare notes from `featured_routes`
    in the main MySQL database and resolves routes via RoutesModel.
    """

    HUB_ICAO = "OTHH"
    MAINLINE_CODE = "QR"

    def __init__(
        self,
        db_manager: DatabaseManager,
        routes_model: RoutesModel,
    ):
        self.db = db_manager
        self.routes_model = routes_model
        self._emoji_mapping: Optional[Dict[str, str]] = None

    def _load_emoji_mapping(self) -> Dict[str, str]:
        if self._emoji_mapping is None:
            mapping_path = (
                Path(__file__).resolve().parent.parent
                / "assets"
                / "codeshare_emoji_mapping.json"
            )
            try:
                with mapping_path.open("r", encoding="utf-8") as mapping_file:
                    mapping = json.load(mapping_file)
            except (OSError, json.JSONDecodeError) as exc:
                raise FeaturedRoutesDataError(
                    f"Could not load airline emoji mapping: {exc}"
                ) from exc

            if not isinstance(mapping, dict) or not all(
                isinstance(code, str) and isinstance(emoji, str)
                for code, emoji in mapping.items()
            ):
                raise FeaturedRoutesDataError(
                    "The airline emoji mapping has an invalid structure."
                )
            self._emoji_mapping = {
                code.strip().upper(): emoji.strip()
                for code, emoji in mapping.items()
                if code.strip() and emoji.strip()
            }
        return self._emoji_mapping

    def _airline_code_for_flight(self, flight_number: str) -> Optional[str]:
        normalized = flight_number.strip().upper()
        mapping = self._load_emoji_mapping()
        return next(
            (
                code
                for code in sorted(mapping, key=len, reverse=True)
                if normalized.startswith(code)
            ),
            None,
        )

    def _build_route_entry(
        self,
        category: str,
        airline_code: str,
        flight_number: str,
        origin_icao: str,
        destination_icao: str,
        duration,
        aircraft: List[Dict],
    ) -> FeaturedRoute:
        origin = str(origin_icao or "").strip().upper()
        destination = str(destination_icao or "").strip().upper()
        if any(
            len(airport) != 4 or not airport.isascii() or not airport.isalpha()
            for airport in (origin, destination)
        ):
            raise FeaturedRoutesDataError(
                f"Route {flight_number} does not contain valid origin and "
                "destination ICAO codes."
            )

        emoji = self._load_emoji_mapping().get(airline_code)
        if not emoji:
            raise FeaturedRoutesDataError(
                f"No emoji is configured for airline code {airline_code}."
            )

        try:
            flight_time_seconds = int(duration) if duration is not None else None
        except (TypeError, ValueError):
            flight_time_seconds = None

        icaos: List[str] = []
        names: List[str] = []
        for item in aircraft or []:
            icao = str(item.get("icao") or "").strip().upper()
            name = str(item.get("name") or "").strip()
            if icao and icao not in icaos:
                icaos.append(icao)
            if name and name not in names:
                names.append(name)

        return FeaturedRoute(
            category=category,
            airline_code=airline_code,
            airline_emoji=emoji,
            flight_number=flight_number,
            origin_icao=origin,
            destination_icao=destination,
            flight_time_seconds=flight_time_seconds,
            aircraft_icaos=tuple(icaos),
            aircraft_names=tuple(names),
        )

    async def get_selection(self, feature_date: date) -> FeatureRouteSelection:
        rows = await self.db.fetch_all_or_raise(
            """
            SELECT id, airport, date, notes, aircraft
            FROM featured_routes
            WHERE date = %s
            ORDER BY id ASC
            """,
            (feature_date,),
        )
        if not rows:
            raise FeaturedRoutesDataError(
                f"No featured airports are scheduled in featured_routes for "
                f"{feature_date.isoformat()}."
            )

        airports: List[str] = []
        seen_airports = set()
        codeshares: List[str] = []
        seen_codeshares = set()

        for row in rows:
            raw_airport = str(row.get("airport") or "").strip().upper()
            if (
                len(raw_airport) != 4
                or not raw_airport.isascii()
                or not raw_airport.isalpha()
            ):
                raise FeaturedRoutesDataError(
                    f"Invalid airport ICAO '{raw_airport}' in featured_routes "
                    f"for {feature_date.isoformat()}."
                )
            if raw_airport not in seen_airports:
                seen_airports.add(raw_airport)
                airports.append(raw_airport)

            raw_notes = str(row.get("notes") or "").strip()
            if raw_notes:
                for part in raw_notes.split(","):
                    flt = part.strip().upper()
                    if flt and flt not in seen_codeshares:
                        seen_codeshares.add(flt)
                        codeshares.append(flt)

        return FeatureRouteSelection(
            feature_date=feature_date,
            airports=tuple(airports),
            codeshare_flight_numbers=tuple(codeshares),
        )

    async def get_available_dates(
        self,
        start_date: date,
        end_date: date,
    ) -> List[Tuple[date, Tuple[str, ...]]]:
        rows = await self.db.fetch_all_or_raise(
            """
            SELECT date, airport
            FROM featured_routes
            WHERE date BETWEEN %s AND %s
            ORDER BY date ASC, id ASC
            """,
            (start_date, end_date),
        )
        grouped: Dict[date, List[str]] = {}
        for row in rows or []:
            raw_date = row.get("date")
            if isinstance(raw_date, datetime):
                parsed_date = raw_date.date()
            elif isinstance(raw_date, date):
                parsed_date = raw_date
            elif isinstance(raw_date, str):
                try:
                    parsed_date = date.fromisoformat(raw_date.strip()[:10])
                except ValueError:
                    continue
            else:
                continue

            airport = str(row.get("airport") or "").strip().upper()
            airports = grouped.setdefault(parsed_date, [])
            if airport and airport not in airports:
                airports.append(airport)

        return [(d, tuple(airports)) for d, airports in grouped.items()]

    async def get_routes_for_date(
        self, feature_date: date
    ) -> Tuple[FeatureRouteSelection, List[FeaturedRoute]]:
        selection = await self.get_selection(feature_date)
        grouped: Dict[Tuple[str, str, str, str, str], FeaturedRoute] = {}

        def _merge_entry(entry: FeaturedRoute) -> None:
            key = (
                entry.category,
                entry.airline_code,
                entry.flight_number,
                entry.origin_icao,
                entry.destination_icao,
            )
            existing = grouped.get(key)
            if existing is None:
                grouped[key] = entry
                return
            merged_icaos = list(existing.aircraft_icaos)
            for icao in entry.aircraft_icaos:
                if icao not in merged_icaos:
                    merged_icaos.append(icao)
            merged_names = list(existing.aircraft_names)
            for name in entry.aircraft_names:
                if name not in merged_names:
                    merged_names.append(name)
            grouped[key] = FeaturedRoute(
                category=existing.category,
                airline_code=existing.airline_code,
                airline_emoji=existing.airline_emoji,
                flight_number=existing.flight_number,
                origin_icao=existing.origin_icao,
                destination_icao=existing.destination_icao,
                flight_time_seconds=existing.flight_time_seconds or entry.flight_time_seconds,
                aircraft_icaos=tuple(merged_icaos),
                aircraft_names=tuple(merged_names),
            )

        for airport_icao in selection.airports:
            if airport_icao == self.HUB_ICAO:
                continue
            for dep_icao, arr_icao in (
                (self.HUB_ICAO, airport_icao),
                (airport_icao, self.HUB_ICAO),
            ):
                routes = await self.routes_model.find_all_routes_by_icao(
                    dep_icao, arr_icao
                )
                for route in routes:
                    flight_numbers = [
                        value.strip().upper()
                        for value in str(route.get("fltnum") or "").split(",")
                        if value.strip()
                    ]
                    first_mainline = next(
                        (
                            flt
                            for flt in flight_numbers
                            if flt.startswith(self.MAINLINE_CODE)
                            and "CLASSIC" not in flt
                        ),
                        None,
                    )
                    if not first_mainline:
                        continue
                    _merge_entry(
                        self._build_route_entry(
                            "mainline",
                            self.MAINLINE_CODE,
                            first_mainline,
                            dep_icao,
                            arr_icao,
                            route.get("duration"),
                            route.get("aircraft") or [],
                        )
                    )

        for codeshare_number in selection.codeshare_flight_numbers:
            airline_code = self._airline_code_for_flight(codeshare_number)
            if not airline_code:
                raise FeaturedRoutesDataError(
                    f"Codeshare flight {codeshare_number} does not match an "
                    "airline code in codeshare_emoji_mapping.json."
                )
            route = await self.routes_model.find_route_by_fltnum(codeshare_number)
            if not route:
                raise FeaturedRoutesDataError(
                    f"No route record matches codeshare flight {codeshare_number}."
                )
            _merge_entry(
                self._build_route_entry(
                    "codeshare",
                    airline_code,
                    codeshare_number,
                    route.get("dep"),
                    route.get("arr"),
                    route.get("duration"),
                    route.get("aircraft") or [],
                )
            )

        return selection, list(grouped.values())


__all__ = [
    "FeatureRouteSelection",
    "FeaturedRoute",
    "FeaturedRoutesDataError",
    "FeaturedRoutesModel",
]
