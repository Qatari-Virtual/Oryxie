"""Weekly entertainment riddle: posting, private answers, results and staff queue.

Rules and scheduling live in `services/riddle_service.py`. Every scheduled step
checks what is already saved or posted first, so it is safe to repeat after a
restart or an error.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from services.riddle_service import (
    MAX_ANSWER_LENGTH,
    AnswerResult,
    AnswerStatus,
    RiddleResults,
)
from services.staff_roles import roles_at_or_above

logger = logging.getLogger("oryxie.cogs.riddles_cog")

SUBMIT_BUTTON_ID = "riddle:submit_answer"
EMBED_COLOR = 0x5C0632
MAX_QUESTION_LENGTH = 1000
QUEUE_LIMIT = 10
RESULTS_LIMIT = 20
HISTORY_LIMIT = 200
# Discord drops a button press after 3 seconds, and a form can't be deferred.
FORM_CHECK_SECONDS = 1.5
RETRY_DELAY = timedelta(minutes=5)
RESULTS_RECOVERY_LIMIT = timedelta(hours=24)

UNAVAILABLE_MESSAGE = (
    "Riddles aren't available right now. Please try again in a few minutes."
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime, style: str = "F") -> str:
    """Show a time in each reader's own time zone. Saved times are naive UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return discord.utils.format_dt(value, style)


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _riddle_footer(riddle_id: int) -> str:
    return f"Riddle #{riddle_id}"


def _results_footer(riddle_id: int) -> str:
    return f"Results for Riddle #{riddle_id}"


def _is_closed_message(message: discord.Message) -> bool:
    """Whether a riddle message already has its answer button disabled."""
    buttons = [
        item
        for row in message.components
        for item in getattr(row, "children", [])
        if getattr(item, "custom_id", None) == SUBMIT_BUTTON_ID
    ]
    return not buttons or all(button.disabled for button in buttons)


def answer_message(result: AnswerResult) -> str:
    """The private reply for an answer, or for a press that can't be answered."""
    status = result.status
    if status is AnswerStatus.CORRECT:
        bonus = (
            f" (includes a {result.bonus_percent}% streak bonus)"
            if result.bonus_percent
            else ""
        )
        return (
            "✅ **Correct!**\n"
            f"Place: **#{result.placement}**\n"
            f"Points earned: **{result.points}**{bonus}\n"
            f"Streak: **{_count(result.streak, 'riddle')}**\n\n"
            "Please keep the answer to yourself until the results are out."
        )
    if status is AnswerStatus.WRONG:
        if not result.answers_left:
            return "❌ Not quite, and that was your last answer for this riddle."
        return (
            f"❌ Not quite. You have {_count(result.answers_left, 'answer')} left "
            f"and can try again {_timestamp(result.retry_at, 'R')}."
        )
    if status is AnswerStatus.COOLDOWN:
        return (
            f"⏳ You can answer again {_timestamp(result.retry_at, 'R')}. "
            f"You have {_count(result.answers_left, 'answer')} left."
        )
    if status is AnswerStatus.INVALID:
        return (
            "That answer has no letters or numbers to check, so it didn't count. "
            "Please try again."
        )
    if status is AnswerStatus.ALREADY_SOLVED:
        return "✅ You already solved this riddle. Results are announced when it closes."
    if status is AnswerStatus.NO_ANSWERS_LEFT:
        return "You have used all your answers for this riddle."
    return "This riddle is closed, so answers no longer count."


class AnswerModal(discord.ui.Modal, title="Submit Your Answer"):
    answer = discord.ui.TextInput(label="Your answer", max_length=MAX_ANSWER_LENGTH)

    def __init__(self, cog: "RiddlesCog", message_id: int):
        super().__init__()
        self.cog = cog
        self.message_id = message_id

    async def on_submit(self, interaction: discord.Interaction):
        submitted_at = _utc_now()
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            text = await self.cog.submit_answer(
                interaction.user.id, self.message_id, self.answer.value, submitted_at
            )
        except Exception:
            logger.exception("Could not check a riddle answer")
            text = (
                "Something went wrong and your answer may not have been saved. "
                "Please try again in a few minutes."
            )
        await interaction.followup.send(text, ephemeral=True)


class RiddleView(discord.ui.View):
    def __init__(self, cog: "RiddlesCog", closed: bool = False):
        super().__init__(timeout=None)
        self.cog = cog
        if closed:
            self.submit_button.disabled = True
            self.submit_button.label = "Results Announced"
            self.submit_button.style = discord.ButtonStyle.secondary

    @discord.ui.button(
        label="Submit Answer",
        style=discord.ButtonStyle.primary,
        custom_id=SUBMIT_BUTTON_ID,
    )
    async def submit_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.open_answer_form(interaction)


class AddRiddleModal(discord.ui.Modal, title="Add a Riddle"):
    question = discord.ui.TextInput(
        label="Riddle",
        style=discord.TextStyle.paragraph,
        max_length=MAX_QUESTION_LENGTH,
    )
    answer = discord.ui.TextInput(label="Answer", max_length=MAX_ANSWER_LENGTH)
    aliases = discord.ui.TextInput(
        label="Other accepted answers (one per line)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
    )

    def __init__(self, cog: "RiddlesCog", difficulty: Optional[str]):
        super().__init__()
        self.cog = cog
        self.difficulty = difficulty

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            riddle_id = await self.cog.service.add_riddle(
                self.question.value,
                self.answer.value,
                self.aliases.value.splitlines(),
                self.difficulty,
                interaction.user.id,
            )
        except ValueError as error:
            await self._reply_not_saved(interaction, str(error))
            return
        except Exception:
            logger.exception("Could not save a new riddle")
            await self._reply_not_saved(
                interaction, "The database could not save it. Please try again later."
            )
            return

        text = f"✅ Riddle #{riddle_id} added to the queue."
        try:
            for riddle, post_at in await self.cog.service.get_queue(_utc_now()):
                if riddle["id"] == riddle_id:
                    text += f" Posting: {self.cog.describe_post_time(post_at)}."
        except Exception:
            logger.exception("Could not work out when riddle %s is posted", riddle_id)
        await interaction.followup.send(text, ephemeral=True)

    async def _reply_not_saved(self, interaction: discord.Interaction, reason: str):
        # Discord clears the form, so give the text back to copy.
        embed = discord.Embed(
            title="Your text", description=self.question.value, color=EMBED_COLOR
        )
        embed.add_field(name="Answer", value=self.answer.value, inline=False)
        if self.aliases.value:
            embed.add_field(
                name="Other accepted answers", value=self.aliases.value, inline=False
            )
        await interaction.followup.send(
            f"The riddle was not saved. {reason}", embed=embed, ephemeral=True
        )


class RiddlesCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.service = bot.riddle_service
        self.model = bot.riddles_model
        self.config = self.service.config
        self.staff_roles = roles_at_or_above(self.config.minimum_staff_role)
        self._retry_at: Optional[datetime] = None
        self._announced_riddle_id: Optional[int] = None
        self._alerted_post_time: Optional[datetime] = None

    async def cog_load(self):
        # Keeps the buttons on existing messages working after a restart.
        self.bot.add_view(RiddleView(self))
        self.riddle_schedule.start()

    async def cog_unload(self):
        self.riddle_schedule.cancel()

    # ==================== SCHEDULE ====================

    @tasks.loop(minutes=1)
    async def riddle_schedule(self):
        now = _utc_now()
        if self._retry_at and now < self._retry_at:
            return
        try:
            await self.run_schedule(now)
            self._retry_at = None
        except Exception:
            self._retry_at = now + RETRY_DELAY
            logger.exception(
                "The riddle schedule failed; retrying in %s minutes",
                int(RETRY_DELAY.total_seconds() // 60),
            )

    @riddle_schedule.before_loop
    async def before_riddle_schedule(self):
        await self.bot.wait_until_ready()

    async def run_schedule(self, now: datetime) -> None:
        """Do whatever is due. Does nothing if everything is up to date."""
        riddle = await self.model.get_active_riddle()
        if riddle and not riddle["posted_message_id"]:
            await self._publish(riddle, now)
            return
        if riddle:
            if not self.service.are_results_due(riddle, now):
                return
            await self.service.close_active_riddle(now)

        latest = await self.model.get_latest_posted_riddle()
        if latest and latest["id"] != self._announced_riddle_id:
            await self._announce_results(latest, now)
            self._announced_riddle_id = latest["id"]

        if not self.service.is_post_due(latest, now):
            return
        # Check the channel first, so a riddle isn't opened with nowhere to go.
        await self._get_channel(self.config.riddle_channel_id)
        riddle = await self.service.open_next_riddle(now)
        if riddle:
            await self._publish(riddle, now)
        else:
            await self._alert_empty_queue(now)

    async def _get_channel(self, channel_id: int) -> discord.abc.Messageable:
        channel_id = int(channel_id)
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            channel = await self.bot.fetch_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            raise RuntimeError(f"Channel {channel_id} can't receive messages.")
        return channel

    async def _find_post(
        self, channel: discord.abc.Messageable, footer: str, since: datetime
    ) -> Optional[discord.Message]:
        """Find a message the bot sent but didn't manage to record."""
        after = since.replace(tzinfo=timezone.utc) - timedelta(minutes=5)
        async for message in channel.history(
            limit=HISTORY_LIMIT, after=after, oldest_first=True
        ):
            if message.author.id == self.bot.user.id and any(
                embed.footer.text == footer for embed in message.embeds
            ):
                return message
        return None

    async def _publish(self, riddle: Dict[str, Any], now: datetime) -> None:
        """Post an active riddle that has no saved message yet."""
        channel = await self._get_channel(self.config.riddle_channel_id)
        message = await self._find_post(
            channel, _riddle_footer(riddle["id"]), riddle["posted_at"]
        )
        if message is None:
            if not self.service.in_post_window(now):
                await self.service.return_to_queue(riddle["id"])
                logger.warning(
                    "Riddle %s was never posted; returned it to the queue", riddle["id"]
                )
                return
            message = await channel.send(
                embed=self._riddle_embed(riddle), view=RiddleView(self)
            )
        await self.model.set_riddle_message(riddle["id"], channel.id, message.id)
        logger.info("Posted riddle %s", riddle["id"])

    async def _announce_results(self, riddle: Dict[str, Any], now: datetime) -> None:
        """Post the results and disable the riddle's button, unless already done."""
        channel = await self._get_channel(
            riddle["posted_channel_id"] or self.config.riddle_channel_id
        )
        try:
            original = await channel.fetch_message(int(riddle["posted_message_id"]))
        except discord.NotFound:
            original = None
            closed_at = riddle["closed_at"].replace(tzinfo=timezone.utc)
            if now - closed_at > RESULTS_RECOVERY_LIMIT:
                return
        # The button is disabled last, so this means the results are already out.
        if original and _is_closed_message(original):
            return

        footer = _results_footer(riddle["id"])
        if not await self._find_post(channel, footer, riddle["closed_at"]):
            results = await self.service.get_results(riddle)
            await channel.send(embed=self._results_embed(results))
        if original:
            await original.edit(
                embed=self._riddle_embed(riddle, closed=True),
                view=RiddleView(self, closed=True),
            )
        logger.info("Announced the results of riddle %s", riddle["id"])

    async def _alert_empty_queue(self, now: datetime) -> None:
        post_time = self.service.last_post_time(now)
        if self._alerted_post_time == post_time:
            return
        channel = await self._get_channel(self.config.staff_log_channel_id)
        await channel.send(
            "⚠️ **No riddle was posted because the queue is empty.**\n"
            "Add one with `/riddle-add` before "
            f"{_timestamp(self.service.post_deadline(now))} and it will be posted right "
            "away. After that, this week is skipped. Streaks are not affected."
        )
        self._alerted_post_time = post_time

    # ==================== EMBEDS ====================

    def _riddle_embed(
        self, riddle: Dict[str, Any], closed: bool = False
    ) -> discord.Embed:
        embed = discord.Embed(
            title="Previous Riddle" if closed else "🧩 Weekly Riddle",
            description=riddle["question"],
            color=discord.Color.dark_grey() if closed else EMBED_COLOR,
        )
        if riddle["difficulty"]:
            embed.add_field(name="Difficulty", value=str(riddle["difficulty"]).title())
        if closed:
            embed.add_field(name="Status", value="Disabled (Results Announced)")
        else:
            config = self.config
            places = " / ".join(str(points) for points in config.placement_points)
            embed.add_field(
                name="Closes", value=_timestamp(self.service.results_time(riddle))
            )
            embed.add_field(
                name="How it works",
                value=(
                    "Press **Submit Answer** below. Only you can see your answer.\n"
                    f"You get {_count(config.max_answers_per_riddle, 'answer')}, with "
                    f"{_count(config.wrong_answer_cooldown_minutes, 'minute')} between "
                    "wrong ones.\n"
                    f"Points by place: {places}, then {config.participation_points} for "
                    "everyone else who solves it. Solving riddles in a row earns a bonus."
                ),
                inline=False,
            )
        embed.set_footer(text=_riddle_footer(riddle["id"]))
        return embed

    @staticmethod
    def _results_embed(results: RiddleResults) -> discord.Embed:
        riddle, solvers = results.riddle, results.solvers
        embed = discord.Embed(
            title="🏆 Riddle Results",
            description=riddle["question"],
            color=EMBED_COLOR,
        )
        embed.add_field(name="Answer", value=riddle["answer_canonical"], inline=False)
        lines = [
            f"**#{solver['placement']}** <@{solver['discord_id']}>: "
            f"{_count(solver['points_awarded'], 'point')}"
            for solver in solvers[:RESULTS_LIMIT]
        ]
        if len(solvers) > RESULTS_LIMIT:
            lines.append(f"…and {len(solvers) - RESULTS_LIMIT} more")
        embed.add_field(
            name=f"Solved by {_count(len(solvers), 'member')}" if solvers else "Solved by",
            value="\n".join(lines) or "Nobody solved this one.",
            inline=False,
        )
        embed.set_footer(text=_results_footer(riddle["id"]))
        return embed

    @staticmethod
    def describe_post_time(post_at: Optional[datetime]) -> str:
        return _timestamp(post_at) if post_at else "in the next few minutes"

    # ==================== ANSWERS ====================

    async def _get_riddle_for(self, message_id: int) -> Optional[Dict[str, Any]]:
        """The active riddle, if this is its message."""
        riddle = await self.model.get_active_riddle()
        # The ID is missing for a moment after posting, until it is saved.
        if riddle and int(riddle["posted_message_id"] or message_id) == message_id:
            return riddle
        return None

    async def _check_member(self, member_id: int, message_id: int) -> AnswerResult:
        riddle = await self._get_riddle_for(message_id)
        if not riddle:
            return AnswerResult(AnswerStatus.CLOSED)
        return await self.service.check_can_answer(riddle["id"], member_id, _utc_now())

    async def open_answer_form(self, interaction: discord.Interaction) -> None:
        message_id = interaction.message.id
        check = asyncio.create_task(self._check_member(interaction.user.id, message_id))
        done, _ = await asyncio.wait({check}, timeout=FORM_CHECK_SECONDS)
        # If the check is slow, open the form anyway: submitting checks again.
        if done:
            try:
                result = check.result()
            except Exception:
                logger.exception("Could not check whether a member can answer")
                await interaction.response.send_message(
                    UNAVAILABLE_MESSAGE, ephemeral=True
                )
                return
            if result.status is not AnswerStatus.CAN_ANSWER:
                await interaction.response.send_message(
                    answer_message(result), ephemeral=True
                )
                return
        await interaction.response.send_modal(AnswerModal(self, message_id))

    async def submit_answer(
        self, member_id: int, message_id: int, answer: str, submitted_at: datetime
    ) -> str:
        """Check and save an answer, and return the private reply."""
        riddle = await self._get_riddle_for(message_id)
        if not riddle:
            return answer_message(AnswerResult(AnswerStatus.CLOSED))
        pilot = await self.bot.pilots_model.get_pilot_by_discord_id(str(member_id))
        result = await self.service.submit_answer(
            riddle["id"],
            member_id,
            pilot["id"] if pilot else None,
            answer,
            submitted_at,
        )
        return answer_message(result)

    # ==================== COMMANDS ====================

    async def _require_staff(self, interaction: discord.Interaction) -> bool:
        if isinstance(interaction.user, discord.Member) and any(
            role.name.casefold() in self.staff_roles for role in interaction.user.roles
        ):
            return True
        await interaction.response.send_message(
            f"Only members with the {self.config.minimum_staff_role} role or higher "
            "can use this command.",
            ephemeral=True,
        )
        return False

    @app_commands.command(
        name="riddle-add", description="Staff: add a riddle to the weekly queue"
    )
    @app_commands.guild_only()
    @app_commands.describe(difficulty="Optional difficulty shown with the riddle")
    @app_commands.choices(
        difficulty=[
            app_commands.Choice(name=name, value=name.lower())
            for name in ("Easy", "Medium", "Hard")
        ]
    )
    async def riddle_add(
        self,
        interaction: discord.Interaction,
        difficulty: Optional[app_commands.Choice[str]] = None,
    ):
        if await self._require_staff(interaction):
            await interaction.response.send_modal(
                AddRiddleModal(self, difficulty.value if difficulty else None)
            )

    @app_commands.command(
        name="riddle-queue", description="Staff: see the riddles waiting to be posted"
    )
    @app_commands.guild_only()
    async def riddle_queue(self, interaction: discord.Interaction):
        if not await self._require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            queue = await self.service.get_queue(_utc_now())
        except Exception:
            logger.exception("Could not load the riddle queue")
            await interaction.followup.send(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        if not queue:
            await interaction.followup.send(
                "The queue is empty. Add a riddle with `/riddle-add`.", ephemeral=True
            )
            return

        embed = discord.Embed(
            title=f"Riddle Queue ({len(queue)})",
            description="These answers are for staff only.",
            color=EMBED_COLOR,
        )
        for riddle, post_at in queue[:QUEUE_LIMIT]:
            answers = ", ".join((riddle["answer_canonical"], *riddle["aliases"]))
            embed.add_field(
                name=f"Riddle #{riddle['id']}",
                value=(
                    f"{_shorten(riddle['question'], 200)}\n"
                    f"**Answers:** {_shorten(answers, 150)}\n"
                    f"**Posting:** {self.describe_post_time(post_at)}"
                ),
                inline=False,
            )
        if len(queue) > QUEUE_LIMIT:
            embed.set_footer(text=f"…and {len(queue) - QUEUE_LIMIT} more")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(
        name="riddle-points", description="See your riddle points and current streak"
    )
    @app_commands.guild_only()
    async def riddle_points(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            balance = await self.model.get_balance(interaction.user.id)
            streak = await self.service.get_streak(interaction.user.id)
        except Exception:
            logger.exception("Could not load a member's riddle points")
            await interaction.followup.send(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        embed = discord.Embed(title="Your Riddle Points", color=EMBED_COLOR)
        embed.add_field(name="Points", value=f"{balance:,}")
        embed.add_field(name="Streak", value=_count(streak, "riddle"))
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    if bot.riddle_service is None:
        logger.warning("The riddle settings are missing, so riddles are disabled.")
        return
    await bot.add_cog(RiddlesCog(bot))
