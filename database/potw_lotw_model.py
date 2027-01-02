"""Database model for POTW/LOTW rounds, entries and votes.

The tables are created manually by the CEO; this module never runs DDL.
All datetimes are passed in and stored as naive UTC values.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from .manager import DatabaseManager


class PotwLotwModel:
    """Queries for weekly photo rounds, their entries, and staff and public votes."""

    ROUND_COLLECTING = "collecting"
    ROUND_REVIEW = "review"
    ROUND_STAFF_VOTING = "staff_voting"
    ROUND_PUBLIC_VOTING = "public_voting"
    ROUND_CLOSED = "closed"

    ENTRY_ACTIVE = "active"
    ENTRY_DUPLICATE = "duplicate"
    ENTRY_REMOVED = "removed"  # By staff
    ENTRY_WITHDRAWN = "withdrawn"  # By the member

    STAGE_STAFF = "staff"
    STAGE_PUBLIC = "public"

    def __init__(self, db_manager: DatabaseManager):
        self.db = db_manager

    # ==================== ROUNDS ====================

    async def create_round(
        self,
        category: str,
        topic: str,
        year: int,
        month: int,
        week_number: int,
        announced_at: datetime,
        submissions_close_at: datetime,
    ) -> int:
        """Save a new round that is open for entries and return its ID."""
        round_id = await self.db.insert(
            """
            INSERT INTO potw_lotw_rounds (
                category, topic, year, month, week_number,
                status, announced_at, submissions_close_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                category,
                topic,
                year,
                month,
                week_number,
                self.ROUND_COLLECTING,
                announced_at,
                submissions_close_at,
            ),
        )
        if not round_id:
            raise RuntimeError("The round could not be saved.")
        return round_id

    async def get_round(self, round_id: int) -> Optional[Dict[str, Any]]:
        return await self.db.fetch_one_or_raise(
            "SELECT * FROM potw_lotw_rounds WHERE id = %s", (round_id,)
        )

    async def get_round_for_week(
        self, category: str, year: int, month: int, week_number: int
    ) -> Optional[Dict[str, Any]]:
        return await self.db.fetch_one_or_raise(
            """
            SELECT * FROM potw_lotw_rounds
            WHERE category = %s AND year = %s AND month = %s AND week_number = %s
            """,
            (category, year, month, week_number),
        )

    async def get_open_rounds(self) -> List[Dict[str, Any]]:
        """Return every round that is not closed, the earliest cutoff first."""
        return await self.db.fetch_all_or_raise(
            """
            SELECT * FROM potw_lotw_rounds
            WHERE status <> %s
            ORDER BY submissions_close_at, id
            """,
            (self.ROUND_CLOSED,),
        )

    async def get_latest_closed_round(self, category: str) -> Optional[Dict[str, Any]]:
        return await self.db.fetch_one_or_raise(
            """
            SELECT * FROM potw_lotw_rounds
            WHERE category = %s AND status = %s
            ORDER BY closed_at DESC, id DESC
            LIMIT 1
            """,
            (category, self.ROUND_CLOSED),
        )

    async def start_review(
        self, round_id: int, started_at: datetime, remind_at: datetime
    ) -> bool:
        """Stop taking entries. Returns False if the round was not collecting.

        `staff_voting_started_at` and `next_check_at` are also used for the review.
        """
        changed = await self.db.execute_or_raise(
            """
            UPDATE potw_lotw_rounds
            SET status = %s, staff_voting_started_at = %s, next_check_at = %s
            WHERE id = %s AND status = %s
            """,
            (
                self.ROUND_REVIEW,
                started_at,
                remind_at,
                round_id,
                self.ROUND_COLLECTING,
            ),
        )
        return changed > 0

    async def start_staff_voting(
        self, round_id: int, started_at: datetime, next_check_at: datetime
    ) -> bool:
        """Go on after the review, in a new thread. False if it wasn't in review."""
        changed = await self.db.execute_or_raise(
            """
            UPDATE potw_lotw_rounds
            SET status = %s, staff_voting_started_at = %s, next_check_at = %s,
                staff_thread_id = NULL
            WHERE id = %s AND status = %s
            """,
            (
                self.ROUND_STAFF_VOTING,
                started_at,
                next_check_at,
                round_id,
                self.ROUND_REVIEW,
            ),
        )
        return changed > 0

    async def set_next_check(
        self, round_id: int, next_check_at: Optional[datetime]
    ) -> None:
        """Set the next check of the review or the staff voting.

        None means that staff were reminded of the review, or must pick by hand.
        """
        await self.db.execute_or_raise(
            """
            UPDATE potw_lotw_rounds SET next_check_at = %s
            WHERE id = %s AND status IN (%s, %s)
            """,
            (next_check_at, round_id, self.ROUND_REVIEW, self.ROUND_STAFF_VOTING),
        )

    async def set_staff_thread(self, round_id: int, thread_id: int) -> None:
        await self.db.execute_or_raise(
            "UPDATE potw_lotw_rounds SET staff_thread_id = %s WHERE id = %s",
            (int(thread_id), round_id),
        )

    async def set_public_message(
        self, round_id: int, channel_id: int, message_id: int
    ) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE potw_lotw_rounds
            SET public_channel_id = %s, public_message_id = %s
            WHERE id = %s
            """,
            (int(channel_id), int(message_id), round_id),
        )

    async def set_public_close(self, round_id: int, public_close_at: datetime) -> None:
        await self.db.execute_or_raise(
            """
            UPDATE potw_lotw_rounds SET public_close_at = %s
            WHERE id = %s AND status = %s
            """,
            (public_close_at, round_id, self.ROUND_PUBLIC_VOTING),
        )

    async def start_public_voting(
        self, round_id: int, finalist_ids: Sequence[int], public_close_at: datetime
    ) -> bool:
        """Save the finalists and open public voting together, or neither.

        Returns False if the round was not in review or staff voting.
        """
        placeholders = ", ".join(["%s"] * len(finalist_ids))
        row_counts = await self.db.execute_transaction_or_raise(
            [
                (
                    """
                    UPDATE potw_lotw_rounds
                    SET status = %s, next_check_at = NULL, public_close_at = %s
                    WHERE id = %s AND status IN (%s, %s)
                    """,
                    (
                        self.ROUND_PUBLIC_VOTING,
                        public_close_at,
                        round_id,
                        self.ROUND_REVIEW,
                        self.ROUND_STAFF_VOTING,
                    ),
                ),
                (
                    f"""
                    UPDATE potw_lotw_submissions SET is_finalist = 1
                    WHERE round_id = %s AND id IN ({placeholders})
                    """,
                    (round_id, *finalist_ids),
                    True,
                ),
            ]
        )
        return row_counts[0] > 0

    async def close_round(
        self,
        round_id: int,
        closed_at: datetime,
        winner_id: Optional[int] = None,
        reward_pilot_id: Optional[int] = None,
        reward_seconds: int = 0,
    ) -> bool:
        """Close a round, save its winner and add their flight time, or do nothing.

        The time is added in the same transaction, so it can't be added twice.
        Returns False if the round was already closed.
        """
        statements = [
            (
                """
                UPDATE potw_lotw_rounds
                SET status = %s, next_check_at = NULL, closed_at = %s
                WHERE id = %s AND status <> %s
                """,
                (self.ROUND_CLOSED, closed_at, round_id, self.ROUND_CLOSED),
            )
        ]
        if winner_id is not None:
            statements.append(
                (
                    """
                    UPDATE potw_lotw_submissions SET is_winner = 1
                    WHERE round_id = %s AND id = %s
                    """,
                    (round_id, winner_id),
                    True,
                )
            )
            if reward_pilot_id is not None:
                statements.append(
                    (
                        "UPDATE pilots SET transhours = transhours + %s WHERE id = %s",
                        (reward_seconds, reward_pilot_id),
                        True,
                    )
                )
        row_counts = await self.db.execute_transaction_or_raise(statements)
        return row_counts[0] > 0

    async def get_reward_pilot_id(self, discord_id: int) -> Optional[int]:
        """The active pilot of a member, or None if there isn't exactly one."""
        pilots = await self.db.fetch_all_or_raise(
            "SELECT id FROM pilots WHERE discordid = %s AND status = 1",
            (str(discord_id),),
        )
        return pilots[0]["id"] if len(pilots) == 1 else None

    # ==================== ENTRIES ====================

    async def add_entry(
        self,
        round_id: int,
        discord_id: int,
        channel_id: int,
        message_id: int,
        submitted_at: datetime,
        status: str,
    ) -> int:
        entry_id = await self.db.insert(
            """
            INSERT INTO potw_lotw_submissions (
                round_id, discord_id, source_channel_id, source_message_id,
                submitted_at, status, is_finalist, is_winner
            ) VALUES (%s, %s, %s, %s, %s, %s, 0, 0)
            """,
            (
                round_id,
                int(discord_id),
                int(channel_id),
                int(message_id),
                submitted_at,
                status,
            ),
        )
        if not entry_id:
            raise RuntimeError("The entry could not be saved.")
        return entry_id

    async def get_entry(self, entry_id: int) -> Optional[Dict[str, Any]]:
        return await self.db.fetch_one_or_raise(
            "SELECT * FROM potw_lotw_submissions WHERE id = %s", (entry_id,)
        )

    async def get_entries_for_message(self, message_id: int) -> List[Dict[str, Any]]:
        """Return a post's entries. A removed post may be entered in another round."""
        return await self.db.fetch_all_or_raise(
            """
            SELECT * FROM potw_lotw_submissions
            WHERE source_message_id = %s
            ORDER BY id
            """,
            (int(message_id),),
        )

    async def has_active_entry(self, round_id: int, discord_id: int) -> bool:
        return await self._has_entry(round_id, discord_id, self.ENTRY_ACTIVE)

    async def has_withdrawn_entry(self, round_id: int, discord_id: int) -> bool:
        return await self._has_entry(round_id, discord_id, self.ENTRY_WITHDRAWN)

    async def has_removed_entry(self, round_id: int) -> bool:
        """Whether the round had an entry that staff or the bot removed."""
        row = await self.db.fetch_one_or_raise(
            """
            SELECT id FROM potw_lotw_submissions
            WHERE round_id = %s AND status = %s
            LIMIT 1
            """,
            (round_id, self.ENTRY_REMOVED),
        )
        return row is not None

    async def _has_entry(self, round_id: int, discord_id: int, status: str) -> bool:
        row = await self.db.fetch_one_or_raise(
            """
            SELECT id FROM potw_lotw_submissions
            WHERE round_id = %s AND discord_id = %s AND status = %s
            LIMIT 1
            """,
            (round_id, int(discord_id), status),
        )
        return row is not None

    async def get_entries_with_votes(
        self, round_id: int, stage: str
    ) -> List[Dict[str, Any]]:
        """Return active entries with their `votes` in a stage, oldest first."""
        return await self.db.fetch_all_or_raise(
            """
            SELECT s.*, (
                SELECT COUNT(*) FROM potw_lotw_votes v
                WHERE v.submission_id = s.id AND v.stage = %s AND v.is_active = 1
            ) AS votes
            FROM potw_lotw_submissions s
            WHERE s.round_id = %s AND s.status = %s
            ORDER BY s.submitted_at, s.id
            """,
            (stage, round_id, self.ENTRY_ACTIVE),
        )

    async def change_entry_status(
        self, entry_id: int, old_status: str, new_status: str
    ) -> bool:
        """Returns False if the entry did not have the old status."""
        changed = await self.db.execute_or_raise(
            "UPDATE potw_lotw_submissions SET status = %s WHERE id = %s AND status = %s",
            (new_status, entry_id, old_status),
        )
        return changed > 0

    # ==================== VOTES ====================

    async def get_voter_choices(
        self, round_id: int, stage: str, voter_id: int
    ) -> List[int]:
        """Return the entries a voter has chosen, ignoring removed entries."""
        rows = await self.db.fetch_all_or_raise(
            """
            SELECT v.submission_id
            FROM potw_lotw_votes v
            JOIN potw_lotw_submissions s ON s.id = v.submission_id
            WHERE v.round_id = %s AND v.stage = %s AND v.voter_discord_id = %s
                AND v.is_active = 1 AND s.status = %s
            ORDER BY v.updated_at, v.id
            """,
            (round_id, stage, int(voter_id), self.ENTRY_ACTIVE),
        )
        return [int(row["submission_id"]) for row in rows]

    async def save_vote(
        self,
        round_id: int,
        entry_id: int,
        stage: str,
        voter_id: int,
        voted_at: datetime,
        replaces: Sequence[int] = (),
    ) -> None:
        """Save a vote and withdraw the ones it replaces together, or neither."""
        statements = [
            self._withdraw_statement(old_id, stage, voter_id, voted_at)
            for old_id in replaces
        ]
        statements.append(
            (
                """
                INSERT INTO potw_lotw_votes (
                    round_id, submission_id, stage, voter_discord_id,
                    is_active, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, 1, %s, %s)
                ON DUPLICATE KEY UPDATE is_active = 1, updated_at = %s
                """,
                (
                    round_id,
                    entry_id,
                    stage,
                    int(voter_id),
                    voted_at,
                    voted_at,
                    voted_at,
                ),
            )
        )
        await self.db.execute_transaction_or_raise(statements)

    async def withdraw_vote(
        self, entry_id: int, stage: str, voter_id: int, withdrawn_at: datetime
    ) -> None:
        """Mark a vote as inactive. Votes are never deleted."""
        query, args = self._withdraw_statement(entry_id, stage, voter_id, withdrawn_at)
        await self.db.execute_or_raise(query, args)

    @staticmethod
    def _withdraw_statement(
        entry_id: int, stage: str, voter_id: int, withdrawn_at: datetime
    ) -> tuple:
        return (
            """
            UPDATE potw_lotw_votes SET is_active = 0, updated_at = %s
            WHERE submission_id = %s AND stage = %s AND voter_discord_id = %s
            """,
            (withdrawn_at, entry_id, stage, int(voter_id)),
        )
