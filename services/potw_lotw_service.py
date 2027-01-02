"""Rules for weekly POTW/LOTW rounds: entries, staff voting and public voting.

A round moves through these stages, and every stage is saved in the database:

    collecting -> review -> staff_voting -> public_voting -> closed

In the review, the CMO or Marketing Manager removes entries that break the rules and
approves the others. With 3 or fewer entries there is nothing for staff to vote on, so
that stage is skipped. A single entry then wins without public voting.
"""

from __future__ import annotations

import asyncio
import calendar
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from database.potw_lotw_model import PotwLotwModel
from services.weekly_schedule import WeeklySchedule, utc_naive

CONFIG_PATH = (
    Path(__file__).resolve().parent.parent
    / "assets"
    / "live_dispatch_center_config.json"
)
CATEGORIES = ("potw", "lotw")
MAX_TOPIC_LENGTH = 100
# If staff finish late, public voting still stays open at least this long.
MIN_PUBLIC_VOTING = timedelta(hours=6)


@dataclass(frozen=True)
class PotwLotwConfig:
    submissions_channel_id: int
    staff_potw_channel_id: int
    staff_lotw_channel_id: int
    # Where the entries are approved first
    staff_review_channel_id: int
    public_potw_channel_id: int
    public_lotw_channel_id: int
    staff_ping_role_id: int
    entertainment_role_id: int
    winner_potw_role_id: int
    winner_lotw_role_id: int
    winner_multiplier_code: str
    winner_hours: int
    minimum_staff_role: str
    submissions_close_utc: Dict[str, str]
    public_voting_close_utc: Dict[str, str]
    finalist_count: int
    review_reminder_minutes: int
    first_check_minutes: int
    recheck_minutes: int
    manual_pick_after_minutes: int
    topics_sheet_id: str
    topic_reminder_channel_id: int
    announce_utc: Dict[str, str]

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "PotwLotwConfig":
        with path.open("r", encoding="utf-8") as config_file:
            return cls(**json.load(config_file)["potw_lotw"])


class RoundExistsError(Exception):
    """This category already has a round for this week."""


class RoundStep(Enum):
    """What a round is due for."""

    CLOSE_SUBMISSIONS = "close_submissions"
    CHECK_REVIEW = "check_review"
    CHECK_STAFF_VOTING = "check_staff_voting"
    CLOSE_PUBLIC_VOTING = "close_public_voting"


class EntryStatus(Enum):
    ADDED = "added"
    DUPLICATE = "duplicate"  # The member already has an entry in this category.
    ALREADY_ENTERED = "already_entered"  # This post was already entered.
    REMOVED = "removed"  # Staff removed this post from this round.
    WITHDRAWN = "withdrawn"  # The member removed this post from this round.
    NOT_OPEN = "not_open"  # Posted outside the entry period.


@dataclass(frozen=True)
class EntryResult:
    status: EntryStatus
    round: Optional[Dict[str, Any]] = None
    entry_id: Optional[int] = None


class WithdrawStatus(Enum):
    """Whether a member can take back their own entry."""

    ALLOWED = "allowed"
    ALREADY_WITHDRAWN = "already_withdrawn"
    ALREADY_USED = "already_used"  # They took back another entry in this round.
    CLOSED = "closed"  # Entries have closed, or staff removed the entry.


class StaffStatus(Enum):
    NO_ENTRIES = "no_entries"  # The round was closed.
    WAITING = "waiting"  # Not clear yet; checked again at `next_check_at`.
    MANUAL_PICK = "manual_pick"  # Staff must pick with `pick_finalists`.
    FINALISTS_CHOSEN = "finalists_chosen"  # Public voting is open.
    NOT_DUE = "not_due"  # The round is in another stage.


@dataclass(frozen=True)
class StaffResult:
    status: StaffStatus
    entries: List[Dict[str, Any]] = field(default_factory=list)
    next_check_at: Optional[datetime] = None


class VoteStatus(Enum):
    ADDED = "added"
    CHANGED = "changed"  # Public only: moved from another entry.
    WITHDRAWN = "withdrawn"
    LIMIT_REACHED = "limit_reached"
    CLOSED = "closed"


@dataclass(frozen=True)
class VoteResult:
    status: VoteStatus
    choices: List[int] = field(default_factory=list)


@dataclass(frozen=True)
class RoundResults:
    round: Dict[str, Any]
    finalists: List[Dict[str, Any]]
    winner: Optional[Dict[str, Any]]
    hours_added: bool = False  # False if staff must add the winner's hours.


def rank_entries(entries: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Most votes first. Entries with equal votes are ordered by who posted first."""
    return sorted(
        entries, key=lambda entry: (-entry["votes"], entry["submitted_at"], entry["id"])
    )


def clear_finalists(
    entries: Sequence[Dict[str, Any]], count: int
) -> Optional[List[Dict[str, Any]]]:
    """Return the top entries, or None if the last place is tied.

    Ties inside the top places don't matter, because all of them go through.
    """
    ranked = rank_entries(entries)
    if len(ranked) > count and ranked[count - 1]["votes"] == ranked[count]["votes"]:
        return None
    return ranked[:count]


def week_start(year: int, month: int, week_number: int) -> date:
    """Monday of a saved week.

    Week 1 is the week containing the 1st, so it can start in the month before. Members
    see another count, see `week_heading` in `cogs/potw_lotw_message.py`.
    """
    first = date(year, month, 1)
    monday = first - timedelta(days=first.weekday()) + timedelta(weeks=week_number - 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    if week_number < 1 or monday > last:
        raise ValueError("That month has no such week.")
    return monday


def week_names(monday: date) -> List[Tuple[int, int, int]]:
    """Year, month and number of a week, the opposite of `week_start`.

    A week across two months has two names, for example the 5th week of March and the
    1st week of April. The month of its Monday comes first.
    """
    names = []
    for day in (monday, monday + timedelta(days=6)):
        first_week = week_start(day.year, day.month, 1)
        name = (day.year, day.month, (monday - first_week).days // 7 + 1)
        if name not in names:
            names.append(name)
    return names


class PotwLotwService:
    """Decides what happens in a round. No Discord code and no SQL."""

    def __init__(self, model: PotwLotwModel, config: PotwLotwConfig):
        self.model = model
        self.config = config
        self._submissions_close = WeeklySchedule.from_config(
            config.submissions_close_utc
        )
        self._public_close = WeeklySchedule.from_config(config.public_voting_close_utc)
        self._announce = WeeklySchedule.from_config(config.announce_utc)
        # Covers every change, so rapid clicks can't pass a limit and nothing is
        # accepted while a round moves to its next stage.
        self._lock = asyncio.Lock()

    # ==================== ROUNDS ====================

    async def find_round(
        self, category: str, monday: date
    ) -> Optional[Dict[str, Any]]:
        """This week's round, under either name of a week across two months."""
        for name in week_names(monday):
            photo_round = await self.model.get_round_for_week(category, *name)
            if photo_round:
                return photo_round
        return None

    async def open_round(
        self,
        category: str,
        topic: str,
        year: int,
        month: int,
        week_number: int,
        announced_at: datetime,
    ) -> Dict[str, Any]:
        """Start taking entries for a week.

        Raises ValueError for unusable input, and RoundExistsError if this week was
        already announced.
        """
        if category not in CATEGORIES:
            raise ValueError("Unknown photo category.")
        topic = self.check_topic(topic)
        announced_at = utc_naive(announced_at)
        # A week announced early still closes in its own week, not in this one.
        monday = week_start(year, month, week_number)
        close_at = self._submissions_close.next(
            max(announced_at, datetime.combine(monday, time.min))
        )

        async with self._lock:
            if await self.find_round(category, monday):
                raise RoundExistsError("This week was already announced.")
            round_id = await self.model.create_round(
                category, topic, year, month, week_number, announced_at, close_at
            )
            return await self.model.get_round(round_id)

    @staticmethod
    def check_topic(topic: str) -> str:
        topic = topic.strip()
        if not topic or len(topic) > MAX_TOPIC_LENGTH:
            raise ValueError(f"The topic must be 1 to {MAX_TOPIC_LENGTH} characters.")
        return topic

    def accepts_post(self, photo_round: Dict[str, Any], posted_at: datetime) -> bool:
        """Whether a post made at this time can be entered in the round."""
        return (
            photo_round["status"] == self.model.ROUND_COLLECTING
            and photo_round["announced_at"]
            <= utc_naive(posted_at)
            < photo_round["submissions_close_at"]
        )

    def due_step(
        self, photo_round: Dict[str, Any], now: datetime
    ) -> Optional[RoundStep]:
        """What a round is due for. Based on saved times, so restarts are safe."""
        due_times = {
            self.model.ROUND_COLLECTING: (
                RoundStep.CLOSE_SUBMISSIONS,
                photo_round["submissions_close_at"],
            ),
            self.model.ROUND_REVIEW: (
                RoundStep.CHECK_REVIEW,
                photo_round["next_check_at"],
            ),
            self.model.ROUND_STAFF_VOTING: (
                RoundStep.CHECK_STAFF_VOTING,
                photo_round["next_check_at"],
            ),
            self.model.ROUND_PUBLIC_VOTING: (
                RoundStep.CLOSE_PUBLIC_VOTING,
                photo_round["public_close_at"],
            ),
        }
        step, due_at = due_times.get(photo_round["status"], (None, None))
        return step if due_at and utc_naive(now) >= due_at else None

    # ==================== ENTRIES ====================

    async def add_entry(
        self,
        category: str,
        discord_id: int,
        channel_id: int,
        message_id: int,
        submitted_at: datetime,
    ) -> EntryResult:
        """Enter a post in a category. `submitted_at` is when it was posted.

        A duplicate can be tried again. It counts if the member's first entry has
        been removed by then.
        """
        async with self._lock:
            photo_round = next(
                (
                    row
                    for row in await self.model.get_open_rounds()
                    if row["category"] == category
                    and self.accepts_post(row, submitted_at)
                ),
                None,
            )
            earlier = None
            for entry in await self.model.get_entries_for_message(message_id):
                if entry["status"] == self.model.ENTRY_ACTIVE:
                    return EntryResult(
                        EntryStatus.ALREADY_ENTERED,
                        await self.model.get_round(entry["round_id"]),
                        entry["id"],
                    )
                if photo_round and entry["round_id"] == photo_round["id"]:
                    earlier = entry
            if photo_round is None:
                return EntryResult(EntryStatus.NOT_OPEN)
            if earlier and earlier["status"] == self.model.ENTRY_REMOVED:
                return EntryResult(EntryStatus.REMOVED, photo_round, earlier["id"])
            if earlier and earlier["status"] == self.model.ENTRY_WITHDRAWN:
                return EntryResult(EntryStatus.WITHDRAWN, photo_round, earlier["id"])

            duplicate = await self.model.has_active_entry(photo_round["id"], discord_id)
            if earlier:
                if duplicate:
                    return EntryResult(
                        EntryStatus.DUPLICATE, photo_round, earlier["id"]
                    )
                await self.model.change_entry_status(
                    earlier["id"], self.model.ENTRY_DUPLICATE, self.model.ENTRY_ACTIVE
                )
                return EntryResult(EntryStatus.ADDED, photo_round, earlier["id"])
            entry_id = await self.model.add_entry(
                photo_round["id"],
                discord_id,
                channel_id,
                message_id,
                utc_naive(submitted_at),
                (
                    self.model.ENTRY_DUPLICATE
                    if duplicate
                    else self.model.ENTRY_ACTIVE
                ),
            )
            return EntryResult(
                EntryStatus.DUPLICATE if duplicate else EntryStatus.ADDED,
                photo_round,
                entry_id,
            )

    async def get_member_entry(
        self, round_id: int, discord_id: int
    ) -> Optional[Dict[str, Any]]:
        """The member's entry that counts in this round, if any."""
        return next(
            (
                entry
                for entry in await self.get_staff_entries(round_id)
                if int(entry["discord_id"]) == int(discord_id)
            ),
            None,
        )

    async def check_withdraw(
        self, entry_id: int, discord_id: int, now: datetime
    ) -> Tuple[WithdrawStatus, Optional[Dict[str, Any]]]:
        """Whether a member can take back their entry, and the round it is in.

        They can do this once per round, so they can enter one other post.
        """
        entry = await self.model.get_entry(entry_id)
        if not entry or int(entry["discord_id"]) != int(discord_id):
            return WithdrawStatus.CLOSED, None
        photo_round = await self.model.get_round(entry["round_id"])
        if entry["status"] == self.model.ENTRY_WITHDRAWN:
            return WithdrawStatus.ALREADY_WITHDRAWN, photo_round
        if (
            entry["status"] != self.model.ENTRY_ACTIVE
            or photo_round["status"] != self.model.ROUND_COLLECTING
            or utc_naive(now) >= photo_round["submissions_close_at"]
        ):
            return WithdrawStatus.CLOSED, photo_round
        if await self.model.has_withdrawn_entry(photo_round["id"], discord_id):
            return WithdrawStatus.ALREADY_USED, photo_round
        return WithdrawStatus.ALLOWED, photo_round

    async def withdraw_entry(
        self, entry_id: int, discord_id: int, now: datetime
    ) -> WithdrawStatus:
        """Take back a member's own entry. ALLOWED means that it was taken back."""
        async with self._lock:
            status, _ = await self.check_withdraw(entry_id, discord_id, now)
            if (
                status is WithdrawStatus.ALLOWED
                and not await self.model.change_entry_status(
                    entry_id, self.model.ENTRY_ACTIVE, self.model.ENTRY_WITHDRAWN
                )
            ):
                return WithdrawStatus.CLOSED
            return status

    async def is_entered(self, message_id: int) -> bool:
        """Whether this post counts as an entry in any round."""
        return any(
            entry["status"] == self.model.ENTRY_ACTIVE
            for entry in await self.model.get_entries_for_message(message_id)
        )

    async def remove_entry(self, entry_id: int, now: datetime) -> bool:
        """Remove an entry that breaks the rules, before public voting starts.

        Returns False if it was already removed or the round has moved on.
        """
        async with self._lock:
            entry = await self.model.get_entry(entry_id)
            photo_round = entry and await self.model.get_round(entry["round_id"])
            if not photo_round or photo_round["status"] not in (
                self.model.ROUND_COLLECTING,
                self.model.ROUND_REVIEW,
                self.model.ROUND_STAFF_VOTING,
            ):
                return False
            removed = await self.model.change_entry_status(
                entry_id, self.model.ENTRY_ACTIVE, self.model.ENTRY_REMOVED
            )
            # Staff were asked to pick by hand; this may have settled the tie.
            check_now = self.needs_manual_pick(photo_round)
            if photo_round["status"] == self.model.ROUND_REVIEW:
                # Without entries there is nothing left to approve.
                check_now = not await self.get_staff_entries(photo_round["id"])
            if removed and check_now:
                await self.model.set_next_check(photo_round["id"], utc_naive(now))
            return removed

    # ==================== REVIEW ====================

    async def close_submissions(self, round_id: int, now: datetime) -> StaffResult:
        """Stop taking entries and start the review."""
        now = utc_naive(now)
        async with self._lock:
            photo_round = await self.model.get_round(round_id)
            if self.due_step(photo_round, now) is not RoundStep.CLOSE_SUBMISSIONS:
                return StaffResult(StaffStatus.NOT_DUE)
            entries = await self.get_staff_entries(round_id)
            if not entries:
                await self.model.close_round(round_id, now)
                return StaffResult(StaffStatus.NO_ENTRIES)
            remind_at = now + timedelta(minutes=self.config.review_reminder_minutes)
            await self.model.start_review(round_id, now, remind_at)
            return StaffResult(StaffStatus.WAITING, entries, remind_at)

    async def check_review(self, round_id: int, now: datetime) -> StaffResult:
        """Close the round if no entries are left. WAITING means: remind staff once."""
        now = utc_naive(now)
        async with self._lock:
            photo_round = await self.model.get_round(round_id)
            if self.due_step(photo_round, now) is not RoundStep.CHECK_REVIEW:
                return StaffResult(StaffStatus.NOT_DUE)
            entries = await self.get_staff_entries(round_id)
            if not entries:
                await self.model.close_round(round_id, now)
                return StaffResult(StaffStatus.NO_ENTRIES)
            await self.model.set_next_check(round_id, None)
            return StaffResult(StaffStatus.WAITING, entries)

    async def approve_entries(self, round_id: int, now: datetime) -> StaffResult:
        """End the review. Whether the person may do this is checked by the caller.

        WAITING means that staff vote next, because there are too many entries.
        NO_ENTRIES means that the next check closes the round.
        """
        now = utc_naive(now)
        async with self._lock:
            photo_round = await self.model.get_round(round_id)
            if photo_round["status"] != self.model.ROUND_REVIEW:
                return StaffResult(StaffStatus.NOT_DUE)
            entries = await self.get_staff_entries(round_id)
            if not entries:
                await self.model.set_next_check(round_id, now)
                return StaffResult(StaffStatus.NO_ENTRIES)
            if len(entries) <= self.config.finalist_count:
                return await self._open_public_voting(photo_round, entries, now)
            next_check_at = now + timedelta(minutes=self.config.first_check_minutes)
            await self.model.start_staff_voting(round_id, now, next_check_at)
            return StaffResult(StaffStatus.WAITING, entries, next_check_at)

    # ==================== STAFF VOTING ====================

    async def check_staff_voting(self, round_id: int, now: datetime) -> StaffResult:
        """Open public voting if the top entries are clear, or set what happens next."""
        now = utc_naive(now)
        async with self._lock:
            photo_round = await self.model.get_round(round_id)
            if self.due_step(photo_round, now) is not RoundStep.CHECK_STAFF_VOTING:
                return StaffResult(StaffStatus.NOT_DUE)
            entries = await self.get_staff_entries(round_id)
            if not entries:
                await self.model.close_round(round_id, now)
                return StaffResult(StaffStatus.NO_ENTRIES)

            finalists = clear_finalists(entries, self.config.finalist_count)
            if finalists:
                return await self._open_public_voting(photo_round, finalists, now)

            manual_pick_at = photo_round["staff_voting_started_at"] + timedelta(
                minutes=self.config.manual_pick_after_minutes
            )
            if now >= manual_pick_at:
                await self.model.set_next_check(round_id, None)
                return StaffResult(StaffStatus.MANUAL_PICK, rank_entries(entries))
            next_check_at = min(
                now + timedelta(minutes=self.config.recheck_minutes), manual_pick_at
            )
            await self.model.set_next_check(round_id, next_check_at)
            return StaffResult(StaffStatus.WAITING, entries, next_check_at)

    async def postpone_check(
        self, photo_round: Dict[str, Any], now: datetime
    ) -> Dict[str, Any]:
        """Give staff the full first wait if their thread was only posted now."""
        next_check_at = utc_naive(now) + timedelta(
            minutes=(
                self.config.review_reminder_minutes
                if photo_round["status"] == self.model.ROUND_REVIEW
                else self.config.first_check_minutes
            )
        )
        await self.model.set_next_check(photo_round["id"], next_check_at)
        return await self.model.get_round(photo_round["id"])

    def needs_manual_pick(self, photo_round: Dict[str, Any]) -> bool:
        return (
            photo_round["status"] == self.model.ROUND_STAFF_VOTING
            and photo_round["next_check_at"] is None
        )

    async def pick_finalists(
        self, round_id: int, entry_ids: Sequence[int], now: datetime
    ) -> StaffResult:
        """Settle a lasting tie by hand.

        Raises ValueError unless exactly the right number of current entries is
        chosen. Whether the person may do this is checked by the caller.
        """
        async with self._lock:
            photo_round = await self.model.get_round(round_id)
            if not self.needs_manual_pick(photo_round):
                return StaffResult(StaffStatus.NOT_DUE)
            entries = await self.get_staff_entries(round_id)
            chosen = [entry for entry in entries if entry["id"] in set(entry_ids)]
            needed = min(self.config.finalist_count, len(entries))
            if len(chosen) != needed or len(entry_ids) != needed:
                raise ValueError(f"Choose exactly {needed} of the current entries.")
            return await self._open_public_voting(photo_round, chosen, utc_naive(now))

    async def get_staff_entries(self, round_id: int) -> List[Dict[str, Any]]:
        """Current entries with their staff votes, oldest first."""
        return await self.model.get_entries_with_votes(round_id, self.model.STAGE_STAFF)

    async def _open_public_voting(
        self,
        photo_round: Dict[str, Any],
        finalists: List[Dict[str, Any]],
        now: datetime,
    ) -> StaffResult:
        if len(finalists) == 1:
            close_at = now  # Nothing to vote on, so the only entry wins.
        else:
            close_at = max(
                self._public_close.next(photo_round["submissions_close_at"]),
                now + MIN_PUBLIC_VOTING,
            )
        await self.model.start_public_voting(
            photo_round["id"], [entry["id"] for entry in finalists], close_at
        )
        return StaffResult(StaffStatus.FINALISTS_CHOSEN, finalists)

    async def ensure_public_time(
        self, photo_round: Dict[str, Any], now: datetime
    ) -> None:
        """Give members enough time to vote if the finalists are only posted now."""
        close_at = utc_naive(now) + MIN_PUBLIC_VOTING
        if close_at > photo_round["public_close_at"]:
            await self.model.set_public_close(photo_round["id"], close_at)

    # ==================== VOTES ====================

    async def vote_staff(self, entry_id: int, voter_id: int, now: datetime) -> VoteResult:
        """Add a staff vote, or withdraw it if this entry was already chosen."""
        return await self._vote(entry_id, voter_id, self.model.STAGE_STAFF, now)

    async def vote_public(
        self, entry_id: int, voter_id: int, now: datetime
    ) -> VoteResult:
        """Add or move a member's vote, or withdraw it if already on this entry."""
        return await self._vote(entry_id, voter_id, self.model.STAGE_PUBLIC, now)

    def _is_voting_open(
        self,
        photo_round: Dict[str, Any],
        entry: Dict[str, Any],
        stage: str,
        now: datetime,
    ) -> bool:
        if entry["status"] != self.model.ENTRY_ACTIVE:
            return False
        if stage == self.model.STAGE_STAFF:
            # Once staff must pick by hand, more votes would change nothing.
            in_staff_voting = photo_round["status"] == self.model.ROUND_STAFF_VOTING
            return in_staff_voting and not self.needs_manual_pick(photo_round)
        return (
            photo_round["status"] == self.model.ROUND_PUBLIC_VOTING
            and bool(entry["is_finalist"])
            and now < photo_round["public_close_at"]
        )

    async def _vote(
        self, entry_id: int, voter_id: int, stage: str, now: datetime
    ) -> VoteResult:
        now = utc_naive(now)
        async with self._lock:
            entry = await self.model.get_entry(entry_id)
            photo_round = entry and await self.model.get_round(entry["round_id"])
            if not photo_round or not self._is_voting_open(
                photo_round, entry, stage, now
            ):
                return VoteResult(VoteStatus.CLOSED)

            round_id = photo_round["id"]
            choices = await self.model.get_voter_choices(round_id, stage, voter_id)
            if entry_id in choices:
                await self.model.withdraw_vote(entry_id, stage, voter_id, now)
                choices.remove(entry_id)
                return VoteResult(VoteStatus.WITHDRAWN, choices)

            if stage == self.model.STAGE_PUBLIC:
                await self.model.save_vote(
                    round_id, entry_id, stage, voter_id, now, replaces=choices
                )
                return VoteResult(
                    VoteStatus.CHANGED if choices else VoteStatus.ADDED, [entry_id]
                )
            if len(choices) >= self.config.finalist_count:
                return VoteResult(VoteStatus.LIMIT_REACHED, choices)
            await self.model.save_vote(round_id, entry_id, stage, voter_id, now)
            return VoteResult(VoteStatus.ADDED, [*choices, entry_id])

    # ==================== RESULTS ====================

    async def close_public_voting(
        self, round_id: int, now: datetime
    ) -> Optional[RoundResults]:
        """Close voting and save the winner. Returns None if it isn't time yet."""
        async with self._lock:
            photo_round = await self.model.get_round(round_id)
            if self.due_step(photo_round, now) is not RoundStep.CLOSE_PUBLIC_VOTING:
                return None
            results = await self.get_results(photo_round)
            winner_id = pilot_id = None
            if results.finalists:
                winner_id = results.finalists[0]["id"]
                pilot_id = await self.model.get_reward_pilot_id(
                    results.finalists[0]["discord_id"]
                )
            await self.model.close_round(
                round_id,
                utc_naive(now),
                winner_id,
                pilot_id,
                self.config.winner_hours * 3600,
            )
            return await self.get_results(await self.model.get_round(round_id))

    async def get_finalists(self, round_id: int) -> List[Dict[str, Any]]:
        """Finalists with their public votes, oldest first."""
        entries = await self.model.get_entries_with_votes(
            round_id, self.model.STAGE_PUBLIC
        )
        return [entry for entry in entries if entry["is_finalist"]]

    def next_topic_at(self, photo_round: Dict[str, Any]) -> datetime:
        """When the topic after a closed round is announced."""
        return self._announce.next(photo_round["closed_at"])

    async def get_results(self, photo_round: Dict[str, Any]) -> RoundResults:
        """Finalists with public votes, best first. The earlier entry wins a tie."""
        finalists = rank_entries(await self.get_finalists(photo_round["id"]))
        winner = next((entry for entry in finalists if entry["is_winner"]), None)
        hours_added = winner is not None and (
            await self.model.get_reward_pilot_id(winner["discord_id"]) is not None
        )
        return RoundResults(photo_round, finalists, winner, hours_added)
