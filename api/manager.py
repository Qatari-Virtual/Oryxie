import os
import asyncio
import aiohttp
from typing import Optional, List, Dict, Any

class InfiniteFlightAPIManager:
    """
    An asynchronous wrapper for the Infinite Flight Live API.
    Handles creating and closing a single aiohttp session for the bot's lifetime,
    with automatic reconnection logic.
    """
    def __init__(self, bot):
        self.bot = bot
        self.api_key = os.getenv("IF_API_KEY")
        if not self.api_key:
            raise ValueError("IF_API_KEY not found in environment variables. Please add it to your .env file.")
        
        self.base_url = "https://api.infiniteflight.com/public/v2"
        self._session: Optional[aiohttp.ClientSession] = None
        self._aircraft_without_livery_endpoint: set[str] = set()
        self._cached_sessions: List[Dict[str, Any]] = []
        self._sessions_cached_at: float = 0.0

    async def _get_session(self) -> aiohttp.ClientSession:
        """
        Gets the current session, creating a new one if it doesn't exist or is closed.
        This is the core of the self-healing logic.
        """
        if self._session is None or self._session.closed:
            if self._session is not None: 
                await asyncio.sleep(1)
            self._session = aiohttp.ClientSession()
            print("Infinite Flight API session created or re-created.")
        return self._session

    async def connect(self):
        """Creates the initial aiohttp ClientSession."""
        await self._get_session()
        print("Initial Infinite Flight API session checked/created.")

    async def close(self):
        """Closes the aiohttp ClientSession if it exists and is open."""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None 
            print("Infinite Flight API session closed.")

    async def _request(self, method: str, endpoint: str, **kwargs) -> Any:
        """
        Helper function to make API requests with improved, resilient error handling.
        """
        session = await self._get_session()
        
        # Handle params separately to avoid double question marks
        params = kwargs.pop('params', {})
        params['apikey'] = self.api_key
        url = f"{self.base_url}{endpoint}"
        
        # Ensure Content-Type: application/json for POST requests
        headers = kwargs.pop('headers', {})
        if method.upper() == 'POST' and 'json' in kwargs:
            headers['Content-Type'] = 'application/json'
        
        try:
            async with session.request(method, url, params=params, headers=headers, **kwargs) as response:
                response.raise_for_status()
                
                if 'application/json' in response.headers.get('Content-Type', ''):
                    json_data = await response.json()
                    return json_data
                text_data = await response.text()
                return text_data
                
        except aiohttp.ClientResponseError as e:
            if (
                e.status == 404
                and endpoint.startswith("/aircraft/")
                and endpoint.endswith("/liveries")
            ):
                aircraft_id = endpoint[len("/aircraft/") : -len("/liveries")]
                self._aircraft_without_livery_endpoint.add(aircraft_id)
                print(
                    "Infinite Flight has no livery endpoint for aircraft "
                    f"{aircraft_id}; future livery lookups will be skipped."
                )
            else:
                print(
                    f"API Request Error to {url}: "
                    f"{e.status}, message='{e.message}'"
                )
            return None

        except (aiohttp.ClientConnectorError, asyncio.TimeoutError) as e:
            print(f"API Connection Error to {url}: {e}. Closing session and will retry.")
            await self.close() 
            return None

        except Exception as e:
            print(f"An unexpected error occurred during API request to {url}: {e}")
            await self.close()
            return None

    async def get_sessions(self) -> Dict:
        return await self._request('GET', '/sessions')

    async def get_flights(self, session_id: str) -> Dict:
        return await self._request('GET', f'/flights/{session_id}')

    async def get_flight_route(self, flight_id: str) -> Dict:
        return await self._request('GET', f'/flight/{flight_id}/route')

    async def get_flight_plan(self, flight_id: str, session_id: Optional[str] = None) -> Optional[Dict]:
        """
        Retrieve the flight plan for a specific active flight.
        Endpoint: GET /sessions/{sessionId}/flights/{flightId}/flightplan
        If session_id is omitted, attempts to find active sessions or try cached sessions.
        """
        import time
        if session_id:
            return await self._request('GET', f'/sessions/{session_id}/flights/{flight_id}/flightplan')

        now = time.monotonic()
        if not self._cached_sessions or (now - self._sessions_cached_at > 300):
            sessions_data = await self.get_sessions()
            if sessions_data and isinstance(sessions_data, dict):
                self._cached_sessions = sessions_data.get("result", []) or []
                self._sessions_cached_at = now

        for s in self._cached_sessions:
            sid = s.get("id") if isinstance(s, dict) else getattr(s, "id", None)
            if not sid:
                continue
            plan = await self._request('GET', f'/sessions/{sid}/flights/{flight_id}/flightplan')
            if plan and isinstance(plan, dict) and plan.get("result"):
                return plan

        return None

    async def get_atc_facilities(self, session_id: str) -> Dict:
        return await self._request('GET', f'/atc/{session_id}')

    async def get_user_stats(self, discourse_names: List[str]) -> Dict:
        payload = {"discourseNames": discourse_names}
        return await self._request('POST', '/user/stats', json=payload)

    async def get_user_grade(self, user_id: str) -> Dict:
        return await self._request('GET', f'/user/grade/{user_id}')
        
    async def get_atis(self, airport_icao: str, session_id: str) -> Dict:
        return await self._request('GET', f'/airport/{airport_icao}/atis/{session_id}')

    async def get_airport_status(self, airport_icao: str, session_id: str) -> Dict:
        return await self._request('GET', f'/airport/{airport_icao}/status/{session_id}')

    async def get_world_status(self, session_id: str) -> str:
        return await self._request('GET', f'/world/status/{session_id}')

    async def get_oceanic_tracks(self) -> Dict:
        return await self._request('GET', '/tracks')

    async def get_aircraft(self) -> Dict:
        print("\n[DEBUG] get_aircraft() called")
        result = await self._request('GET', '/aircraft')
        print(f"[DEBUG] get_aircraft() returning: {type(result)}")
        return result
    
    async def get_aircraft_liveries(self, aircraft_id: str) -> Dict:
        """
        Fetches all available liveries for a specific aircraft ID.
        """
        if aircraft_id in self._aircraft_without_livery_endpoint:
            return {"result": []}
        response = await self._request(
            'GET',
            f'/aircraft/{aircraft_id}/liveries',
        )
        if aircraft_id in self._aircraft_without_livery_endpoint:
            return {"result": []}
        return response
    
    async def get_user_flights(self, user_id: str, hours: int = 72) -> Dict:
        """
        Get user flights using the correct Public API v2 endpoint.
        Endpoint: GET /users/{userId}/flights
        """
        # The correct endpoint uses plural 'users' and 'flights'
        # This returns a paginated result including 'data' list.
        return await self._request('GET', f'/users/{user_id}/flights')

    async def get_user_flights_page(
        self,
        user_id: str,
        page_index: int = 0,
        page_size: int = 25,
    ) -> Dict:
        """Fetch a page of confirmed Infinite Flight user flight history."""
        return await self._request(
            'GET',
            f'/users/{user_id}/flights',
            params={"pageIndex": page_index, "pageSize": page_size},
        )
    
    async def get_user_flights_all_time(self, user_id: str, limit: int = 4) -> Dict:
        """
        Get a limited number of recent user flights.
        Endpoint: GET /users/{userId}/flights
        Args:
            user_id: The user's Infinite Flight ID.
            limit: The number of recent flights to fetch.
        """
        # The pageSize parameter seems to cause issues, returning 0 flights.
        # Removing it and letting the calling service slice the result array.
        return await self._request('GET', f'/users/{user_id}/flights')

    async def get_last_user_flights(self, user_id: str, limit: int = 4) -> List[Dict]:
    
        params = {
            "pageIndex": 0,
            "pageSize": 25
        }
    
        response = await self._request(
            "GET",
            f"/users/{user_id}/flights",
            params=params
        )
    
        if not response:
            return []
    
        flights = response.get("result", {}).get("data", [])
    
        # Preserve IF API ordering (most recently completed/updated flight first);
        # sorting by `created` pushes long-haul flights behind shorter flights started later.
    
        processed = []
    
        for f in flights:
    
            # basic meaningful flight detection
            if (f.get("totalTime") or 0) <= 0:
                continue
    
            entry = {
                "if_flight_id": f.get("id"),
                "departure": (f.get("originAirport") or "").upper(),
                "arrival": (f.get("destinationAirport") or "").upper(),
                "aircraft_id": f.get("aircraftId"),
                "livery_id": f.get("liveryId"),
                "duration_minutes": f.get("totalTime"),
                "created": f.get("created")
            }
    
            processed.append(entry)
    
            if len(processed) == limit:
                break
    
        return processed

    async def get_user_by_ifc_username(self, username: str) -> Dict:
        payload = {"discourseNames": [username]}
        response = await self._request('POST', '/user/stats', json=payload)
        
        if response and isinstance(response, dict) and response.get('result'):
            result_list = response['result']
            if isinstance(result_list, list) and len(result_list) > 0:
                user_obj = result_list[0]
                return {'result': user_obj}
        
        return None