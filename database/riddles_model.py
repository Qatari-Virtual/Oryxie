"""Database model for the weekly entertainment riddles and the Riddle Shop.

The tables are created manually by the CEO; this module never runs DDL.
All datetimes are passed in and stored as naive UTC values.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

import aiomysql

from .manager import DatabaseManager


class RiddleConflictError(Exception):
    """A unique index rejected a correct answer (placement or solver already saved)."""


class RiddlesModel:
    """Queries for riddles, answers, the points ledger and shop purchases."""

    STATUS_QUEUED = "queued"
    STATUS_ACTIVE = "active"
    STATUS_CLOSED = "closed"

    PURCHASE_PENDING = "pending"
    PURCHASE_FULFILLED = "fulfilled"
    PURCHASE_CANCELLED = "cancelled"

    def __init__(self, db_manager: DatabaseManager):
        self.db = db_manager

    @staticmethod
    def _discord_id(value: Any) -> int:
        # Must match the column type: MySQL compares text with numbers as
        # floats, which is not precise enough for Discord IDs.
        return int(value)

    @staticmethod
    def _parse_riddle(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Return the riddle with its accepted aliases as a list under `aliases`."""
        if not row:
            return None
        riddle = dict(row)
        aliases = riddle.pop("answer_aliases_json", None)
        if isinstance(aliases, (str, bytes)):
            aliases = json.loads(aliases) if aliases else []
        riddle["aliases"] = aliases or []
        return riddle

    # ==================== RIDDLES ====================

    async def add_riddle(
        self,
        question: str,
        answer: str,
        aliases: Sequence[str],
        difficulty: Optional[str],
        created_by: int,
    ) -> int:
        """Add a riddle to the end of the queue and return its ID."""
        riddle_id = await self.db.insert(
            """
            INSERT INTO riddles_pool (
                question, answer_canonical, answer_aliases_json,
                difficulty, status, created_by
            ) VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                question,
                answer,
                json.dumps(list(aliases), ensure_ascii=False),
                difficulty,
                self.STATUS_QUEUED,
                self._discord_id(created_by),
            ),
        )
        if not riddle_id:
            raise RuntimeError("The riddle could not be saved.")
        return riddle_id

    async def get_queued_riddles(self) -> List[Dict[str, Any]]:
        """Return queued riddles in the order they will be posted."""
        rows = await self.db.fetch_all_or_raise(
            "SELECT * FROM riddles_pool WHERE status = %s ORDER BY id",
            (self.STATUS_QUEUED,),
        )
        return [self._parse_riddle(row) for row in rows]

    async def get_next_queued_riddle(self) -> Optional[Dict[str, Any]]:
        return self._parse_riddle(
            await self.db.fetch_one_or_raise(
                "SELECT * FROM riddles_pool WHERE status = %s ORDER BY id LIMIT 1",
                (self.STATUS_QUEUED,),
            )
        )

    async def get_active_riddle(self) -> Optional[Dict[str, Any]]:
        return self._parse_riddle(
            await self.db.fetch_one_or_raise(
                """
                SELECT * FROM riddles_pool
                WHERE status = %s
                ORDER BY posted_at DESC, id DESC
                LIMIT 1
                """,
                (self.STATUS_ACTIVE,),
            )
        )

    async def get_latest_posted_riddle(self) -> Optional[Dict[str, Any]]:
        """Return the most recently posted riddle, whether active or closed."""
        return self._parse_riddle(
            await self.db.fetch_one_or_raise(
                """
                SELECT * FROM riddles_pool
                WHERE posted_at IS NOT NULL
                ORDER BY posted_at DESC, id DESC
                LIMIT 1
                """
            )
        )

    async def activate_riddle(self, riddle_id: int, posted_at: datetime) -> bool:
        """Mark a queued riddle as active. Returns False if it was not queued."""
        changed = await self.db.execute_or_raise(
            """
            UPDATE riddles_pool SET status = %s, posted_at = %s
            WHERE id = %s AND status = %s
            """,
            (self.STATUS_ACTIVE, posted_at, riddle_id, self.STATUS_QUEUED),
        )
        return changed > 0

    async def set_riddle_message(
        self, riddle_id: int, channel_id: int, message_id: int
    ) -> None:
        """Save where the active riddle was posted in Discord."""
        await self.db.execute_or_raise(
            """
            UPDATE riddles_pool SET posted_channel_id = %s, posted_message_id = %s
            WHERE id = %s
            """,
            (
                self._discord_id(channel_id),
                self._discord_id(message_id),
                riddle_id,
            ),
        )

    async def close_riddle(self, riddle_id: int, closed_at: datetime) -> bool:
        """Mark an active riddle as closed. Returns False if it was not active."""
        changed = await self.db.execute_or_raise(
            """
            UPDATE riddles_pool SET status = %s, closed_at = %s
            WHERE id = %s AND status = %s
            """,
            (self.STATUS_CLOSED, closed_at, riddle_id, self.STATUS_ACTIVE),
        )
        return changed > 0

    async def requeue_riddle(self, riddle_id: int) -> bool:
        """Return an active riddle to the queue if it was never posted in Discord."""
        changed = await self.db.execute_or_raise(
            """
            UPDATE riddles_pool SET status = %s, posted_at = NULL
            WHERE id = %s AND status = %s AND posted_message_id IS NULL
            """,
            (self.STATUS_QUEUED, riddle_id, self.STATUS_ACTIVE),
        )
        return changed > 0

    # ==================== ANSWERS ====================

    async def get_member_answers(
        self, riddle_id: int, discord_id: int
    ) -> List[Dict[str, Any]]:
        """Return one member's answers to a riddle, oldest first."""
        return await self.db.fetch_all_or_raise(
            """
            SELECT * FROM riddle_submissions
            WHERE riddle_id = %s AND discord_id = %s
            ORDER BY submitted_at, id
            """,
            (riddle_id, self._discord_id(discord_id)),
        )

    async def get_solvers(self, riddle_id: int) -> List[Dict[str, Any]]:
        """Return the correct answers to a riddle in placement order."""
        return await self.db.fetch_all_or_raise(
            """
            SELECT discord_id, pilot_id, placement, points_awarded, submitted_at
            FROM riddle_submissions
            WHERE riddle_id = %s AND is_correct = 1
            ORDER BY placement
            """,
            (riddle_id,),
        )

    async def get_next_placement(self, riddle_id: int) -> int:
        row = await self.db.fetch_one_or_raise(
            """
            SELECT COALESCE(MAX(placement), 0) + 1 AS next_placement
            FROM riddle_submissions
            WHERE riddle_id = %s
            """,
            (riddle_id,),
        )
        return int(row["next_placement"])

    async def get_closed_riddle_results(self, discord_id: int) -> List[bool]:
        """Return whether a member solved each closed riddle, newest first."""
        rows = await self.db.fetch_all_or_raise(
            """
            SELECT CASE WHEN s.id IS NULL THEN 0 ELSE 1 END AS solved
            FROM riddles_pool r
            LEFT JOIN riddle_submissions s
                ON s.riddle_id = r.id AND s.solver_discord_id = %s
            WHERE r.status = %s
            ORDER BY r.posted_at DESC, r.id DESC
            """,
            (self._discord_id(discord_id), self.STATUS_CLOSED),
        )
        return [bool(row["solved"]) for row in rows]

    async def save_wrong_answer(
        self,
        riddle_id: int,
        discord_id: int,
        pilot_id: Optional[int],
        answer: str,
        submitted_at: datetime,
    ) -> None:
        await self.db.execute_or_raise(
            """
            INSERT INTO riddle_submissions (
                riddle_id, discord_id, pilot_id, submitted_answer,
                is_correct, points_awarded, submitted_at
            ) VALUES (%s, %s, %s, %s, 0, 0, %s)
            """,
            (riddle_id, self._discord_id(discord_id), pilot_id, answer, submitted_at),
        )

    async def save_correct_answer(
        self,
        riddle_id: int,
        discord_id: int,
        pilot_id: Optional[int],
        answer: str,
        placement: int,
        points: int,
        submitted_at: datetime,
    ) -> None:
        """Save a correct answer and its points together, or neither.

        Raises RiddleConflictError if the member already solved this riddle or
        the placement is already taken.
        """
        member = self._discord_id(discord_id)
        try:
            await self.db.execute_transaction_or_raise(
                [
                    (
                        """
                        INSERT INTO riddle_submissions (
                            riddle_id, discord_id, pilot_id, submitted_answer,
                            is_correct, solver_discord_id, placement,
                            points_awarded, submitted_at
                        ) VALUES (%s, %s, %s, %s, 1, %s, %s, %s, %s)
                        """,
                        (
                            riddle_id,
                            member,
                            pilot_id,
                            answer,
                            member,
                            placement,
                            points,
                            submitted_at,
                        ),
                    ),
                    (
                        """
                        INSERT INTO riddle_points_ledger (
                            discord_id, delta, reason, riddle_id, created_at
                        ) VALUES (%s, %s, %s, %s, %s)
                        """,
                        (
                            member,
                            points,
                            f"Riddle solved: place {placement}",
                            riddle_id,
                            submitted_at,
                        ),
                    ),
                ]
            )
        except aiomysql.IntegrityError as exc:
            raise RiddleConflictError(str(exc)) from exc

    # ==================== POINTS ====================

    async def get_balance(self, discord_id: int) -> int:
        row = await self.db.fetch_one_or_raise(
            """
            SELECT COALESCE(SUM(delta), 0) AS balance
            FROM riddle_points_ledger
            WHERE discord_id = %s
            """,
            (self._discord_id(discord_id),),
        )
        return int(row["balance"])

    async def get_leaderboard(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Return the members who earned the most points, ignoring shop spending."""
        return await self.db.fetch_all_or_raise(
            """
            SELECT discord_id, SUM(delta) AS points, COUNT(*) AS solved
            FROM riddle_points_ledger
            WHERE riddle_id IS NOT NULL
            GROUP BY discord_id
            ORDER BY points DESC, solved DESC, discord_id
            LIMIT %s
            """,
            (int(limit),),
        )

    # ==================== SHOP ====================

    async def create_purchase(
        self, discord_id: int, item_key: str, cost: int, created_at: datetime
    ) -> Optional[int]:
        """Save a purchase and deduct its cost together.

        Returns the purchase ID, or None if the balance is too low.
        """
        member = self._discord_id(discord_id)
        row_counts = await self.db.execute_transaction_or_raise(
            [
                (
                    """
                    INSERT INTO riddle_shop_purchases (
                        discord_id, item_key, cost, status, created_at
                    )
                    SELECT %s, %s, %s, %s, %s
                    FROM (
                        SELECT COALESCE(SUM(delta), 0) AS balance
                        FROM riddle_points_ledger
                        WHERE discord_id = %s
                    ) member_points
                    WHERE member_points.balance >= %s
                    """,
                    (
                        member,
                        item_key,
                        cost,
                        self.PURCHASE_PENDING,
                        created_at,
                        member,
                        cost,
                    ),
                ),
                (
                    """
                    INSERT INTO riddle_points_ledger (
                        discord_id, delta, reason, purchase_id, created_at
                    ) VALUES (%s, %s, %s, LAST_INSERT_ID(), %s)
                    """,
                    (member, -cost, f"Shop purchase: {item_key}", created_at),
                    True,
                ),
            ]
        )
        if row_counts[0] == 0:
            return None
        row = await self.db.fetch_one_or_raise(
            """
            SELECT MAX(id) AS purchase_id FROM riddle_shop_purchases
            WHERE discord_id = %s AND item_key = %s
            """,
            (member, item_key),
        )
        return int(row["purchase_id"])

    async def get_purchase(self, purchase_id: int) -> Optional[Dict[str, Any]]:
        return await self.db.fetch_one_or_raise(
            "SELECT * FROM riddle_shop_purchases WHERE id = %s", (purchase_id,)
        )

    async def get_member_purchases(
        self, discord_id: int, limit: int = 10
    ) -> List[Dict[str, Any]]:
        return await self.db.fetch_all_or_raise(
            """
            SELECT * FROM riddle_shop_purchases
            WHERE discord_id = %s
            ORDER BY id DESC
            LIMIT %s
            """,
            (self._discord_id(discord_id), int(limit)),
        )

    async def get_pending_purchases(self) -> List[Dict[str, Any]]:
        return await self.db.fetch_all_or_raise(
            "SELECT * FROM riddle_shop_purchases WHERE status = %s ORDER BY id",
            (self.PURCHASE_PENDING,),
        )

    async def has_purchased(self, discord_id: int, item_key: str) -> bool:
        """Whether a member has a pending or fulfilled purchase of an item."""
        row = await self.db.fetch_one_or_raise(
            """
            SELECT id FROM riddle_shop_purchases
            WHERE discord_id = %s AND item_key = %s AND status <> %s
            LIMIT 1
            """,
            (self._discord_id(discord_id), item_key, self.PURCHASE_CANCELLED),
        )
        return row is not None

    async def count_sold_since(self, since: Optional[datetime]) -> Dict[str, int]:
        """How many of each item were sold since a time, without refunded ones."""
        rows = await self.db.fetch_all_or_raise(
            """
            SELECT item_key, COUNT(*) AS sold FROM riddle_shop_purchases
            WHERE (%s IS NULL OR created_at >= %s) AND status <> %s
            GROUP BY item_key
            """,
            (since, since, self.PURCHASE_CANCELLED),
        )
        return {row["item_key"]: int(row["sold"]) for row in rows}

    async def fulfill_purchase(self, purchase_id: int, staff_id: int) -> bool:
        """Mark a pending purchase as delivered. Returns False if not pending."""
        changed = await self.db.execute_or_raise(
            """
            UPDATE riddle_shop_purchases SET status = %s, fulfilled_by = %s
            WHERE id = %s AND status = %s
            """,
            (
                self.PURCHASE_FULFILLED,
                self._discord_id(staff_id),
                purchase_id,
                self.PURCHASE_PENDING,
            ),
        )
        return changed > 0

    async def cancel_purchase(
        self, purchase_id: int, staff_id: int, cancelled_at: datetime
    ) -> bool:
        """Cancel a pending purchase and refund it. Returns False if not pending."""
        row_counts = await self.db.execute_transaction_or_raise(
            [
                (
                    """
                    UPDATE riddle_shop_purchases SET status = %s, fulfilled_by = %s
                    WHERE id = %s AND status = %s
                    """,
                    (
                        self.PURCHASE_CANCELLED,
                        self._discord_id(staff_id),
                        purchase_id,
                        self.PURCHASE_PENDING,
                    ),
                ),
                (
                    """
                    INSERT INTO riddle_points_ledger (
                        discord_id, delta, reason, purchase_id, created_at
                    )
                    SELECT discord_id, cost, %s, id, %s
                    FROM riddle_shop_purchases
                    WHERE id = %s
                    """,
                    ("Shop refund", cancelled_at, purchase_id),
                    True,
                ),
            ]
        )
        return row_counts[0] > 0
