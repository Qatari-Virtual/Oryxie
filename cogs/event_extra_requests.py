"""Lets Event Coordinators and Event Leaders ask the CMO to lead one more event.

The rules live in `services/events/extra_events.py`. The request and its answer are
posted in the weekly event thread. Every step is saved, so the bot goes on where it
stopped after a restart.
"""

import asyncio
import logging
import re
from datetime import date, datetime, timedelta
from typing import Dict, Optional, Tuple

import discord
from discord.ext import commands, tasks

from cogs.cog_helpers import get_channel, timestamp, utc_now
from database.events_model import SavedItem
from services.events.extra_events import (
    ANSWERED,
    CLOSED,
    OPEN,
    Answer,
    ExtraEventService,
    is_long_over,
)
from services.events.parser import display_event_time

logger = logging.getLogger(__name__)

RETRY_DELAY = timedelta(minutes=15)
HISTORY_LIMIT = 200
_COG_NAME = "EventExtraRequestsCog"
_BUTTONS = {
    "approve": ("Approve", discord.ButtonStyle.success),
    "deny": ("Deny", discord.ButtonStyle.danger),
    "withdraw": ("Cancel request", discord.ButtonStyle.secondary),
}


class RequestButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"extra_event:(?P<action>approve|deny|withdraw):(?P<key>L[0-9a-f]{9})",
):
    """Its ID contains the key of the request, so it keeps working after a restart."""

    def __init__(self, action: str, key: str):
        label, style = _BUTTONS[action]
        super().__init__(
            discord.ui.Button(
                label=label, style=style, custom_id=f"extra_event:{action}:{key}"
            )
        )
        self.action = action
        self.key = key

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: "re.Match[str]",
    ):
        return cls(match["action"], match["key"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog(_COG_NAME)
        if cog is None:
            await interaction.response.send_message(
                "This isn't available right now. Please try again later.",
                ephemeral=True,
            )
            return
        await cog.handle_button(interaction, self.action, self.key)


def _request_view(item: SavedItem) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in _BUTTONS:
        view.add_item(RequestButton(action, item.key))
    return view


def _is_request_message(message: discord.Message, item: SavedItem) -> bool:
    return any(
        getattr(button, "custom_id", None) == f"extra_event:approve:{item.key}"
        for row in message.components
        for button in getattr(row, "children", ())
    )


def _event_text(item: SavedItem) -> str:
    event_date = date.fromisoformat(item.data["event_date"]).strftime("%d %b")
    event_time = display_event_time(item.data["selected_time"] or "")
    details = f"{event_date}, {event_time}" if event_time else event_date
    return f"**{item.data['event_name']}** ({details})"


def _request_text(item: SavedItem) -> str:
    return (
        f"<@{item.member_id}> asks to lead one more event this week: "
        f"{_event_text(item)}.\n"
        f"They already lead: {', '.join(item.data['led_events'])}."
    )


def _outcome_text(item: SavedItem) -> str:
    """How the request ended, for the request message."""
    answer = Answer(item.data["answer"])
    by_and_when = (
        f"by <@{item.data['answered_by']}> on "
        f"{timestamp(datetime.fromisoformat(item.data['answered_at']))}"
    )
    return {
        Answer.APPROVED: f"**Approved** {by_and_when}",
        Answer.DENIED: f"**Denied** {by_and_when}",
        Answer.WITHDRAWN: f"**Request cancelled** {by_and_when}",
        Answer.FULL: "**Closed:** someone else took the last spot.",
        Answer.DEPARTED: "**Closed:** the event has departed.",
        Answer.REMOVED: "**Closed:** the event was removed from the schedule.",
        Answer.CLAIMED: "**Closed:** they claimed the event without needing approval.",
    }[answer]


def _ping_text(item: SavedItem) -> Optional[str]:
    """The answer for the person, or None if they don't need a ping."""
    name = f"**{item.data['event_name']}**"
    return {
        Answer.APPROVED: f"your request was approved. You now lead {name}.",
        Answer.DENIED: f"your request to lead {name} was denied.",
        Answer.FULL: (
            f"someone else took the last spot of {name}, so the request is closed."
        ),
        Answer.REMOVED: (
            f"{name} was removed from the schedule, so your request is closed."
        ),
    }.get(Answer(item.data["answer"]))


class EventExtraRequestsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.model = bot.events_model
        self.events_service = bot.events_service
        self.config = bot.events_service.config
        self.service = ExtraEventService(bot.events_model)
        # One change at a time, so a click and the schedule never both post something.
        self._lock = asyncio.Lock()
        self._retry_at: Dict[str, datetime] = {}

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(RequestButton)
        self.check_requests.start()

    async def cog_unload(self) -> None:
        self.check_requests.cancel()
        self.bot.remove_dynamic_items(RequestButton)

    # ==================== SCHEDULE ====================

    @tasks.loop(minutes=1)
    async def check_requests(self) -> None:
        try:
            await self.run_checks(utc_now())
        except Exception:
            logger.exception("Could not check the requests for extra events.")

    @check_requests.before_loop
    async def before_check_requests(self) -> None:
        await self.bot.wait_until_ready()

    async def run_checks(self, now: datetime) -> None:
        """Finish what a crash stopped, and end requests that can't be approved."""
        for found in await self.service.unfinished():
            if now < self._retry_at.get(found.key, now):
                continue
            async with self._lock:
                try:
                    # Someone may have clicked a button in the meantime.
                    item = await self.model.get_saved_item_by_key(found.key)
                    if item.status == OPEN:
                        reason = await self.service.reason_to_end(item, now)
                        if reason is None:
                            if not item.data.get("message_id"):
                                await self._post_request(item, now)
                        else:
                            item = await self.service.end(item, reason, now)
                    if item is not None and item.status == ANSWERED:
                        await self._close(item, now)
                    self._retry_at.pop(found.key, None)
                except Exception:
                    self._retry_at[found.key] = now + RETRY_DELAY
                    logger.exception(
                        "Extra event request %s failed; retrying in 15 minutes.",
                        found.key,
                    )

    # ==================== ASKING ====================

    async def ask(
        self,
        interaction: discord.Interaction,
        week_id: str,
        week_start: date,
        event: dict,
        selected_time: Optional[str],
        led_events: Tuple[str, ...],
    ) -> str:
        """Save and post a request. Returns the text for the person who asked."""
        now = utc_now()
        async with self._lock:
            item, is_new = await self.service.ask(
                interaction.user.id,
                week_id,
                week_start,
                event,
                selected_time,
                led_events,
                now,
            )
            if item is None:
                return "Your last request is still being closed. Try again in a minute."
            try:
                message = await self._get_request_message(item)
                if message is None:
                    message = await self._post_request(item, now)
            except Exception:
                logger.exception("Could not post extra event request %s.", item.key)
                return (
                    "Your request is saved, but I couldn't post it in the weekly "
                    "event thread yet. I'll keep trying."
                )
        if is_new:
            return (
                f"I asked the CMO: {message.jump_url}\nYou'll get a ping there with "
                "the answer. The event isn't reserved until then."
            )
        return f"You already asked the CMO for this event: {message.jump_url}"

    async def _get_request_message(
        self, item: SavedItem
    ) -> Optional[discord.Message]:
        if not item.data.get("message_id"):
            return None
        try:
            thread = await get_channel(self.bot, item.data["thread_id"])
            return await thread.fetch_message(item.data["message_id"])
        except discord.NotFound:
            return None

    async def _post_request(self, item: SavedItem, now: datetime) -> discord.Message:
        thread = await self._get_thread(item)
        # The bot may have stopped after posting it, but before saving that.
        message = await self._find_message(
            thread, None, lambda message: _is_request_message(message, item)
        )
        if message is None:
            message = await thread.send(
                f"<@&{self.config.cmo_role_id}> {_request_text(item)}",
                view=_request_view(item),
                allowed_mentions=self._mentions(cmo=True),
            )
        await self.service.save(
            item, OPEN, now, message_id=message.id, thread_id=thread.id
        )
        return message

    # ==================== BUTTONS ====================

    async def handle_button(
        self, interaction: discord.Interaction, action: str, key: str
    ) -> None:
        is_cmo = self.config.cmo_role_id in {
            role.id for role in getattr(interaction.user, "roles", ())
        }
        if action != "withdraw" and not is_cmo:
            await interaction.response.send_message(
                "Only the CMO can answer this request.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with self._lock:
                text = await self._answer(interaction, action, key)
        except Exception:
            logger.exception("Could not answer extra event request %s.", key)
            text = "Something went wrong. Please try again in a minute."
        await interaction.followup.send(text, ephemeral=True)

    async def _answer(
        self, interaction: discord.Interaction, action: str, key: str
    ) -> str:
        now, user = utc_now(), interaction.user
        item = await self.model.get_saved_item_by_key(key)
        if (
            item is None
            or item.status != OPEN
            or item.data.get("message_id", interaction.message.id)
            != interaction.message.id
        ):
            return "This request was already closed."
        if not item.data.get("message_id"):
            item = await self.service.save(
                item,
                OPEN,
                now,
                message_id=interaction.message.id,
                thread_id=interaction.channel_id,
            )

        name = f"**{item.data['event_name']}**"
        if action == "withdraw":
            if user.id != item.member_id:
                return "Only the person who asked can cancel this request."
            answered = await self.service.end(item, Answer.WITHDRAWN, now, user.id)
            text = f"Your request to lead {name} is cancelled."
        elif reason := await self.service.reason_to_end(item, now):
            answered = await self.service.end(item, reason, now)
            text = "This request can't be answered anymore."
        elif action == "deny":
            answered = await self.service.end(item, Answer.DENIED, now, user.id)
            text = f"Denied. <@{item.member_id}> gets a ping."
        else:
            answered = await self.service.approve(item, user.id, now)
            text = f"Approved. <@{item.member_id}> now leads {name}."
        if answered is None:
            return f"{name} can't be claimed right now. Please try again in a minute."
        logger.info(
            "Extra event request %s: %s after a click by user %s.",
            key,
            answered.data["answer"],
            user.id,
        )
        try:
            await self._close(answered, now)
        except Exception:
            # The answer is saved, so the schedule finishes this.
            logger.exception("Could not finish extra event request %s yet.", key)
            text += " I couldn't update everything yet, but I'll keep trying."
        return text

    # ==================== TELLING THE ANSWER ====================

    async def _close(self, item: SavedItem, now: datetime) -> None:
        """Show the answer in the request message, and ping the person."""
        if not is_long_over(item, now):
            if item.data["answer"] == Answer.APPROVED:
                await self._announce_claim(item)
            request_message = await self._get_request_message(item)
            if request_message is not None:
                await request_message.edit(
                    content=f"{_request_text(item)}\n{_outcome_text(item)}",
                    view=None,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            await self._ping_once(item)
        await self.service.save(item, CLOSED, now)

    async def _announce_claim(self, item: SavedItem) -> None:
        """Do what `/claim_event` does after a claim.

        The bot also does this by itself later, so a problem doesn't stop the answer.
        """
        try:
            await self.events_service.sync_announcement_event_lead(
                item.week_id, item.event_id
            )
            claim = await self.model.get_claim(
                item.week_id, item.event_id, item.member_id
            )
            if claim:
                await self.events_service.send_claim_notification(claim)
        except Exception:
            logger.exception("Could not announce the claim of request %s.", item.key)

    async def _ping_once(self, item: SavedItem) -> None:
        text = _ping_text(item)
        if text is None:
            return
        # The CMO also has to know that there is nothing left to answer.
        tell_cmo = item.data["answer"] == Answer.FULL
        mentions = f"<@{item.member_id}>"
        if tell_cmo:
            mentions += f" <@&{self.config.cmo_role_id}>"
        content = f"{mentions} {text}"
        thread = await self._get_thread(item)
        # The bot may have stopped right after the ping. Only look after the request
        # message, because an earlier request can have had the same answer.
        after = item.data.get("message_id")
        if await self._find_message(
            thread, after, lambda message: message.content == content
        ):
            return
        await thread.send(
            content, allowed_mentions=self._mentions(item.member_id, cmo=tell_cmo)
        )

    # ==================== HELPERS ====================

    async def _get_thread(self, item: SavedItem) -> discord.abc.Messageable:
        week = await self.model.get_week(item.week_id)
        return await get_channel(self.bot, week["thread_id"])

    async def _find_message(
        self, thread: discord.abc.Messageable, after: Optional[int], matches
    ) -> Optional[discord.Message]:
        async for message in thread.history(
            limit=HISTORY_LIMIT,
            after=discord.Object(after) if after else None,
            oldest_first=False,
        ):
            if message.author.id == self.bot.user.id and matches(message):
                return message
        return None

    def _mentions(
        self, member_id: Optional[int] = None, *, cmo: bool
    ) -> discord.AllowedMentions:
        return discord.AllowedMentions(
            everyone=False,
            users=[discord.Object(member_id)] if member_id else False,
            roles=[discord.Object(self.config.cmo_role_id)] if cmo else False,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventExtraRequestsCog(bot))
