"""Rules for the weekly entertainment riddles and the Riddle Shop."""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from database.riddles_model import RiddleConflictError, RiddlesModel
from services.weekly_schedule import WeeklySchedule, utc_naive

CONFIG_PATH = (
    Path(__file__).resolve().parent.parent
    / "assets"
    / "live_dispatch_center_config.json"
)
SOLVER_ROLE_ITEM = "riddle_solver_role"
MAX_ANSWER_LENGTH = 200
MAX_SAVE_ATTEMPTS = 3
# How long after the weekly posting time a riddle may still be posted, for example
# after a restart. Later than this, the week is skipped.
LATE_POST_LIMIT = timedelta(hours=24)

_ARTICLES = {"a", "an", "the"}
_APOSTROPHES = re.compile(r"['’‘`]")
_THOUSANDS_SEPARATOR = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_TOKENS = re.compile(r"\d+(?:\.\d+)+|[^\W_]+")


@dataclass(frozen=True)
class RiddleConfig:
    riddle_channel_id: int
    shop_channel_id: int
    staff_log_channel_id: int
    solver_role_id: int
    minimum_staff_role: str
    post_schedule_utc: Dict[str, str]
    results_schedule_utc: Dict[str, str]
    wrong_answer_cooldown_minutes: int
    max_answers_per_riddle: int
    placement_points: Tuple[int, ...]
    participation_points: int
    streak_bonus_percent_per_riddle: int
    streak_bonus_max_percent: int
    shop_prices: Dict[str, int]
    # For all members together. Items that aren't listed never sell out.
    shop_weekly_stock: Dict[str, int]

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "RiddleConfig":
        with path.open("r", encoding="utf-8") as config_file:
            settings = json.load(config_file)["riddles"]
        return cls(
            **{**settings, "placement_points": tuple(settings["placement_points"])}
        )


class AnswerStatus(Enum):
    CAN_ANSWER = "can_answer"
    CORRECT = "correct"
    WRONG = "wrong"
    INVALID = "invalid"
    CLOSED = "closed"
    ALREADY_SOLVED = "already_solved"
    COOLDOWN = "cooldown"
    NO_ANSWERS_LEFT = "no_answers_left"


@dataclass(frozen=True)
class AnswerResult:
    status: AnswerStatus
    answers_left: int = 0
    retry_at: Optional[datetime] = None
    placement: Optional[int] = None
    points: int = 0
    streak: int = 0
    bonus_percent: int = 0


@dataclass(frozen=True)
class RiddleResults:
    riddle: Dict[str, Any]
    solvers: List[Dict[str, Any]]


class PurchaseStatus(Enum):
    PURCHASED = "purchased"
    UNKNOWN_ITEM = "unknown_item"
    ALREADY_OWNED = "already_owned"
    NOT_ENOUGH_POINTS = "not_enough_points"
    SOLD_OUT = "sold_out"


@dataclass(frozen=True)
class PurchaseResult:
    status: PurchaseStatus
    balance: int = 0
    cost: int = 0
    purchase_id: Optional[int] = None


class RiddleAlreadyActiveError(Exception):
    """A new riddle cannot be opened while another one is active."""


def normalize_answer(text: str) -> str:
    """Reduce an answer to the form used for comparison.

    Ignores case, accents, punctuation, spacing and the words a/an/the, so
    "The Take-Off!" and "takeoff" match. Decimal points are kept, so "3.5" and
    "35" stay different.
    """
    decomposed = unicodedata.normalize("NFKD", str(text or "")).casefold()
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    plain = _THOUSANDS_SEPARATOR.sub("", _APOSTROPHES.sub("", plain))
    words = _TOKENS.findall(plain)
    return "".join([word for word in words if word not in _ARTICLES] or words)


class RiddleService:
    """Answer checking, points, streaks and shop purchases. No Discord code."""

    def __init__(self, model: RiddlesModel, config: RiddleConfig):
        self.model = model
        self.config = config
        # Only one riddle is active at a time, so one lock covers its answers.
        # Opening and closing use it too, so no answer is accepted after closing.
        self._riddle_lock = asyncio.Lock()
        self._shop_lock = asyncio.Lock()
        self._post_schedule = WeeklySchedule.from_config(config.post_schedule_utc)
        self._results_schedule = WeeklySchedule.from_config(config.results_schedule_utc)

    # ==================== RIDDLES ====================

    async def add_riddle(
        self,
        question: str,
        answer: str,
        aliases: Sequence[str],
        difficulty: Optional[str],
        created_by: int,
    ) -> int:
        """Queue a riddle. Raises ValueError if the question or answer is unusable."""
        question = question.strip()
        answer = answer.strip()
        if not question:
            raise ValueError("The riddle needs a question.")
        if not normalize_answer(answer):
            raise ValueError("The answer must contain letters or numbers.")

        accepted = {normalize_answer(answer)}
        unique_aliases = []
        for alias in (alias.strip() for alias in aliases):
            normalized = normalize_answer(alias)
            if normalized and normalized not in accepted:
                accepted.add(normalized)
                unique_aliases.append(alias)
        if any(len(text) > MAX_ANSWER_LENGTH for text in (answer, *unique_aliases)):
            raise ValueError(
                f"Answers must be {MAX_ANSWER_LENGTH} characters or fewer."
            )
        return await self.model.add_riddle(
            question, answer, unique_aliases, difficulty, created_by
        )

    async def open_next_riddle(self, now: datetime) -> Optional[Dict[str, Any]]:
        """Activate the next queued riddle, or return None if the queue is empty."""
        async with self._riddle_lock:
            if await self.model.get_active_riddle():
                raise RiddleAlreadyActiveError("Another riddle is still active.")
            riddle = await self.model.get_next_queued_riddle()
            if not riddle or not await self.model.activate_riddle(
                riddle["id"], utc_naive(now)
            ):
                return None
            return await self.model.get_active_riddle()

    async def close_active_riddle(self, now: datetime) -> Optional[RiddleResults]:
        """Close the active riddle and return its results, or None if none is active."""
        async with self._riddle_lock:
            riddle = await self.model.get_active_riddle()
            if not riddle:
                return None
            await self.model.close_riddle(riddle["id"], utc_naive(now))
            return RiddleResults(riddle, await self.model.get_solvers(riddle["id"]))

    async def return_to_queue(self, riddle_id: int) -> bool:
        """Put back an active riddle that was never shown to anyone."""
        async with self._riddle_lock:
            return await self.model.requeue_riddle(riddle_id)

    async def get_results(self, riddle: Dict[str, Any]) -> RiddleResults:
        return RiddleResults(riddle, await self.model.get_solvers(riddle["id"]))

    # ==================== SCHEDULE ====================
    # What is due is worked out from the saved riddles, so a restart never skips
    # or repeats a step. Returned times are naive UTC, like the saved ones.

    def last_post_time(self, now: datetime) -> datetime:
        return self._post_schedule.latest(utc_naive(now))

    def results_time(self, riddle: Dict[str, Any]) -> datetime:
        """When a posted riddle closes and its results are announced."""
        return self._results_schedule.next(riddle["posted_at"])

    def are_results_due(self, riddle: Dict[str, Any], now: datetime) -> bool:
        return utc_naive(now) >= self.results_time(riddle)

    def post_deadline(self, now: datetime) -> datetime:
        """Until when this week's riddle may still be posted late."""
        return self.last_post_time(now) + LATE_POST_LIMIT

    def in_post_window(self, now: datetime) -> bool:
        return utc_naive(now) < self.post_deadline(now)

    def is_post_due(
        self, latest_riddle: Optional[Dict[str, Any]], now: datetime
    ) -> bool:
        """Whether this week's riddle still has to be posted."""
        if not self.in_post_window(now):
            return False
        return (
            latest_riddle is None
            or latest_riddle["posted_at"] < self.last_post_time(now)
        )

    async def get_queue(
        self, now: datetime
    ) -> List[Tuple[Dict[str, Any], Optional[datetime]]]:
        """Queued riddles with their expected posting time (None = right away)."""
        queued = await self.model.get_queued_riddles()
        due = self.is_post_due(await self.model.get_latest_posted_riddle(), now)
        next_post = self._post_schedule.next(utc_naive(now))
        times = [next_post + timedelta(weeks=week) for week in range(len(queued))]
        return list(zip(queued, [None, *times] if due else times))

    # ==================== ANSWERS ====================

    @staticmethod
    def is_correct(riddle: Dict[str, Any], answer: str) -> bool:
        accepted = (riddle["answer_canonical"], *riddle["aliases"])
        return normalize_answer(answer) in {normalize_answer(text) for text in accepted}

    def streak_bonus_percent(self, streak: int) -> int:
        """Bonus for a streak, counting the riddle just solved (1 = no bonus)."""
        return min(
            max(streak - 1, 0) * self.config.streak_bonus_percent_per_riddle,
            self.config.streak_bonus_max_percent,
        )

    def points_for(self, placement: int, streak: int) -> int:
        """Placement points plus streak bonus, with halves rounded up."""
        if placement <= len(self.config.placement_points):
            base = self.config.placement_points[placement - 1]
        else:
            base = self.config.participation_points
        return (base * (100 + self.streak_bonus_percent(streak)) + 50) // 100

    async def _closed_streak(self, discord_id: int) -> int:
        """Closed riddles solved in a row. Weeks without a riddle are not counted."""
        streak = 0
        for solved in await self.model.get_closed_riddle_results(discord_id):
            if not solved:
                break
            streak += 1
        return streak

    async def get_streak(self, discord_id: int) -> int:
        """Current streak. An active riddle only counts once it is solved."""
        streak = await self._closed_streak(discord_id)
        riddle = await self.model.get_active_riddle()
        if riddle:
            answers = await self.model.get_member_answers(riddle["id"], discord_id)
            streak += any(answer["is_correct"] for answer in answers)
        return streak

    async def _check_member(
        self, riddle: Optional[Dict[str, Any]], discord_id: int, now: datetime
    ) -> AnswerResult:
        if not riddle:
            return AnswerResult(AnswerStatus.CLOSED)
        answers = await self.model.get_member_answers(riddle["id"], discord_id)
        if any(answer["is_correct"] for answer in answers):
            return AnswerResult(AnswerStatus.ALREADY_SOLVED)

        answers_left = self.config.max_answers_per_riddle - len(answers)
        if answers_left <= 0:
            return AnswerResult(AnswerStatus.NO_ANSWERS_LEFT)
        if answers:
            retry_at = answers[-1]["submitted_at"] + timedelta(
                minutes=self.config.wrong_answer_cooldown_minutes
            )
            if now < retry_at:
                return AnswerResult(
                    AnswerStatus.COOLDOWN,
                    answers_left=answers_left,
                    retry_at=retry_at.replace(tzinfo=timezone.utc),
                )
        return AnswerResult(AnswerStatus.CAN_ANSWER, answers_left=answers_left)

    async def check_can_answer(
        self, riddle_id: int, discord_id: int, now: datetime
    ) -> AnswerResult:
        """Check whether a member may answer, without using up an answer."""
        riddle = await self.model.get_active_riddle()
        if riddle and riddle["id"] != riddle_id:
            riddle = None
        return await self._check_member(riddle, discord_id, utc_naive(now))

    async def submit_answer(
        self,
        riddle_id: int,
        discord_id: int,
        pilot_id: Optional[int],
        answer: str,
        now: datetime,
    ) -> AnswerResult:
        """Check and save one answer. Blank answers are not counted."""
        answer = answer.strip()
        submitted_at = utc_naive(now)
        async with self._riddle_lock:
            for attempt in range(MAX_SAVE_ATTEMPTS):
                check = await self.check_can_answer(riddle_id, discord_id, now)
                if check.status is not AnswerStatus.CAN_ANSWER:
                    return check
                if not normalize_answer(answer) or len(answer) > MAX_ANSWER_LENGTH:
                    return AnswerResult(
                        AnswerStatus.INVALID, answers_left=check.answers_left
                    )

                riddle = await self.model.get_active_riddle()
                if not self.is_correct(riddle, answer):
                    await self.model.save_wrong_answer(
                        riddle_id, discord_id, pilot_id, answer, submitted_at
                    )
                    answers_left = check.answers_left - 1
                    retry_at = None
                    if answers_left:
                        retry_at = submitted_at.replace(
                            tzinfo=timezone.utc
                        ) + timedelta(minutes=self.config.wrong_answer_cooldown_minutes)
                    return AnswerResult(
                        AnswerStatus.WRONG, answers_left=answers_left, retry_at=retry_at
                    )

                streak = await self._closed_streak(discord_id) + 1
                placement = await self.model.get_next_placement(riddle_id)
                points = self.points_for(placement, streak)
                try:
                    await self.model.save_correct_answer(
                        riddle_id,
                        discord_id,
                        pilot_id,
                        answer,
                        placement,
                        points,
                        submitted_at,
                    )
                except RiddleConflictError:
                    # Another bot process saved first; check again and retry.
                    if attempt == MAX_SAVE_ATTEMPTS - 1:
                        raise
                    continue
                return AnswerResult(
                    AnswerStatus.CORRECT,
                    placement=placement,
                    points=points,
                    streak=streak,
                    bonus_percent=self.streak_bonus_percent(streak),
                )
        raise RuntimeError("The answer could not be saved.")

    # ==================== SHOP ====================

    async def stock_left(self) -> Dict[str, int]:
        """What is left of each limited item. Every new riddle restocks the shop."""
        riddle = await self.model.get_latest_posted_riddle()
        sold = await self.model.count_sold_since(riddle["posted_at"] if riddle else None)
        return {
            item_key: max(stock - sold.get(item_key, 0), 0)
            for item_key, stock in self.config.shop_weekly_stock.items()
        }

    def next_restock(self, now: datetime) -> datetime:
        """When the next riddle, and with it new stock, is planned."""
        return self._post_schedule.next(utc_naive(now))

    async def purchase(
        self, discord_id: int, item_key: str, now: datetime
    ) -> PurchaseResult:
        """Buy a shop item. The purchase stays pending until it is delivered."""
        cost = self.config.shop_prices.get(item_key)
        if cost is None:
            return PurchaseResult(PurchaseStatus.UNKNOWN_ITEM)

        async with self._shop_lock:
            if item_key == SOLVER_ROLE_ITEM and await self.model.has_purchased(
                discord_id, item_key
            ):
                return PurchaseResult(PurchaseStatus.ALREADY_OWNED, cost=cost)
            if (await self.stock_left()).get(item_key) == 0:
                return PurchaseResult(PurchaseStatus.SOLD_OUT, cost=cost)

            purchase_id = await self.model.create_purchase(
                discord_id, item_key, cost, utc_naive(now)
            )
            balance = await self.model.get_balance(discord_id)
            if purchase_id is None:
                return PurchaseResult(
                    PurchaseStatus.NOT_ENOUGH_POINTS, balance=balance, cost=cost
                )
            return PurchaseResult(
                PurchaseStatus.PURCHASED,
                balance=balance,
                cost=cost,
                purchase_id=purchase_id,
            )

    async def fulfill_purchase(self, purchase_id: int, staff_id: int) -> bool:
        """Mark a purchase as delivered. Returns False if it was already handled."""
        return await self.model.fulfill_purchase(purchase_id, staff_id)

    async def cancel_purchase(
        self, purchase_id: int, staff_id: int, now: datetime
    ) -> bool:
        """Cancel and refund a purchase. Returns False if it was already handled."""
        return await self.model.cancel_purchase(purchase_id, staff_id, utc_naive(now))
