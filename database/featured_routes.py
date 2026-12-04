import json
import logging
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import aiomysql

from database.manager import DatabaseManager
from database.routes_model import RoutesModel

logger = logging.getLogger(__name__)


class FeaturedRoutesIntegrationUnavailable(RuntimeError):
    """Raised when the CrewCenter route-data contract is absent."""


class FeaturedRoutesDataError(RuntimeError):
    """Raised when confirmed source data cannot be resolved safely."""


@dataclass(frozen=True)
class FeatureRouteSelection:
    feature_date: date
    airport_name: str
    airport_icao: str
    codeshare_flight_number: Optional[str] = None


@dataclass(frozen=True)
class FeaturedRoute:
    category: str
    airline_code: str
    airline_emoji: str
    flight_number: str
    origin_icao: str
    destination_icao: str
    flight_time_seconds: Optional[int]
    aircraft_icao: Optional[str]
    aircraft_name: Optional[str]

    def to_dict(self) -> Dict:
        result = asdict(self)
        return result

    @classmethod
    def from_dict(cls, data: Dict) -> "FeaturedRoute":
        return cls(**data)


class CrewCenterFeaturedRouteAdapter:
    """Boundary for staff route inputs; no CrewCenter route contract exists here.

    A concrete adapter must return the staff-selected date, canonical airport
    ICAO/name, and the optional flight number parsed from Notes according to the
    CrewCenter's actual stored format. This default implementation is
    intentionally unavailable rather than guessing a table, endpoint, or Notes
    syntax.
    """

    async def get_selection(self, feature_date: date) -> FeatureRouteSelection:
        raise FeaturedRoutesIntegrationUnavailable(
            "CrewCenter route inputs are unavailable: the existing CrewCenter "
            "client exposes PIREP submission and aircraft lookup, but no "
            "staff-route endpoint or table contract. The adapter needs the staff "
            "date, airport name/ICAO, and an exact Notes-to-codeshare-flight "
            "number contract."
        )


class FeaturedRoutesModel:
    """Feature Routes data and publication-state model.

    Publication state is stored in the dedicated `featured_routes` database.
    Curated route candidates are resolved through the existing RoutesModel.
    """

    MAINLINE_CODE = "QR"
    PUBLICATION_STALE_AFTER = timedelta(minutes=5)

    def __init__(
        self,
        db_manager: DatabaseManager,
        routes_model: RoutesModel,
        source_adapter: Optional[CrewCenterFeaturedRouteAdapter] = None,
    ):
        self.db = db_manager
        self.routes_model = routes_model
        self.source_adapter = source_adapter or CrewCenterFeaturedRouteAdapter()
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

    def _route_entries(
        self,
        category: str,
        airline_code: str,
        flight_number: str,
        origin_icao: str,
        destination_icao: str,
        duration,
        aircraft: List[Dict],
    ) -> List[FeaturedRoute]:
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

        aircraft_options = aircraft or [{}]
        return [
            FeaturedRoute(
                category=category,
                airline_code=airline_code,
                airline_emoji=emoji,
                flight_number=flight_number,
                origin_icao=origin,
                destination_icao=destination,
                flight_time_seconds=flight_time_seconds,
                aircraft_icao=(
                    str(item.get("icao")).strip().upper()
                    if item.get("icao")
                    else None
                ),
                aircraft_name=(
                    str(item.get("name")).strip()
                    if item.get("name")
                    else None
                ),
            )
            for item in aircraft_options
        ]

    async def get_routes_for_date(
        self, feature_date: date
    ) -> Tuple[FeatureRouteSelection, List[FeaturedRoute]]:
        selection = await self.source_adapter.get_selection(feature_date)
        if selection.feature_date != feature_date:
            raise FeaturedRoutesDataError(
                "The CrewCenter selection date does not match the requested date."
            )
        if (
            not selection.airport_icao
            or len(selection.airport_icao.strip()) != 4
            or not selection.airport_icao.strip().isascii()
            or not selection.airport_icao.strip().isalpha()
        ):
            raise FeaturedRoutesDataError(
                "The CrewCenter adapter must provide a four-letter airport ICAO."
            )
        if not selection.airport_name or not selection.airport_name.strip():
            raise FeaturedRoutesDataError(
                "The CrewCenter adapter must provide the selected airport name."
            )

        airport_icao = selection.airport_icao.strip().upper()
        selection = FeatureRouteSelection(
            feature_date=selection.feature_date,
            airport_name=selection.airport_name.strip(),
            airport_icao=airport_icao,
            codeshare_flight_number=(
                selection.codeshare_flight_number.strip().upper()
                if selection.codeshare_flight_number
                else None
            ),
        )
        route_entries: List[FeaturedRoute] = []
        mainline_routes = await self.routes_model.find_routes_to_airport(
            airport_icao
        )

        for route in mainline_routes:
            flight_numbers = [
                value.strip()
                for value in str(route.get("fltnum") or "").split(",")
                if value.strip()
            ]
            for flight_number in flight_numbers:
                if not flight_number.upper().startswith(self.MAINLINE_CODE):
                    continue
                route_entries.extend(
                    self._route_entries(
                        "mainline",
                        self.MAINLINE_CODE,
                        flight_number,
                        route.get("dep"),
                        route.get("arr"),
                        route.get("duration"),
                        route.get("aircraft") or [],
                    )
                )

        codeshare_number = selection.codeshare_flight_number
        if codeshare_number:
            airline_code = self._airline_code_for_flight(codeshare_number)
            if not airline_code:
                raise FeaturedRoutesDataError(
                    "The supplied codeshare flight number does not match an "
                    "airline code in codeshare_emoji_mapping.json."
                )
            route = await self.routes_model.find_route_by_fltnum(codeshare_number)
            if not route:
                raise FeaturedRoutesDataError(
                    f"No route record matches codeshare flight {codeshare_number}."
                )
            if str(route.get("arr") or "").strip().upper() != airport_icao:
                raise FeaturedRoutesDataError(
                    f"Codeshare flight {codeshare_number} does not arrive at "
                    f"the selected airport {airport_icao}."
                )
            route_entries.extend(
                self._route_entries(
                    "codeshare",
                    airline_code,
                    codeshare_number,
                    route.get("dep"),
                    route.get("arr"),
                    route.get("duration"),
                    route.get("aircraft") or [],
                )
            )
        return selection, route_entries

    async def get_publication(self, feature_date: date) -> Optional[Dict]:
        return await self.db.fetch_one_or_raise(
            """
            SELECT feature_date, airport_name, airport_icao, channel_id,
                   message_id, status, route_snapshot, last_error,
                   created_at, updated_at, published_at
            FROM featured_route_publications
            WHERE feature_date = %s
            """,
            (feature_date,),
        )

    async def claim_publication(
        self,
        feature_date: date,
        selection: FeatureRouteSelection,
        routes: List[FeaturedRoute],
        channel_id: int,
    ) -> bool:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        snapshot = json.dumps([route.to_dict() for route in routes])
        existing = await self.get_publication(feature_date)
        if existing is None:
            try:
                inserted = await self.db.execute_or_raise(
                    """
                    INSERT INTO featured_route_publications
                        (feature_date, airport_name, airport_icao, channel_id,
                         status, route_snapshot, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, 'sending', %s, %s, %s)
                    """,
                    (
                        feature_date,
                        selection.airport_name,
                        selection.airport_icao,
                        channel_id,
                        snapshot,
                        now,
                        now,
                    ),
                )
                return inserted == 1
            except aiomysql.IntegrityError:
                existing = await self.get_publication(feature_date)
                if existing is None:
                    raise

        if existing.get("status") == "published":
            return False

        updated_at = existing.get("updated_at")
        if isinstance(updated_at, str):
            try:
                updated_at = datetime.fromisoformat(updated_at)
            except ValueError:
                updated_at = None
        if updated_at is not None and updated_at.tzinfo is not None:
            updated_at = updated_at.astimezone(timezone.utc).replace(tzinfo=None)
        stale_before = now - self.PUBLICATION_STALE_AFTER
        is_stale_sending = (
            existing.get("status") == "sending"
            and updated_at is not None
            and updated_at < stale_before
        )
        if existing.get("status") != "failed" and not is_stale_sending:
            return False

        rowcount = await self.db.execute_or_raise(
            """
            UPDATE featured_route_publications
            SET airport_name = %s, airport_icao = %s, channel_id = %s,
                message_id = NULL, status = 'sending', route_snapshot = %s,
                last_error = NULL, updated_at = %s
            WHERE feature_date = %s AND status = %s AND updated_at = %s
            """,
            (
                selection.airport_name,
                selection.airport_icao,
                channel_id,
                snapshot,
                now,
                feature_date,
                existing.get("status"),
                existing.get("updated_at"),
            ),
        )
        return rowcount == 1

    async def mark_published(
        self, feature_date: date, message_id: int
    ) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        rowcount = await self.db.execute_or_raise(
            """
            UPDATE featured_route_publications
            SET status = 'published', message_id = %s, last_error = NULL,
                published_at = %s, updated_at = %s
            WHERE feature_date = %s
            """,
            (message_id, now, now, feature_date),
        )
        if rowcount != 1:
            raise RuntimeError(
                f"Could not persist the Feature Routes publication for "
                f"{feature_date.isoformat()}."
            )

    async def mark_failed(self, feature_date: date, error: str) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await self.db.execute_or_raise(
            """
            UPDATE featured_route_publications
            SET status = 'failed', last_error = %s, updated_at = %s
            WHERE feature_date = %s AND status = 'sending'
            """,
            (str(error)[:2000], now, feature_date),
        )

    @staticmethod
    def routes_from_publication(publication: Dict) -> List[FeaturedRoute]:
        snapshot = publication.get("route_snapshot")
        if isinstance(snapshot, str):
            snapshot = json.loads(snapshot)
        if not isinstance(snapshot, list):
            raise FeaturedRoutesDataError(
                "The saved Feature Routes publication has an invalid route snapshot."
            )
        return [FeaturedRoute.from_dict(route) for route in snapshot]


__all__ = [
    "CrewCenterFeaturedRouteAdapter",
    "FeatureRouteSelection",
    "FeaturedRoute",
    "FeaturedRoutesDataError",
    "FeaturedRoutesIntegrationUnavailable",
    "FeaturedRoutesModel",
]
