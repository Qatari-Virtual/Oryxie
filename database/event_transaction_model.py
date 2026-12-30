from typing import Optional, Dict, List, Any
from .manager import DatabaseManager
import datetime
class EventTransactionModel:
    def __init__(self, db_manager: DatabaseManager, event_name: str = "christmas_2025_v3", currency_name: str = "Cookies"):
        self.db = db_manager
        self.event_name = event_name
        self.currency_name = currency_name

    async def get_balance(self, pilot_id: int) -> int:
        # V3 Logic: PIREPs from V3 only + All other Cookie transactions (drops, admin, shop) excluding old system corrections
        query = """SELECT COALESCE(SUM(amount), 0) AS balance 
                   FROM event_transactions 
                   WHERE pilot_id = %s AND currency_name = %s AND (
                       (event_name = %s) OR
                       (event_name != %s AND reason NOT LIKE %s AND reason NOT LIKE %s AND reason NOT LIKE %s AND reason NOT LIKE %s)
                   )"""
        result = await self.db.fetch_one(query, (pilot_id, self.currency_name, self.event_name, self.event_name, '%PIREP%', 'Nuclear Reset%', 'Multiplier Fix%', 'test%'))
        return int(result['balance']) if result else 0

    async def add_transaction(self, pilot_id: int, amount: int, reason: str) -> bool:
        query = "INSERT INTO event_transactions (pilot_id, event_name, currency_name, amount, reason) VALUES (%s, %s, %s, %s, %s)"
        args = (pilot_id, self.event_name, self.currency_name, amount, reason)
        return await self.db.execute(query, args) is not None

    async def check_duplicate(self, pilot_id: int, reason_pattern: str) -> bool:
        query = "SELECT id FROM event_transactions WHERE pilot_id = %s AND event_name = %s AND reason LIKE %s"
        result = await self.db.fetch_one(query, (pilot_id, self.event_name, reason_pattern))
        return result is not None

    async def check_cooldown(self, pilot_id: int, reason_pattern: str, hours: int = 20) -> bool:
        query = """SELECT id FROM event_transactions 
                   WHERE pilot_id = %s AND reason LIKE %s 
                   AND transaction_date > DATE_SUB(NOW(), INTERVAL %s HOUR)"""
        result = await self.db.fetch_one(query, (pilot_id, reason_pattern, hours))
        return result is not None

    async def get_all_records(self) -> List[Dict]:
        query = "SELECT et.*, p.callsign FROM event_transactions et LEFT JOIN pilots p ON et.pilot_id = p.id ORDER BY et.transaction_date DESC"
        return await self.db.fetch_all(query)

    async def get_all_records_for_event(self, event_name: str, currency_name: str) -> List[Dict]:
        """Fetches all transactions for a specific event and currency."""
        query = "SELECT et.*, p.callsign FROM event_transactions et LEFT JOIN pilots p ON et.pilot_id = p.id WHERE et.event_name = %s AND et.currency_name = %s ORDER BY et.transaction_date DESC"
        return await self.db.fetch_all(query, (event_name, currency_name))

    async def get_top_holders(self, limit: int = 3) -> List[Dict]:
        query = """SELECT p.callsign, SUM(et.amount) as total_cookies 
                   FROM event_transactions et 
                   JOIN pilots p ON et.pilot_id = p.id 
                   WHERE p.status = 1 AND et.currency_name = %s AND (
                       (et.event_name = %s) OR
                       (et.event_name != %s AND et.reason NOT LIKE %s AND et.reason NOT LIKE %s AND et.reason NOT LIKE %s AND et.reason NOT LIKE %s)
                   )
                   GROUP BY et.pilot_id, p.callsign 
                   ORDER BY total_cookies DESC 
                   LIMIT %s"""
        return await self.db.fetch_all(query, (self.currency_name, self.event_name, self.event_name, '%PIREP%', 'Nuclear Reset%', 'Multiplier Fix%', 'test%', limit))

    async def count_claims(self, reason: str) -> int:
        query = "SELECT COUNT(id) AS claim_count FROM event_transactions WHERE reason = %s"
        result = await self.db.fetch_one(query, (reason,))
        return result['claim_count'] if result else 0

    async def get_last_transaction(self, pilot_id: int, reason_pattern: str) -> Optional[Dict]:
        query = """SELECT * FROM event_transactions 
                   WHERE pilot_id = %s AND reason LIKE %s 
                   ORDER BY transaction_date DESC LIMIT 1"""
        return await self.db.fetch_one(query, (pilot_id, reason_pattern))

    async def process_pirep_reward(self, pirep_data: Dict, pilots_model, cookie_multiplier: int) -> bool:
        pirep_id = pirep_data['pirep_id']
        pilot_id = pirep_data['pilotid']
        flight_time_seconds = pirep_data.get('flighttime', 0)
        multiplier = float(pirep_data.get('multi', 1) or 1)
        
        if cookie_multiplier < 1:
            return False
        
        # Check for duplicate BEFORE calculating (V3 only)
        if await self.check_duplicate(pilot_id, f"PIREP Reward: #{pirep_id}%"):
            return False
        
        raw_flight_time_seconds = flight_time_seconds / multiplier if multiplier > 0 else flight_time_seconds
        base_cookies = max(1, int(raw_flight_time_seconds // 60)) if raw_flight_time_seconds else 1
        final_cookie_amount = base_cookies * cookie_multiplier
        
        reason = f"PIREP Reward: #{pirep_id} ({cookie_multiplier}x)"
            
        pilot_data = await pilots_model.get_pilot_by_id(pilot_id)
        if not pilot_data:
            return False
            
        return await self.add_transaction(pilot_id, final_cookie_amount, reason)

    async def get_candy_balance_report(self) -> List[Dict]:
        """Get candy balance for all members minus candy drops after Nov 1, 2025"""
        query = """
            SELECT 
                et.pilot_id,
                COALESCE(SUM(et.amount), 0) as total_balance,
                COALESCE(SUM(CASE 
                    WHEN et.reason LIKE %s 
                    AND et.transaction_date > %s 
                    THEN et.amount 
                    ELSE 0 
                END), 0) as candy_drop_after_nov1
            FROM event_transactions et
            WHERE et.currency_name = %s
            GROUP BY et.pilot_id
            HAVING total_balance > 0
            ORDER BY total_balance DESC
        """
        return await self.db.fetch_all(query, ('Candy Drop Claim:%', '2025-11-01 00:00:00', self.currency_name))

    async def get_strict_balance(
        self,
        pilot_id: int,
        event_name: Optional[str] = None,
        currency_name: Optional[str] = None,
    ) -> int:
        """Fetch balance strictly isolated to a single event_name and currency_name."""
        ev = event_name or self.event_name
        curr = currency_name or self.currency_name
        query = """
            SELECT COALESCE(SUM(amount), 0) AS balance
            FROM event_transactions
            WHERE pilot_id = %s
              AND event_name = %s
              AND currency_name = %s
        """
        result = await self.db.fetch_one(query, (int(pilot_id), ev, curr))
        return int(result['balance']) if result else 0

    async def get_strict_top_holders(
        self,
        limit: int = 10,
        event_name: Optional[str] = None,
        currency_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch top currency holders strictly isolated by event_name and currency_name."""
        ev = event_name or self.event_name
        curr = currency_name or self.currency_name
        query = """
            SELECT
                et.pilot_id,
                p.callsign,
                p.discordid,
                COALESCE(SUM(et.amount), 0) AS total_balance
            FROM event_transactions et
            JOIN pilots p ON et.pilot_id = p.id
            WHERE p.status = 1
              AND et.event_name = %s
              AND et.currency_name = %s
            GROUP BY et.pilot_id, p.callsign, p.discordid
            HAVING total_balance > 0
            ORDER BY total_balance DESC
            LIMIT %s
        """
        return await self.db.fetch_all(query, (ev, curr, int(limit))) or []

    async def check_strict_duplicate(
        self,
        pilot_id: int,
        reason_pattern: str,
        event_name: Optional[str] = None,
        currency_name: Optional[str] = None,
    ) -> bool:
        """Check whether a transaction already exists for the exact event and currency."""
        ev = event_name or self.event_name
        curr = currency_name or self.currency_name
        query = """
            SELECT id
            FROM event_transactions
            WHERE pilot_id = %s
              AND event_name = %s
              AND currency_name = %s
              AND reason LIKE %s
            LIMIT 1
        """
        result = await self.db.fetch_one(query, (int(pilot_id), ev, curr, reason_pattern))
        return result is not None

    async def add_strict_transaction(
        self,
        pilot_id: int,
        amount: int,
        reason: str,
        event_name: Optional[str] = None,
        currency_name: Optional[str] = None,
    ) -> bool:
        """Insert a transaction strictly tagged with event_name and currency_name."""
        ev = event_name or self.event_name
        curr = currency_name or self.currency_name
        query = """
            INSERT INTO event_transactions (pilot_id, event_name, currency_name, amount, reason)
            VALUES (%s, %s, %s, %s, %s)
        """
        affected = await self.db.execute(query, (int(pilot_id), ev, curr, int(amount), reason))
        return bool(affected)

    async def get_strict_records(
        self,
        limit: int = 25,
        pilot_id: Optional[int] = None,
        event_name: Optional[str] = None,
        currency_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch recent transactions strictly filtered by event_name and currency_name."""
        ev = event_name or self.event_name
        curr = currency_name or self.currency_name
        if pilot_id is not None:
            query = """
                SELECT et.*, p.callsign
                FROM event_transactions et
                LEFT JOIN pilots p ON et.pilot_id = p.id
                WHERE et.event_name = %s
                  AND et.currency_name = %s
                  AND et.pilot_id = %s
                ORDER BY et.id DESC
                LIMIT %s
            """
            args = (ev, curr, int(pilot_id), int(limit))
        else:
            query = """
                SELECT et.*, p.callsign
                FROM event_transactions et
                LEFT JOIN pilots p ON et.pilot_id = p.id
                WHERE et.event_name = %s
                  AND et.currency_name = %s
                ORDER BY et.id DESC
                LIMIT %s
            """
            args = (ev, curr, int(limit))
        return await self.db.fetch_all(query, args) or []


    async def get_strict_balances_by_currencies(
        self,
        pilot_id: int,
        currency_names: List[str],
        event_name: Optional[str] = None,
    ) -> Dict[str, int]:
        """Fetch per-currency balances strictly isolated to one event_name."""
        ev = event_name or self.event_name
        clean = [str(c) for c in (currency_names or []) if c]
        if not clean:
            return {}
        placeholders = ", ".join(["%s"] * len(clean))
        query = f"""
            SELECT currency_name, COALESCE(SUM(amount), 0) AS balance
            FROM event_transactions
            WHERE pilot_id = %s
              AND event_name = %s
              AND currency_name IN ({placeholders})
            GROUP BY currency_name
        """
        rows = await self.db.fetch_all(query, (int(pilot_id), ev, *clean)) or []
        out = {c: 0 for c in clean}
        for row in rows:
            cname = str(row.get("currency_name") or "")
            if cname in out:
                out[cname] = int(row.get("balance") or 0)
        return out

    async def get_strict_multi_currency_top_holders(
        self,
        currency_rates: Dict[str, int],
        limit: int = 10,
        event_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch top holders across tiered ticket currencies ranked by Cookie Value."""
        ev = event_name or self.event_name
        clean = {str(k): int(v) for k, v in (currency_rates or {}).items() if k}
        if not clean:
            return []
        currencies = list(clean.keys())
        placeholders = ", ".join(["%s"] * len(currencies))
        case_parts = " + ".join(
            f"CASE WHEN et.currency_name = %s THEN et.amount * %s ELSE 0 END"
            for _ in currencies
        )
        case_args: List[Any] = []
        for curr, rate in clean.items():
            case_args.extend([curr, rate])

        query = f"""
            SELECT
                et.pilot_id,
                p.callsign,
                p.discordid,
                COALESCE(SUM(et.amount), 0) AS total_tickets,
                COALESCE(SUM({case_parts}), 0) AS cookie_value
            FROM event_transactions et
            JOIN pilots p ON et.pilot_id = p.id
            WHERE p.status = 1
              AND et.event_name = %s
              AND et.currency_name IN ({placeholders})
            GROUP BY et.pilot_id, p.callsign, p.discordid
            HAVING total_tickets > 0 OR cookie_value > 0
            ORDER BY cookie_value DESC, total_tickets DESC
            LIMIT %s
        """
        args = (*case_args, ev, *currencies, int(limit))
        return await self.db.fetch_all(query, args) or []

    async def check_strict_duplicate_any(
        self,
        pilot_id: int,
        reason_pattern: str,
        currency_names: List[str],
        event_name: Optional[str] = None,
    ) -> bool:
        """Check whether a transaction already exists across any of the given currencies."""
        ev = event_name or self.event_name
        clean = [str(c) for c in (currency_names or []) if c]
        if not clean:
            return False
        placeholders = ", ".join(["%s"] * len(clean))
        query = f"""
            SELECT id
            FROM event_transactions
            WHERE pilot_id = %s
              AND event_name = %s
              AND currency_name IN ({placeholders})
              AND reason LIKE %s
            LIMIT 1
        """
        result = await self.db.fetch_one(query, (int(pilot_id), ev, *clean, reason_pattern))
        return result is not None

    async def get_strict_records_any(
        self,
        limit: int = 25,
        pilot_id: Optional[int] = None,
        currency_names: Optional[List[str]] = None,
        event_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch recent transactions across any of the given currencies."""
        ev = event_name or self.event_name
        clean = [str(c) for c in (currency_names or []) if c]
        if not clean:
            return []
        placeholders = ", ".join(["%s"] * len(clean))
        if pilot_id is not None:
            query = f"""
                SELECT et.*, p.callsign
                FROM event_transactions et
                LEFT JOIN pilots p ON et.pilot_id = p.id
                WHERE et.event_name = %s
                  AND et.currency_name IN ({placeholders})
                  AND et.pilot_id = %s
                ORDER BY et.id DESC
                LIMIT %s
            """
            args = (ev, *clean, int(pilot_id), int(limit))
        else:
            query = f"""
                SELECT et.*, p.callsign
                FROM event_transactions et
                LEFT JOIN pilots p ON et.pilot_id = p.id
                WHERE et.event_name = %s
                  AND et.currency_name IN ({placeholders})
                ORDER BY et.id DESC
                LIMIT %s
            """
            args = (ev, *clean, int(limit))
        return await self.db.fetch_all(query, args) or []

    async def get_strict_purchase_history(
        self,
        pilot_id: int,
        limit: Optional[int] = 10,
        event_name: Optional[str] = None,
        currency_name: Optional[str] = None,
        reason_prefix: str = "Shop Purchase:",
    ) -> List[Dict[str, Any]]:
        """Fetch shop purchase transactions for a pilot, filtered by event and currency."""
        ev = event_name or self.event_name
        curr = currency_name or self.currency_name
        if limit is None:
            query = """
                SELECT amount, reason, transaction_date
                FROM event_transactions
                WHERE pilot_id = %s
                  AND event_name = %s
                  AND currency_name = %s
                  AND reason LIKE %s
                ORDER BY transaction_date DESC, id DESC
            """
            params = (int(pilot_id), ev, curr, f"{reason_prefix}%")
        else:
            query = """
                SELECT amount, reason, transaction_date
                FROM event_transactions
                WHERE pilot_id = %s
                  AND event_name = %s
                  AND currency_name = %s
                  AND reason LIKE %s
                ORDER BY transaction_date DESC, id DESC
                LIMIT %s
            """
            params = (int(pilot_id), ev, curr, f"{reason_prefix}%", int(limit))
        return await self.db.fetch_all(query, params) or []

    async def get_strict_ticket_exchanges(
        self,
        pilot_id: int,
        event_name: Optional[str] = None,
        currency_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch ticket-to-cookie exchange credit rows for a pilot, filtered by event and currency."""
        ev = event_name or self.event_name
        curr = currency_name or self.currency_name
        query = """
            SELECT amount, reason
            FROM event_transactions
            WHERE pilot_id = %s
              AND event_name = %s
              AND currency_name = %s
              AND reason LIKE %s
            ORDER BY id DESC
        """
        return await self.db.fetch_all(
            query,
            (int(pilot_id), ev, curr, "Ticket Exchange <-%"),
        ) or []

    async def get_event_all_records_with_pilots(
        self,
        event_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch all transactions for an event joined with pilot metadata (read-only)."""
        ev = event_name or self.event_name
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
            WHERE et.event_name = %s
            ORDER BY et.transaction_date ASC, et.id ASC
        """
        return await self.db.fetch_all(query, (ev,)) or []
