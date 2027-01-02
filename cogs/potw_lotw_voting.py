"""POTW/LOTW entries, staff voting, public voting and winners.

Members enter by choosing a category on their own forum post. After the cutoff, the
CMO or Marketing Manager approves the entries in the review channel. If there are more
than three, staff then vote in a thread until the Top 3 is clear. Members then vote on
the finalists in the public channel. The rules live in
`services/potw_lotw_service.py`.

Every step first checks what is already saved or posted, so it is safe to repeat
after a restart or an error.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import discord
from discord.ext import commands, tasks

from cogs.cog_helpers import count, get_channel, require_staff, timestamp, utc_now
from cogs.potw_lotw_message import week_heading
from services.events.config import CMO_ROLE_ID, MARKETING_MANAGER_ROLE_ID
from services.potw_lotw_service import (
    CATEGORIES,
    EntryResult,
    EntryStatus,
    RoundResults,
    RoundStep,
    StaffResult,
    StaffStatus,
    VoteStatus,
    WithdrawStatus,
    rank_entries,
    week_start,
)
from services.staff_roles import roles_at_or_above

logger = logging.getLogger("oryxie.cogs.potw_lotw_voting")

RETRY_DELAY = timedelta(minutes=5)
CATCH_UP_INTERVAL = timedelta(minutes=30)
ARCHIVED_POST_LIMIT = 50
POST_HISTORY_LIMIT = 20
STAFF_HISTORY_LIMIT = 500
PUBLIC_HISTORY_LIMIT = 200
SELECT_LIMIT = 25
CONFIRM_TIMEOUT_SECONDS = 180
THREAD_ARCHIVE_MINUTES = 4320
# They approve the entries before anyone votes.
REVIEWER_ROLE_IDS = (CMO_ROLE_ID, MARKETING_MANAGER_ROLE_ID)
STAFF_INTRO = "📋 **Staff check**"
PUBLIC_INTRO = "Time To Vote!"
WINNER_INTRO = "🏆 **Winner!**"
# Used if the winner role is missing. Otherwise the role itself is shown.
WINNER_TITLES = {"potw": "Champion Spotter", "lotw": "Smooth Operator"}
WINNER_PRAISE = {
    "potw": "for winning this week's POTW. Very, very nice shot.",
    "lotw": "for winning this LOTW. Nice landing.",
}
NO_ENTRIES_INTRO = "No {kind} posted for this week 😭"
NO_ENTRIES_JOKES = {
    "potw": (
        "200+ airports, endless sunsets, and not one screenshot? Our gallery is just a "
        "blank wall right now 🖼️"
    ),
    "lotw": (
        "So either everyone is still in the holding pattern, or those landings were too "
        "hard to show us 👀 We felt that one from here."
    ),
}
# Only shown if somebody has the winner role.
NO_ENTRIES_CROWN = {
    "potw": "{role} keeps the crown for another week without lifting a finger 👑",
    "lotw": "{role} keeps the crown for another week without even touching down 👑",
}
NO_ENTRIES_OUTRO = {
    "potw": "Please bring your cameras 📸",
    "lotw": "Butter only please 🧈",
}

LINK_PATTERN = re.compile(r"https?://\S+")
NO_PINGS = discord.AllowedMentions.none()
UNAVAILABLE_MESSAGE = (
    "Photo entries and voting aren't available right now. Please try again in a few "
    "minutes."
)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc)


def thread_name(photo_round: Dict[str, Any]) -> str:
    return week_heading(
        week_start(
            photo_round["year"], photo_round["month"], photo_round["week_number"]
        )
    )


def review_thread_name(photo_round: Dict[str, Any]) -> str:
    """POTW and LOTW share the review channel, so there the name says which it is."""
    return f"{photo_round['category'].upper()} {thread_name(photo_round)}"


def photo_word(category: str) -> str:
    return "picture" if category == "potw" else "landing"


def public_announcement(category: str, finalist_count: int, role: str) -> str:
    chosen = (
        "The finalist has been chosen"
        if finalist_count == 1
        else f"The top {finalist_count} have been chosen"
    )
    word = photo_word(category)
    return (
        f"{PUBLIC_INTRO}\n\n"
        f"Hey {role}\n\n"
        f"Thank you to all participants in this week's {category.upper()}.\n\n"
        f"{chosen} and it is now in your hands.\n\n"
        f"You can vote by clicking the button for the {word} you like.\n\n"
        f"📢 : Each member can only vote on ONE {word}."
    )


def find_media(message: discord.Message) -> Optional[discord.Attachment]:
    """The first photo or video. Only one per member counts."""
    return next(
        (
            attachment
            for attachment in message.attachments
            if (attachment.content_type or "").startswith(("image/", "video/"))
        ),
        None,
    )


def has_entry_content(message: discord.Message) -> bool:
    return bool(find_media(message) or LINK_PATTERN.search(message.content))


async def send_entry(
    channel: discord.abc.Messageable,
    source: discord.Message,
    text: str,
    size_limit: int,
    view: Optional[discord.ui.View] = None,
) -> discord.Message:
    """Post an entry with its photo or video.

    Discord's file links expire, so the file is uploaded again. If it is too large,
    the link to the original post is used instead.
    """
    text = f"{text}\n[Original post]({source.jump_url})"
    media = find_media(source)
    if media is None:
        link = LINK_PATTERN.search(source.content)
        if link:
            text += f"\n{link.group()}"
    elif media.size <= size_limit:
        try:
            return await channel.send(
                text,
                file=await media.to_file(),
                view=view,
                allowed_mentions=NO_PINGS,
            )
        except discord.HTTPException as error:
            if error.status not in (404, 413):
                raise
            logger.warning("Could not upload %s again: %s", source.jump_url, error)
            text += "\nThe file couldn't be copied here. Open the original post."
    else:
        text += "\nThe file is too large to show here. Open the original post."
    return await channel.send(text, view=view, allowed_mentions=NO_PINGS)


class EntryView(discord.ui.View):
    """Category buttons on a member's forum post."""

    def __init__(self, cog: "PotwLotwVotingCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="POTW", style=discord.ButtonStyle.primary, custom_id="photo_entry:potw"
    )
    async def potw(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.enter_post(interaction, "potw")

    @discord.ui.button(
        label="LOTW", style=discord.ButtonStyle.primary, custom_id="photo_entry:lotw"
    )
    async def lotw(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.enter_post(interaction, "lotw")


class StaffButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"photo_staff:(?P<action>vote|remove|pick|approve):(?P<id>[0-9]+)",
):
    """The entry or round ID is in the button, so it survives restarts."""

    STYLES = {
        "vote": ("Vote", discord.ButtonStyle.success),
        "remove": ("Remove Entry", discord.ButtonStyle.danger),
        "pick": ("Pick Finalists", discord.ButtonStyle.primary),
        "approve": ("Approve All", discord.ButtonStyle.success),
    }

    def __init__(self, action: str, item_id: int, label: Optional[str] = None):
        default_label, style = self.STYLES[action]
        super().__init__(
            discord.ui.Button(
                label=label or default_label,
                style=style,
                custom_id=f"photo_staff:{action}:{item_id}",
            )
        )
        self.action = action
        self.item_id = item_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: "re.Match[str]",
    ):
        return cls(match["action"], int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("PotwLotwVotingCog")
        if cog is None:
            await interaction.response.send_message(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        handler = {
            "vote": cog.vote,
            "remove": cog.ask_to_remove,
            "pick": cog.show_pick_menu,
            "approve": cog.approve_all,
        }[self.action]
        await handler(interaction, self.item_id)


def staff_view(*buttons: StaffButton) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for button in buttons:
        view.add_item(button)
    return view


class PublicVoteButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"photo_public:(?P<id>[0-9]+)",
):
    """The entry ID is in the button, so it survives restarts."""

    def __init__(self, entry_id: int, label: str = "Vote", disabled: bool = False):
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.success,
                custom_id=f"photo_public:{entry_id}",
                disabled=disabled,
            )
        )
        self.entry_id = entry_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: "re.Match[str]",
    ):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("PotwLotwVotingCog")
        if cog is None:
            await interaction.response.send_message(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        await cog.vote_public(interaction, self.entry_id)


def single_button_view(
    button: discord.ui.DynamicItem[discord.ui.Button],
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(button)
    return view


class RemoveView(discord.ui.View):
    """Private confirmation, because removing an entry can't be undone."""

    def __init__(
        self, cog: "PotwLotwVotingCog", entry_id: int, message: discord.Message
    ):
        super().__init__(timeout=CONFIRM_TIMEOUT_SECONDS)
        self.cog = cog
        self.entry_id = entry_id
        self.message = message

    @discord.ui.button(label="Remove", style=discord.ButtonStyle.danger)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.edit_message(content="Removing…", view=None)
        text = await self.cog.remove_entry(interaction, self.entry_id, self.message)
        await interaction.edit_original_response(content=text)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="Nothing was removed.", view=None
        )


class WithdrawView(discord.ui.View):
    """Private confirmation for a member who removes their own entry."""

    def __init__(
        self, cog: "PotwLotwVotingCog", entry_id: int, message: discord.Message
    ):
        super().__init__(timeout=CONFIRM_TIMEOUT_SECONDS)
        self.cog = cog
        self.entry_id = entry_id
        self.message = message

    @discord.ui.button(label="Remove and Delete Post", style=discord.ButtonStyle.danger)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.edit_message(content="Removing…", view=None)
        problem = await self.cog.withdraw_own_entry(
            interaction, self.entry_id, self.message
        )
        # Without a problem, this message is gone together with the post.
        if problem:
            await interaction.edit_original_response(content=problem)

    @discord.ui.button(label="Keep It", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="Nothing was removed.", view=None
        )


class DuplicateView(discord.ui.View):
    """Lets a member choose which of their two posts to keep. Only they can see it."""

    def __init__(
        self,
        cog: "PotwLotwVotingCog",
        category: str,
        previous: Dict[str, Any],
        prompt: discord.Message,
        can_replace: bool,
    ):
        super().__init__(timeout=CONFIRM_TIMEOUT_SECONDS)
        self.cog = cog
        self.category = category
        self.previous = previous
        self.prompt = prompt
        if not can_replace:
            self.remove_item(self.delete_previous)
        self.delete_previous.label = f"Delete Previous {category.upper()} Post"

    @discord.ui.button(style=discord.ButtonStyle.danger)
    async def delete_previous(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.edit_message(content="Replacing…", view=None)
        text = await self.cog.replace_entry(
            interaction, self.category, self.previous, self.prompt
        )
        await interaction.edit_original_response(content=text)

    @discord.ui.button(label="Delete This Post", style=discord.ButtonStyle.danger)
    async def delete_this(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.edit_message(content="Deleting…", view=None)
        problem = await self.cog.delete_new_post(interaction)
        # Without a problem, this message is gone together with the post.
        if problem:
            await interaction.edit_original_response(content=problem)


class PickSelect(discord.ui.Select):
    def __init__(
        self,
        cog: "PotwLotwVotingCog",
        round_id: int,
        options: List[discord.SelectOption],
        needed: int,
    ):
        super().__init__(
            placeholder=f"Choose {needed}",
            min_values=needed,
            max_values=needed,
            options=options,
        )
        self.cog = cog
        self.round_id = round_id

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.edit_message(content="Saving…", view=None)
        text = await self.cog.pick_finalists(
            self.round_id, [int(value) for value in self.values]
        )
        await interaction.edit_original_response(content=text)


def _withdraw_problem(status: WithdrawStatus) -> str:
    if status is WithdrawStatus.ALREADY_USED:
        return (
            "You already changed your entry once this week, so this one is final. "
            "Please ask staff if there's a problem with it."
        )
    return "This entry can't be removed any more, because entries have closed."


class PotwLotwVotingCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.service = bot.potw_lotw_service
        self.model = bot.potw_lotw_model
        self.config = self.service.config
        self.staff_roles = roles_at_or_above(self.config.minimum_staff_role)
        self._retry_at: Dict[int, datetime] = {}
        self._catch_up_at: Optional[datetime] = None
        self._prompted: Set[int] = set()
        # Rounds whose staff thread is known to be complete, and in which state.
        self._synced: Dict[int, Tuple[str, bool]] = {}
        # Rounds whose finalists are known to be posted.
        self._published: Set[int] = set()
        # Categories whose last closed round may still need its winner post.
        self._unfinished: Set[str] = set(CATEGORIES)

    async def cog_load(self):
        # Keeps the buttons on existing messages working after a restart.
        self.bot.add_view(EntryView(self))
        self.bot.add_dynamic_items(StaffButton, PublicVoteButton)
        self.photo_schedule.start()

    async def cog_unload(self):
        self.photo_schedule.cancel()
        self.bot.remove_dynamic_items(StaffButton, PublicVoteButton)

    # ==================== SCHEDULE ====================

    @tasks.loop(minutes=1)
    async def photo_schedule(self):
        now = utc_now()
        try:
            if now >= self._retry_at.get(0, now):
                await self.run_schedule(now)
        except Exception:
            # 0 is never a round ID; it holds back the whole schedule.
            self._retry_at[0] = now + RETRY_DELAY
            logger.exception("The photo voting schedule failed; retrying in 5 minutes")

    @photo_schedule.before_loop
    async def before_photo_schedule(self):
        await self.bot.wait_until_ready()

    async def run_schedule(self, now: datetime) -> None:
        """Bring every open round up to date. One failing round can't stop another."""
        rounds = await self.model.get_open_rounds()
        if self._catch_up_at is None or now >= self._catch_up_at:
            self._catch_up_at = now + CATCH_UP_INTERVAL
            try:
                # A round that is about to close can't take new choices.
                await self._prompt_missed_posts(
                    [row for row in rounds if not self.service.due_step(row, now)]
                )
            except Exception:
                logger.exception("Could not look for missed photo posts")

        for photo_round in rounds:
            round_id = photo_round["id"]
            if now < self._retry_at.get(round_id, now):
                continue
            try:
                await self._run_round(photo_round, now)
            except Exception:
                self._retry_at[round_id] = now + RETRY_DELAY
                self._synced.pop(round_id, None)
                self._published.discard(round_id)
                logger.exception("Photo round %s failed; retrying later", round_id)

        for category in sorted(self._unfinished):
            photo_round = await self.model.get_latest_closed_round(category)
            round_id = photo_round["id"] if photo_round else None
            if now < self._retry_at.get(round_id, now):
                continue
            try:
                if photo_round:
                    await self._announce_winner(photo_round)
                self._unfinished.discard(category)
            except Exception:
                self._retry_at[round_id] = now + RETRY_DELAY
                logger.exception(
                    "Could not announce the winner of photo round %s", round_id
                )

    async def _run_round(self, photo_round: Dict[str, Any], now: datetime) -> None:
        round_id = photo_round["id"]
        if self.service.due_step(photo_round, now) is RoundStep.CLOSE_SUBMISSIONS:
            result = await self.service.close_submissions(round_id, now)
            if result.status is StaffStatus.NO_ENTRIES:
                await self._report_no_entries(photo_round)
                return
            photo_round = await self.model.get_round(round_id)

        if photo_round["status"] == self.model.ROUND_PUBLIC_VOTING:
            # A single entry wins right away, so there is nothing to vote on.
            if len(await self.service.get_finalists(round_id)) > 1:
                photo_round = await self._publish_finalists(photo_round, now)
            if await self.service.close_public_voting(round_id, now):
                self._unfinished.add(photo_round["category"])
            return
        if photo_round["status"] == self.model.ROUND_REVIEW:
            await self._run_review(photo_round, now)
            return
        if photo_round["status"] != self.model.ROUND_STAFF_VOTING:
            return
        photo_round = await self._sync_staff_thread(photo_round, now)
        if self.service.due_step(photo_round, now) is not RoundStep.CHECK_STAFF_VOTING:
            return
        result = await self.service.check_staff_voting(round_id, now)
        if result.status is StaffStatus.NO_ENTRIES:
            await self._report_no_entries(photo_round)
        elif result.status is StaffStatus.WAITING:
            thread = await get_channel(self.bot, photo_round["staff_thread_id"])
            await thread.send(
                "⏳ There's no clear Top "
                f"{self.config.finalist_count} yet. I'll check again "
                f"{timestamp(result.next_check_at, 'R')}.",
                allowed_mentions=NO_PINGS,
            )
        elif result.status is StaffStatus.MANUAL_PICK:
            await self._sync_staff_thread(await self.model.get_round(round_id), now)
        elif result.status is StaffStatus.FINALISTS_CHOSEN:
            await self._announce_finalists(photo_round, result)

    async def _run_review(self, photo_round: Dict[str, Any], now: datetime) -> None:
        """Post the entries for the CMO and Marketing Manager, and remind them once."""
        photo_round = await self._sync_staff_thread(photo_round, now)
        if self.service.due_step(photo_round, now) is not RoundStep.CHECK_REVIEW:
            return
        result = await self.service.check_review(photo_round["id"], now)
        if result.status is StaffStatus.NO_ENTRIES:
            await self._report_no_entries(photo_round)
        elif result.status is StaffStatus.WAITING:
            thread = await get_channel(self.bot, photo_round["staff_thread_id"])
            await thread.send(
                f"⏰ {self._mentions(REVIEWER_ROLE_IDS)} These "
                f"{photo_round['category'].upper()} entries still need to be checked. "
                "Voting starts after you press **Approve All**.",
                allowed_mentions=self._ping(REVIEWER_ROLE_IDS),
            )

    # ==================== ENTRIES ====================

    def _is_photo_post(self, channel: Any) -> bool:
        return (
            isinstance(channel, discord.Thread)
            and channel.parent_id == self.config.submissions_channel_id
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # The first message of a forum post has the same ID as the post.
        if (
            message.author.bot
            or message.id != message.channel.id
            or not self._is_photo_post(message.channel)
        ):
            return
        try:
            await self._prompt(message.channel, await self.model.get_open_rounds())
        except Exception:
            # The regular catch-up tries this post again.
            logger.exception("Could not ask for the category of a photo post")

    async def _prompt(
        self, thread: discord.Thread, rounds: Sequence[Dict[str, Any]]
    ) -> None:
        """Ask the member which category their post is for, once per post."""
        posted_at = discord.utils.snowflake_time(thread.id)
        if thread.id in self._prompted or not any(
            self.service.accepts_post(photo_round, posted_at) for photo_round in rounds
        ):
            return
        self._prompted.add(thread.id)
        try:
            await thread.send(
                f"<@{thread.owner_id}> Which competition is this for?\n"
                "Your post only counts after you choose. You get one entry in each, "
                "and only the first photo or video in a post counts.",
                view=EntryView(self),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    roles=False,
                    users=[discord.Object(thread.owner_id)],
                ),
            )
        except Exception:
            self._prompted.discard(thread.id)
            raise

    async def _prompt_missed_posts(self, rounds: Sequence[Dict[str, Any]]) -> None:
        """Ask on posts that were made while the bot was offline."""
        if not any(row["status"] == self.model.ROUND_COLLECTING for row in rounds):
            return
        forum = self.bot.get_channel(self.config.submissions_channel_id)
        if not isinstance(forum, discord.ForumChannel):
            logger.warning(
                "The submissions channel %s is not a forum the bot can see",
                self.config.submissions_channel_id,
            )
            return
        threads = list(forum.threads)
        async for thread in forum.archived_threads(limit=ARCHIVED_POST_LIMIT):
            threads.append(thread)
        for thread in threads:
            posted_at = discord.utils.snowflake_time(thread.id)
            if thread.id in self._prompted or not any(
                self.service.accepts_post(row, posted_at) for row in rounds
            ):
                continue
            if await self._was_prompted(thread):
                self._prompted.add(thread.id)
            else:
                await self._prompt(thread, rounds)

    async def _was_prompted(self, thread: discord.Thread) -> bool:
        async for message in thread.history(
            limit=POST_HISTORY_LIMIT, oldest_first=True
        ):
            if message.author.id == self.bot.user.id:
                return True
        return False

    async def enter_post(self, interaction: discord.Interaction, category: str) -> None:
        thread = interaction.channel
        if interaction.user.id != thread.owner_id:
            await interaction.response.send_message(
                "Only the member who made this post can choose.", ephemeral=True
            )
            return
        await interaction.response.defer()
        previous = None
        can_replace = False
        try:
            result, problem = await self._enter_thread(thread, category)
            if problem is None:
                content, view = self._entered_message(result)
                await interaction.edit_original_response(content=content, view=view)
                return
            if result and result.status is EntryStatus.DUPLICATE:
                previous = await self.service.get_member_entry(
                    result.round["id"], thread.owner_id
                )
                if previous:
                    status, _ = await self.service.check_withdraw(
                        previous["id"], thread.owner_id, utc_now()
                    )
                    can_replace = status is WithdrawStatus.ALLOWED
        except Exception:
            logger.exception("Could not enter a photo post")
            problem = UNAVAILABLE_MESSAGE
        if previous is None:
            await interaction.followup.send(problem, ephemeral=True)
            return
        if can_replace:
            choices = (
                "You can delete the earlier post and enter this one instead, or delete "
                "this one. A deleted post can't be restored.\n"
                "You can only change your entry once a week, so the new one is final."
            )
        else:
            choices = (
                "You already changed your entry this week, so your earlier post stays. "
                "You can delete this one."
            )
        await interaction.followup.send(
            f"{problem}\nYour earlier post: <#{previous['source_channel_id']}>\n\n"
            f"{choices}",
            view=DuplicateView(
                self, category, previous, interaction.message, can_replace
            ),
            ephemeral=True,
        )

    async def _enter_thread(
        self, thread: discord.Thread, category: str
    ) -> Tuple[Optional[EntryResult], Optional[str]]:
        """Enter a post. The text says why it wasn't entered, or is None if it was."""
        try:
            source = await thread.fetch_message(thread.id)
        except discord.NotFound:
            return None, (
                "I can't find the first message of this post. Please make a new post."
            )
        if not has_entry_content(source):
            return None, (
                "I can't find a photo, video or link in the first message of this "
                "post. Please make a new post that includes it."
            )
        result = await self.service.add_entry(
            category, thread.owner_id, thread.id, source.id, source.created_at
        )
        if result.status in (EntryStatus.ADDED, EntryStatus.ALREADY_ENTERED):
            return result, None
        return result, self._entry_problem(result, category.upper())

    @staticmethod
    def _entered_message(result: EntryResult) -> Tuple[str, discord.ui.View]:
        return (
            f"✅ Entered in this week's **{result.round['category'].upper()}"
            f"**. The topic is **{result.round['topic']}**.",
            staff_view(StaffButton("remove", result.entry_id)),
        )

    @staticmethod
    def _entry_problem(result: EntryResult, kind: str) -> str:
        if result.status is EntryStatus.DUPLICATE:
            return (
                f"You already have a {kind} entry this week, and only the first one "
                "counts."
            )
        if result.status is EntryStatus.REMOVED:
            return f"Staff removed this post from {kind}. You can make a new post."
        if result.status is EntryStatus.WITHDRAWN:
            return f"You removed this post from {kind}. Please make a new post."
        return f"{kind} isn't taking this post. Entries may have closed."

    async def replace_entry(
        self,
        interaction: discord.Interaction,
        category: str,
        previous: Dict[str, Any],
        prompt: discord.Message,
    ) -> str:
        """Delete the member's earlier post, enter this one, and return the reply."""
        thread, member_id = interaction.channel, interaction.user.id
        try:
            # Check this post first, so nobody loses their entry for an unusable one.
            if await self.service.is_entered(thread.id):
                return "This post is already entered, so I didn't change anything."
            if not has_entry_content(await thread.fetch_message(thread.id)):
                return "I can't find a photo, video or link in this post."
            status = await self.service.withdraw_entry(
                previous["id"], member_id, utc_now()
            )
            if status is not WithdrawStatus.ALLOWED:
                return (
                    "Your earlier entry can't be replaced any more. It was already "
                    "removed, you already changed your entry this week, or entries "
                    "have closed."
                )
            result, problem = await self._enter_thread(thread, category)
            if problem is None:
                content, view = self._entered_message(result)
                await prompt.edit(content=content, view=view, allowed_mentions=NO_PINGS)
        except Exception:
            logger.exception("Could not replace photo entry %s", previous["id"])
            return (
                "Something went wrong. Please press the "
                f"{category.upper()} button on this post again."
            )
        if problem:
            return problem
        if await self._delete_post(previous["source_channel_id"], member_id):
            return "✅ Your earlier post was deleted, and this one is entered instead."
        return (
            "✅ This post is entered instead of your earlier one. I couldn't delete the "
            "earlier post, so please delete it yourself."
        )

    async def delete_new_post(self, interaction: discord.Interaction) -> Optional[str]:
        """Delete the post this was pressed in. Returns why not, or None if deleted."""
        try:
            # It may have been entered after the buttons were shown.
            if await self.service.is_entered(interaction.channel.id):
                return "This post is entered now, so I didn't delete it."
        except Exception:
            logger.exception("Could not check a photo post before deleting it")
            return UNAVAILABLE_MESSAGE
        if await self._delete_post(interaction.channel.id, interaction.user.id):
            return None
        return "I couldn't delete this post, so please delete it yourself."

    async def _delete_post(self, thread_id: int, member_id: int) -> bool:
        """Delete a member's own forum post. Returns whether it is gone."""
        try:
            thread = await get_channel(self.bot, thread_id)
            if not self._is_photo_post(thread) or thread.owner_id != member_id:
                logger.error("Refused to delete %s: not this member's post", thread_id)
                return False
            await thread.delete()
        except discord.NotFound:
            pass  # The member already deleted it.
        except Exception:
            logger.exception("Could not delete photo post %s", thread_id)
            return False
        return True

    # ==================== REMOVING ENTRIES ====================

    async def ask_to_remove(
        self, interaction: discord.Interaction, entry_id: int
    ) -> None:
        in_photo_post = self._is_photo_post(interaction.channel)
        if in_photo_post and interaction.channel.owner_id == interaction.user.id:
            await self._ask_to_withdraw(interaction, entry_id)
            return
        refusal = (
            "This isn't your post, so you can't remove it." if in_photo_post else None
        )
        if self._is_reviewer(interaction.user) or await self._require_staff(
            interaction, refusal
        ):
            await interaction.response.send_message(
                "Remove this entry? You can't undo this.",
                view=RemoveView(self, entry_id, interaction.message),
                ephemeral=True,
            )

    async def _ask_to_withdraw(
        self, interaction: discord.Interaction, entry_id: int
    ) -> None:
        """Tell a member what removing their own entry means, before they confirm."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            status, photo_round = await self.service.check_withdraw(
                entry_id, interaction.user.id, utc_now()
            )
        except Exception:
            logger.exception("Could not check photo entry %s", entry_id)
            await interaction.followup.send(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        if status is WithdrawStatus.ALLOWED:
            text = (
                f"Remove your {photo_round['category'].upper()} entry?\n"
                "• Your post is deleted, and that can't be undone.\n"
                "• You can only do this **once** this week.\n"
                "• After that you can enter **one more** post, before "
                f"{timestamp(photo_round['submissions_close_at'])}. That one is final."
            )
        elif status is WithdrawStatus.ALREADY_WITHDRAWN:
            text = "Your entry is already removed. Do you want to delete this post too?"
        else:
            await interaction.followup.send(_withdraw_problem(status), ephemeral=True)
            return
        await interaction.followup.send(
            text,
            view=WithdrawView(self, entry_id, interaction.message),
            ephemeral=True,
        )

    async def withdraw_own_entry(
        self, interaction: discord.Interaction, entry_id: int, message: discord.Message
    ) -> Optional[str]:
        """Remove a member's own entry and delete the post.

        Returns what went wrong, or None if the post is gone.
        """
        try:
            status = await self.service.withdraw_entry(
                entry_id, interaction.user.id, utc_now()
            )
        except Exception:
            logger.exception("Could not withdraw photo entry %s", entry_id)
            return UNAVAILABLE_MESSAGE
        if status not in (WithdrawStatus.ALLOWED, WithdrawStatus.ALREADY_WITHDRAWN):
            return _withdraw_problem(status)
        if await self._delete_post(interaction.channel.id, interaction.user.id):
            return None
        try:
            await message.edit(
                content=f"🗑️ Entry removed by {interaction.user.mention}.",
                view=None,
                allowed_mentions=NO_PINGS,
            )
        except discord.HTTPException:
            logger.exception("Could not show that entry %s was removed", entry_id)
        return "Your entry is removed, but I couldn't delete the post. Please ask staff."

    async def remove_entry(
        self, interaction: discord.Interaction, entry_id: int, message: discord.Message
    ) -> str:
        """Remove an entry and return the private reply."""
        try:
            if not await self.service.remove_entry(entry_id, utc_now()):
                return (
                    "This entry was already removed, or the finalists have been chosen."
                )
            entry = await self.model.get_entry(entry_id)
            photo_round = await self.model.get_round(entry["round_id"])
        except Exception:
            logger.exception("Could not remove photo entry %s", entry_id)
            return UNAVAILABLE_MESSAGE

        kind = photo_round["category"].upper()
        text = f"Staff removed this post from {kind}."
        if photo_round["status"] == self.model.ROUND_COLLECTING:
            text += (
                " You can make a new post before "
                f"{timestamp(photo_round['submissions_close_at'])}."
            )
        try:
            # First, because it also reopens an archived post. Messages in an
            # archived post can't be edited.
            post = await get_channel(self.bot, entry["source_channel_id"])
            await post.send(f"<@{entry['discord_id']}> {text}")
            await message.edit(
                content=f"🗑️ {kind} entry by <@{entry['discord_id']}> removed by "
                f"{interaction.user.mention}.",
                view=None,
                allowed_mentions=NO_PINGS,
            )
        except discord.HTTPException:
            logger.exception("Could not show that entry %s was removed", entry_id)
            return (
                "Entry removed, but I couldn't update the messages. Please check that "
                "the member knows."
            )
        return "Entry removed."

    # ==================== STAFF THREAD ====================

    async def _get_staff_thread(
        self, photo_round: Dict[str, Any], now: datetime
    ) -> discord.Thread:
        """Find the round's staff thread, or create it."""
        if photo_round["staff_thread_id"]:
            try:
                return await get_channel(self.bot, photo_round["staff_thread_id"])
            except discord.NotFound:
                logger.warning(
                    "The staff thread of photo round %s was deleted; making a new one",
                    photo_round["id"],
                )

        if photo_round["status"] == self.model.ROUND_REVIEW:
            parent = await self._get_staff_channel(self.config.staff_review_channel_id)
            name = review_thread_name(photo_round)
        else:
            parent = await self._get_staff_channel(
                getattr(self.config, f"staff_{photo_round['category']}_channel_id")
            )
            name = thread_name(photo_round)
        started_at = _aware(photo_round["staff_voting_started_at"])
        # Created before a crash, but not saved.
        thread = next(
            (
                thread
                for thread in parent.threads
                if thread.name == name
                and thread.owner_id == self.bot.user.id
                and discord.utils.snowflake_time(thread.id)
                >= started_at - timedelta(minutes=1)
            ),
            None,
        )
        if thread is None and isinstance(parent, discord.ForumChannel):
            created = await parent.create_thread(
                name=name,
                content=f"{photo_round['category'].upper()} entries",
                auto_archive_duration=THREAD_ARCHIVE_MINUTES,
            )
            thread = created.thread
        elif thread is None:
            thread = await parent.create_thread(
                name=name,
                type=discord.ChannelType.public_thread,
                auto_archive_duration=THREAD_ARCHIVE_MINUTES,
            )
        await self.model.set_staff_thread(photo_round["id"], thread.id)
        return thread

    async def _remove_deleted_posts(self, round_id: int, now: datetime) -> None:
        """Remove entries whose post was deleted."""
        for entry in await self.service.get_staff_entries(round_id):
            if await self._fetch_source(entry) is None:
                await self.service.remove_entry(entry["id"], now)

    async def _get_staff_channel(
        self, channel_id: int
    ) -> discord.TextChannel | discord.ForumChannel:
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            channel = await self.bot.fetch_channel(channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
            raise RuntimeError(f"Channel {channel_id} can't have threads.")
        return channel

    async def _read_staff_thread(self, thread: discord.Thread) -> Tuple[Set[str], bool]:
        """Return the button IDs already posted, and whether staff were told."""
        button_ids: Set[str] = set()
        has_intro = False
        async for message in thread.history(
            limit=STAFF_HISTORY_LIMIT, oldest_first=True
        ):
            if message.author.id != self.bot.user.id:
                continue
            has_intro = has_intro or message.content.startswith(STAFF_INTRO)
            for row in message.components:
                for item in getattr(row, "children", []):
                    button_ids.add(getattr(item, "custom_id", None))
        return button_ids, has_intro

    async def _sync_staff_thread(
        self, photo_round: Dict[str, Any], now: datetime
    ) -> Dict[str, Any]:
        """Post whatever is still missing in the staff thread. Returns the round."""
        round_id = photo_round["id"]
        manual = self.service.needs_manual_pick(photo_round)
        state = (photo_round["status"], manual)
        if self._synced.get(round_id) == state:
            return photo_round
        thread = await self._get_staff_thread(photo_round, now)
        button_ids, has_intro = await self._read_staff_thread(thread)

        if not has_intro:
            await self._post_entries(thread, photo_round, button_ids, now)
            entries = await self.service.get_staff_entries(round_id)
            if entries and not manual:
                # The bot may have been offline; staff still get the full wait.
                photo_round = await self.service.postpone_check(photo_round, now)
            if entries:
                await self._post_intro(thread, photo_round, len(entries))
        if manual and f"photo_staff:pick:{round_id}" not in button_ids:
            await self._post_pick_request(thread, round_id)

        photo_round = await self.model.get_round(round_id)
        self._synced[round_id] = state
        return photo_round

    async def _post_entries(
        self,
        thread: discord.Thread,
        photo_round: Dict[str, Any],
        button_ids: Set[str],
        now: datetime,
    ) -> None:
        round_id = photo_round["id"]
        entries = await self.service.get_staff_entries(round_id)
        missing = []
        for entry in entries:
            if f"photo_staff:remove:{entry['id']}" in button_ids:
                continue
            source = await self._fetch_source(entry)
            if source is None:
                # The member deleted their post.
                await self.service.remove_entry(entry["id"], now)
            else:
                missing.append((entry, source))

        remaining = len(await self.service.get_staff_entries(round_id))
        number = sum(
            str(button_id).startswith("photo_staff:remove:") for button_id in button_ids
        )
        for number, (entry, source) in enumerate(missing, start=number + 1):
            buttons = [StaffButton("remove", entry["id"])]
            if (
                photo_round["status"] == self.model.ROUND_STAFF_VOTING
                and remaining > self.config.finalist_count
            ):
                buttons.insert(
                    0, StaffButton("vote", entry["id"], f"Vote for Entry {number}")
                )
            await send_entry(
                thread,
                source,
                f"**Entry {number}** by <@{entry['discord_id']}>",
                thread.guild.filesize_limit,
                staff_view(*buttons),
            )

    async def _fetch_source(self, entry: Dict[str, Any]) -> Optional[discord.Message]:
        try:
            channel = await get_channel(self.bot, entry["source_channel_id"])
            return await channel.fetch_message(int(entry["source_message_id"]))
        except discord.NotFound:
            return None

    async def _post_intro(
        self, thread: discord.Thread, photo_round: Dict[str, Any], entry_count: int
    ) -> None:
        kind = photo_round["category"].upper()
        limit = self.config.finalist_count
        if photo_round["status"] == self.model.ROUND_REVIEW:
            if entry_count == 1:
                after = "This is the only entry, so it then wins without any voting."
            elif entry_count > limit:
                after = f"Staff then vote for the Top {limit}."
            else:
                after = "The public vote then starts."
            await thread.send(
                f"{STAFF_INTRO} {self._mentions(REVIEWER_ROLE_IDS)}\n"
                f"Topic: **{photo_round['topic']}**\n"
                f"{kind} entries: {entry_count}. Please press **Remove Entry** on any "
                "that break the rules, then press **Approve All** for the others.\n"
                f"{after}",
                view=staff_view(StaffButton("approve", photo_round["id"])),
                allowed_mentions=self._ping(REVIEWER_ROLE_IDS),
            )
            return
        role_ids = (self.config.staff_ping_role_id,)
        text = (
            f"{STAFF_INTRO} {self._mentions(role_ids)}\n"
            f"Topic: **{photo_round['topic']}**\n"
        )
        if entry_count > limit:
            text += (
                f"Please vote for {limit} of these {entry_count} {kind} entries. Choose "
                f"only {limit}. Press an entry again to take your vote back.\n"
                f"{self.config.minimum_staff_role}s and above can remove entries that "
                "break the rules."
            )
        else:
            # Entries were removed right after the review.
            text += f"{kind} entries: {entry_count}, so no staff vote is needed."
        if photo_round["next_check_at"]:
            text += f" I'll check {timestamp(photo_round['next_check_at'], 'R')}."
        await thread.send(text, allowed_mentions=self._ping(role_ids))

    @staticmethod
    def _mentions(role_ids: Sequence[int]) -> str:
        return " ".join(f"<@&{role_id}>" for role_id in role_ids)

    @staticmethod
    def _ping(role_ids: Sequence[int]) -> discord.AllowedMentions:
        return discord.AllowedMentions(
            everyone=False,
            users=False,
            roles=[discord.Object(role_id) for role_id in role_ids],
        )

    async def _post_pick_request(self, thread: discord.Thread, round_id: int) -> None:
        entries = rank_entries(await self.service.get_staff_entries(round_id))
        await thread.send(
            f"⚠️ <@&{self.config.staff_ping_role_id}> There's still a tie, so a "
            f"{self.config.minimum_staff_role} or above needs to pick the finalists.\n"
            + self._describe_votes(entries),
            view=staff_view(StaffButton("pick", round_id)),
            allowed_mentions=self._ping([self.config.staff_ping_role_id]),
        )

    @staticmethod
    def _describe_votes(entries: Sequence[Dict[str, Any]]) -> str:
        lines = [
            f"<@{entry['discord_id']}>: {count(entry['votes'], 'vote')}"
            for entry in entries[:SELECT_LIMIT]
        ]
        return "\n".join(lines)

    async def _announce_finalists(
        self, photo_round: Dict[str, Any], result: StaffResult
    ) -> None:
        thread = await get_channel(self.bot, photo_round["staff_thread_id"])
        if len(result.entries) == 1:
            text = f"✅ <@{result.entries[0]['discord_id']}> wins with the only entry."
        else:
            text = "✅ **Finalists chosen**\n" + self._describe_votes(result.entries)
        await thread.send(text, allowed_mentions=NO_PINGS)

    async def _report_no_entries(self, photo_round: Dict[str, Any]) -> None:
        """Tell staff. The schedule tells members, and retries that if it fails."""
        self._unfinished.add(photo_round["category"])
        kind = photo_round["category"].upper()
        channel = (
            await get_channel(self.bot, photo_round["staff_thread_id"])
            if photo_round["staff_thread_id"]
            else await self._get_staff_channel(self.config.staff_review_channel_id)
        )
        text = (
            f"There are no {kind} entries for the {thread_name(photo_round)}, so there "
            "is no voting this week."
        )
        if isinstance(channel, discord.ForumChannel):
            await channel.create_thread(
                name=review_thread_name(photo_round), content=text
            )
        else:
            await channel.send(text, allowed_mentions=NO_PINGS)

    # ==================== REVIEW ====================

    async def approve_all(self, interaction: discord.Interaction, round_id: int) -> None:
        """End the review. The schedule starts the next step within a minute."""
        if not self._is_reviewer(interaction.user) and not await self._require_staff(
            interaction
        ):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = utc_now()
        try:
            await self._remove_deleted_posts(round_id, now)
            result = await self.service.approve_entries(round_id, now)
            photo_round = await self.model.get_round(round_id)
        except Exception:
            logger.exception("Could not approve the entries of round %s", round_id)
            await interaction.followup.send(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        if result.status is StaffStatus.NOT_DUE:
            await interaction.followup.send(
                "These entries were already approved.", ephemeral=True
            )
            return
        if result.status is StaffStatus.NO_ENTRIES:
            await interaction.followup.send(
                "There are no entries left to approve.", ephemeral=True
            )
            return
        category = photo_round["category"]
        if result.status is StaffStatus.WAITING:
            channel_id = getattr(self.config, f"staff_{category}_channel_id")
            next_step = f"The staff vote starts in <#{channel_id}>."
        else:
            channel_id = getattr(self.config, f"public_{category}_channel_id")
            next_step = (
                f"<@{result.entries[0]['discord_id']}> wins with the only entry. I'll "
                f"announce it in <#{channel_id}>."
                if len(result.entries) == 1
                else f"The public vote starts in <#{channel_id}>."
            )
        try:
            await interaction.message.edit(
                content=(
                    f"✅ {count(len(result.entries), 'entry', 'entries')} approved by "
                    f"{interaction.user.mention}. {next_step}"
                ),
                view=None,
                allowed_mentions=NO_PINGS,
            )
        except discord.HTTPException:
            logger.exception("Could not show that round %s was approved", round_id)
        await interaction.followup.send(f"Approved. {next_step}", ephemeral=True)

    # ==================== STAFF VOTING ====================

    async def _require_staff(
        self, interaction: discord.Interaction, refusal: Optional[str] = None
    ) -> bool:
        return await require_staff(
            interaction, self.staff_roles, self.config.minimum_staff_role, refusal
        )

    @staticmethod
    def _is_reviewer(member: discord.abc.User) -> bool:
        return isinstance(member, discord.Member) and any(
            role.id in REVIEWER_ROLE_IDS for role in member.roles
        )

    def _can_vote(self, member: discord.abc.User) -> bool:
        return isinstance(member, discord.Member) and any(
            role.id == self.config.staff_ping_role_id
            or role.name.casefold() in self.staff_roles
            for role in member.roles
        )

    async def vote(self, interaction: discord.Interaction, entry_id: int) -> None:
        if not self._can_vote(interaction.user):
            await interaction.response.send_message(
                "Only staff can vote here.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        limit = self.config.finalist_count
        try:
            result = await self.service.vote_staff(
                entry_id, interaction.user.id, utc_now()
            )
            chosen = [await self.model.get_entry(choice) for choice in result.choices]
        except Exception:
            logger.exception("Could not save a staff photo vote")
            await interaction.followup.send(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        if result.status is VoteStatus.CLOSED:
            text = "Voting on this entry is closed."
        else:
            text = {
                VoteStatus.ADDED: "✅ Vote saved.",
                VoteStatus.WITHDRAWN: "↩️ Vote taken back.",
                VoteStatus.LIMIT_REACHED: (
                    f"You already chose {limit}. Take one back first by pressing it "
                    "again."
                ),
            }[result.status]
            text += f" You have used {len(chosen)} of {limit} votes."
            if chosen:
                text += "\nYour choices: " + ", ".join(
                    f"<@{entry['discord_id']}>" for entry in chosen
                )
        await interaction.followup.send(
            text, ephemeral=True, allowed_mentions=NO_PINGS
        )

    async def show_pick_menu(
        self, interaction: discord.Interaction, round_id: int
    ) -> None:
        if not await self._require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            photo_round = await self.model.get_round(round_id)
            entries = rank_entries(await self.service.get_staff_entries(round_id))
        except Exception:
            logger.exception("Could not load the entries of photo round %s", round_id)
            await interaction.followup.send(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        if not entries or not self.service.needs_manual_pick(photo_round):
            await interaction.followup.send(
                "The finalists don't need to be picked by hand any more.",
                ephemeral=True,
            )
            return
        options = []
        for entry in entries[:SELECT_LIMIT]:
            member = self.bot.get_user(int(entry["discord_id"]))
            name = member.display_name if member else f"Member {entry['discord_id']}"
            options.append(
                discord.SelectOption(
                    label=name[:100],
                    value=str(entry["id"]),
                    description=count(entry["votes"], "vote"),
                )
            )
        needed = min(self.config.finalist_count, len(options))
        view = discord.ui.View(timeout=CONFIRM_TIMEOUT_SECONDS)
        view.add_item(PickSelect(self, round_id, options, needed))
        await interaction.followup.send(
            f"Choose {needed}. This is final.", view=view, ephemeral=True
        )

    async def pick_finalists(self, round_id: int, entry_ids: List[int]) -> str:
        """Save the finalists picked by hand and return the private reply."""
        try:
            result = await self.service.pick_finalists(round_id, entry_ids, utc_now())
        except ValueError:
            return "The entries have changed. Please press **Pick Finalists** again."
        except Exception:
            logger.exception("Could not save the finalists of round %s", round_id)
            return UNAVAILABLE_MESSAGE
        if result.status is not StaffStatus.FINALISTS_CHOSEN:
            return "The finalists were already chosen."
        try:
            await self._announce_finalists(await self.model.get_round(round_id), result)
        except Exception:
            logger.exception("Could not announce the finalists of round %s", round_id)
        return "Finalists saved."


    # ==================== PUBLIC VOTING ====================

    async def _publish_finalists(
        self, photo_round: Dict[str, Any], now: datetime
    ) -> Dict[str, Any]:
        """Post whatever is still missing in the public channel. Returns the round."""
        round_id = photo_round["id"]
        if round_id in self._published:
            return photo_round
        category = photo_round["category"]
        finalists = await self.service.get_finalists(round_id)
        channel = await get_channel(
            self.bot,
            photo_round["public_channel_id"]
            or getattr(self.config, f"public_{category}_channel_id"),
        )

        message_id = photo_round["public_message_id"]
        if not message_id:
            message_id = await self._find_public_intro(
                channel, _aware(photo_round["staff_voting_started_at"])
            )
            if message_id is None:
                message_id = await self._post_public_intro(
                    channel, category, len(finalists)
                )
            await self.model.set_public_message(round_id, channel.id, message_id)

        posted = await self._read_vote_messages(channel, message_id)
        missing = [
            (number, entry)
            for number, entry in enumerate(finalists, start=1)
            if entry["id"] not in posted
        ]
        for number, entry in missing:
            await self._post_finalist(channel, number, entry)
        if missing:
            await self.service.ensure_public_time(photo_round, now)
        self._published.add(round_id)
        return await self.model.get_round(round_id)

    async def _find_public_intro(
        self, channel: discord.abc.Messageable, after: datetime
    ) -> Optional[int]:
        """Find an announcement that was posted before a crash, but not saved."""
        async for message in channel.history(
            limit=PUBLIC_HISTORY_LIMIT, after=after, oldest_first=True
        ):
            if message.author.id == self.bot.user.id and message.content.startswith(
                PUBLIC_INTRO
            ):
                return message.id
        return None

    async def _post_public_intro(
        self, channel: discord.abc.Messageable, category: str, finalist_count: int
    ) -> int:
        role_id = self.config.entertainment_role_id
        message = await channel.send(
            public_announcement(
                category,
                finalist_count,
                f"<@&{role_id}>",
            ),
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[discord.Object(role_id)]
            ),
        )
        return message.id

    async def _post_finalist(
        self, channel: discord.abc.Messageable, number: int, entry: Dict[str, Any]
    ) -> None:
        text = f"**Entry {number}** by <@{entry['discord_id']}>"
        view = single_button_view(
            PublicVoteButton(entry["id"], f"Vote for Entry {number}")
        )
        source = await self._fetch_source(entry)
        if source is None:
            await channel.send(
                f"{text}\nThe member has deleted the original post.",
                view=view,
                allowed_mentions=NO_PINGS,
            )
            return
        await send_entry(channel, source, text, channel.guild.filesize_limit, view)

    async def _read_vote_messages(
        self, channel: discord.abc.Messageable, intro_id: int
    ) -> Dict[int, discord.Message]:
        """Return the posted finalists by entry ID."""
        messages: Dict[int, discord.Message] = {}
        async for message in channel.history(
            limit=PUBLIC_HISTORY_LIMIT,
            after=discord.Object(int(intro_id)),
            oldest_first=True,
        ):
            if message.author.id != self.bot.user.id:
                continue
            for row in message.components:
                for item in getattr(row, "children", []):
                    match = re.fullmatch(
                        r"photo_public:([0-9]+)", getattr(item, "custom_id", None) or ""
                    )
                    if match:
                        messages[int(match[1])] = message
        return messages

    async def vote_public(self, interaction: discord.Interaction, entry_id: int) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            entry = await self.model.get_entry(entry_id)
            photo_round = await self.model.get_round(entry["round_id"])
            result = await self.service.vote_public(
                entry_id, interaction.user.id, utc_now()
            )
        except Exception:
            logger.exception("Could not save a public photo vote")
            await interaction.followup.send(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        if result.status is VoteStatus.CLOSED:
            text = "Voting is closed."
        else:
            text = {
                VoteStatus.ADDED: "✅ Vote saved. Press the button again to take it back.",
                VoteStatus.CHANGED: "🔄 Your vote moved to this entry.",
                VoteStatus.WITHDRAWN: "↩️ Vote taken back.",
            }[result.status]
            text += f"\nVoting closes {timestamp(photo_round['public_close_at'])}."
        await interaction.followup.send(text, ephemeral=True)

    # ==================== WINNER ====================

    async def _announce_winner(self, photo_round: Dict[str, Any]) -> None:
        """Announce the winner or that nobody entered, then mark the round as finished.

        The mark is made last, so without it there is still something to do after a
        restart. It is the disabled buttons, or the saved message if there was at most
        one entry and so no public voting.
        """
        results = await self.service.get_results(photo_round)
        channel = await get_channel(
            self.bot,
            photo_round["public_channel_id"]
            or getattr(self.config, f"public_{photo_round['category']}_channel_id"),
        )
        if not photo_round["public_message_id"]:
            if results.winner:
                source = await self._fetch_source(results.winner)
                message_id = await self._post_winner(channel, results, source)
                await self.model.set_public_message(
                    photo_round["id"], channel.id, message_id
                )
            elif not results.finalists:
                await self._announce_no_entries(channel, photo_round)
            return

        messages = await self._read_vote_messages(
            channel, photo_round["public_message_id"]
        )
        # The next round's buttons may be in the channel too. Leave those alone.
        finalist_ids = {entry["id"] for entry in results.finalists}
        active = {
            entry_id: message
            for entry_id, message in messages.items()
            if entry_id in finalist_ids
            and not all(
                item.disabled for row in message.components for item in row.children
            )
        }
        if not active:
            return

        if results.winner:
            await self._post_winner(
                channel, results, messages.get(results.winner["id"])
            )
        for entry_id, message in active.items():
            label = message.components[0].children[0].label
            await message.edit(
                view=single_button_view(
                    PublicVoteButton(entry_id, label, disabled=True)
                )
            )

    async def _announce_no_entries(
        self, channel: discord.abc.Messageable, photo_round: Dict[str, Any]
    ) -> None:
        """Tell members that nobody entered, unless that is old news or not true."""
        next_topic = self.service.next_topic_at(photo_round)
        if utc_now() >= _aware(next_topic) or await self.model.has_removed_entry(
            photo_round["id"]
        ):
            return
        category = photo_round["category"]
        intro = NO_ENTRIES_INTRO.format(kind=category.upper())
        message_id = await self._find_closing_post(channel, photo_round, intro)
        if message_id is None:
            role = channel.guild.get_role(
                getattr(self.config, f"winner_{category}_role_id")
            )
            lines = [intro, NO_ENTRIES_JOKES[category]]
            if role and role.members:
                lines.append(NO_ENTRIES_CROWN[category].format(role=role.mention))
            lines.append(
                f"New topic will be announced {timestamp(next_topic, 'R')}. "
                f"{NO_ENTRIES_OUTRO[category]}"
            )
            message = await channel.send(
                "\n\n".join(lines), allowed_mentions=NO_PINGS
            )
            message_id = message.id
        await self.model.set_public_message(photo_round["id"], channel.id, message_id)

    async def _post_winner(
        self,
        channel: discord.abc.Messageable,
        results: RoundResults,
        winning_message: Optional[discord.Message],
    ) -> int:
        """Post the winner unless that was already done, and move the role to them."""
        category = results.round["category"]
        winner_id = int(results.winner["discord_id"])
        role_id = getattr(self.config, f"winner_{category}_role_id")
        role = channel.guild.get_role(role_id)
        message_id = await self._find_closing_post(
            channel, results.round, WINNER_INTRO
        )
        if message_id is None:
            message = await channel.send(
                self._winner_text(results, winning_message, role),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, users=[discord.Object(winner_id)]
                ),
            )
            message_id = message.id
            if not results.hours_added:
                await self._ask_staff_for_hours(results)
        if role is None:
            logger.error("The %s winner role %s doesn't exist", category, role_id)
        else:
            await self._move_winner_role(channel.guild, role, winner_id)
        return message_id

    async def _ask_staff_for_hours(self, results: RoundResults) -> None:
        """Tell the winner and staff if the winner has no clear pilot account."""
        winner_id = int(results.winner["discord_id"])
        logger.warning("Photo winner %s doesn't have exactly one pilot", winner_id)
        told = await self._tell_winner_about_hours(results)
        try:
            thread = await get_channel(self.bot, results.round["staff_thread_id"])
            await thread.send(
                f"⚠️ I couldn't add the {self.config.winner_hours} hours for "
                f"<@{winner_id}>, because their Discord account isn't linked to "
                "exactly one active pilot. Please add them by hand.\n"
                + (
                    "I sent them a DM asking them to open a ticket for the CMO."
                    if told
                    else "I couldn't send them a DM, so please contact them."
                ),
                allowed_mentions=NO_PINGS,
            )
        except discord.HTTPException:
            logger.exception("Could not ask staff to add the hours of %s", winner_id)

    async def _tell_winner_about_hours(self, results: RoundResults) -> bool:
        """DM the winner how to get their hours. Returns False if that fails."""
        winner_id = int(results.winner["discord_id"])
        category = results.round["category"].upper()
        hours = self.config.winner_hours
        try:
            user = self.bot.get_user(winner_id) or await self.bot.fetch_user(winner_id)
            await user.send(
                f"🏆 Congratulations on winning this week's {category}!\n\n"
                f"I couldn't add your {hours} hours, because your Discord account "
                "isn't linked to exactly one active Qatari Virtual pilot account."
                "\n\nPlease open a ticket in the main Qatari Virtual server and "
                "contact the CMO, so your hours can be added."
            )
        except discord.HTTPException as error:
            logger.warning("Could not DM photo winner %s: %s", winner_id, error)
            return False
        return True

    async def _move_winner_role(
        self, guild: discord.Guild, role: discord.Role, winner_id: int
    ) -> None:
        """Give the role to the winner only. A problem never blocks the results."""
        reason = "Weekly photo winner"
        try:
            winner = guild.get_member(winner_id) or await guild.fetch_member(winner_id)
            if role not in winner.roles:
                await winner.add_roles(role, reason=reason)
        except discord.HTTPException:
            logger.exception("Could not give %s the role %s", winner_id, role.name)
        for member in list(role.members):
            if member.id == winner_id:
                continue
            try:
                await member.remove_roles(role, reason=reason)
            except discord.HTTPException:
                logger.exception("Could not take %s from %s", role.name, member.id)

    async def _find_closing_post(
        self,
        channel: discord.abc.Messageable,
        photo_round: Dict[str, Any],
        intro: str,
    ) -> Optional[int]:
        """Find the round's last post, which starts with `intro`, after a restart."""
        closed_at = _aware(photo_round["closed_at"])
        async for message in channel.history(
            limit=PUBLIC_HISTORY_LIMIT,
            after=closed_at - timedelta(minutes=1),
            oldest_first=True,
        ):
            if (
                message.author.id == self.bot.user.id
                and message.content.startswith(intro)
                and photo_round["category"].upper() in message.content
            ):
                return message.id
        return None

    def _winner_text(
        self,
        results: RoundResults,
        winning_message: Optional[discord.Message],
        role: Optional[discord.Role],
    ) -> str:
        category = results.round["category"]
        title = role.mention if role else f"**{WINNER_TITLES[category]}**"
        hours = f"{self.config.winner_hours} hours"
        reward = (
            f"We have deposited {hours} into your account"
            if results.hours_added
            else f"Our staff will add {hours} to your account"
        )
        text = (
            f"{WINNER_INTRO}\n\n"
            f"Congratulations <@{results.winner['discord_id']}>\n\n"
            f"You have been crowned {title} {WINNER_PRAISE[category]}\n\n"
            f"{reward}, in addition to a x3 multiplier to use on your next "
            "flight!\n\n"
            "Keep up the great work!\n\n"
            f"The code to use is **{self.config.winner_multiplier_code}**"
        )
        if winning_message:
            text += f"\n\n[See the winning {photo_word(category)}]"
            text += f"({winning_message.jump_url})"
        if len(results.finalists) > 1:
            text += "\n\n**Results**\n" + self._describe_votes(results.finalists)
            if results.finalists[0]["votes"] == results.finalists[1]["votes"]:
                text += "\nThe votes were tied, so the earlier entry wins."
        next_topic = timestamp(self.service.next_topic_at(results.round))
        return f"{text}\n\nNew topic will be announced {next_topic}"


async def setup(bot: commands.Bot):
    if bot.potw_lotw_service is None:
        logger.warning("The photo settings are missing, so photo voting is disabled.")
        return
    await bot.add_cog(PotwLotwVotingCog(bot))
