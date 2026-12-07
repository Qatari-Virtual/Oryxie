import logging
from datetime import datetime
import os
import re
import time
from datetime import timezone
from typing import Any, Dict, List, Optional, Tuple

from api.if_live_manager import IFLiveRateLimitError, RequestPriority, if_live_context


def _flight_attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _parse_utc_date(value: Any) -> Optional[str]:
    """Parse an ISO UTC timestamp string into YYYY-MM-DD (ignoring sentinel dates)."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw or raw.startswith("0001-01-01"):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        if dt.year <= 1:
            return None
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return None


def _normalize_flight_date(flight_date: Optional[str]) -> Optional[str]:
    """Normalize YYYY-MM-DD or ISO timestamp string into YYYY-MM-DD."""
    if not flight_date:
        return None
    raw = str(flight_date).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            datetime.strptime(raw, "%Y-%m-%d")
            return raw
        except ValueError:
            return None
    return _parse_utc_date(raw)


def seconds_to_total_minutes(total_seconds: int) -> int:
    """Convert non-negative duration seconds to nearest whole minutes (half-up)."""
    return (max(0, int(total_seconds)) + 30) // 60


def split_fleet_minutes_50_50(
    total_minutes: int,
    dual_pilot: bool,
) -> Tuple[Tuple[int, int], Tuple[int, int]]:
    """Split total minutes 50/50 (odd minute goes to Pilot 1) as ((h1, m1), (h2, m2))."""
    mins = max(0, int(total_minutes))
    if not dual_pilot:
        return divmod(mins, 60), (0, 0)
    p2_mins = mins // 2
    p1_mins = p2_mins + (mins % 2)
    return divmod(p1_mins, 60), divmod(p2_mins, 60)

FLEET_NON_LIFT_MULTIPLIER = "150000"
FLEET_LIFT_MULTIPLIER = "200000"
IF_LIVE_TOKEN_OWNER_ID = 1

class PirepFilingService:
    def __init__(self, bot):
        self.bot = bot
        self.logger = logging.getLogger('oryxie.pirep_filing_service')
        self._aircraft_flights_cache: Dict[Tuple[str, int, int], Tuple[float, Dict[str, Any]]] = {}

    async def get_pilot_and_aircraft(self, discord_id: int, aircraft_icao: str = None, cc_aircraft_id: int = None, aircraft_name: str = None, aircraft_livery: str = None):
        """
        Retrieves pilot DB ID and Aircraft DB ID.
        
        Parameters:
        - discord_id: Discord user ID
        - aircraft_icao: ICAO code (e.g., 'B77W')
        - cc_aircraft_id: Crew Center aircraft ID (optional, takes precedence)
        - aircraft_name: Full aircraft name from aircraft_data.json (e.g., 'Boeing 777-300ER')
        - aircraft_livery: Livery name from aircraft_data.json (e.g., 'Qatar Airways')
        """
        # 1. Get Pilot Data
        pilot_data = await self.bot.pilots_model.get_pilot_by_discord_id(str(discord_id))
        if not pilot_data:
            return None, None, "Pilot not found in database. Please link your account."
        
        # 2. Get Aircraft Data
        aircraft_data = None
        
        # Priority 1: Use CC aircraft ID if provided
        # Priority 1: Use Crew Center aircraft ID (from DB) if provided
        if cc_aircraft_id:
            aircraft_data = await self.bot.aircraft_model.get_aircraft_by_id(cc_aircraft_id)
            if aircraft_data:
                return pilot_data, aircraft_data, None # Found aircraft by CC ID, no further lookup needed
            else:
                self.logger.warning(f"Provided CC Aircraft ID {cc_aircraft_id} not found in VA database. Falling back to other methods.")

        # Priority 2: Use name and livery if provided (most accurate)
        if aircraft_name and aircraft_livery:
            aircraft_data = await self.bot.aircraft_model.get_aircraft_by_name_and_livery(aircraft_name, aircraft_livery)
            if aircraft_data:
                return pilot_data, aircraft_data, None

        # Priority 3: Use aircraft name alone if livery not available
        if aircraft_name:
            aircraft_data = await self.bot.aircraft_model.get_aircraft_by_name(aircraft_name)
            if aircraft_data:
                return pilot_data, aircraft_data, None

        # Priority 4: Use ICAO code as fallback
        # Priority 2: Use ICAO code (from aircraft_data.json) if provided
        # We trust that this 'aircraft_icao' is already a valid ICAO from the flight_board_service
        if aircraft_icao:
            aircraft_data = await self.bot.aircraft_model.get_aircraft_by_icao(aircraft_icao)
            
            if not aircraft_data:
                # Fallback: Try to find by name if ICAO lookup fails
                # This helps if aircraft_icao is actually a name like "Boeing 777-300ER"
                all_aircraft = await self.bot.aircraft_model.get_all_aircraft()
                for ac in all_aircraft:
                    # Check if name matches or if ICAO is contained in the input string
                    if ac['name'].lower() == aircraft_icao.lower() or ac['icao'] == aircraft_icao:
                        aircraft_data = ac
                        break
        
        if not aircraft_data:
             return pilot_data, None, f"Aircraft not found in VA database."

        return pilot_data, aircraft_data, None

    async def detect_flight_duration(self, if_user_id: str, dep_icao: str, arr_icao: str):
        """
        Attempts to find a matching flight in IF API and return duration string (HH:MM).
        """
        if not if_user_id:
            return None

        try:
            # Fetch recent flights from Infinite Flight API
            response = await self.bot.if_api_manager.get_user_flights(if_user_id)
            
            flights = []
            if isinstance(response, dict) and response.get("result"):
                 flights = response.get("result", {}).get("data", [])
            
            for flight in flights:
                # Check route match
                f_dep = flight.get('departure', {}).get('code', '').upper()
                f_arr = flight.get('arrival', {}).get('code', '').upper()
                
                if f_dep == dep_icao and f_arr == arr_icao:
                    start_time_str = flight.get('startTime')
                    end_time_str = flight.get('endTime')
                    
                    if start_time_str and end_time_str:
                        try:
                            # Parse ISO format (handle Z for UTC)
                            start_dt = datetime.fromisoformat(start_time_str.replace('Z', '+00:00'))
                            end_dt = datetime.fromisoformat(end_time_str.replace('Z', '+00:00'))
                            duration_seconds = (end_dt - start_dt).total_seconds()
                            
                            hours = int(duration_seconds // 3600)
                            minutes = int((duration_seconds % 3600) // 60)
                            return f"{hours:02d}:{minutes:02d}"
                        except Exception as e:
                            self.logger.error(f"Error parsing dates for PIREP detection: {e}")
                            continue
            
            return None

        except Exception as e:
            self.logger.error(f"Error fetching flights from IF API: {e}")
            return None

    async def submit_pirep(self, pilot_id, flight_num, dep, arr, aircraft_id, duration_str, multiplier_id=None):
        """
        Submits the PIREP to Crew Center with default date (today) and fuel (0).
        """
        date_str = datetime.now().strftime("%Y-%m-%d")
        fuel_used = 0
        
        # Get multiplier name if ID provided
        multiplier_name = None
        if multiplier_id and hasattr(self.bot, 'multiplier_model'):
            try:
                mult_data = await self.bot.multiplier_model.get_multiplier_by_id(multiplier_id)
                if mult_data:
                    # API expects the 'code' field value (e.g., 120000), NOT name or multiplier
                    code_val = mult_data.get('code')
                    if code_val:
                        multiplier_name = str(code_val)
                    else:
                        multiplier_name = mult_data.get('name')
                else:
                    self.logger.warning(f"Multiplier ID {multiplier_id} not found in database.")
            except Exception as e:
                self.logger.error(f"Error fetching multiplier name: {e}")
                pass
        
        response = await self.bot.cc_api_manager.submit_pirep(
            pilot_id=pilot_id,
            flight_num=flight_num,
            departure=dep,
            arrival=arr,
            flight_time=duration_str,
            date=date_str,
            aircraft_id=aircraft_id,
            fuel_used=fuel_used,
            multiplier=multiplier_name
        )
        return response
    
    async def get_pilot_multipliers(self, pilot_id: int) -> List[Dict]:
        """
        Get available multipliers for a pilot based on their rank.
        """
        if not hasattr(self.bot, 'multiplier_model'):
            return []
        
        try:
            # Get pilot's actual rank object from DB
            rank_data = await self.bot.rank_model.get_pilot_rank(pilot_id)
            if not rank_data:
                return await self.bot.multiplier_model.get_all_multipliers()

            # Filter multipliers by rank requirement
            return await self.bot.multiplier_model.get_multipliers_for_rank(rank_data['id'])
        except Exception as e:
            self.logger.error(f"Error getting multipliers: {e}")
            return []
    
    async def prepare_pirep_data(self, discord_id: int, flight_data: dict) -> Dict:
        """
        Prepares all PIREP data for review.
        Returns a dictionary with all details needed for the review embed.
        
        Returns:
            {
                'success': True/False,
                'pilot_data': {...},
                'aircraft_data': {...},
                'pirep_data': {...},  # flight_num, dep, arr, duration, etc.
                'error': 'error message if failed'
            }
        """
        result = {
            'success': False,
            'pilot_data': None,
            'aircraft_data': None,
            'pirep_data': {},
            'error': None
        }
        
        # Get aircraft info from flight_data
        aircraft_icao = flight_data.get('aircraft', 'XXXX')
        aircraft_name = flight_data.get('aircraft_name')
        aircraft_livery = flight_data.get('livery')
        cc_aircraft_id = flight_data.get('aircraft_id') or flight_data.get('cc_aircraft_id')
        
        # 1. Get Pilot and Aircraft
        pilot_data, aircraft_data, error = await self.get_pilot_and_aircraft(
            discord_id=discord_id,
            aircraft_icao=aircraft_icao,
            cc_aircraft_id=cc_aircraft_id,
            aircraft_name=aircraft_name,
            aircraft_livery=aircraft_livery
        )
        
        if error:
            result['error'] = error
            return result
        
        # 2. Try to detect flight duration
        duration_str = None
        if pilot_data.get('ifuserid'):
            duration_str = await self.detect_flight_duration(
                pilot_data.get('ifuserid'),
                flight_data.get('departure'),
                flight_data.get('arrival')
            )
        
        # Build pirep data
        result['success'] = True
        result['pilot_data'] = pilot_data
        result['aircraft_data'] = aircraft_data
        result['pirep_data'] = {
            'flight_num': flight_data.get('flight_num') or flight_data.get('flight_number'),
            'departure': flight_data.get('departure'),
            'arrival': flight_data.get('arrival'),
            'duration': duration_str,  # Can be None if not detected
            'duration_seconds': flight_data.get('duration', 0),
            'aircraft_icao': aircraft_icao,
            'aircraft_name': aircraft_data.get('name') if aircraft_data else aircraft_name,
            'livery': aircraft_livery,
            'pilot_name': pilot_data.get('name') if pilot_data else None,
            'callsign': pilot_data.get('callsign') if pilot_data else None
        }
        
        return result

    @staticmethod
    def _extract_ifc_username(ifc_url: Optional[str]) -> Optional[str]:
        """Extract an IFC username from a profile URL or plain username string."""
        raw = str(ifc_url or "").strip()
        if not raw:
            return None
        match = re.search(r"/u/([^/?#]+)", raw)
        if match:
            return match.group(1).strip() or None
        if "/" not in raw:
            return raw
        return None

    async def _resolve_pilot_if_userid(
        self, pilot_data: Dict, pilot_label: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """Return (ifuserid, ifc_username), resolving missing ifuserid via IFC if possible."""
        ifuserid = str(pilot_data.get("ifuserid") or "").strip() or None
        ifc_username = self._extract_ifc_username(pilot_data.get("ifc"))
        if ifuserid or not ifc_username:
            return ifuserid, ifc_username

        if_api = getattr(self.bot, "if_api_manager", None)
        if if_api is None or not hasattr(if_api, "get_user_by_ifc_username"):
            return None, ifc_username

        try:
            user_data = await if_api.get_user_by_ifc_username(ifc_username)
            resolved_id = (
                str((user_data or {}).get("result", {}).get("userId") or "").strip()
                if isinstance(user_data, dict)
                else ""
            )
            if resolved_id:
                ifuserid = resolved_id
                pilot_data["ifuserid"] = resolved_id
                pilots_model = getattr(self.bot, "pilots_model", None)
                if pilots_model is not None:
                    if hasattr(pilots_model, "update_ifuserid_by_id") and pilot_data.get("id"):
                        await pilots_model.update_ifuserid_by_id(pilot_data["id"], resolved_id)
                    elif hasattr(pilots_model, "update_ifuserid_by_ifc_username"):
                        await pilots_model.update_ifuserid_by_ifc_username(ifc_username, resolved_id)
                self.logger.info(
                    "[FLEET-LIFTS] %s (callsign=%s): resolved missing ifuserid=%s via IFC username '%s'",
                    pilot_label,
                    pilot_data.get("callsign"),
                    resolved_id,
                    ifc_username,
                )
        except Exception as exc:
            self.logger.warning(
                "[FLEET-LIFTS] %s (callsign=%s): failed resolving ifuserid for IFC '%s': %s",
                pilot_label,
                pilot_data.get("callsign"),
                ifc_username,
                exc,
            )

        return ifuserid, ifc_username

    async def _get_org_lifts_cache(self) -> Dict[str, Any]:
        """Fetch 15-minute cached organization member lift counts from IF Live v3."""
        org_id = os.getenv("IF_ORGANIZATION_ID", "").strip()
        manager = getattr(self.bot, "if_live_manager", None)
        if not org_id or manager is None:
            reason = (
                "IF_ORGANIZATION_ID not configured"
                if not org_id
                else "if_live_manager unavailable"
            )
            self.logger.warning(
                "[FLEET-LIFTS] Org lift lookup unavailable (%s); defaulting pilots to 1.5x (%s)",
                reason,
                FLEET_NON_LIFT_MULTIPLIER,
            )
            return {
                "success": False,
                "cache_hit": False,
                "cache_age_seconds": None,
                "total_members": 0,
                "members_with_lifts": 0,
                "by_user_id": {},
                "by_username": {},
                "stale_fallback": False,
                "error": reason,
            }

        if hasattr(manager, "get_organization_members_lifts"):
            snapshot = await manager.get_organization_members_lifts(
                org_id, pilot_id=IF_LIVE_TOKEN_OWNER_ID
            )
        elif hasattr(manager, "fleet_service") and hasattr(
            manager.fleet_service, "get_organization_members_lifts"
        ):
            snapshot = await manager.fleet_service.get_organization_members_lifts(
                org_id, pilot_id=IF_LIVE_TOKEN_OWNER_ID
            )
        else:
            return {
                "success": False,
                "cache_hit": False,
                "cache_age_seconds": None,
                "total_members": 0,
                "members_with_lifts": 0,
                "by_user_id": {},
                "by_username": {},
                "stale_fallback": False,
                "error": "IFLiveManager does not expose get_organization_members_lifts",
            }

        cache_age = snapshot.get("cache_age_seconds")
        age_str = f"{cache_age:.1f}s" if isinstance(cache_age, (int, float)) else "n/a"
        self.logger.info(
            "[FLEET-LIFTS] Snapshot status: success=%s, cache_hit=%s, age=%s, total_members=%s, members_with_lifts=%s, stale_fallback=%s, error=%s",
            snapshot.get("success"),
            snapshot.get("cache_hit"),
            age_str,
            snapshot.get("total_members", 0),
            snapshot.get("members_with_lifts", 0),
            snapshot.get("stale_fallback", False),
            snapshot.get("error"),
        )
        return snapshot

    async def _resolve_pilot_lift_multiplier(
        self,
        pilot_data: Dict,
        discord_id: int,
        pilot_label: str,
        lifts_snapshot: Optional[Dict[str, Any]],
        explicit_multiplier: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Determine a single pilot's fleet multiplier (2x with active org lift, else 1.5x)."""
        callsign = pilot_data.get("callsign")
        pilot_id = pilot_data.get("id")

        if explicit_multiplier is not None and str(explicit_multiplier).strip():
            mult_code = str(explicit_multiplier).strip()
            mult_label = "2x" if mult_code == FLEET_LIFT_MULTIPLIER else "1.5x"
            self.logger.info(
                "[FLEET-LIFTS] %s (discord_id=%s, pilot_id=%s, callsign=%s): using explicit multiplier=%s (%s)",
                pilot_label,
                discord_id,
                pilot_id,
                callsign,
                mult_label,
                mult_code,
            )
            return {
                "multiplier": mult_code,
                "multiplier_label": mult_label,
                "active_lifts": None,
                "has_active_lift": mult_code == FLEET_LIFT_MULTIPLIER,
                "lift_status": "manual",
                "lift_note": None,
            }

        ifuserid, ifc_username = await self._resolve_pilot_if_userid(pilot_data, pilot_label)

        if not lifts_snapshot or not lifts_snapshot.get("success"):
            err = (lifts_snapshot or {}).get("error") or "IF Live members cache unavailable"
            self.logger.warning(
                "[FLEET-LIFTS] %s (discord_id=%s, pilot_id=%s, callsign=%s, ifuserid=%s): lookup failed (%s) -> fallback 1.5x (%s)",
                pilot_label,
                discord_id,
                pilot_id,
                callsign,
                ifuserid,
                err,
                FLEET_NON_LIFT_MULTIPLIER,
            )
            return {
                "multiplier": FLEET_NON_LIFT_MULTIPLIER,
                "multiplier_label": "1.5x",
                "active_lifts": None,
                "has_active_lift": False,
                "lift_status": "lookup_failed",
                "lift_note": "IF Live lift check unavailable; defaulted to 1.5x",
            }

        by_uid = lifts_snapshot.get("by_user_id") or {}
        by_uname = lifts_snapshot.get("by_username") or {}
        member = by_uid.get(ifuserid.lower()) if ifuserid else None
        match_via = "ifuserid" if member else None

        if member is None and not ifuserid and ifc_username:
            member = by_uname.get(ifc_username.lower())
            if member is not None:
                match_via = "ifc_username"

        if member is not None:
            active_lifts = int(member.get("active_lifts", 0) or 0)
            has_lift = active_lifts > 0
            mult_code = FLEET_LIFT_MULTIPLIER if has_lift else FLEET_NON_LIFT_MULTIPLIER
            mult_label = "2x" if has_lift else "1.5x"
            self.logger.info(
                "[FLEET-LIFTS] %s (discord_id=%s, pilot_id=%s, callsign=%s, ifuserid=%s, if_username=%s): matched via %s -> active_lifts=%d -> multiplier=%s (%s)",
                pilot_label,
                discord_id,
                pilot_id,
                callsign,
                member.get("user_id") or ifuserid,
                member.get("username"),
                match_via,
                active_lifts,
                mult_label,
                mult_code,
            )
            return {
                "multiplier": mult_code,
                "multiplier_label": mult_label,
                "active_lifts": active_lifts,
                "has_active_lift": has_lift,
                "lift_status": "matched",
                "lift_note": None,
            }

        if not ifuserid:
            self.logger.warning(
                "[FLEET-LIFTS] %s (discord_id=%s, pilot_id=%s, callsign=%s, ifc=%s): no ifuserid linked -> defaulting to 1.5x (%s)",
                pilot_label,
                discord_id,
                pilot_id,
                callsign,
                ifc_username,
                FLEET_NON_LIFT_MULTIPLIER,
            )
            return {
                "multiplier": FLEET_NON_LIFT_MULTIPLIER,
                "multiplier_label": "1.5x",
                "active_lifts": 0,
                "has_active_lift": False,
                "lift_status": "missing_ifuserid",
                "lift_note": "No IF account linked; defaulted to 1.5x",
            }

        self.logger.info(
            "[FLEET-LIFTS] %s (discord_id=%s, pilot_id=%s, callsign=%s, ifuserid=%s): not found in org members (%d total) -> active_lifts=0 -> multiplier=1.5x (%s)",
            pilot_label,
            discord_id,
            pilot_id,
            callsign,
            ifuserid,
            lifts_snapshot.get("total_members", 0),
            FLEET_NON_LIFT_MULTIPLIER,
        )
        return {
            "multiplier": FLEET_NON_LIFT_MULTIPLIER,
            "multiplier_label": "1.5x",
            "active_lifts": 0,
            "has_active_lift": False,
            "lift_status": "not_org_member",
            "lift_note": "Not found in IF org member list; defaulted to 1.5x",
        }

    @staticmethod
    def _fleet_lift_result_fields(lift_info: Dict[str, Any]) -> Dict[str, Any]:
        """Extract lift metadata fields attached to each pilot PIREP result."""
        return {
            "multiplier": lift_info["multiplier"],
            "multiplier_label": lift_info["multiplier_label"],
            "active_lifts": lift_info["active_lifts"],
            "has_active_lift": lift_info["has_active_lift"],
            "lift_status": lift_info["lift_status"],
            "lift_note": lift_info.get("lift_note"),
        }

    async def fetch_aircraft_completed_flights(
        self,
        if_org_aircraft_id: str,
        limit: int = 4,
        page_size: int = 10,
        *,
        force_refresh: bool = False,
        cache_ttl_seconds: float = 45.0,
    ) -> Dict[str, Any]:
        """Fetch the latest completed flights for a persistent IF organization aircraft."""
        org_ac_id = str(if_org_aircraft_id or "").strip()
        if not org_ac_id:
            return {
                "success": False,
                "flights": [],
                "error": "IF organization aircraft ID is unavailable for this frame.",
            }

        eff_limit = int(limit)
        eff_page_size = max(eff_limit, int(page_size))
        cache_key = (org_ac_id, eff_limit, eff_page_size)
        now = time.monotonic()
        cached_entry = self._aircraft_flights_cache.get(cache_key)
        if not force_refresh and cached_entry is not None:
            cached_at, cached_payload = cached_entry
            if (now - cached_at) < cache_ttl_seconds:
                return dict(cached_payload)

        manager = getattr(self.bot, "if_live_manager", None)
        if manager is None:
            return {
                "success": False,
                "flights": [],
                "error": "Infinite Flight Live manager is unavailable.",
            }

        try:
            with if_live_context("PirepFiling.completed_flights", RequestPriority.HIGH):
                async with await manager.get_client(
                    IF_LIVE_TOKEN_OWNER_ID,
                    caller="PirepFiling.completed_flights",
                    priority=RequestPriority.HIGH,
                ) as client:
                    if not hasattr(client, "list_aircraft_flights"):
                        return {
                            "success": False,
                            "flights": [],
                            "error": "IF Live client does not support list_aircraft_flights.",
                        }
                    page = await client.list_aircraft_flights(
                        org_ac_id,
                        page=1,
                        page_size=eff_page_size,
                    )
        except IFLiveRateLimitError as exc:
            self.logger.warning(
                "[FLEET-FLIGHTS] Rate limited fetching /live/aircraft/%s/flights: %s",
                org_ac_id,
                exc,
            )
            if cached_entry is not None:
                return dict(cached_entry[1])
            return {
                "success": False,
                "flights": [],
                "error": f"Infinite Flight API rate limit / cooldown active: {exc}",
            }
        except Exception as exc:
            self.logger.warning(
                "[FLEET-FLIGHTS] Failed fetching /live/aircraft/%s/flights: %s",
                org_ac_id,
                exc,
            )
            if cached_entry is not None:
                return dict(cached_entry[1])
            return {
                "success": False,
                "flights": [],
                "error": str(exc),
            }

        raw_items = (
            getattr(page, "items", None)
            if page is not None and not isinstance(page, dict)
            else (page or {}).get("items", [])
        ) or []

        completed_flights: List[Dict[str, Any]] = []
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        for item in raw_items:
            raw_status = _flight_attr(item, "status")
            try:
                status_int = int(raw_status) if raw_status is not None else -1
            except (TypeError, ValueError):
                status_int = -1
            if status_int != 1:
                continue

            raw_minutes = _flight_attr(
                item,
                "flightTimeMinutes",
                _flight_attr(item, "flight_time_minutes", 0),
            )
            try:
                flight_time_minutes = float(raw_minutes or 0)
            except (TypeError, ValueError):
                flight_time_minutes = 0.0

            total_seconds = max(0, round(flight_time_minutes * 60))
            total_minutes = seconds_to_total_minutes(total_seconds)
            hh, mm = divmod(total_minutes, 60)

            dep_icao = str(
                _flight_attr(item, "originIcao", _flight_attr(item, "origin_icao")) or ""
            ).strip().upper()
            arr_icao = str(
                _flight_attr(item, "destinationIcao", _flight_attr(item, "destination_icao")) or ""
            ).strip().upper()

            actual_arrival_utc = _flight_attr(
                item, "actualArrivalUtc", _flight_attr(item, "actual_arrival_utc")
            )
            actual_departure_utc = _flight_attr(
                item, "actualDepartureUtc", _flight_attr(item, "actual_departure_utc")
            )
            flight_date = (
                _parse_utc_date(actual_arrival_utc)
                or _parse_utc_date(actual_departure_utc)
                or today_utc
            )

            seen_uids = set()
            crew: List[Dict[str, Any]] = []
            raw_crew = list(
                _flight_attr(item, "crew")
                or _flight_attr(
                    item,
                    "pilotFlightTimes",
                    _flight_attr(item, "pilot_flight_times"),
                )
                or []
            )
            for member in raw_crew:
                uid = str(
                    _flight_attr(member, "userId", _flight_attr(member, "user_id")) or ""
                ).strip()
                uname = str(_flight_attr(member, "username") or "").strip() or None
                key = uid.lower() if uid else (f"name:{uname.lower()}" if uname else "")
                if not key or key in seen_uids:
                    continue
                seen_uids.add(key)
                crew.append({"user_id": uid, "username": uname})

            completed_flights.append(
                {
                    "flight_id": str(_flight_attr(item, "id") or "").strip(),
                    "callsign": str(_flight_attr(item, "callsign") or "").strip(),
                    "departure": dep_icao,
                    "arrival": arr_icao,
                    "actual_departure_utc": actual_departure_utc,
                    "actual_arrival_utc": actual_arrival_utc,
                    "flight_date": flight_date,
                    "flight_time_minutes": flight_time_minutes,
                    "total_seconds": total_seconds,
                    "total_minutes": total_minutes,
                    "duration": f"{hh:02d}:{mm:02d}",
                    "total_duration_hhmm": f"{hh:02d}:{mm:02d}",
                    "crew": crew,
                }
            )
            if len(completed_flights) >= limit:
                break

        res = {"success": True, "flights": completed_flights, "error": None}
        self._aircraft_flights_cache[cache_key] = (time.monotonic(), dict(res))
        return res

    async def resolve_pilots_from_if_crew(self, crew: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Resolve active VA pilot records from IF crew userIds."""
        pilots_model = getattr(self.bot, "pilots_model", None)
        matched_pilots: List[Dict[str, Any]] = []
        unmatched_crew: List[Dict[str, Any]] = []
        seen_discord_ids = set()

        for member in crew or []:
            uid = str(_flight_attr(member, "user_id", _flight_attr(member, "userId")) or "").strip()
            uname = _flight_attr(member, "username")
            row = None
            if uid and pilots_model is not None:
                if hasattr(pilots_model, "get_active_pilot_by_ifuserid"):
                    row = await pilots_model.get_active_pilot_by_ifuserid(uid)
                elif hasattr(pilots_model, "get_pilot_by_ifuserid"):
                    row = await pilots_model.get_pilot_by_ifuserid(uid)

            discord_id = None
            if row and row.get("discordid"):
                try:
                    discord_id = int(str(row["discordid"]).strip())
                except (TypeError, ValueError):
                    discord_id = None

            if discord_id is not None and discord_id not in seen_discord_ids:
                seen_discord_ids.add(discord_id)
                display_label = (
                    row.get("callsign")
                    or row.get("name")
                    or uname
                    or f"User {discord_id}"
                )
                matched_pilots.append(
                    {
                        "discord_id": discord_id,
                        "pilot_id": row.get("id"),
                        "callsign": row.get("callsign"),
                        "name": row.get("name"),
                        "display_name": str(display_label),
                        "if_user_id": uid,
                        "if_username": uname,
                    }
                )
            else:
                reason = "unlinked_ifuserid" if not row else "missing_discord_id"
                unmatched_crew.append(
                    {
                        "user_id": uid,
                        "username": uname or (uid[:8] if uid else "Unknown"),
                        "reason": reason,
                    }
                )

        return {
            "matched_pilots": matched_pilots,
            "pilot1": matched_pilots[0] if len(matched_pilots) >= 1 else None,
            "pilot2": matched_pilots[1] if len(matched_pilots) >= 2 else None,
            "unmatched_crew": unmatched_crew,
        }

    async def submit_fleet_pirep(
        self, 
        pilot1_discord_id: int, 
        pilot2_discord_id: int,
        frame_data: dict,
        dep_icao: str, 
        arr_icao: str, 
        total_duration_hours: int = 0,
        total_duration_minutes: int = 0,
        pilot1_name: str = None,
        pilot2_name: str = None,
        multiplier: Optional[str] = None,
        pilot1_multiplier: Optional[str] = None,
        pilot2_multiplier: Optional[str] = None,
        flight_date: Optional[str] = None,
        total_seconds: Optional[int] = None,
    ) -> Dict:
        """
        Submits dual-pilot PIREP with 50/50 hour split.
        
        Args:
            pilot1_discord_id: Discord ID of Pilot 1
            pilot2_discord_id: Discord ID of Pilot 2 (can be None for single pilot)
            frame_data: Frame info from fleet_frames.json (contains icao and livery)
            dep_icao: Departure airport ICAO
            arr_icao: Arrival airport ICAO
            total_duration_hours: Total flight hours
            total_duration_minutes: Total flight minutes
            pilot1_name: Discord display name of Pilot 1 (fallback if DB name is None)
            pilot2_name: Discord display name of Pilot 2 (fallback if DB name is None)
            multiplier: Optional shared multiplier override ("150000" or "200000"). When omitted, resolves per pilot via IF activeLifts.
            pilot1_multiplier: Optional multiplier override for Pilot 1 only.
            pilot2_multiplier: Optional multiplier override for Pilot 2 only.
        
        Returns:
            Dict with success status and results
        """
        result = {
            'success': False,
            'pilot1_result': None,
            'pilot2_result': None,
            'error': None
        }
        
        # Hardcoded aircraft_id = 11; per-pilot multipliers default to cached IF org activeLifts detection
        aircraft_id = 11
        p1_override = (
            str(pilot1_multiplier).strip()
            if pilot1_multiplier is not None and str(pilot1_multiplier).strip()
            else (str(multiplier).strip() if multiplier is not None and str(multiplier).strip() else None)
        )
        p2_override = (
            str(pilot2_multiplier).strip()
            if pilot2_multiplier is not None and str(pilot2_multiplier).strip()
            else (str(multiplier).strip() if multiplier is not None and str(multiplier).strip() else None)
        )
        result['lift_lookup_warning'] = None
        
        # Calculate duration string
        effective_date = _normalize_flight_date(flight_date) or datetime.now().strftime("%Y-%m-%d")
        if total_seconds is not None:
            total_minutes = seconds_to_total_minutes(total_seconds)
        else:
            total_minutes = (int(total_duration_hours or 0) * 60) + int(total_duration_minutes or 0)
        
        # Determine split
        if pilot2_discord_id:
            # 50/50 split
            split_minutes = total_minutes // 2
            pilot1_hours = split_minutes // 60
            pilot1_minutes = split_minutes % 60
            pilot2_hours = split_minutes // 60
            pilot2_minutes = split_minutes % 60
            
            # Handle odd minute remainder - add to pilot 1
            if total_minutes % 2 == 1:
                pilot1_minutes += 1
                if pilot1_minutes >= 60:
                    pilot1_hours += 1
                    pilot1_minutes -= 60
        else:
            # Full duration for pilot 1 only
            pilot1_hours, pilot1_minutes = divmod(max(0, total_minutes), 60)
            # Single pilot receives full total_minutes
            pilot2_hours = 0
            pilot2_minutes = 0
        
        # Get frame name (becomes flight number)
        frame_name = frame_data.get('name')
        
        # Use hardcoded aircraft_id = 11 for all fleet PIREPs
        # Resolve per-pilot multipliers from 15-minute cached IF org activeLifts (1.5x / 2x)
        
        # Get Pilot 1 data
        pilot1_data = await self.bot.pilots_model.get_pilot_by_discord_id(str(pilot1_discord_id))
        if not pilot1_data:
            result['error'] = "Pilot 1 not found in database. Please link their account."
            return result
        
        # Submit PIREP for Pilot 1
        lifts_snapshot = None
        if p1_override is None or (pilot2_discord_id and p2_override is None):
            lifts_snapshot = await self._get_org_lifts_cache()
            if not lifts_snapshot.get("success") and lifts_snapshot.get("error"):
                result["lift_lookup_warning"] = lifts_snapshot["error"]

        p1_lift = await self._resolve_pilot_lift_multiplier(
            pilot1_data,
            pilot1_discord_id,
            "Pilot 1",
            lifts_snapshot,
            explicit_multiplier=p1_override,
        )

        # Submit PIREP for Pilot 1
        pilot1_duration = f"{pilot1_hours:02d}:{pilot1_minutes:02d}"
        try:
            pilot1_response = await self.bot.cc_api_manager.submit_pirep(
                pilot_id=pilot1_data['id'],
                flight_num=frame_name or 'FLEET',
                departure=dep_icao,
                arrival=arr_icao,
                flight_time=pilot1_duration,
                date=effective_date,
                aircraft_id=aircraft_id,  # Always 11
                fuel_used=0,
                multiplier=p1_lift["multiplier"]
            )
            result['pilot1_result'] = {
                'success': pilot1_response and pilot1_response.get('status') == 0,
                'pilot_name': pilot1_name,  # Always use Discord name
                'duration': pilot1_duration,
                'response': pilot1_response,
                **self._fleet_lift_result_fields(p1_lift)
            }
        except Exception as e:
            self.logger.error(f"Error submitting PIREP for Pilot 1: {e}")
            result['pilot1_result'] = {
                'success': False,
                'pilot_name': pilot1_name or "Unknown",
                **self._fleet_lift_result_fields(p1_lift),
                'duration': pilot1_duration,
                'error': str(e)
            }
        
        # Submit PIREP for Pilot 2 if provided
        if pilot2_discord_id:
            pilot2_data = await self.bot.pilots_model.get_pilot_by_discord_id(str(pilot2_discord_id))
            if not pilot2_data:
                result['pilot2_result'] = {
                    'success': False,
                    'pilot_name': pilot2_name or "Unknown",
                    'error': "Pilot 2 not found in database"
                }
            else:
                p2_lift = await self._resolve_pilot_lift_multiplier(
                    pilot2_data,
                    pilot2_discord_id,
                    "Pilot 2",
                    lifts_snapshot,
                    explicit_multiplier=p2_override,
                )
                pilot2_duration = f"{pilot2_hours:02d}:{pilot2_minutes:02d}"
                try:
                    pilot2_response = await self.bot.cc_api_manager.submit_pirep(
                        pilot_id=pilot2_data['id'],
                        flight_num=frame_name or 'FLEET',
                        departure=dep_icao,
                        arrival=arr_icao,
                        flight_time=pilot2_duration,
                        date=effective_date,
                        aircraft_id=aircraft_id,  # Always 11
                        fuel_used=0,
                        multiplier=p2_lift["multiplier"]
                    )
                    result['pilot2_result'] = {
                        'success': pilot2_response and pilot2_response.get('status') == 0,
                        'pilot_name': pilot2_name,  # Always use Discord name
                        'duration': pilot2_duration,
                        'response': pilot2_response,
                        **self._fleet_lift_result_fields(p2_lift)
                    }
                except Exception as e:
                    self.logger.error(f"Error submitting PIREP for Pilot 2: {e}")
                    result['pilot2_result'] = {
                        'success': False,
                        'pilot_name': pilot2_name or "Unknown",
                        **self._fleet_lift_result_fields(p2_lift),
                        'duration': pilot2_duration,
                        'error': str(e)
                    }
        
        # Determine overall success
        result['success'] = result['pilot1_result'] and result['pilot1_result'].get('success', False)
        
        return result

    # ================================================================================
    # ASCARIS PIREP FILING METHODS
    # ================================================================================

    async def fetch_if_flights(self, discord_id: int, limit: int = 4) -> Dict:
        """
        Fetch recent flights from Infinite Flight API for a pilot.
        
        Args:
            discord_id: Discord user ID
            limit: Number of flights to fetch (default 4)
            
        Returns:
            {
                'success': True/False,
                'pilot_data': {...},
                'flights': [...],
                'error': 'error message if failed'
            }
        """
        self.logger.info(f"[ASCARIS] fetch_if_flights called for discord_id={discord_id}, limit={limit}")
        
        result = {
            'success': False,
            'pilot_data': None,
            'flights': [],
            'error': None
        }
        
        # 1. Get pilot by Discord ID
        self.logger.info(f"[ASCARIS] Looking up pilot by discord_id={discord_id}")
        pilot_data = await self.bot.pilots_model.get_pilot_by_discord_id(str(discord_id))
        
        if not pilot_data:
            self.logger.warning(f"[ASCARIS] Pilot not found for discord_id={discord_id}")
            result['error'] = "Pilot not found. Please link your account first."
            return result
        
        self.logger.info(f"[ASCARIS] Pilot found: id={pilot_data.get('id')}, callsign={pilot_data.get('callsign')}")
        
        # 2. Check if user has IF user ID
        ifuserid = pilot_data.get('ifuserid')
        if not ifuserid:
            self.logger.warning(f"[ASCARIS] No IF user ID linked for pilot_id={pilot_data.get('id')}")
            # Try to resolve it using the IFC username from pilot_data
            ifc_url = pilot_data.get('ifc')
            if ifc_url:
                import re
                username_match = re.search(r'/u/([^/]+)', ifc_url)
                if username_match:
                    ifc_username = username_match.group(1)
                    self.logger.info(f"[ASCARIS] Missing ifuserid. Attempting to resolve via IFC username: {ifc_username}")
                    try:
                        user_data = await self.bot.if_api_manager.get_user_by_ifc_username(ifc_username)
                        if user_data and user_data.get('result'):
                            resolved_id = user_data['result'].get('userId')
                            if resolved_id:
                                self.logger.info(f"[ASCARIS] Successfully resolved ifuserid ({resolved_id}) for {ifc_username}. Updating DB.")
                                await self.bot.pilots_model.update_ifuserid_by_ifc_username(ifc_username, resolved_id)
                                ifuserid = resolved_id
                                pilot_data['ifuserid'] = resolved_id  # Update local dict too
                    except Exception as e:
                        self.logger.error(f"[ASCARIS] Error resolving ifuserid from IFC username: {e}")
            
            if not ifuserid:
                result['error'] = "No Infinite Flight account linked. Please link your IF account first."
                return result
        
        self.logger.info(f"[ASCARIS] IF user ID found: {ifuserid}")
        
        # 3. Fetch flights from IF API (all time, not just last 72 hours)
        try:
            self.logger.info(f"[ASCARIS] Fetching up to {limit} flights from IF API for user_id={ifuserid}")
            flights_data = await self.bot.if_api_manager.get_last_user_flights(ifuserid, limit=limit)
            
            self.logger.info(f"[ASCARIS] IF API response received: {type(flights_data)}")
            
            flights = []
            if isinstance(flights_data, list):
                self.logger.info(f"[ASCARIS] Processing {len(flights_data)} flights from API manager")
                
                for i, flight in enumerate(flights_data): # flights_data is already processed
                    duration_minutes = flight.get('duration_minutes', 0) or 0
                    duration_seconds = int(duration_minutes * 60)
                    hours = int(duration_minutes // 60)
                    minutes = int(duration_minutes % 60)
                    duration_str = f"{hours:02d}:{minutes:02d}"
                    
                    created_str = flight.get('created', '')
                    flight_date = created_str[:10] if created_str else datetime.now().strftime('%Y-%m-%d')
                    
                    flight_entry = {
                        'if_flight_id': flight.get('if_flight_id'),
                        'departure': flight.get('departure'),
                        'arrival': flight.get('arrival'),
                        'aircraft_id': flight.get('aircraft_id'),
                        'livery_id': flight.get('livery_id'),
                        'duration_seconds': duration_seconds,
                        'duration': duration_str,
                        'date': flight_date
                    }
                    flights.append(flight_entry)
                    self.logger.info(f"[ASCARIS] Flight {i+1}: {flight_entry['departure']}→{flight_entry['arrival']}, aircraft={flight_entry['aircraft_id'][:20]}..., livery={flight_entry['livery_id'][:20] if flight_entry['livery_id'] else 'None'}...")

            result['success'] = True
            result['pilot_data'] = pilot_data
            result['flights'] = flights
            self.logger.info(f"[ASCARIS] Successfully processed {len(flights)} flights")
            
        except Exception as e:
            self.logger.error(f"[ASCARIS] Error fetching IF flights: {e}", exc_info=True)
            result['error'] = f"Failed to fetch flights from Infinite Flight: {str(e)}"
        
        return result

    async def process_flight(self, pilot_id: int, flight_data: Dict) -> Dict:
        """
        Process a single flight - match aircraft, check rank, validate route.
        
        Args:
            pilot_id: Pilot's database ID
            flight_data: Flight data from IF API
            
        Returns:
            {
                'success': True/False,
                'aircraft_data': {...},
                'route_data': {...},
                'rank_check': {...},
                'pirep_data': {...},
                'error': 'error message if failed'
            }
        """
        self.logger.info(f"[ASCARIS] process_flight called for pilot_id={pilot_id}")
        self.logger.info(f"[ASCARIS] Flight data: dep={flight_data.get('departure')}, arr={flight_data.get('arrival')}, aircraft_id={flight_data.get('aircraft_id', '')[:30]}..., livery_id={flight_data.get('livery_id', '')[:30] if flight_data.get('livery_id') else 'None'}...")
        
        result = {
            'success': False,
            'aircraft_data': None,
            'route_data': None,
            'rank_check': None,
            'pirep_data': None,
            'error': None
        }
        
        # 1. Match aircraft (IF aircraft + livery → CC aircraft)
        self.logger.info(f"[ASCARIS] Step 1: Matching aircraft...")
        aircraft = await self.bot.aircraft_model.get_aircraft_by_if_ids_fallback(
            flight_data.get('aircraft_id', ''),
            flight_data.get('livery_id', '')
        )
        
        if not aircraft:
            self.logger.error(f"[ASCARIS] Aircraft not found in VA database for IF aircraft_id={flight_data.get('aircraft_id')}")
            result['error'] = "Aircraft not found in VA database."
            return result
        
        self.logger.info(f"[ASCARIS] Aircraft matched: CC aircraft_id={aircraft.get('id')}, name={aircraft.get('name')}, livery={aircraft.get('liveryname')}")
        result['aircraft_data'] = aircraft
        
        # 2. Check rank requirement
        self.logger.info(f"[ASCARIS] Step 2: Checking rank requirement for pilot_id={pilot_id} and aircraft_id={aircraft.get('id')}")
        rank_check = await self.bot.rank_model.can_pilot_fly_aircraft(pilot_id, aircraft['id'])
        self.logger.info(f"[ASCARIS] Rank check result: can_fly={rank_check.get('can_fly')}, message={rank_check.get('message')}")
        result['rank_check'] = rank_check
        
        if not rank_check.get('can_fly'):
            self.logger.warning(f"[ASCARIS] Rank check failed: {rank_check.get('message')}")
        
        # 3. Validate route
        dep = flight_data.get('departure', '')
        arr = flight_data.get('arrival', '')
        
        self.logger.info(f"[ASCARIS] Step 3: Validating route {dep} → {arr}")
        route_data = await self.bot.routes_model.find_route_by_icao(dep, arr)
        
        if route_data:
            self.logger.info(f"[ASCARIS] Route found: fltnum={route_data.get('fltnum')}, duration={route_data.get('duration')}")
        else:
            self.logger.warning(f"[ASCARIS] Route NOT found in database for {dep} → {arr}")
        
        result['route_data'] = route_data
        
        # 4. Build PIREP data
        flight_num = route_data.get('fltnum', '').split(',')[0] if route_data else ''
        
        self.logger.info(f"[ASCARIS] Step 4: Building PIREP data")
        result['pirep_data'] = {
            'departure': dep,
            'arrival': arr,
            'duration': flight_data.get('duration', '00:00'),
            'duration_seconds': flight_data.get('duration_seconds', 0),
            'date': flight_data.get('date', datetime.now().strftime('%Y-%m-%d')),
            'aircraft_id': aircraft['id'],  # CC aircraft ID
            'aircraft_name': aircraft.get('name', ''),
            'livery': aircraft.get('liveryname', ''),
            'route_found': route_data is not None,
            'flight_num': flight_num
        }
        
        self.logger.info(f"[ASCARIS] PIREP data built: flight_num={flight_num}, aircraft_id={aircraft['id']}, route_found={route_data is not None}")
        
        result['success'] = True
        return result

    async def auto_process_flight(self, pilot_id: int, flight_data: Dict) -> Dict:
        """
        Automatically determines the flight type and processes the flight
        using a waterfall logic: CC Route -> OWD Route -> Event/Manual.
        """
        dep = flight_data.get('departure', '')
        arr = flight_data.get('arrival', '')
        self.logger.info(f"[ASCARIS-AUTO] Starting auto-detection for {dep} -> {arr}")

        # 1. Check for Normal CC Route
        self.logger.info("[ASCARIS-AUTO] -> Checking for CC Route...")
        # Find any route for the airport pair first. Aircraft validity is handled inside process_flight_by_type.
        all_cc_routes = await self.bot.routes_model.find_all_routes_with_exact_aircraft_by_icao(dep, arr)
        if all_cc_routes:
            self.logger.info(f"[ASCARIS-AUTO] -> CC Route found. Processing as 'normal'.")
            return await self.process_flight_by_type(pilot_id, flight_data, 'normal')

        # 2. Check for One World Route
        self.logger.info("[ASCARIS-AUTO] -> CC Route check failed. Checking for OWD Route...")
        pilot_rank = await self.bot.rank_model.get_pilot_rank(pilot_id)
        if self._has_owd_rank(pilot_rank):
            self.logger.info("[ASCARIS-AUTO] -> Pilot has OWD rank. Searching OWD routes.")
            if hasattr(self.bot, 'owd_route_model'):
                owd_route = await self.bot.owd_route_model.find_route_by_icao(dep, arr)
                if owd_route:
                    self.logger.info("[ASCARIS-AUTO] -> OWD Route found. Processing as 'oneworld'.")
                    return await self.process_flight_by_type(pilot_id, flight_data, 'oneworld')
        else:
            self.logger.info("[ASCARIS-AUTO] -> Pilot does not have OWD rank. Skipping OWD check.")


        # 3. Fallback to Event/Manual
        self.logger.info("[ASCARIS-AUTO] -> All checks failed. Falling back to 'event' type.")
        return await self.process_flight_by_type(pilot_id, flight_data, 'event')


    async def _has_owd_rank(self, pilot_rank: dict) -> bool:
        """
        Check if pilot has OneWorld rank or higher.
        
        Args:
            pilot_rank: Dictionary containing rank info from get_pilot_rank
            
        Returns:
            True if pilot has OWD rank, False otherwise
        """
        if not pilot_rank:
            return False
        
        rank_name = pilot_rank.get('name', '').lower()
        # Check for OneWorld or higher ranks
        owd_ranks = ['oneworld', 'one world', 'discover']
        
        # Also check rank level/id - assuming higher IDs = higher ranks
        rank_id = pilot_rank.get('id', 0)
        
        return rank_name in owd_ranks or rank_id >= 5  # Adjust threshold as needed

    async def process_flight_by_type(
        self, 
        pilot_id: int, 
        flight_data: Dict,
        flight_type: str,
        selected_aircraft_id: int = None
    ) -> Dict:
        """
        Process a single flight based on flight type (normal, oneworld, event).
        
        Args:
            pilot_id: Pilot's database ID
            flight_data: Flight data from IF API
            flight_type: 'normal' | 'oneworld' | 'event'
            selected_aircraft_id: Aircraft ID selected from dropdown (optional)
            
        Returns:
            {
                'success': True/False,
                'aircraft_data': {...},
                'route_data': {...},
                'rank_check': {...},
                'pirep_data': {...},
                'error': 'error message if failed'
            }
        """
        self.logger.info(f"[ASCARIS] process_flight_by_type called for pilot_id={pilot_id}, flight_type={flight_type}")
        
        result = {
            'success': False,
            'aircraft_data': None,
            'route_data': None,
            'rank_check': None,
            'pirep_data': None,
            'flight_type': flight_type,
            'error': None
        }
        
        dep = flight_data.get('departure', '')
        arr = flight_data.get('arrival', '')
        
        if flight_type == 'oneworld':
            # ONE WORLD: Check rank first, then search OWD routes only
            self.logger.info(f"[ASCARIS] Processing as One World flight")
            
            # 1. Check pilot rank for OWD access
            pilot_rank = await self.bot.rank_model.get_pilot_rank(pilot_id)
            if not self._has_owd_rank(pilot_rank):
                self.logger.warning(f"[ASCARIS] Pilot does not have OneWorld rank")
                result['error'] = "You need OneWorld rank or higher to file OWD flights."
                return result
            
            # 2. Get aircraft data for ID 78 (fixed for OWD)
            self.logger.info(f"[ASCARIS] Getting aircraft ID 78 for OWD")
            aircraft = await self.bot.aircraft_model.get_aircraft_by_id(78)
            if not aircraft:
                self.logger.error(f"[ASCARIS] One World aircraft (ID: 78) not found in database")
                result['error'] = "One World aircraft (ID: 78) not found in database."
                return result
            
            result['aircraft_data'] = aircraft
            
            # 3. Search OWD routes ONLY
            self.logger.info(f"[ASCARIS] Searching OWD route for {dep} → {arr}")
            if hasattr(self.bot, 'owd_route_model'):
                route_data = await self.bot.owd_route_model.find_route_by_icao(dep, arr)
            else:
                self.logger.error(f"[ASCARIS] owd_route_model not available")
                route_data = None
            
            if not route_data:
                self.logger.warning(f"[ASCARIS] OWD route NOT found for {dep} → {arr}")
                result['error'] = f"One World route not found for {dep} → {arr}."
                return result
            
            self.logger.info(f"[ASCARIS] OWD route found: {route_data}")
            result['route_data'] = route_data
            
            # 4. Build PIREP data with fixed aircraft_id = 78
            flight_num = route_data.get('flight_number', '')
            
            result['rank_check'] = {'can_fly': True, 'message': 'OneWorld rank verified'}
            result['pirep_data'] = {
                'departure': dep,
                'arrival': arr,
                'aircraft_id': 78,  # Fixed for OWD
                'aircraft_name': aircraft.get('name', ''),
                'livery': aircraft.get('liveryname', ''),
                'flight_num': flight_num,
                'duration': flight_data.get('duration', '00:00'),
                'duration_seconds': flight_data.get('duration_seconds', 0),
                'date': flight_data.get('date', datetime.now().strftime('%Y-%m-%d')),
                'route_found': True,
                'is_owd': True
            }
            result['flight_type'] = 'oneworld'
            
            result['success'] = True
            return result
        
        elif flight_type == 'event':
            # EVENTS: Skip all searches, go to manual entry with aircraft_id=11
            self.logger.info(f"[ASCARIS] Processing as Event flight")
            
            # 1. Get aircraft data for ID 11 (fixed for events)
            aircraft = await self.bot.aircraft_model.get_aircraft_by_id(11)
            if not aircraft:
                self.logger.error(f"[ASCARIS] Event aircraft (ID: 11) not found in database")
                result['error'] = "Event aircraft (ID: 11) not found in database."
                return result
            
            result['aircraft_data'] = aircraft
            
            # 2. No route search for events
            result['route_data'] = None
            
            # 3. Build PIREP data for manual entry
            result['rank_check'] = {'can_fly': True, 'message': 'Event flight - no rank check'}
            result['pirep_data'] = {
                'departure': dep,
                'arrival': arr,
                'aircraft_id': 11,  # Fixed for events
                'aircraft_name': aircraft.get('name', ''),
                'livery': aircraft.get('liveryname', ''),
                'flight_num': '',  # Empty - user must enter
                'duration': flight_data.get('duration', ''),
                'duration_seconds': flight_data.get('duration_seconds', 0),
                'date': flight_data.get('date', datetime.now().strftime('%Y-%m-%d')),
                'route_found': False,
                'is_manual': True,
                'is_event': True
            }
            result['flight_type'] = 'event'
            
            result['success'] = True
            return result
        
        else:
            # NORMAL: Search CC routes, no OWD fallback
            self.logger.info(f"[ASCARIS] Processing as Normal flight")
            
            if_aircraft_id = flight_data.get('aircraft_id', '')
            if_livery_id = flight_data.get('livery_id', '')
            
            # 1. Check if aircraft is valid by attempting exact match
            exact_aircraft = await self.bot.aircraft_model.get_aircraft_by_if_ids(if_aircraft_id, if_livery_id)
            is_invalid_aircraft = (exact_aircraft is None)
            
            # 2. Assign aircraft
            aircraft = None
            rank_warning = None
            
            if not is_invalid_aircraft:
                aircraft = exact_aircraft
            
            # 3. If no aircraft matched or invalid, try to use aircraft from selected dropdown or default to 11
            if not aircraft:
                if selected_aircraft_id:
                    aircraft = await self.bot.aircraft_model.get_aircraft_by_id(selected_aircraft_id)
                else:
                    # Try to get aircraft ID 11 as fallback
                    aircraft = await self.bot.aircraft_model.get_aircraft_by_id(11)
                    if aircraft:
                        rank_warning = "⚠️ Aircraft not recognized, used default"
            
            if not aircraft:
                self.logger.error(f"[ASCARIS] Aircraft not found in VA database")
                result['error'] = "Aircraft not found in VA database."
                return result
            
            self.logger.info(f"[ASCARIS] Aircraft matched: CC aircraft_id={aircraft.get('id')}, name={aircraft.get('name')}")
            result['aircraft_data'] = aircraft
            
            # 4. Check rank requirement
            self.logger.info(f"[ASCARIS] Checking rank requirement for aircraft_id={aircraft.get('id')}")
            rank_check = await self.bot.rank_model.can_pilot_fly_aircraft(pilot_id, aircraft['id'])
            
            # If rank check fails, use aircraft_id=11
            if not rank_check.get('can_fly'):
                self.logger.warning(f"[ASCARIS] Rank check failed, using aircraft_id=11")
                aircraft = await self.bot.aircraft_model.get_aircraft_by_id(11)
                if aircraft:
                    rank_check = {'can_fly': True, 'message': 'Used default aircraft due to rank'}
                    rank_warning = "⚠️ Aircraft not in rank, used default aircraft"
                    result['aircraft_data'] = aircraft
            
            result['rank_check'] = rank_check
            
            # 5. Search CC routes ONLY (no OWD fallback)
            self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Starting extensive route search for DEP={dep} ARR={arr}")
            self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Calling: self.bot.routes_model.find_all_routes_with_exact_aircraft_by_icao('{dep}', '{arr}')")
            
            routes_list = await self.bot.routes_model.find_all_routes_with_exact_aircraft_by_icao(dep, arr)
            
            self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Database returned {len(routes_list)} route row(s).")
            
            for idx, r in enumerate(routes_list):
                r_fltnum = r.get('fltnum', 'N/A')
                r_duration = r.get('duration', 'N/A')
                r_aircraft = [ac.get('icao', 'Unk') for ac in r.get('aircraft', [])]
                self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Route #{idx+1} -> FltNum: {r_fltnum} | Duration: {r_duration} | Aircraft Allowed: {r_aircraft}")
                
            if len(routes_list) == 0:
                route_data = None
                multiple_routes = False
                self.logger.warning(f"[ASCARIS-ROUTE-DEBUG] CC route NOT found for {dep} → {arr}")
            elif len(routes_list) == 1:
                route_data = routes_list[0]
                multiple_routes = False
                self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Single CC route selected: {route_data.get('fltnum')}")
            else:
                route_data = routes_list[0]
                multiple_routes = True
                self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Multiple CC routes found ({len(routes_list)}). Selected default index 0: {route_data.get('fltnum')}")
            
            result['route_data'] = route_data
            result['routes_list'] = routes_list
            result['multiple_routes'] = multiple_routes
            
            # 6. Build PIREP data
            flight_num = route_data.get('fltnum', '') if route_data else ''
            
            result['pirep_data'] = {
                'departure': dep,
                'arrival': arr,
                'aircraft_id': aircraft['id'],
                'aircraft_name': aircraft.get('name', ''),
                'livery': aircraft.get('liveryname', ''),
                'flight_num': flight_num,
                'duration': flight_data.get('duration', '00:00'),
                'duration_seconds': flight_data.get('duration_seconds', 0),
                'date': flight_data.get('date', datetime.now().strftime('%Y-%m-%d')),
                'route_found': route_data is not None,
                'rank_warning': rank_warning
            }
            result['flight_type'] = 'normal'
            
            result['success'] = True
            return result

    async def submit_ascaris_pirep(
        self, 
        pilot_id: int, 
        flight_num: str, 
        departure: str, 
        arrival: str, 
        flight_time: str, 
        date: str,
        aircraft_id: int, 
        multiplier: str = None
    ) -> Dict:
        """
        Submit PIREP via Crew Center API.
        
        Args:
            pilot_id: Pilot's database ID
            flight_num: Flight number
            departure: Departure airport ICAO
            arrival: Arrival airport ICAO
            flight_time: Duration in HH:MM format
            date: Flight date YYYY-MM-DD
            aircraft_id: CC aircraft ID
            multiplier: Multiplier code (e.g., '100000', '120000')
            
        Returns:
            {
                'success': True/False,
                'response': {...},
                'error': 'error message if failed'
            }
        """
        self.logger.info(f"[ASCARIS] submit_ascaris_pirep called:")
        self.logger.info(f"  - pilot_id: {pilot_id}")
        self.logger.info(f"  - flight_num: {flight_num}")
        self.logger.info(f"  - departure: {departure}")
        self.logger.info(f"  - arrival: {arrival}")
        self.logger.info(f"  - flight_time: {flight_time}")
        self.logger.info(f"  - date: {date}")
        self.logger.info(f"  - aircraft_id: {aircraft_id}")
        self.logger.info(f"  - multiplier: {multiplier}")
        
        try:
            self.logger.info(f"[ASCARIS] Submitting PIREP to Crew Center API...")
            response = await self.bot.cc_api_manager.submit_pirep(
                pilot_id=pilot_id,
                flight_num=flight_num,
                departure=departure,
                arrival=arrival,
                flight_time=flight_time,
                date=date,
                aircraft_id=aircraft_id,
                fuel_used=0,
                multiplier=multiplier
            )
            
            self.logger.info(f"[ASCARIS] Crew Center API response: {response}")
            
            success = response and response.get('status') == 0
            
            if success:
                self.logger.info(f"[ASCARIS] PIREP submitted successfully!")
            else:
                self.logger.warning(f"[ASCARIS] PIREP submission failed: status={response.get('status') if response else 'None'}, message={response.get('message') if response else 'None'}")
            
            return {
                'success': success,
                'response': response,
                'error': None if success else (response.get('message', 'API error') if response else 'Crew Center returned empty response (400 Bad Request)')
            }
            
        except Exception as e:
            self.logger.error(f"[ASCARIS] Error submitting Ascaris PIREP: {e}", exc_info=True)
            return {
                'success': False,
                'response': None,
                'error': str(e)
            }

# ==============================================================================
# === LEGACY IMPLEMENTATION (COMMENTED FOR ROLLBACK) ===
# To roll back: delete everything above this banner and strip the "# [LEGACY] "
# prefix from every line below.
# ==============================================================================
# [LEGACY] import logging
# [LEGACY] from datetime import datetime
# [LEGACY] import os
# [LEGACY] import re
# [LEGACY] from datetime import timezone
# [LEGACY] from typing import Any, Dict, List, Optional, Tuple
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _flight_attr(obj: Any, key: str, default: Any = None) -> Any:
# [LEGACY]     if isinstance(obj, dict):
# [LEGACY]         return obj.get(key, default)
# [LEGACY]     return getattr(obj, key, default)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _parse_utc_date(value: Any) -> Optional[str]:
# [LEGACY]     """Parse an ISO UTC timestamp string into YYYY-MM-DD (ignoring sentinel dates)."""
# [LEGACY]     if not value:
# [LEGACY]         return None
# [LEGACY]     raw = str(value).strip()
# [LEGACY]     if not raw or raw.startswith("0001-01-01"):
# [LEGACY]         return None
# [LEGACY]     try:
# [LEGACY]         dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
# [LEGACY]         if dt.tzinfo is not None:
# [LEGACY]             dt = dt.astimezone(timezone.utc)
# [LEGACY]         if dt.year <= 1:
# [LEGACY]             return None
# [LEGACY]         return dt.strftime("%Y-%m-%d")
# [LEGACY]     except ValueError:
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def _normalize_flight_date(flight_date: Optional[str]) -> Optional[str]:
# [LEGACY]     """Normalize YYYY-MM-DD or ISO timestamp string into YYYY-MM-DD."""
# [LEGACY]     if not flight_date:
# [LEGACY]         return None
# [LEGACY]     raw = str(flight_date).strip()
# [LEGACY]     if not raw:
# [LEGACY]         return None
# [LEGACY]     if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
# [LEGACY]         try:
# [LEGACY]             datetime.strptime(raw, "%Y-%m-%d")
# [LEGACY]             return raw
# [LEGACY]         except ValueError:
# [LEGACY]             return None
# [LEGACY]     return _parse_utc_date(raw)
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def seconds_to_total_minutes(total_seconds: int) -> int:
# [LEGACY]     """Convert non-negative duration seconds to nearest whole minutes (half-up)."""
# [LEGACY]     return (max(0, int(total_seconds)) + 30) // 60
# [LEGACY] 
# [LEGACY] 
# [LEGACY] def split_fleet_minutes_50_50(
# [LEGACY]     total_minutes: int,
# [LEGACY]     dual_pilot: bool,
# [LEGACY] ) -> Tuple[Tuple[int, int], Tuple[int, int]]:
# [LEGACY]     """Split total minutes 50/50 (odd minute goes to Pilot 1) as ((h1, m1), (h2, m2))."""
# [LEGACY]     mins = max(0, int(total_minutes))
# [LEGACY]     if not dual_pilot:
# [LEGACY]         return divmod(mins, 60), (0, 0)
# [LEGACY]     p2_mins = mins // 2
# [LEGACY]     p1_mins = p2_mins + (mins % 2)
# [LEGACY]     return divmod(p1_mins, 60), divmod(p2_mins, 60)
# [LEGACY] 
# [LEGACY] FLEET_NON_LIFT_MULTIPLIER = "150000"
# [LEGACY] FLEET_LIFT_MULTIPLIER = "200000"
# [LEGACY] IF_LIVE_TOKEN_OWNER_ID = 1
# [LEGACY] 
# [LEGACY] class PirepFilingService:
# [LEGACY]     def __init__(self, bot):
# [LEGACY]         self.bot = bot
# [LEGACY]         self.logger = logging.getLogger('oryxie.pirep_filing_service')
# [LEGACY] 
# [LEGACY]     async def get_pilot_and_aircraft(self, discord_id: int, aircraft_icao: str = None, cc_aircraft_id: int = None, aircraft_name: str = None, aircraft_livery: str = None):
# [LEGACY]         """
# [LEGACY]         Retrieves pilot DB ID and Aircraft DB ID.
# [LEGACY]         
# [LEGACY]         Parameters:
# [LEGACY]         - discord_id: Discord user ID
# [LEGACY]         - aircraft_icao: ICAO code (e.g., 'B77W')
# [LEGACY]         - cc_aircraft_id: Crew Center aircraft ID (optional, takes precedence)
# [LEGACY]         - aircraft_name: Full aircraft name from aircraft_data.json (e.g., 'Boeing 777-300ER')
# [LEGACY]         - aircraft_livery: Livery name from aircraft_data.json (e.g., 'Qatar Airways')
# [LEGACY]         """
# [LEGACY]         # 1. Get Pilot Data
# [LEGACY]         pilot_data = await self.bot.pilots_model.get_pilot_by_discord_id(str(discord_id))
# [LEGACY]         if not pilot_data:
# [LEGACY]             return None, None, "Pilot not found in database. Please link your account."
# [LEGACY]         
# [LEGACY]         # 2. Get Aircraft Data
# [LEGACY]         aircraft_data = None
# [LEGACY]         
# [LEGACY]         # Priority 1: Use CC aircraft ID if provided
# [LEGACY]         # Priority 1: Use Crew Center aircraft ID (from DB) if provided
# [LEGACY]         if cc_aircraft_id:
# [LEGACY]             aircraft_data = await self.bot.aircraft_model.get_aircraft_by_id(cc_aircraft_id)
# [LEGACY]             if aircraft_data:
# [LEGACY]                 return pilot_data, aircraft_data, None # Found aircraft by CC ID, no further lookup needed
# [LEGACY]             else:
# [LEGACY]                 self.logger.warning(f"Provided CC Aircraft ID {cc_aircraft_id} not found in VA database. Falling back to other methods.")
# [LEGACY] 
# [LEGACY]         # Priority 2: Use name and livery if provided (most accurate)
# [LEGACY]         if aircraft_name and aircraft_livery:
# [LEGACY]             aircraft_data = await self.bot.aircraft_model.get_aircraft_by_name_and_livery(aircraft_name, aircraft_livery)
# [LEGACY]             if aircraft_data:
# [LEGACY]                 return pilot_data, aircraft_data, None
# [LEGACY] 
# [LEGACY]         # Priority 3: Use aircraft name alone if livery not available
# [LEGACY]         if aircraft_name:
# [LEGACY]             aircraft_data = await self.bot.aircraft_model.get_aircraft_by_name(aircraft_name)
# [LEGACY]             if aircraft_data:
# [LEGACY]                 return pilot_data, aircraft_data, None
# [LEGACY] 
# [LEGACY]         # Priority 4: Use ICAO code as fallback
# [LEGACY]         # Priority 2: Use ICAO code (from aircraft_data.json) if provided
# [LEGACY]         # We trust that this 'aircraft_icao' is already a valid ICAO from the flight_board_service
# [LEGACY]         if aircraft_icao:
# [LEGACY]             aircraft_data = await self.bot.aircraft_model.get_aircraft_by_icao(aircraft_icao)
# [LEGACY]             
# [LEGACY]             if not aircraft_data:
# [LEGACY]                 # Fallback: Try to find by name if ICAO lookup fails
# [LEGACY]                 # This helps if aircraft_icao is actually a name like "Boeing 777-300ER"
# [LEGACY]                 all_aircraft = await self.bot.aircraft_model.get_all_aircraft()
# [LEGACY]                 for ac in all_aircraft:
# [LEGACY]                     # Check if name matches or if ICAO is contained in the input string
# [LEGACY]                     if ac['name'].lower() == aircraft_icao.lower() or ac['icao'] == aircraft_icao:
# [LEGACY]                         aircraft_data = ac
# [LEGACY]                         break
# [LEGACY]         
# [LEGACY]         if not aircraft_data:
# [LEGACY]              return pilot_data, None, f"Aircraft not found in VA database."
# [LEGACY] 
# [LEGACY]         return pilot_data, aircraft_data, None
# [LEGACY] 
# [LEGACY]     async def detect_flight_duration(self, if_user_id: str, dep_icao: str, arr_icao: str):
# [LEGACY]         """
# [LEGACY]         Attempts to find a matching flight in IF API and return duration string (HH:MM).
# [LEGACY]         """
# [LEGACY]         if not if_user_id:
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             # Fetch recent flights from Infinite Flight API
# [LEGACY]             response = await self.bot.if_api_manager.get_user_flights(if_user_id)
# [LEGACY]             
# [LEGACY]             flights = []
# [LEGACY]             if isinstance(response, dict) and response.get("result"):
# [LEGACY]                  flights = response.get("result", {}).get("data", [])
# [LEGACY]             
# [LEGACY]             for flight in flights:
# [LEGACY]                 # Check route match
# [LEGACY]                 f_dep = flight.get('departure', {}).get('code', '').upper()
# [LEGACY]                 f_arr = flight.get('arrival', {}).get('code', '').upper()
# [LEGACY]                 
# [LEGACY]                 if f_dep == dep_icao and f_arr == arr_icao:
# [LEGACY]                     start_time_str = flight.get('startTime')
# [LEGACY]                     end_time_str = flight.get('endTime')
# [LEGACY]                     
# [LEGACY]                     if start_time_str and end_time_str:
# [LEGACY]                         try:
# [LEGACY]                             # Parse ISO format (handle Z for UTC)
# [LEGACY]                             start_dt = datetime.fromisoformat(start_time_str.replace('Z', '+00:00'))
# [LEGACY]                             end_dt = datetime.fromisoformat(end_time_str.replace('Z', '+00:00'))
# [LEGACY]                             duration_seconds = (end_dt - start_dt).total_seconds()
# [LEGACY]                             
# [LEGACY]                             hours = int(duration_seconds // 3600)
# [LEGACY]                             minutes = int((duration_seconds % 3600) // 60)
# [LEGACY]                             return f"{hours:02d}:{minutes:02d}"
# [LEGACY]                         except Exception as e:
# [LEGACY]                             self.logger.error(f"Error parsing dates for PIREP detection: {e}")
# [LEGACY]                             continue
# [LEGACY]             
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]         except Exception as e:
# [LEGACY]             self.logger.error(f"Error fetching flights from IF API: {e}")
# [LEGACY]             return None
# [LEGACY] 
# [LEGACY]     async def submit_pirep(self, pilot_id, flight_num, dep, arr, aircraft_id, duration_str, multiplier_id=None):
# [LEGACY]         """
# [LEGACY]         Submits the PIREP to Crew Center with default date (today) and fuel (0).
# [LEGACY]         """
# [LEGACY]         date_str = datetime.now().strftime("%Y-%m-%d")
# [LEGACY]         fuel_used = 0
# [LEGACY]         
# [LEGACY]         # Get multiplier name if ID provided
# [LEGACY]         multiplier_name = None
# [LEGACY]         if multiplier_id and hasattr(self.bot, 'multiplier_model'):
# [LEGACY]             try:
# [LEGACY]                 mult_data = await self.bot.multiplier_model.get_multiplier_by_id(multiplier_id)
# [LEGACY]                 if mult_data:
# [LEGACY]                     # API expects the 'code' field value (e.g., 120000), NOT name or multiplier
# [LEGACY]                     code_val = mult_data.get('code')
# [LEGACY]                     if code_val:
# [LEGACY]                         multiplier_name = str(code_val)
# [LEGACY]                     else:
# [LEGACY]                         multiplier_name = mult_data.get('name')
# [LEGACY]                 else:
# [LEGACY]                     self.logger.warning(f"Multiplier ID {multiplier_id} not found in database.")
# [LEGACY]             except Exception as e:
# [LEGACY]                 self.logger.error(f"Error fetching multiplier name: {e}")
# [LEGACY]                 pass
# [LEGACY]         
# [LEGACY]         response = await self.bot.cc_api_manager.submit_pirep(
# [LEGACY]             pilot_id=pilot_id,
# [LEGACY]             flight_num=flight_num,
# [LEGACY]             departure=dep,
# [LEGACY]             arrival=arr,
# [LEGACY]             flight_time=duration_str,
# [LEGACY]             date=date_str,
# [LEGACY]             aircraft_id=aircraft_id,
# [LEGACY]             fuel_used=fuel_used,
# [LEGACY]             multiplier=multiplier_name
# [LEGACY]         )
# [LEGACY]         return response
# [LEGACY]     
# [LEGACY]     async def get_pilot_multipliers(self, pilot_id: int) -> List[Dict]:
# [LEGACY]         """
# [LEGACY]         Get available multipliers for a pilot based on their rank.
# [LEGACY]         """
# [LEGACY]         if not hasattr(self.bot, 'multiplier_model'):
# [LEGACY]             return []
# [LEGACY]         
# [LEGACY]         try:
# [LEGACY]             # Get pilot's actual rank object from DB
# [LEGACY]             rank_data = await self.bot.rank_model.get_pilot_rank(pilot_id)
# [LEGACY]             if not rank_data:
# [LEGACY]                 return await self.bot.multiplier_model.get_all_multipliers()
# [LEGACY] 
# [LEGACY]             # Filter multipliers by rank requirement
# [LEGACY]             return await self.bot.multiplier_model.get_multipliers_for_rank(rank_data['id'])
# [LEGACY]         except Exception as e:
# [LEGACY]             self.logger.error(f"Error getting multipliers: {e}")
# [LEGACY]             return []
# [LEGACY]     
# [LEGACY]     async def prepare_pirep_data(self, discord_id: int, flight_data: dict) -> Dict:
# [LEGACY]         """
# [LEGACY]         Prepares all PIREP data for review.
# [LEGACY]         Returns a dictionary with all details needed for the review embed.
# [LEGACY]         
# [LEGACY]         Returns:
# [LEGACY]             {
# [LEGACY]                 'success': True/False,
# [LEGACY]                 'pilot_data': {...},
# [LEGACY]                 'aircraft_data': {...},
# [LEGACY]                 'pirep_data': {...},  # flight_num, dep, arr, duration, etc.
# [LEGACY]                 'error': 'error message if failed'
# [LEGACY]             }
# [LEGACY]         """
# [LEGACY]         result = {
# [LEGACY]             'success': False,
# [LEGACY]             'pilot_data': None,
# [LEGACY]             'aircraft_data': None,
# [LEGACY]             'pirep_data': {},
# [LEGACY]             'error': None
# [LEGACY]         }
# [LEGACY]         
# [LEGACY]         # Get aircraft info from flight_data
# [LEGACY]         aircraft_icao = flight_data.get('aircraft', 'XXXX')
# [LEGACY]         aircraft_name = flight_data.get('aircraft_name')
# [LEGACY]         aircraft_livery = flight_data.get('livery')
# [LEGACY]         cc_aircraft_id = flight_data.get('aircraft_id') or flight_data.get('cc_aircraft_id')
# [LEGACY]         
# [LEGACY]         # 1. Get Pilot and Aircraft
# [LEGACY]         pilot_data, aircraft_data, error = await self.get_pilot_and_aircraft(
# [LEGACY]             discord_id=discord_id,
# [LEGACY]             aircraft_icao=aircraft_icao,
# [LEGACY]             cc_aircraft_id=cc_aircraft_id,
# [LEGACY]             aircraft_name=aircraft_name,
# [LEGACY]             aircraft_livery=aircraft_livery
# [LEGACY]         )
# [LEGACY]         
# [LEGACY]         if error:
# [LEGACY]             result['error'] = error
# [LEGACY]             return result
# [LEGACY]         
# [LEGACY]         # 2. Try to detect flight duration
# [LEGACY]         duration_str = None
# [LEGACY]         if pilot_data.get('ifuserid'):
# [LEGACY]             duration_str = await self.detect_flight_duration(
# [LEGACY]                 pilot_data.get('ifuserid'),
# [LEGACY]                 flight_data.get('departure'),
# [LEGACY]                 flight_data.get('arrival')
# [LEGACY]             )
# [LEGACY]         
# [LEGACY]         # Build pirep data
# [LEGACY]         result['success'] = True
# [LEGACY]         result['pilot_data'] = pilot_data
# [LEGACY]         result['aircraft_data'] = aircraft_data
# [LEGACY]         result['pirep_data'] = {
# [LEGACY]             'flight_num': flight_data.get('flight_num') or flight_data.get('flight_number'),
# [LEGACY]             'departure': flight_data.get('departure'),
# [LEGACY]             'arrival': flight_data.get('arrival'),
# [LEGACY]             'duration': duration_str,  # Can be None if not detected
# [LEGACY]             'duration_seconds': flight_data.get('duration', 0),
# [LEGACY]             'aircraft_icao': aircraft_icao,
# [LEGACY]             'aircraft_name': aircraft_data.get('name') if aircraft_data else aircraft_name,
# [LEGACY]             'livery': aircraft_livery,
# [LEGACY]             'pilot_name': pilot_data.get('name') if pilot_data else None,
# [LEGACY]             'callsign': pilot_data.get('callsign') if pilot_data else None
# [LEGACY]         }
# [LEGACY]         
# [LEGACY]         return result
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def _extract_ifc_username(ifc_url: Optional[str]) -> Optional[str]:
# [LEGACY]         """Extract an IFC username from a profile URL or plain username string."""
# [LEGACY]         raw = str(ifc_url or "").strip()
# [LEGACY]         if not raw:
# [LEGACY]             return None
# [LEGACY]         match = re.search(r"/u/([^/?#]+)", raw)
# [LEGACY]         if match:
# [LEGACY]             return match.group(1).strip() or None
# [LEGACY]         if "/" not in raw:
# [LEGACY]             return raw
# [LEGACY]         return None
# [LEGACY] 
# [LEGACY]     async def _resolve_pilot_if_userid(
# [LEGACY]         self, pilot_data: Dict, pilot_label: str
# [LEGACY]     ) -> Tuple[Optional[str], Optional[str]]:
# [LEGACY]         """Return (ifuserid, ifc_username), resolving missing ifuserid via IFC if possible."""
# [LEGACY]         ifuserid = str(pilot_data.get("ifuserid") or "").strip() or None
# [LEGACY]         ifc_username = self._extract_ifc_username(pilot_data.get("ifc"))
# [LEGACY]         if ifuserid or not ifc_username:
# [LEGACY]             return ifuserid, ifc_username
# [LEGACY] 
# [LEGACY]         if_api = getattr(self.bot, "if_api_manager", None)
# [LEGACY]         if if_api is None or not hasattr(if_api, "get_user_by_ifc_username"):
# [LEGACY]             return None, ifc_username
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             user_data = await if_api.get_user_by_ifc_username(ifc_username)
# [LEGACY]             resolved_id = (
# [LEGACY]                 str((user_data or {}).get("result", {}).get("userId") or "").strip()
# [LEGACY]                 if isinstance(user_data, dict)
# [LEGACY]                 else ""
# [LEGACY]             )
# [LEGACY]             if resolved_id:
# [LEGACY]                 ifuserid = resolved_id
# [LEGACY]                 pilot_data["ifuserid"] = resolved_id
# [LEGACY]                 pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]                 if pilots_model is not None:
# [LEGACY]                     if hasattr(pilots_model, "update_ifuserid_by_id") and pilot_data.get("id"):
# [LEGACY]                         await pilots_model.update_ifuserid_by_id(pilot_data["id"], resolved_id)
# [LEGACY]                     elif hasattr(pilots_model, "update_ifuserid_by_ifc_username"):
# [LEGACY]                         await pilots_model.update_ifuserid_by_ifc_username(ifc_username, resolved_id)
# [LEGACY]                 self.logger.info(
# [LEGACY]                     "[FLEET-LIFTS] %s (callsign=%s): resolved missing ifuserid=%s via IFC username '%s'",
# [LEGACY]                     pilot_label,
# [LEGACY]                     pilot_data.get("callsign"),
# [LEGACY]                     resolved_id,
# [LEGACY]                     ifc_username,
# [LEGACY]                 )
# [LEGACY]         except Exception as exc:
# [LEGACY]             self.logger.warning(
# [LEGACY]                 "[FLEET-LIFTS] %s (callsign=%s): failed resolving ifuserid for IFC '%s': %s",
# [LEGACY]                 pilot_label,
# [LEGACY]                 pilot_data.get("callsign"),
# [LEGACY]                 ifc_username,
# [LEGACY]                 exc,
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]         return ifuserid, ifc_username
# [LEGACY] 
# [LEGACY]     async def _get_org_lifts_cache(self) -> Dict[str, Any]:
# [LEGACY]         """Fetch 15-minute cached organization member lift counts from IF Live v3."""
# [LEGACY]         org_id = os.getenv("IF_ORGANIZATION_ID", "").strip()
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if not org_id or manager is None:
# [LEGACY]             reason = (
# [LEGACY]                 "IF_ORGANIZATION_ID not configured"
# [LEGACY]                 if not org_id
# [LEGACY]                 else "if_live_manager unavailable"
# [LEGACY]             )
# [LEGACY]             self.logger.warning(
# [LEGACY]                 "[FLEET-LIFTS] Org lift lookup unavailable (%s); defaulting pilots to 1.5x (%s)",
# [LEGACY]                 reason,
# [LEGACY]                 FLEET_NON_LIFT_MULTIPLIER,
# [LEGACY]             )
# [LEGACY]             return {
# [LEGACY]                 "success": False,
# [LEGACY]                 "cache_hit": False,
# [LEGACY]                 "cache_age_seconds": None,
# [LEGACY]                 "total_members": 0,
# [LEGACY]                 "members_with_lifts": 0,
# [LEGACY]                 "by_user_id": {},
# [LEGACY]                 "by_username": {},
# [LEGACY]                 "stale_fallback": False,
# [LEGACY]                 "error": reason,
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         if hasattr(manager, "get_organization_members_lifts"):
# [LEGACY]             snapshot = await manager.get_organization_members_lifts(
# [LEGACY]                 org_id, pilot_id=IF_LIVE_TOKEN_OWNER_ID
# [LEGACY]             )
# [LEGACY]         elif hasattr(manager, "fleet_service") and hasattr(
# [LEGACY]             manager.fleet_service, "get_organization_members_lifts"
# [LEGACY]         ):
# [LEGACY]             snapshot = await manager.fleet_service.get_organization_members_lifts(
# [LEGACY]                 org_id, pilot_id=IF_LIVE_TOKEN_OWNER_ID
# [LEGACY]             )
# [LEGACY]         else:
# [LEGACY]             return {
# [LEGACY]                 "success": False,
# [LEGACY]                 "cache_hit": False,
# [LEGACY]                 "cache_age_seconds": None,
# [LEGACY]                 "total_members": 0,
# [LEGACY]                 "members_with_lifts": 0,
# [LEGACY]                 "by_user_id": {},
# [LEGACY]                 "by_username": {},
# [LEGACY]                 "stale_fallback": False,
# [LEGACY]                 "error": "IFLiveManager does not expose get_organization_members_lifts",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         cache_age = snapshot.get("cache_age_seconds")
# [LEGACY]         age_str = f"{cache_age:.1f}s" if isinstance(cache_age, (int, float)) else "n/a"
# [LEGACY]         self.logger.info(
# [LEGACY]             "[FLEET-LIFTS] Snapshot status: success=%s, cache_hit=%s, age=%s, total_members=%s, members_with_lifts=%s, stale_fallback=%s, error=%s",
# [LEGACY]             snapshot.get("success"),
# [LEGACY]             snapshot.get("cache_hit"),
# [LEGACY]             age_str,
# [LEGACY]             snapshot.get("total_members", 0),
# [LEGACY]             snapshot.get("members_with_lifts", 0),
# [LEGACY]             snapshot.get("stale_fallback", False),
# [LEGACY]             snapshot.get("error"),
# [LEGACY]         )
# [LEGACY]         return snapshot
# [LEGACY] 
# [LEGACY]     async def _resolve_pilot_lift_multiplier(
# [LEGACY]         self,
# [LEGACY]         pilot_data: Dict,
# [LEGACY]         discord_id: int,
# [LEGACY]         pilot_label: str,
# [LEGACY]         lifts_snapshot: Optional[Dict[str, Any]],
# [LEGACY]         explicit_multiplier: Optional[str] = None,
# [LEGACY]     ) -> Dict[str, Any]:
# [LEGACY]         """Determine a single pilot's fleet multiplier (2x with active org lift, else 1.5x)."""
# [LEGACY]         callsign = pilot_data.get("callsign")
# [LEGACY]         pilot_id = pilot_data.get("id")
# [LEGACY] 
# [LEGACY]         if explicit_multiplier is not None and str(explicit_multiplier).strip():
# [LEGACY]             mult_code = str(explicit_multiplier).strip()
# [LEGACY]             mult_label = "2x" if mult_code == FLEET_LIFT_MULTIPLIER else "1.5x"
# [LEGACY]             self.logger.info(
# [LEGACY]                 "[FLEET-LIFTS] %s (discord_id=%s, pilot_id=%s, callsign=%s): using explicit multiplier=%s (%s)",
# [LEGACY]                 pilot_label,
# [LEGACY]                 discord_id,
# [LEGACY]                 pilot_id,
# [LEGACY]                 callsign,
# [LEGACY]                 mult_label,
# [LEGACY]                 mult_code,
# [LEGACY]             )
# [LEGACY]             return {
# [LEGACY]                 "multiplier": mult_code,
# [LEGACY]                 "multiplier_label": mult_label,
# [LEGACY]                 "active_lifts": None,
# [LEGACY]                 "has_active_lift": mult_code == FLEET_LIFT_MULTIPLIER,
# [LEGACY]                 "lift_status": "manual",
# [LEGACY]                 "lift_note": None,
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         ifuserid, ifc_username = await self._resolve_pilot_if_userid(pilot_data, pilot_label)
# [LEGACY] 
# [LEGACY]         if not lifts_snapshot or not lifts_snapshot.get("success"):
# [LEGACY]             err = (lifts_snapshot or {}).get("error") or "IF Live members cache unavailable"
# [LEGACY]             self.logger.warning(
# [LEGACY]                 "[FLEET-LIFTS] %s (discord_id=%s, pilot_id=%s, callsign=%s, ifuserid=%s): lookup failed (%s) -> fallback 1.5x (%s)",
# [LEGACY]                 pilot_label,
# [LEGACY]                 discord_id,
# [LEGACY]                 pilot_id,
# [LEGACY]                 callsign,
# [LEGACY]                 ifuserid,
# [LEGACY]                 err,
# [LEGACY]                 FLEET_NON_LIFT_MULTIPLIER,
# [LEGACY]             )
# [LEGACY]             return {
# [LEGACY]                 "multiplier": FLEET_NON_LIFT_MULTIPLIER,
# [LEGACY]                 "multiplier_label": "1.5x",
# [LEGACY]                 "active_lifts": None,
# [LEGACY]                 "has_active_lift": False,
# [LEGACY]                 "lift_status": "lookup_failed",
# [LEGACY]                 "lift_note": "IF Live lift check unavailable; defaulted to 1.5x",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         by_uid = lifts_snapshot.get("by_user_id") or {}
# [LEGACY]         by_uname = lifts_snapshot.get("by_username") or {}
# [LEGACY]         member = by_uid.get(ifuserid.lower()) if ifuserid else None
# [LEGACY]         match_via = "ifuserid" if member else None
# [LEGACY] 
# [LEGACY]         if member is None and not ifuserid and ifc_username:
# [LEGACY]             member = by_uname.get(ifc_username.lower())
# [LEGACY]             if member is not None:
# [LEGACY]                 match_via = "ifc_username"
# [LEGACY] 
# [LEGACY]         if member is not None:
# [LEGACY]             active_lifts = int(member.get("active_lifts", 0) or 0)
# [LEGACY]             has_lift = active_lifts > 0
# [LEGACY]             mult_code = FLEET_LIFT_MULTIPLIER if has_lift else FLEET_NON_LIFT_MULTIPLIER
# [LEGACY]             mult_label = "2x" if has_lift else "1.5x"
# [LEGACY]             self.logger.info(
# [LEGACY]                 "[FLEET-LIFTS] %s (discord_id=%s, pilot_id=%s, callsign=%s, ifuserid=%s, if_username=%s): matched via %s -> active_lifts=%d -> multiplier=%s (%s)",
# [LEGACY]                 pilot_label,
# [LEGACY]                 discord_id,
# [LEGACY]                 pilot_id,
# [LEGACY]                 callsign,
# [LEGACY]                 member.get("user_id") or ifuserid,
# [LEGACY]                 member.get("username"),
# [LEGACY]                 match_via,
# [LEGACY]                 active_lifts,
# [LEGACY]                 mult_label,
# [LEGACY]                 mult_code,
# [LEGACY]             )
# [LEGACY]             return {
# [LEGACY]                 "multiplier": mult_code,
# [LEGACY]                 "multiplier_label": mult_label,
# [LEGACY]                 "active_lifts": active_lifts,
# [LEGACY]                 "has_active_lift": has_lift,
# [LEGACY]                 "lift_status": "matched",
# [LEGACY]                 "lift_note": None,
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         if not ifuserid:
# [LEGACY]             self.logger.warning(
# [LEGACY]                 "[FLEET-LIFTS] %s (discord_id=%s, pilot_id=%s, callsign=%s, ifc=%s): no ifuserid linked -> defaulting to 1.5x (%s)",
# [LEGACY]                 pilot_label,
# [LEGACY]                 discord_id,
# [LEGACY]                 pilot_id,
# [LEGACY]                 callsign,
# [LEGACY]                 ifc_username,
# [LEGACY]                 FLEET_NON_LIFT_MULTIPLIER,
# [LEGACY]             )
# [LEGACY]             return {
# [LEGACY]                 "multiplier": FLEET_NON_LIFT_MULTIPLIER,
# [LEGACY]                 "multiplier_label": "1.5x",
# [LEGACY]                 "active_lifts": 0,
# [LEGACY]                 "has_active_lift": False,
# [LEGACY]                 "lift_status": "missing_ifuserid",
# [LEGACY]                 "lift_note": "No IF account linked; defaulted to 1.5x",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         self.logger.info(
# [LEGACY]             "[FLEET-LIFTS] %s (discord_id=%s, pilot_id=%s, callsign=%s, ifuserid=%s): not found in org members (%d total) -> active_lifts=0 -> multiplier=1.5x (%s)",
# [LEGACY]             pilot_label,
# [LEGACY]             discord_id,
# [LEGACY]             pilot_id,
# [LEGACY]             callsign,
# [LEGACY]             ifuserid,
# [LEGACY]             lifts_snapshot.get("total_members", 0),
# [LEGACY]             FLEET_NON_LIFT_MULTIPLIER,
# [LEGACY]         )
# [LEGACY]         return {
# [LEGACY]             "multiplier": FLEET_NON_LIFT_MULTIPLIER,
# [LEGACY]             "multiplier_label": "1.5x",
# [LEGACY]             "active_lifts": 0,
# [LEGACY]             "has_active_lift": False,
# [LEGACY]             "lift_status": "not_org_member",
# [LEGACY]             "lift_note": "Not found in IF org member list; defaulted to 1.5x",
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     @staticmethod
# [LEGACY]     def _fleet_lift_result_fields(lift_info: Dict[str, Any]) -> Dict[str, Any]:
# [LEGACY]         """Extract lift metadata fields attached to each pilot PIREP result."""
# [LEGACY]         return {
# [LEGACY]             "multiplier": lift_info["multiplier"],
# [LEGACY]             "multiplier_label": lift_info["multiplier_label"],
# [LEGACY]             "active_lifts": lift_info["active_lifts"],
# [LEGACY]             "has_active_lift": lift_info["has_active_lift"],
# [LEGACY]             "lift_status": lift_info["lift_status"],
# [LEGACY]             "lift_note": lift_info.get("lift_note"),
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     async def fetch_aircraft_completed_flights(
# [LEGACY]         self,
# [LEGACY]         if_org_aircraft_id: str,
# [LEGACY]         limit: int = 4,
# [LEGACY]         page_size: int = 10,
# [LEGACY]     ) -> Dict[str, Any]:
# [LEGACY]         """Fetch the latest completed flights for a persistent IF organization aircraft."""
# [LEGACY]         org_ac_id = str(if_org_aircraft_id or "").strip()
# [LEGACY]         if not org_ac_id:
# [LEGACY]             return {
# [LEGACY]                 "success": False,
# [LEGACY]                 "flights": [],
# [LEGACY]                 "error": "IF organization aircraft ID is unavailable for this frame.",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         manager = getattr(self.bot, "if_live_manager", None)
# [LEGACY]         if manager is None:
# [LEGACY]             return {
# [LEGACY]                 "success": False,
# [LEGACY]                 "flights": [],
# [LEGACY]                 "error": "Infinite Flight Live manager is unavailable.",
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         try:
# [LEGACY]             async with await manager.get_client(IF_LIVE_TOKEN_OWNER_ID) as client:
# [LEGACY]                 if not hasattr(client, "list_aircraft_flights"):
# [LEGACY]                     return {
# [LEGACY]                         "success": False,
# [LEGACY]                         "flights": [],
# [LEGACY]                         "error": "IF Live client does not support list_aircraft_flights.",
# [LEGACY]                     }
# [LEGACY]                 page = await client.list_aircraft_flights(
# [LEGACY]                     org_ac_id,
# [LEGACY]                     page=1,
# [LEGACY]                     page_size=max(int(limit), int(page_size)),
# [LEGACY]                 )
# [LEGACY]         except Exception as exc:
# [LEGACY]             self.logger.warning(
# [LEGACY]                 "[FLEET-FLIGHTS] Failed fetching /live/aircraft/%s/flights: %s",
# [LEGACY]                 org_ac_id,
# [LEGACY]                 exc,
# [LEGACY]             )
# [LEGACY]             return {
# [LEGACY]                 "success": False,
# [LEGACY]                 "flights": [],
# [LEGACY]                 "error": str(exc),
# [LEGACY]             }
# [LEGACY] 
# [LEGACY]         raw_items = (
# [LEGACY]             getattr(page, "items", None)
# [LEGACY]             if page is not None and not isinstance(page, dict)
# [LEGACY]             else (page or {}).get("items", [])
# [LEGACY]         ) or []
# [LEGACY] 
# [LEGACY]         completed_flights: List[Dict[str, Any]] = []
# [LEGACY]         today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
# [LEGACY] 
# [LEGACY]         for item in raw_items:
# [LEGACY]             raw_status = _flight_attr(item, "status")
# [LEGACY]             try:
# [LEGACY]                 status_int = int(raw_status) if raw_status is not None else -1
# [LEGACY]             except (TypeError, ValueError):
# [LEGACY]                 status_int = -1
# [LEGACY]             if status_int != 1:
# [LEGACY]                 continue
# [LEGACY] 
# [LEGACY]             raw_minutes = _flight_attr(
# [LEGACY]                 item,
# [LEGACY]                 "flightTimeMinutes",
# [LEGACY]                 _flight_attr(item, "flight_time_minutes", 0),
# [LEGACY]             )
# [LEGACY]             try:
# [LEGACY]                 flight_time_minutes = float(raw_minutes or 0)
# [LEGACY]             except (TypeError, ValueError):
# [LEGACY]                 flight_time_minutes = 0.0
# [LEGACY] 
# [LEGACY]             total_seconds = max(0, round(flight_time_minutes * 60))
# [LEGACY]             total_minutes = seconds_to_total_minutes(total_seconds)
# [LEGACY]             hh, mm = divmod(total_minutes, 60)
# [LEGACY] 
# [LEGACY]             dep_icao = str(
# [LEGACY]                 _flight_attr(item, "originIcao", _flight_attr(item, "origin_icao")) or ""
# [LEGACY]             ).strip().upper()
# [LEGACY]             arr_icao = str(
# [LEGACY]                 _flight_attr(item, "destinationIcao", _flight_attr(item, "destination_icao")) or ""
# [LEGACY]             ).strip().upper()
# [LEGACY] 
# [LEGACY]             actual_arrival_utc = _flight_attr(
# [LEGACY]                 item, "actualArrivalUtc", _flight_attr(item, "actual_arrival_utc")
# [LEGACY]             )
# [LEGACY]             actual_departure_utc = _flight_attr(
# [LEGACY]                 item, "actualDepartureUtc", _flight_attr(item, "actual_departure_utc")
# [LEGACY]             )
# [LEGACY]             flight_date = (
# [LEGACY]                 _parse_utc_date(actual_arrival_utc)
# [LEGACY]                 or _parse_utc_date(actual_departure_utc)
# [LEGACY]                 or today_utc
# [LEGACY]             )
# [LEGACY] 
# [LEGACY]             seen_uids = set()
# [LEGACY]             crew: List[Dict[str, Any]] = []
# [LEGACY]             raw_crew = list(
# [LEGACY]                 _flight_attr(item, "crew")
# [LEGACY]                 or _flight_attr(
# [LEGACY]                     item,
# [LEGACY]                     "pilotFlightTimes",
# [LEGACY]                     _flight_attr(item, "pilot_flight_times"),
# [LEGACY]                 )
# [LEGACY]                 or []
# [LEGACY]             )
# [LEGACY]             for member in raw_crew:
# [LEGACY]                 uid = str(
# [LEGACY]                     _flight_attr(member, "userId", _flight_attr(member, "user_id")) or ""
# [LEGACY]                 ).strip()
# [LEGACY]                 uname = str(_flight_attr(member, "username") or "").strip() or None
# [LEGACY]                 key = uid.lower() if uid else (f"name:{uname.lower()}" if uname else "")
# [LEGACY]                 if not key or key in seen_uids:
# [LEGACY]                     continue
# [LEGACY]                 seen_uids.add(key)
# [LEGACY]                 crew.append({"user_id": uid, "username": uname})
# [LEGACY] 
# [LEGACY]             completed_flights.append(
# [LEGACY]                 {
# [LEGACY]                     "flight_id": str(_flight_attr(item, "id") or "").strip(),
# [LEGACY]                     "callsign": str(_flight_attr(item, "callsign") or "").strip(),
# [LEGACY]                     "departure": dep_icao,
# [LEGACY]                     "arrival": arr_icao,
# [LEGACY]                     "actual_departure_utc": actual_departure_utc,
# [LEGACY]                     "actual_arrival_utc": actual_arrival_utc,
# [LEGACY]                     "flight_date": flight_date,
# [LEGACY]                     "flight_time_minutes": flight_time_minutes,
# [LEGACY]                     "total_seconds": total_seconds,
# [LEGACY]                     "total_minutes": total_minutes,
# [LEGACY]                     "duration": f"{hh:02d}:{mm:02d}",
# [LEGACY]                     "crew": crew,
# [LEGACY]                 }
# [LEGACY]             )
# [LEGACY]             if len(completed_flights) >= limit:
# [LEGACY]                 break
# [LEGACY] 
# [LEGACY]         return {"success": True, "flights": completed_flights, "error": None}
# [LEGACY] 
# [LEGACY]     async def resolve_pilots_from_if_crew(self, crew: List[Dict[str, Any]]) -> Dict[str, Any]:
# [LEGACY]         """Resolve active VA pilot records from IF crew userIds."""
# [LEGACY]         pilots_model = getattr(self.bot, "pilots_model", None)
# [LEGACY]         matched_pilots: List[Dict[str, Any]] = []
# [LEGACY]         unmatched_crew: List[Dict[str, Any]] = []
# [LEGACY]         seen_discord_ids = set()
# [LEGACY] 
# [LEGACY]         for member in crew or []:
# [LEGACY]             uid = str(_flight_attr(member, "user_id", _flight_attr(member, "userId")) or "").strip()
# [LEGACY]             uname = _flight_attr(member, "username")
# [LEGACY]             row = None
# [LEGACY]             if uid and pilots_model is not None:
# [LEGACY]                 if hasattr(pilots_model, "get_active_pilot_by_ifuserid"):
# [LEGACY]                     row = await pilots_model.get_active_pilot_by_ifuserid(uid)
# [LEGACY]                 elif hasattr(pilots_model, "get_pilot_by_ifuserid"):
# [LEGACY]                     row = await pilots_model.get_pilot_by_ifuserid(uid)
# [LEGACY] 
# [LEGACY]             discord_id = None
# [LEGACY]             if row and row.get("discordid"):
# [LEGACY]                 try:
# [LEGACY]                     discord_id = int(str(row["discordid"]).strip())
# [LEGACY]                 except (TypeError, ValueError):
# [LEGACY]                     discord_id = None
# [LEGACY] 
# [LEGACY]             if discord_id is not None and discord_id not in seen_discord_ids:
# [LEGACY]                 seen_discord_ids.add(discord_id)
# [LEGACY]                 display_label = (
# [LEGACY]                     row.get("callsign")
# [LEGACY]                     or row.get("name")
# [LEGACY]                     or uname
# [LEGACY]                     or f"User {discord_id}"
# [LEGACY]                 )
# [LEGACY]                 matched_pilots.append(
# [LEGACY]                     {
# [LEGACY]                         "discord_id": discord_id,
# [LEGACY]                         "pilot_id": row.get("id"),
# [LEGACY]                         "callsign": row.get("callsign"),
# [LEGACY]                         "name": row.get("name"),
# [LEGACY]                         "display_name": str(display_label),
# [LEGACY]                         "if_user_id": uid,
# [LEGACY]                         "if_username": uname,
# [LEGACY]                     }
# [LEGACY]                 )
# [LEGACY]             else:
# [LEGACY]                 reason = "unlinked_ifuserid" if not row else "missing_discord_id"
# [LEGACY]                 unmatched_crew.append(
# [LEGACY]                     {
# [LEGACY]                         "user_id": uid,
# [LEGACY]                         "username": uname or (uid[:8] if uid else "Unknown"),
# [LEGACY]                         "reason": reason,
# [LEGACY]                     }
# [LEGACY]                 )
# [LEGACY] 
# [LEGACY]         return {
# [LEGACY]             "matched_pilots": matched_pilots,
# [LEGACY]             "pilot1": matched_pilots[0] if len(matched_pilots) >= 1 else None,
# [LEGACY]             "pilot2": matched_pilots[1] if len(matched_pilots) >= 2 else None,
# [LEGACY]             "unmatched_crew": unmatched_crew,
# [LEGACY]         }
# [LEGACY] 
# [LEGACY]     async def submit_fleet_pirep(
# [LEGACY]         self, 
# [LEGACY]         pilot1_discord_id: int, 
# [LEGACY]         pilot2_discord_id: int,
# [LEGACY]         frame_data: dict,
# [LEGACY]         dep_icao: str, 
# [LEGACY]         arr_icao: str, 
# [LEGACY]         total_duration_hours: int = 0,
# [LEGACY]         total_duration_minutes: int = 0,
# [LEGACY]         pilot1_name: str = None,
# [LEGACY]         pilot2_name: str = None,
# [LEGACY]         multiplier: Optional[str] = None,
# [LEGACY]         pilot1_multiplier: Optional[str] = None,
# [LEGACY]         pilot2_multiplier: Optional[str] = None,
# [LEGACY]         flight_date: Optional[str] = None,
# [LEGACY]         total_seconds: Optional[int] = None,
# [LEGACY]     ) -> Dict:
# [LEGACY]         """
# [LEGACY]         Submits dual-pilot PIREP with 50/50 hour split.
# [LEGACY]         
# [LEGACY]         Args:
# [LEGACY]             pilot1_discord_id: Discord ID of Pilot 1
# [LEGACY]             pilot2_discord_id: Discord ID of Pilot 2 (can be None for single pilot)
# [LEGACY]             frame_data: Frame info from fleet_frames.json (contains icao and livery)
# [LEGACY]             dep_icao: Departure airport ICAO
# [LEGACY]             arr_icao: Arrival airport ICAO
# [LEGACY]             total_duration_hours: Total flight hours
# [LEGACY]             total_duration_minutes: Total flight minutes
# [LEGACY]             pilot1_name: Discord display name of Pilot 1 (fallback if DB name is None)
# [LEGACY]             pilot2_name: Discord display name of Pilot 2 (fallback if DB name is None)
# [LEGACY]             multiplier: Optional shared multiplier override ("150000" or "200000"). When omitted, resolves per pilot via IF activeLifts.
# [LEGACY]             pilot1_multiplier: Optional multiplier override for Pilot 1 only.
# [LEGACY]             pilot2_multiplier: Optional multiplier override for Pilot 2 only.
# [LEGACY]         
# [LEGACY]         Returns:
# [LEGACY]             Dict with success status and results
# [LEGACY]         """
# [LEGACY]         result = {
# [LEGACY]             'success': False,
# [LEGACY]             'pilot1_result': None,
# [LEGACY]             'pilot2_result': None,
# [LEGACY]             'error': None
# [LEGACY]         }
# [LEGACY]         
# [LEGACY]         # Hardcoded aircraft_id = 11; per-pilot multipliers default to cached IF org activeLifts detection
# [LEGACY]         aircraft_id = 11
# [LEGACY]         p1_override = (
# [LEGACY]             str(pilot1_multiplier).strip()
# [LEGACY]             if pilot1_multiplier is not None and str(pilot1_multiplier).strip()
# [LEGACY]             else (str(multiplier).strip() if multiplier is not None and str(multiplier).strip() else None)
# [LEGACY]         )
# [LEGACY]         p2_override = (
# [LEGACY]             str(pilot2_multiplier).strip()
# [LEGACY]             if pilot2_multiplier is not None and str(pilot2_multiplier).strip()
# [LEGACY]             else (str(multiplier).strip() if multiplier is not None and str(multiplier).strip() else None)
# [LEGACY]         )
# [LEGACY]         result['lift_lookup_warning'] = None
# [LEGACY]         
# [LEGACY]         # Calculate duration string
# [LEGACY]         effective_date = _normalize_flight_date(flight_date) or datetime.now().strftime("%Y-%m-%d")
# [LEGACY]         if total_seconds is not None:
# [LEGACY]             total_minutes = seconds_to_total_minutes(total_seconds)
# [LEGACY]         else:
# [LEGACY]             total_minutes = (int(total_duration_hours or 0) * 60) + int(total_duration_minutes or 0)
# [LEGACY]         
# [LEGACY]         # Determine split
# [LEGACY]         if pilot2_discord_id:
# [LEGACY]             # 50/50 split
# [LEGACY]             split_minutes = total_minutes // 2
# [LEGACY]             pilot1_hours = split_minutes // 60
# [LEGACY]             pilot1_minutes = split_minutes % 60
# [LEGACY]             pilot2_hours = split_minutes // 60
# [LEGACY]             pilot2_minutes = split_minutes % 60
# [LEGACY]             
# [LEGACY]             # Handle odd minute remainder - add to pilot 1
# [LEGACY]             if total_minutes % 2 == 1:
# [LEGACY]                 pilot1_minutes += 1
# [LEGACY]                 if pilot1_minutes >= 60:
# [LEGACY]                     pilot1_hours += 1
# [LEGACY]                     pilot1_minutes -= 60
# [LEGACY]         else:
# [LEGACY]             # Full duration for pilot 1 only
# [LEGACY]             pilot1_hours, pilot1_minutes = divmod(max(0, total_minutes), 60)
# [LEGACY]             # Single pilot receives full total_minutes
# [LEGACY]             pilot2_hours = 0
# [LEGACY]             pilot2_minutes = 0
# [LEGACY]         
# [LEGACY]         # Get frame name (becomes flight number)
# [LEGACY]         frame_name = frame_data.get('name')
# [LEGACY]         
# [LEGACY]         # Use hardcoded aircraft_id = 11 for all fleet PIREPs
# [LEGACY]         # Resolve per-pilot multipliers from 15-minute cached IF org activeLifts (1.5x / 2x)
# [LEGACY]         
# [LEGACY]         # Get Pilot 1 data
# [LEGACY]         pilot1_data = await self.bot.pilots_model.get_pilot_by_discord_id(str(pilot1_discord_id))
# [LEGACY]         if not pilot1_data:
# [LEGACY]             result['error'] = "Pilot 1 not found in database. Please link their account."
# [LEGACY]             return result
# [LEGACY]         
# [LEGACY]         # Submit PIREP for Pilot 1
# [LEGACY]         lifts_snapshot = None
# [LEGACY]         if p1_override is None or (pilot2_discord_id and p2_override is None):
# [LEGACY]             lifts_snapshot = await self._get_org_lifts_cache()
# [LEGACY]             if not lifts_snapshot.get("success") and lifts_snapshot.get("error"):
# [LEGACY]                 result["lift_lookup_warning"] = lifts_snapshot["error"]
# [LEGACY] 
# [LEGACY]         p1_lift = await self._resolve_pilot_lift_multiplier(
# [LEGACY]             pilot1_data,
# [LEGACY]             pilot1_discord_id,
# [LEGACY]             "Pilot 1",
# [LEGACY]             lifts_snapshot,
# [LEGACY]             explicit_multiplier=p1_override,
# [LEGACY]         )
# [LEGACY] 
# [LEGACY]         # Submit PIREP for Pilot 1
# [LEGACY]         pilot1_duration = f"{pilot1_hours:02d}:{pilot1_minutes:02d}"
# [LEGACY]         try:
# [LEGACY]             pilot1_response = await self.bot.cc_api_manager.submit_pirep(
# [LEGACY]                 pilot_id=pilot1_data['id'],
# [LEGACY]                 flight_num=frame_name or 'FLEET',
# [LEGACY]                 departure=dep_icao,
# [LEGACY]                 arrival=arr_icao,
# [LEGACY]                 flight_time=pilot1_duration,
# [LEGACY]                 date=effective_date,
# [LEGACY]                 aircraft_id=aircraft_id,  # Always 11
# [LEGACY]                 fuel_used=0,
# [LEGACY]                 multiplier=p1_lift["multiplier"]
# [LEGACY]             )
# [LEGACY]             result['pilot1_result'] = {
# [LEGACY]                 'success': pilot1_response and pilot1_response.get('status') == 0,
# [LEGACY]                 'pilot_name': pilot1_name,  # Always use Discord name
# [LEGACY]                 'duration': pilot1_duration,
# [LEGACY]                 'response': pilot1_response,
# [LEGACY]                 **self._fleet_lift_result_fields(p1_lift)
# [LEGACY]             }
# [LEGACY]         except Exception as e:
# [LEGACY]             self.logger.error(f"Error submitting PIREP for Pilot 1: {e}")
# [LEGACY]             result['pilot1_result'] = {
# [LEGACY]                 'success': False,
# [LEGACY]                 'pilot_name': pilot1_name or "Unknown",
# [LEGACY]                 **self._fleet_lift_result_fields(p1_lift),
# [LEGACY]                 'duration': pilot1_duration,
# [LEGACY]                 'error': str(e)
# [LEGACY]             }
# [LEGACY]         
# [LEGACY]         # Submit PIREP for Pilot 2 if provided
# [LEGACY]         if pilot2_discord_id:
# [LEGACY]             pilot2_data = await self.bot.pilots_model.get_pilot_by_discord_id(str(pilot2_discord_id))
# [LEGACY]             if not pilot2_data:
# [LEGACY]                 result['pilot2_result'] = {
# [LEGACY]                     'success': False,
# [LEGACY]                     'pilot_name': pilot2_name or "Unknown",
# [LEGACY]                     'error': "Pilot 2 not found in database"
# [LEGACY]                 }
# [LEGACY]             else:
# [LEGACY]                 p2_lift = await self._resolve_pilot_lift_multiplier(
# [LEGACY]                     pilot2_data,
# [LEGACY]                     pilot2_discord_id,
# [LEGACY]                     "Pilot 2",
# [LEGACY]                     lifts_snapshot,
# [LEGACY]                     explicit_multiplier=p2_override,
# [LEGACY]                 )
# [LEGACY]                 pilot2_duration = f"{pilot2_hours:02d}:{pilot2_minutes:02d}"
# [LEGACY]                 try:
# [LEGACY]                     pilot2_response = await self.bot.cc_api_manager.submit_pirep(
# [LEGACY]                         pilot_id=pilot2_data['id'],
# [LEGACY]                         flight_num=frame_name or 'FLEET',
# [LEGACY]                         departure=dep_icao,
# [LEGACY]                         arrival=arr_icao,
# [LEGACY]                         flight_time=pilot2_duration,
# [LEGACY]                         date=effective_date,
# [LEGACY]                         aircraft_id=aircraft_id,  # Always 11
# [LEGACY]                         fuel_used=0,
# [LEGACY]                         multiplier=p2_lift["multiplier"]
# [LEGACY]                     )
# [LEGACY]                     result['pilot2_result'] = {
# [LEGACY]                         'success': pilot2_response and pilot2_response.get('status') == 0,
# [LEGACY]                         'pilot_name': pilot2_name,  # Always use Discord name
# [LEGACY]                         'duration': pilot2_duration,
# [LEGACY]                         'response': pilot2_response,
# [LEGACY]                         **self._fleet_lift_result_fields(p2_lift)
# [LEGACY]                     }
# [LEGACY]                 except Exception as e:
# [LEGACY]                     self.logger.error(f"Error submitting PIREP for Pilot 2: {e}")
# [LEGACY]                     result['pilot2_result'] = {
# [LEGACY]                         'success': False,
# [LEGACY]                         'pilot_name': pilot2_name or "Unknown",
# [LEGACY]                         **self._fleet_lift_result_fields(p2_lift),
# [LEGACY]                         'duration': pilot2_duration,
# [LEGACY]                         'error': str(e)
# [LEGACY]                     }
# [LEGACY]         
# [LEGACY]         # Determine overall success
# [LEGACY]         result['success'] = result['pilot1_result'] and result['pilot1_result'].get('success', False)
# [LEGACY]         
# [LEGACY]         return result
# [LEGACY] 
# [LEGACY]     # ================================================================================
# [LEGACY]     # ASCARIS PIREP FILING METHODS
# [LEGACY]     # ================================================================================
# [LEGACY] 
# [LEGACY]     async def fetch_if_flights(self, discord_id: int, limit: int = 4) -> Dict:
# [LEGACY]         """
# [LEGACY]         Fetch recent flights from Infinite Flight API for a pilot.
# [LEGACY]         
# [LEGACY]         Args:
# [LEGACY]             discord_id: Discord user ID
# [LEGACY]             limit: Number of flights to fetch (default 4)
# [LEGACY]             
# [LEGACY]         Returns:
# [LEGACY]             {
# [LEGACY]                 'success': True/False,
# [LEGACY]                 'pilot_data': {...},
# [LEGACY]                 'flights': [...],
# [LEGACY]                 'error': 'error message if failed'
# [LEGACY]             }
# [LEGACY]         """
# [LEGACY]         self.logger.info(f"[ASCARIS] fetch_if_flights called for discord_id={discord_id}, limit={limit}")
# [LEGACY]         
# [LEGACY]         result = {
# [LEGACY]             'success': False,
# [LEGACY]             'pilot_data': None,
# [LEGACY]             'flights': [],
# [LEGACY]             'error': None
# [LEGACY]         }
# [LEGACY]         
# [LEGACY]         # 1. Get pilot by Discord ID
# [LEGACY]         self.logger.info(f"[ASCARIS] Looking up pilot by discord_id={discord_id}")
# [LEGACY]         pilot_data = await self.bot.pilots_model.get_pilot_by_discord_id(str(discord_id))
# [LEGACY]         
# [LEGACY]         if not pilot_data:
# [LEGACY]             self.logger.warning(f"[ASCARIS] Pilot not found for discord_id={discord_id}")
# [LEGACY]             result['error'] = "Pilot not found. Please link your account first."
# [LEGACY]             return result
# [LEGACY]         
# [LEGACY]         self.logger.info(f"[ASCARIS] Pilot found: id={pilot_data.get('id')}, callsign={pilot_data.get('callsign')}")
# [LEGACY]         
# [LEGACY]         # 2. Check if user has IF user ID
# [LEGACY]         ifuserid = pilot_data.get('ifuserid')
# [LEGACY]         if not ifuserid:
# [LEGACY]             self.logger.warning(f"[ASCARIS] No IF user ID linked for pilot_id={pilot_data.get('id')}")
# [LEGACY]             # Try to resolve it using the IFC username from pilot_data
# [LEGACY]             ifc_url = pilot_data.get('ifc')
# [LEGACY]             if ifc_url:
# [LEGACY]                 import re
# [LEGACY]                 username_match = re.search(r'/u/([^/]+)', ifc_url)
# [LEGACY]                 if username_match:
# [LEGACY]                     ifc_username = username_match.group(1)
# [LEGACY]                     self.logger.info(f"[ASCARIS] Missing ifuserid. Attempting to resolve via IFC username: {ifc_username}")
# [LEGACY]                     try:
# [LEGACY]                         user_data = await self.bot.if_api_manager.get_user_by_ifc_username(ifc_username)
# [LEGACY]                         if user_data and user_data.get('result'):
# [LEGACY]                             resolved_id = user_data['result'].get('userId')
# [LEGACY]                             if resolved_id:
# [LEGACY]                                 self.logger.info(f"[ASCARIS] Successfully resolved ifuserid ({resolved_id}) for {ifc_username}. Updating DB.")
# [LEGACY]                                 await self.bot.pilots_model.update_ifuserid_by_ifc_username(ifc_username, resolved_id)
# [LEGACY]                                 ifuserid = resolved_id
# [LEGACY]                                 pilot_data['ifuserid'] = resolved_id  # Update local dict too
# [LEGACY]                     except Exception as e:
# [LEGACY]                         self.logger.error(f"[ASCARIS] Error resolving ifuserid from IFC username: {e}")
# [LEGACY]             
# [LEGACY]             if not ifuserid:
# [LEGACY]                 result['error'] = "No Infinite Flight account linked. Please link your IF account first."
# [LEGACY]                 return result
# [LEGACY]         
# [LEGACY]         self.logger.info(f"[ASCARIS] IF user ID found: {ifuserid}")
# [LEGACY]         
# [LEGACY]         # 3. Fetch flights from IF API (all time, not just last 72 hours)
# [LEGACY]         try:
# [LEGACY]             self.logger.info(f"[ASCARIS] Fetching up to {limit} flights from IF API for user_id={ifuserid}")
# [LEGACY]             flights_data = await self.bot.if_api_manager.get_last_user_flights(ifuserid, limit=limit)
# [LEGACY]             
# [LEGACY]             self.logger.info(f"[ASCARIS] IF API response received: {type(flights_data)}")
# [LEGACY]             
# [LEGACY]             flights = []
# [LEGACY]             if isinstance(flights_data, list):
# [LEGACY]                 self.logger.info(f"[ASCARIS] Processing {len(flights_data)} flights from API manager")
# [LEGACY]                 
# [LEGACY]                 for i, flight in enumerate(flights_data): # flights_data is already processed
# [LEGACY]                     duration_minutes = flight.get('duration_minutes', 0) or 0
# [LEGACY]                     duration_seconds = int(duration_minutes * 60)
# [LEGACY]                     hours = int(duration_minutes // 60)
# [LEGACY]                     minutes = int(duration_minutes % 60)
# [LEGACY]                     duration_str = f"{hours:02d}:{minutes:02d}"
# [LEGACY]                     
# [LEGACY]                     created_str = flight.get('created', '')
# [LEGACY]                     flight_date = created_str[:10] if created_str else datetime.now().strftime('%Y-%m-%d')
# [LEGACY]                     
# [LEGACY]                     flight_entry = {
# [LEGACY]                         'if_flight_id': flight.get('if_flight_id'),
# [LEGACY]                         'departure': flight.get('departure'),
# [LEGACY]                         'arrival': flight.get('arrival'),
# [LEGACY]                         'aircraft_id': flight.get('aircraft_id'),
# [LEGACY]                         'livery_id': flight.get('livery_id'),
# [LEGACY]                         'duration_seconds': duration_seconds,
# [LEGACY]                         'duration': duration_str,
# [LEGACY]                         'date': flight_date
# [LEGACY]                     }
# [LEGACY]                     flights.append(flight_entry)
# [LEGACY]                     self.logger.info(f"[ASCARIS] Flight {i+1}: {flight_entry['departure']}→{flight_entry['arrival']}, aircraft={flight_entry['aircraft_id'][:20]}..., livery={flight_entry['livery_id'][:20] if flight_entry['livery_id'] else 'None'}...")
# [LEGACY] 
# [LEGACY]             result['success'] = True
# [LEGACY]             result['pilot_data'] = pilot_data
# [LEGACY]             result['flights'] = flights
# [LEGACY]             self.logger.info(f"[ASCARIS] Successfully processed {len(flights)} flights")
# [LEGACY]             
# [LEGACY]         except Exception as e:
# [LEGACY]             self.logger.error(f"[ASCARIS] Error fetching IF flights: {e}", exc_info=True)
# [LEGACY]             result['error'] = f"Failed to fetch flights from Infinite Flight: {str(e)}"
# [LEGACY]         
# [LEGACY]         return result
# [LEGACY] 
# [LEGACY]     async def process_flight(self, pilot_id: int, flight_data: Dict) -> Dict:
# [LEGACY]         """
# [LEGACY]         Process a single flight - match aircraft, check rank, validate route.
# [LEGACY]         
# [LEGACY]         Args:
# [LEGACY]             pilot_id: Pilot's database ID
# [LEGACY]             flight_data: Flight data from IF API
# [LEGACY]             
# [LEGACY]         Returns:
# [LEGACY]             {
# [LEGACY]                 'success': True/False,
# [LEGACY]                 'aircraft_data': {...},
# [LEGACY]                 'route_data': {...},
# [LEGACY]                 'rank_check': {...},
# [LEGACY]                 'pirep_data': {...},
# [LEGACY]                 'error': 'error message if failed'
# [LEGACY]             }
# [LEGACY]         """
# [LEGACY]         self.logger.info(f"[ASCARIS] process_flight called for pilot_id={pilot_id}")
# [LEGACY]         self.logger.info(f"[ASCARIS] Flight data: dep={flight_data.get('departure')}, arr={flight_data.get('arrival')}, aircraft_id={flight_data.get('aircraft_id', '')[:30]}..., livery_id={flight_data.get('livery_id', '')[:30] if flight_data.get('livery_id') else 'None'}...")
# [LEGACY]         
# [LEGACY]         result = {
# [LEGACY]             'success': False,
# [LEGACY]             'aircraft_data': None,
# [LEGACY]             'route_data': None,
# [LEGACY]             'rank_check': None,
# [LEGACY]             'pirep_data': None,
# [LEGACY]             'error': None
# [LEGACY]         }
# [LEGACY]         
# [LEGACY]         # 1. Match aircraft (IF aircraft + livery → CC aircraft)
# [LEGACY]         self.logger.info(f"[ASCARIS] Step 1: Matching aircraft...")
# [LEGACY]         aircraft = await self.bot.aircraft_model.get_aircraft_by_if_ids_fallback(
# [LEGACY]             flight_data.get('aircraft_id', ''),
# [LEGACY]             flight_data.get('livery_id', '')
# [LEGACY]         )
# [LEGACY]         
# [LEGACY]         if not aircraft:
# [LEGACY]             self.logger.error(f"[ASCARIS] Aircraft not found in VA database for IF aircraft_id={flight_data.get('aircraft_id')}")
# [LEGACY]             result['error'] = "Aircraft not found in VA database."
# [LEGACY]             return result
# [LEGACY]         
# [LEGACY]         self.logger.info(f"[ASCARIS] Aircraft matched: CC aircraft_id={aircraft.get('id')}, name={aircraft.get('name')}, livery={aircraft.get('liveryname')}")
# [LEGACY]         result['aircraft_data'] = aircraft
# [LEGACY]         
# [LEGACY]         # 2. Check rank requirement
# [LEGACY]         self.logger.info(f"[ASCARIS] Step 2: Checking rank requirement for pilot_id={pilot_id} and aircraft_id={aircraft.get('id')}")
# [LEGACY]         rank_check = await self.bot.rank_model.can_pilot_fly_aircraft(pilot_id, aircraft['id'])
# [LEGACY]         self.logger.info(f"[ASCARIS] Rank check result: can_fly={rank_check.get('can_fly')}, message={rank_check.get('message')}")
# [LEGACY]         result['rank_check'] = rank_check
# [LEGACY]         
# [LEGACY]         if not rank_check.get('can_fly'):
# [LEGACY]             self.logger.warning(f"[ASCARIS] Rank check failed: {rank_check.get('message')}")
# [LEGACY]         
# [LEGACY]         # 3. Validate route
# [LEGACY]         dep = flight_data.get('departure', '')
# [LEGACY]         arr = flight_data.get('arrival', '')
# [LEGACY]         
# [LEGACY]         self.logger.info(f"[ASCARIS] Step 3: Validating route {dep} → {arr}")
# [LEGACY]         route_data = await self.bot.routes_model.find_route_by_icao(dep, arr)
# [LEGACY]         
# [LEGACY]         if route_data:
# [LEGACY]             self.logger.info(f"[ASCARIS] Route found: fltnum={route_data.get('fltnum')}, duration={route_data.get('duration')}")
# [LEGACY]         else:
# [LEGACY]             self.logger.warning(f"[ASCARIS] Route NOT found in database for {dep} → {arr}")
# [LEGACY]         
# [LEGACY]         result['route_data'] = route_data
# [LEGACY]         
# [LEGACY]         # 4. Build PIREP data
# [LEGACY]         flight_num = route_data.get('fltnum', '').split(',')[0] if route_data else ''
# [LEGACY]         
# [LEGACY]         self.logger.info(f"[ASCARIS] Step 4: Building PIREP data")
# [LEGACY]         result['pirep_data'] = {
# [LEGACY]             'departure': dep,
# [LEGACY]             'arrival': arr,
# [LEGACY]             'duration': flight_data.get('duration', '00:00'),
# [LEGACY]             'duration_seconds': flight_data.get('duration_seconds', 0),
# [LEGACY]             'date': flight_data.get('date', datetime.now().strftime('%Y-%m-%d')),
# [LEGACY]             'aircraft_id': aircraft['id'],  # CC aircraft ID
# [LEGACY]             'aircraft_name': aircraft.get('name', ''),
# [LEGACY]             'livery': aircraft.get('liveryname', ''),
# [LEGACY]             'route_found': route_data is not None,
# [LEGACY]             'flight_num': flight_num
# [LEGACY]         }
# [LEGACY]         
# [LEGACY]         self.logger.info(f"[ASCARIS] PIREP data built: flight_num={flight_num}, aircraft_id={aircraft['id']}, route_found={route_data is not None}")
# [LEGACY]         
# [LEGACY]         result['success'] = True
# [LEGACY]         return result
# [LEGACY] 
# [LEGACY]     async def auto_process_flight(self, pilot_id: int, flight_data: Dict) -> Dict:
# [LEGACY]         """
# [LEGACY]         Automatically determines the flight type and processes the flight
# [LEGACY]         using a waterfall logic: CC Route -> OWD Route -> Event/Manual.
# [LEGACY]         """
# [LEGACY]         dep = flight_data.get('departure', '')
# [LEGACY]         arr = flight_data.get('arrival', '')
# [LEGACY]         self.logger.info(f"[ASCARIS-AUTO] Starting auto-detection for {dep} -> {arr}")
# [LEGACY] 
# [LEGACY]         # 1. Check for Normal CC Route
# [LEGACY]         self.logger.info("[ASCARIS-AUTO] -> Checking for CC Route...")
# [LEGACY]         # Find any route for the airport pair first. Aircraft validity is handled inside process_flight_by_type.
# [LEGACY]         all_cc_routes = await self.bot.routes_model.find_all_routes_with_exact_aircraft_by_icao(dep, arr)
# [LEGACY]         if all_cc_routes:
# [LEGACY]             self.logger.info(f"[ASCARIS-AUTO] -> CC Route found. Processing as 'normal'.")
# [LEGACY]             return await self.process_flight_by_type(pilot_id, flight_data, 'normal')
# [LEGACY] 
# [LEGACY]         # 2. Check for One World Route
# [LEGACY]         self.logger.info("[ASCARIS-AUTO] -> CC Route check failed. Checking for OWD Route...")
# [LEGACY]         pilot_rank = await self.bot.rank_model.get_pilot_rank(pilot_id)
# [LEGACY]         if self._has_owd_rank(pilot_rank):
# [LEGACY]             self.logger.info("[ASCARIS-AUTO] -> Pilot has OWD rank. Searching OWD routes.")
# [LEGACY]             if hasattr(self.bot, 'owd_route_model'):
# [LEGACY]                 owd_route = await self.bot.owd_route_model.find_route_by_icao(dep, arr)
# [LEGACY]                 if owd_route:
# [LEGACY]                     self.logger.info("[ASCARIS-AUTO] -> OWD Route found. Processing as 'oneworld'.")
# [LEGACY]                     return await self.process_flight_by_type(pilot_id, flight_data, 'oneworld')
# [LEGACY]         else:
# [LEGACY]             self.logger.info("[ASCARIS-AUTO] -> Pilot does not have OWD rank. Skipping OWD check.")
# [LEGACY] 
# [LEGACY] 
# [LEGACY]         # 3. Fallback to Event/Manual
# [LEGACY]         self.logger.info("[ASCARIS-AUTO] -> All checks failed. Falling back to 'event' type.")
# [LEGACY]         return await self.process_flight_by_type(pilot_id, flight_data, 'event')
# [LEGACY] 
# [LEGACY] 
# [LEGACY]     async def _has_owd_rank(self, pilot_rank: dict) -> bool:
# [LEGACY]         """
# [LEGACY]         Check if pilot has OneWorld rank or higher.
# [LEGACY]         
# [LEGACY]         Args:
# [LEGACY]             pilot_rank: Dictionary containing rank info from get_pilot_rank
# [LEGACY]             
# [LEGACY]         Returns:
# [LEGACY]             True if pilot has OWD rank, False otherwise
# [LEGACY]         """
# [LEGACY]         if not pilot_rank:
# [LEGACY]             return False
# [LEGACY]         
# [LEGACY]         rank_name = pilot_rank.get('name', '').lower()
# [LEGACY]         # Check for OneWorld or higher ranks
# [LEGACY]         owd_ranks = ['oneworld', 'one world', 'discover']
# [LEGACY]         
# [LEGACY]         # Also check rank level/id - assuming higher IDs = higher ranks
# [LEGACY]         rank_id = pilot_rank.get('id', 0)
# [LEGACY]         
# [LEGACY]         return rank_name in owd_ranks or rank_id >= 5  # Adjust threshold as needed
# [LEGACY] 
# [LEGACY]     async def process_flight_by_type(
# [LEGACY]         self, 
# [LEGACY]         pilot_id: int, 
# [LEGACY]         flight_data: Dict,
# [LEGACY]         flight_type: str,
# [LEGACY]         selected_aircraft_id: int = None
# [LEGACY]     ) -> Dict:
# [LEGACY]         """
# [LEGACY]         Process a single flight based on flight type (normal, oneworld, event).
# [LEGACY]         
# [LEGACY]         Args:
# [LEGACY]             pilot_id: Pilot's database ID
# [LEGACY]             flight_data: Flight data from IF API
# [LEGACY]             flight_type: 'normal' | 'oneworld' | 'event'
# [LEGACY]             selected_aircraft_id: Aircraft ID selected from dropdown (optional)
# [LEGACY]             
# [LEGACY]         Returns:
# [LEGACY]             {
# [LEGACY]                 'success': True/False,
# [LEGACY]                 'aircraft_data': {...},
# [LEGACY]                 'route_data': {...},
# [LEGACY]                 'rank_check': {...},
# [LEGACY]                 'pirep_data': {...},
# [LEGACY]                 'error': 'error message if failed'
# [LEGACY]             }
# [LEGACY]         """
# [LEGACY]         self.logger.info(f"[ASCARIS] process_flight_by_type called for pilot_id={pilot_id}, flight_type={flight_type}")
# [LEGACY]         
# [LEGACY]         result = {
# [LEGACY]             'success': False,
# [LEGACY]             'aircraft_data': None,
# [LEGACY]             'route_data': None,
# [LEGACY]             'rank_check': None,
# [LEGACY]             'pirep_data': None,
# [LEGACY]             'flight_type': flight_type,
# [LEGACY]             'error': None
# [LEGACY]         }
# [LEGACY]         
# [LEGACY]         dep = flight_data.get('departure', '')
# [LEGACY]         arr = flight_data.get('arrival', '')
# [LEGACY]         
# [LEGACY]         if flight_type == 'oneworld':
# [LEGACY]             # ONE WORLD: Check rank first, then search OWD routes only
# [LEGACY]             self.logger.info(f"[ASCARIS] Processing as One World flight")
# [LEGACY]             
# [LEGACY]             # 1. Check pilot rank for OWD access
# [LEGACY]             pilot_rank = await self.bot.rank_model.get_pilot_rank(pilot_id)
# [LEGACY]             if not self._has_owd_rank(pilot_rank):
# [LEGACY]                 self.logger.warning(f"[ASCARIS] Pilot does not have OneWorld rank")
# [LEGACY]                 result['error'] = "You need OneWorld rank or higher to file OWD flights."
# [LEGACY]                 return result
# [LEGACY]             
# [LEGACY]             # 2. Get aircraft data for ID 78 (fixed for OWD)
# [LEGACY]             self.logger.info(f"[ASCARIS] Getting aircraft ID 78 for OWD")
# [LEGACY]             aircraft = await self.bot.aircraft_model.get_aircraft_by_id(78)
# [LEGACY]             if not aircraft:
# [LEGACY]                 self.logger.error(f"[ASCARIS] One World aircraft (ID: 78) not found in database")
# [LEGACY]                 result['error'] = "One World aircraft (ID: 78) not found in database."
# [LEGACY]                 return result
# [LEGACY]             
# [LEGACY]             result['aircraft_data'] = aircraft
# [LEGACY]             
# [LEGACY]             # 3. Search OWD routes ONLY
# [LEGACY]             self.logger.info(f"[ASCARIS] Searching OWD route for {dep} → {arr}")
# [LEGACY]             if hasattr(self.bot, 'owd_route_model'):
# [LEGACY]                 route_data = await self.bot.owd_route_model.find_route_by_icao(dep, arr)
# [LEGACY]             else:
# [LEGACY]                 self.logger.error(f"[ASCARIS] owd_route_model not available")
# [LEGACY]                 route_data = None
# [LEGACY]             
# [LEGACY]             if not route_data:
# [LEGACY]                 self.logger.warning(f"[ASCARIS] OWD route NOT found for {dep} → {arr}")
# [LEGACY]                 result['error'] = f"One World route not found for {dep} → {arr}."
# [LEGACY]                 return result
# [LEGACY]             
# [LEGACY]             self.logger.info(f"[ASCARIS] OWD route found: {route_data}")
# [LEGACY]             result['route_data'] = route_data
# [LEGACY]             
# [LEGACY]             # 4. Build PIREP data with fixed aircraft_id = 78
# [LEGACY]             flight_num = route_data.get('flight_number', '')
# [LEGACY]             
# [LEGACY]             result['rank_check'] = {'can_fly': True, 'message': 'OneWorld rank verified'}
# [LEGACY]             result['pirep_data'] = {
# [LEGACY]                 'departure': dep,
# [LEGACY]                 'arrival': arr,
# [LEGACY]                 'aircraft_id': 78,  # Fixed for OWD
# [LEGACY]                 'aircraft_name': aircraft.get('name', ''),
# [LEGACY]                 'livery': aircraft.get('liveryname', ''),
# [LEGACY]                 'flight_num': flight_num,
# [LEGACY]                 'duration': flight_data.get('duration', '00:00'),
# [LEGACY]                 'duration_seconds': flight_data.get('duration_seconds', 0),
# [LEGACY]                 'date': flight_data.get('date', datetime.now().strftime('%Y-%m-%d')),
# [LEGACY]                 'route_found': True,
# [LEGACY]                 'is_owd': True
# [LEGACY]             }
# [LEGACY]             result['flight_type'] = 'oneworld'
# [LEGACY]             
# [LEGACY]             result['success'] = True
# [LEGACY]             return result
# [LEGACY]         
# [LEGACY]         elif flight_type == 'event':
# [LEGACY]             # EVENTS: Skip all searches, go to manual entry with aircraft_id=11
# [LEGACY]             self.logger.info(f"[ASCARIS] Processing as Event flight")
# [LEGACY]             
# [LEGACY]             # 1. Get aircraft data for ID 11 (fixed for events)
# [LEGACY]             aircraft = await self.bot.aircraft_model.get_aircraft_by_id(11)
# [LEGACY]             if not aircraft:
# [LEGACY]                 self.logger.error(f"[ASCARIS] Event aircraft (ID: 11) not found in database")
# [LEGACY]                 result['error'] = "Event aircraft (ID: 11) not found in database."
# [LEGACY]                 return result
# [LEGACY]             
# [LEGACY]             result['aircraft_data'] = aircraft
# [LEGACY]             
# [LEGACY]             # 2. No route search for events
# [LEGACY]             result['route_data'] = None
# [LEGACY]             
# [LEGACY]             # 3. Build PIREP data for manual entry
# [LEGACY]             result['rank_check'] = {'can_fly': True, 'message': 'Event flight - no rank check'}
# [LEGACY]             result['pirep_data'] = {
# [LEGACY]                 'departure': dep,
# [LEGACY]                 'arrival': arr,
# [LEGACY]                 'aircraft_id': 11,  # Fixed for events
# [LEGACY]                 'aircraft_name': aircraft.get('name', ''),
# [LEGACY]                 'livery': aircraft.get('liveryname', ''),
# [LEGACY]                 'flight_num': '',  # Empty - user must enter
# [LEGACY]                 'duration': flight_data.get('duration', ''),
# [LEGACY]                 'duration_seconds': flight_data.get('duration_seconds', 0),
# [LEGACY]                 'date': flight_data.get('date', datetime.now().strftime('%Y-%m-%d')),
# [LEGACY]                 'route_found': False,
# [LEGACY]                 'is_manual': True,
# [LEGACY]                 'is_event': True
# [LEGACY]             }
# [LEGACY]             result['flight_type'] = 'event'
# [LEGACY]             
# [LEGACY]             result['success'] = True
# [LEGACY]             return result
# [LEGACY]         
# [LEGACY]         else:
# [LEGACY]             # NORMAL: Search CC routes, no OWD fallback
# [LEGACY]             self.logger.info(f"[ASCARIS] Processing as Normal flight")
# [LEGACY]             
# [LEGACY]             if_aircraft_id = flight_data.get('aircraft_id', '')
# [LEGACY]             if_livery_id = flight_data.get('livery_id', '')
# [LEGACY]             
# [LEGACY]             # 1. Check if aircraft is valid by attempting exact match
# [LEGACY]             exact_aircraft = await self.bot.aircraft_model.get_aircraft_by_if_ids(if_aircraft_id, if_livery_id)
# [LEGACY]             is_invalid_aircraft = (exact_aircraft is None)
# [LEGACY]             
# [LEGACY]             # 2. Assign aircraft
# [LEGACY]             aircraft = None
# [LEGACY]             rank_warning = None
# [LEGACY]             
# [LEGACY]             if not is_invalid_aircraft:
# [LEGACY]                 aircraft = exact_aircraft
# [LEGACY]             
# [LEGACY]             # 3. If no aircraft matched or invalid, try to use aircraft from selected dropdown or default to 11
# [LEGACY]             if not aircraft:
# [LEGACY]                 if selected_aircraft_id:
# [LEGACY]                     aircraft = await self.bot.aircraft_model.get_aircraft_by_id(selected_aircraft_id)
# [LEGACY]                 else:
# [LEGACY]                     # Try to get aircraft ID 11 as fallback
# [LEGACY]                     aircraft = await self.bot.aircraft_model.get_aircraft_by_id(11)
# [LEGACY]                     if aircraft:
# [LEGACY]                         rank_warning = "⚠️ Aircraft not recognized, used default"
# [LEGACY]             
# [LEGACY]             if not aircraft:
# [LEGACY]                 self.logger.error(f"[ASCARIS] Aircraft not found in VA database")
# [LEGACY]                 result['error'] = "Aircraft not found in VA database."
# [LEGACY]                 return result
# [LEGACY]             
# [LEGACY]             self.logger.info(f"[ASCARIS] Aircraft matched: CC aircraft_id={aircraft.get('id')}, name={aircraft.get('name')}")
# [LEGACY]             result['aircraft_data'] = aircraft
# [LEGACY]             
# [LEGACY]             # 4. Check rank requirement
# [LEGACY]             self.logger.info(f"[ASCARIS] Checking rank requirement for aircraft_id={aircraft.get('id')}")
# [LEGACY]             rank_check = await self.bot.rank_model.can_pilot_fly_aircraft(pilot_id, aircraft['id'])
# [LEGACY]             
# [LEGACY]             # If rank check fails, use aircraft_id=11
# [LEGACY]             if not rank_check.get('can_fly'):
# [LEGACY]                 self.logger.warning(f"[ASCARIS] Rank check failed, using aircraft_id=11")
# [LEGACY]                 aircraft = await self.bot.aircraft_model.get_aircraft_by_id(11)
# [LEGACY]                 if aircraft:
# [LEGACY]                     rank_check = {'can_fly': True, 'message': 'Used default aircraft due to rank'}
# [LEGACY]                     rank_warning = "⚠️ Aircraft not in rank, used default aircraft"
# [LEGACY]                     result['aircraft_data'] = aircraft
# [LEGACY]             
# [LEGACY]             result['rank_check'] = rank_check
# [LEGACY]             
# [LEGACY]             # 5. Search CC routes ONLY (no OWD fallback)
# [LEGACY]             self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Starting extensive route search for DEP={dep} ARR={arr}")
# [LEGACY]             self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Calling: self.bot.routes_model.find_all_routes_with_exact_aircraft_by_icao('{dep}', '{arr}')")
# [LEGACY]             
# [LEGACY]             routes_list = await self.bot.routes_model.find_all_routes_with_exact_aircraft_by_icao(dep, arr)
# [LEGACY]             
# [LEGACY]             self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Database returned {len(routes_list)} route row(s).")
# [LEGACY]             
# [LEGACY]             for idx, r in enumerate(routes_list):
# [LEGACY]                 r_fltnum = r.get('fltnum', 'N/A')
# [LEGACY]                 r_duration = r.get('duration', 'N/A')
# [LEGACY]                 r_aircraft = [ac.get('icao', 'Unk') for ac in r.get('aircraft', [])]
# [LEGACY]                 self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Route #{idx+1} -> FltNum: {r_fltnum} | Duration: {r_duration} | Aircraft Allowed: {r_aircraft}")
# [LEGACY]                 
# [LEGACY]             if len(routes_list) == 0:
# [LEGACY]                 route_data = None
# [LEGACY]                 multiple_routes = False
# [LEGACY]                 self.logger.warning(f"[ASCARIS-ROUTE-DEBUG] CC route NOT found for {dep} → {arr}")
# [LEGACY]             elif len(routes_list) == 1:
# [LEGACY]                 route_data = routes_list[0]
# [LEGACY]                 multiple_routes = False
# [LEGACY]                 self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Single CC route selected: {route_data.get('fltnum')}")
# [LEGACY]             else:
# [LEGACY]                 route_data = routes_list[0]
# [LEGACY]                 multiple_routes = True
# [LEGACY]                 self.logger.info(f"[ASCARIS-ROUTE-DEBUG] Multiple CC routes found ({len(routes_list)}). Selected default index 0: {route_data.get('fltnum')}")
# [LEGACY]             
# [LEGACY]             result['route_data'] = route_data
# [LEGACY]             result['routes_list'] = routes_list
# [LEGACY]             result['multiple_routes'] = multiple_routes
# [LEGACY]             
# [LEGACY]             # 6. Build PIREP data
# [LEGACY]             flight_num = route_data.get('fltnum', '') if route_data else ''
# [LEGACY]             
# [LEGACY]             result['pirep_data'] = {
# [LEGACY]                 'departure': dep,
# [LEGACY]                 'arrival': arr,
# [LEGACY]                 'aircraft_id': aircraft['id'],
# [LEGACY]                 'aircraft_name': aircraft.get('name', ''),
# [LEGACY]                 'livery': aircraft.get('liveryname', ''),
# [LEGACY]                 'flight_num': flight_num,
# [LEGACY]                 'duration': flight_data.get('duration', '00:00'),
# [LEGACY]                 'duration_seconds': flight_data.get('duration_seconds', 0),
# [LEGACY]                 'date': flight_data.get('date', datetime.now().strftime('%Y-%m-%d')),
# [LEGACY]                 'route_found': route_data is not None,
# [LEGACY]                 'rank_warning': rank_warning
# [LEGACY]             }
# [LEGACY]             result['flight_type'] = 'normal'
# [LEGACY]             
# [LEGACY]             result['success'] = True
# [LEGACY]             return result
# [LEGACY] 
# [LEGACY]     async def submit_ascaris_pirep(
# [LEGACY]         self, 
# [LEGACY]         pilot_id: int, 
# [LEGACY]         flight_num: str, 
# [LEGACY]         departure: str, 
# [LEGACY]         arrival: str, 
# [LEGACY]         flight_time: str, 
# [LEGACY]         date: str,
# [LEGACY]         aircraft_id: int, 
# [LEGACY]         multiplier: str = None
# [LEGACY]     ) -> Dict:
# [LEGACY]         """
# [LEGACY]         Submit PIREP via Crew Center API.
# [LEGACY]         
# [LEGACY]         Args:
# [LEGACY]             pilot_id: Pilot's database ID
# [LEGACY]             flight_num: Flight number
# [LEGACY]             departure: Departure airport ICAO
# [LEGACY]             arrival: Arrival airport ICAO
# [LEGACY]             flight_time: Duration in HH:MM format
# [LEGACY]             date: Flight date YYYY-MM-DD
# [LEGACY]             aircraft_id: CC aircraft ID
# [LEGACY]             multiplier: Multiplier code (e.g., '100000', '120000')
# [LEGACY]             
# [LEGACY]         Returns:
# [LEGACY]             {
# [LEGACY]                 'success': True/False,
# [LEGACY]                 'response': {...},
# [LEGACY]                 'error': 'error message if failed'
# [LEGACY]             }
# [LEGACY]         """
# [LEGACY]         self.logger.info(f"[ASCARIS] submit_ascaris_pirep called:")
# [LEGACY]         self.logger.info(f"  - pilot_id: {pilot_id}")
# [LEGACY]         self.logger.info(f"  - flight_num: {flight_num}")
# [LEGACY]         self.logger.info(f"  - departure: {departure}")
# [LEGACY]         self.logger.info(f"  - arrival: {arrival}")
# [LEGACY]         self.logger.info(f"  - flight_time: {flight_time}")
# [LEGACY]         self.logger.info(f"  - date: {date}")
# [LEGACY]         self.logger.info(f"  - aircraft_id: {aircraft_id}")
# [LEGACY]         self.logger.info(f"  - multiplier: {multiplier}")
# [LEGACY]         
# [LEGACY]         try:
# [LEGACY]             self.logger.info(f"[ASCARIS] Submitting PIREP to Crew Center API...")
# [LEGACY]             response = await self.bot.cc_api_manager.submit_pirep(
# [LEGACY]                 pilot_id=pilot_id,
# [LEGACY]                 flight_num=flight_num,
# [LEGACY]                 departure=departure,
# [LEGACY]                 arrival=arrival,
# [LEGACY]                 flight_time=flight_time,
# [LEGACY]                 date=date,
# [LEGACY]                 aircraft_id=aircraft_id,
# [LEGACY]                 fuel_used=0,
# [LEGACY]                 multiplier=multiplier
# [LEGACY]             )
# [LEGACY]             
# [LEGACY]             self.logger.info(f"[ASCARIS] Crew Center API response: {response}")
# [LEGACY]             
# [LEGACY]             success = response and response.get('status') == 0
# [LEGACY]             
# [LEGACY]             if success:
# [LEGACY]                 self.logger.info(f"[ASCARIS] PIREP submitted successfully!")
# [LEGACY]             else:
# [LEGACY]                 self.logger.warning(f"[ASCARIS] PIREP submission failed: status={response.get('status') if response else 'None'}, message={response.get('message') if response else 'None'}")
# [LEGACY]             
# [LEGACY]             return {
# [LEGACY]                 'success': success,
# [LEGACY]                 'response': response,
# [LEGACY]                 'error': None if success else (response.get('message', 'API error') if response else 'Crew Center returned empty response (400 Bad Request)')
# [LEGACY]             }
# [LEGACY]             
# [LEGACY]         except Exception as e:
# [LEGACY]             self.logger.error(f"[ASCARIS] Error submitting Ascaris PIREP: {e}", exc_info=True)
# [LEGACY]             return {
# [LEGACY]                 'success': False,
# [LEGACY]                 'response': None,
# [LEGACY]                 'error': str(e)
# [LEGACY]             }
