"""Riddle Shop: spend riddle points on flight hours, a multiplier or a role.

Separate from the Cookie shop in `cogs/shop_cog.py`. Prices come from the bot's
settings, and balance checks, stock and refunds live in `services/riddle_service.py`.
"""

import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.cog_helpers import (
    EMBED_COLOR,
    count,
    get_channel,
    require_staff,
    timestamp,
    utc_now,
)
from database.riddles_model import RiddlesModel
from services.riddle_service import SOLVER_ROLE_ITEM, PurchaseStatus
from services.staff_roles import roles_at_or_above

logger = logging.getLogger("oryxie.cogs.riddle_shop_cog")

SHOP_FOOTER = "Riddle Shop"
SHOP_HISTORY_LIMIT = 100
MENU_TIMEOUT_SECONDS = 180
PENDING_LIMIT = 5
RETRY_DELAY = timedelta(minutes=5)

# Item key in the settings: (name, description)
ITEMS = {
    "hours_5": ("5 Hours", "5 flight hours, added by staff"),
    "hours_10": ("10 Hours", "10 flight hours, added by staff"),
    "multiplier_3x": ("3x Multiplier", "For one PIREP, applied by staff"),
    SOLVER_ROLE_ITEM: ("Riddle Solver Role", "A Discord role, given right away"),
}
STATUS_NAMES = {
    RiddlesModel.PURCHASE_PENDING: "⏳ Waiting for staff",
    RiddlesModel.PURCHASE_FULFILLED: "✅ Delivered",
    RiddlesModel.PURCHASE_CANCELLED: "↩️ Refunded",
}

UNAVAILABLE_MESSAGE = (
    "The Riddle Shop isn't available right now. Please try again in a few minutes."
)


def item_name(item_key: str) -> str:
    return ITEMS.get(item_key, (item_key, ""))[0]


def _stock_text(left: int) -> str:
    return f"{left} left" if left else "sold out"


def _is_shop_message(message: discord.Message) -> bool:
    return any(embed.footer.text == SHOP_FOOTER for embed in message.embeds)


class ShopView(discord.ui.View):
    """Buttons on the public shop message."""

    def __init__(self, cog: "RiddleShopCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Buy", style=discord.ButtonStyle.success, custom_id="riddle_shop:buy"
    )
    async def buy(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.show_items(interaction)

    @discord.ui.button(
        label="My Points",
        style=discord.ButtonStyle.secondary,
        custom_id="riddle_shop:balance",
    )
    async def balance(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.show_balance(interaction)

    @discord.ui.button(
        label="My Purchases",
        style=discord.ButtonStyle.secondary,
        custom_id="riddle_shop:history",
    )
    async def history(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await self.cog.show_history(interaction)


class ItemSelect(discord.ui.Select):
    def __init__(self, cog: "RiddleShopCog", stock: Dict[str, int]):
        super().__init__(
            placeholder="Choose an item",
            options=[
                discord.SelectOption(
                    label=item_name(key),
                    value=key,
                    description=count(price, "point")
                    + (f", {_stock_text(stock[key])}" if key in stock else ""),
                )
                for key, price in cog.config.shop_prices.items()
            ],
        )
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        await self.cog.ask_to_confirm(interaction, self.values[0])


class ItemView(discord.ui.View):
    def __init__(self, cog: "RiddleShopCog", stock: Dict[str, int]):
        super().__init__(timeout=MENU_TIMEOUT_SECONDS)
        self.add_item(ItemSelect(cog, stock))


class ConfirmView(discord.ui.View):
    """Works for one press only, so a double-click can't buy twice."""

    def __init__(self, cog: "RiddleShopCog", item_key: str):
        super().__init__(timeout=MENU_TIMEOUT_SECONDS)
        self.cog = cog
        self.item_key = item_key
        self._used = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # No await before the flag is set, so only the first press gets through.
        if self._used:
            await interaction.response.defer()
            return False
        self._used = True
        self.stop()
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.edit_message(content="Buying…", view=None)
        try:
            text = await self.cog.buy(interaction, self.item_key)
        except Exception:
            logger.exception("Could not complete a Riddle Shop purchase")
            text = (
                "Something went wrong. Please check **My Purchases** before trying "
                "again, in case your points were already used."
            )
        await interaction.edit_original_response(content=text)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="Nothing was bought.", view=None
        )


class PurchaseButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"riddle_purchase:(?P<action>deliver|refund):(?P<id>[0-9]+)",
):
    """Staff button for one purchase. The ID is in the button, so it survives restarts."""

    def __init__(self, action: str, purchase_id: int):
        deliver = action == "deliver"
        super().__init__(
            discord.ui.Button(
                label="Mark Delivered" if deliver else "Cancel and Refund",
                style=(
                    discord.ButtonStyle.success
                    if deliver
                    else discord.ButtonStyle.danger
                ),
                custom_id=f"riddle_purchase:{action}:{purchase_id}",
            )
        )
        self.action = action
        self.purchase_id = purchase_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: "re.Match[str]",
    ):
        return cls(match["action"], int(match["id"]))

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("RiddleShopCog")
        if cog is None:
            await interaction.response.send_message(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        await cog.handle_purchase(interaction, self.action, self.purchase_id)


def purchase_view(purchase: Dict[str, Any]) -> Optional[discord.ui.View]:
    """Staff buttons, or None once the purchase has been handled."""
    if purchase["status"] != RiddlesModel.PURCHASE_PENDING:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(PurchaseButton("deliver", purchase["id"]))
    view.add_item(PurchaseButton("refund", purchase["id"]))
    return view


class RiddleShopCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.service = bot.riddle_service
        self.model = bot.riddles_model
        self.config = self.service.config
        self.staff_roles = roles_at_or_above(self.config.minimum_staff_role)
        # Stops one purchase being delivered and refunded at the same time.
        self._purchase_lock = asyncio.Lock()
        # The public shop message, and what it shows now.
        self._shop_message: Optional[discord.Message] = None
        self._searched_shop_message = False
        self._shown_shop: Optional[Dict[str, Any]] = None
        self._shop_message_lock = asyncio.Lock()
        self._retry_at: Optional[datetime] = None

    async def cog_load(self):
        # Keeps the buttons on existing messages working after a restart.
        self.bot.add_view(ShopView(self))
        self.bot.add_dynamic_items(PurchaseButton)
        self.keep_shop_updated.start()

    async def cog_unload(self):
        self.keep_shop_updated.cancel()
        self.bot.remove_dynamic_items(PurchaseButton)

    # ==================== SHOP MESSAGE ====================

    @tasks.loop(minutes=1)
    async def keep_shop_updated(self):
        """Show sales, refunds and new stock by editing the one shop message."""
        now = utc_now()
        if self._retry_at and now < self._retry_at:
            return
        try:
            await self._update_shop_message()
            self._retry_at = None
        except Exception:
            self._retry_at = now + RETRY_DELAY
            logger.exception("Could not update the Riddle Shop message")

    @keep_shop_updated.before_loop
    async def before_keep_shop_updated(self):
        await self.bot.wait_until_ready()

    async def _find_shop_message(self) -> Optional[discord.Message]:
        channel = await get_channel(self.bot, self.config.shop_channel_id)
        async for message in channel.history(limit=SHOP_HISTORY_LIMIT):
            if message.author.id == self.bot.user.id and _is_shop_message(message):
                return message
        return None

    async def _update_shop_message(self) -> Optional[discord.Message]:
        """Edit the shop message if something changed. Returns None if there is none."""
        async with self._shop_message_lock:
            if self._shop_message is None and not self._searched_shop_message:
                self._shop_message = await self._find_shop_message()
                self._searched_shop_message = True
            if self._shop_message is None:
                return None
            embed = await self._shop_embed()
            if embed.to_dict() != self._shown_shop:
                try:
                    await self._shop_message.edit(embed=embed, view=ShopView(self))
                except discord.NotFound:
                    # Staff deleted it, and can post it again with the command.
                    self._shop_message = self._shown_shop = None
                    return None
                self._shown_shop = embed.to_dict()
            return self._shop_message

    # ==================== MEMBERS ====================

    async def show_items(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            stock = await self.service.stock_left()
        except Exception:
            logger.exception("Could not load the Riddle Shop stock")
            await interaction.followup.send(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        await interaction.followup.send(
            "What would you like to buy?", view=ItemView(self, stock), ephemeral=True
        )

    def _sold_out_message(self) -> str:
        restock = self.service.next_restock(utc_now())
        return (
            "Sold out. New stock comes with the next riddle, planned for "
            f"{timestamp(restock)}."
        )

    async def show_balance(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            balance = await self.model.get_balance(interaction.user.id)
            text = f"You have **{count(balance, 'point')}**."
        except Exception:
            logger.exception("Could not load a riddle point balance")
            text = UNAVAILABLE_MESSAGE
        await interaction.followup.send(text, ephemeral=True)

    async def show_history(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            purchases = await self.model.get_member_purchases(interaction.user.id)
        except Exception:
            logger.exception("Could not load a member's Riddle Shop purchases")
            await interaction.followup.send(UNAVAILABLE_MESSAGE, ephemeral=True)
            return
        embed = discord.Embed(
            title="Your Latest Purchases",
            description="\n".join(
                f"**{item_name(purchase['item_key'])}** "
                f"({count(purchase['cost'], 'point')}), "
                f"{timestamp(purchase['created_at'], 'd')}: "
                f"{STATUS_NAMES[purchase['status']]}"
                for purchase in purchases
            )
            or "You haven't bought anything yet.",
            color=EMBED_COLOR,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _reason_not_to_buy(
        self, member: discord.Member, item_key: str, balance: int
    ) -> Optional[str]:
        """Check before the member confirms. Buying checks the points again."""
        if item_key == SOLVER_ROLE_ITEM:
            if any(role.id == self.config.solver_role_id for role in member.roles):
                return "You already have this role."
            if await self.model.has_purchased(member.id, item_key):
                return "You already bought this role."
        elif not (await self.bot.pilots_model.identify_pilot(member))["success"]:
            return (
                "This item needs a pilot account, and I couldn't find yours. "
                "Please contact staff."
            )
        if (await self.service.stock_left()).get(item_key) == 0:
            return self._sold_out_message()
        missing = self.config.shop_prices[item_key] - balance
        if missing > 0:
            return f"You need {count(missing, 'more point')} for this."
        return None

    async def ask_to_confirm(
        self, interaction: discord.Interaction, item_key: str
    ) -> None:
        await interaction.response.defer()
        name, price = item_name(item_key), self.config.shop_prices[item_key]
        try:
            balance = await self.model.get_balance(interaction.user.id)
            reason = await self._reason_not_to_buy(interaction.user, item_key, balance)
        except Exception:
            logger.exception("Could not check a Riddle Shop purchase")
            reason = UNAVAILABLE_MESSAGE
        if reason:
            # The menu stays, so the member can choose something else.
            await interaction.edit_original_response(content=f"**{name}:** {reason}")
            return
        await interaction.edit_original_response(
            content=(
                f"Buy **{name}** for **{count(price, 'point')}**?\n"
                f"You have {count(balance, 'point')} and will have "
                f"{count(balance - price, 'point')} left."
            ),
            view=ConfirmView(self, item_key),
        )

    async def buy(self, interaction: discord.Interaction, item_key: str) -> str:
        """Buy an item and return the private reply."""
        result = await self.service.purchase(interaction.user.id, item_key, utc_now())
        if result.status is PurchaseStatus.NOT_ENOUGH_POINTS:
            return (
                f"You don't have enough points. This costs {result.cost:,} and you "
                f"have {result.balance:,}."
            )
        if result.status is PurchaseStatus.ALREADY_OWNED:
            return "You already bought this role."
        if result.status is PurchaseStatus.SOLD_OUT:
            return f"{self._sold_out_message()} Your points were not used."
        if result.status is not PurchaseStatus.PURCHASED:
            return "This item is no longer sold."

        delivered = False
        if item_key == SOLVER_ROLE_ITEM:
            delivered = await self._deliver_role(interaction, result.purchase_id)
        await self._log_purchase(result.purchase_id)

        text = f"✅ You bought **{item_name(item_key)}**. "
        if delivered:
            text += "The role is now on your profile."
        elif item_key == SOLVER_ROLE_ITEM:
            text += "I couldn't give you the role myself, so staff will do it."
        else:
            text += "Staff will deliver it."
        return f"{text}\nYou have {count(result.balance, 'point')} left."

    # ==================== DELIVERY ====================

    async def _grant_solver_role(self, guild: discord.Guild, member_id: int) -> bool:
        """Give the role. Returns whether the member has it now."""
        role = guild.get_role(self.config.solver_role_id)
        if role is None:
            logger.error("The Riddle Solver role does not exist in this server")
            return False
        try:
            member = guild.get_member(member_id) or await guild.fetch_member(member_id)
            if role not in member.roles:
                await member.add_roles(role, reason="Bought in the Riddle Shop")
            return True
        except discord.HTTPException:
            logger.exception("Could not give the Riddle Solver role")
            return False

    async def _deliver_role(
        self, interaction: discord.Interaction, purchase_id: int
    ) -> bool:
        async with self._purchase_lock:
            if not await self._grant_solver_role(
                interaction.guild, interaction.user.id
            ):
                return False
            try:
                await self.service.fulfill_purchase(purchase_id, self.bot.user.id)
            except Exception:
                # The member has the role; staff can still mark it as delivered.
                logger.exception("Could not mark purchase %s as delivered", purchase_id)
            return True

    async def _purchase_embed(self, purchase: Dict[str, Any]) -> discord.Embed:
        member_id = int(purchase["discord_id"])
        pilot = await self.bot.pilots_model.get_pilot_by_discord_id(str(member_id))
        embed = discord.Embed(
            title=f"Riddle Shop Purchase #{purchase['id']}", color=EMBED_COLOR
        )
        embed.add_field(name="Item", value=item_name(purchase["item_key"]))
        embed.add_field(name="Cost", value=count(purchase["cost"], "point"))
        embed.add_field(name="Bought", value=timestamp(purchase["created_at"]))
        embed.add_field(name="Member", value=f"<@{member_id}>")
        embed.add_field(
            name="Callsign", value=pilot["callsign"] if pilot else "Not linked"
        )
        status = STATUS_NAMES[purchase["status"]]
        if purchase["fulfilled_by"]:
            status += f" by <@{purchase['fulfilled_by']}>"
        embed.add_field(name="Status", value=status)
        return embed

    async def _log_purchase(self, purchase_id: int) -> None:
        """Tell staff. If this fails, `/riddle-purchases` still shows the purchase."""
        try:
            purchase = await self.model.get_purchase(purchase_id)
            channel = await get_channel(self.bot, self.config.staff_log_channel_id)
            pending = purchase["status"] == RiddlesModel.PURCHASE_PENDING
            content = None
            if pending and purchase["item_key"] == SOLVER_ROLE_ITEM:
                content = (
                    "⚠️ I couldn't finish this role purchase. Check that the bot has "
                    "**Manage Roles** and that its own role is above Riddle Solver, "
                    "then press **Mark Delivered**."
                )
            embed = await self._purchase_embed(purchase)
            if pending:
                await channel.send(content, embed=embed, view=purchase_view(purchase))
            else:
                await channel.send(content, embed=embed)
        except Exception:
            logger.exception("Could not tell staff about purchase %s", purchase_id)

    async def handle_purchase(
        self, interaction: discord.Interaction, action: str, purchase_id: int
    ) -> None:
        """Deliver or refund a purchase from a staff button."""
        if not await self._require_staff(interaction):
            return
        await interaction.response.defer()
        try:
            async with self._purchase_lock:
                problem = await self._change_purchase(interaction, action, purchase_id)
            purchase = await self.model.get_purchase(purchase_id)
            embed = await self._purchase_embed(purchase)
            if problem is None and not await self._tell_buyer(purchase):
                embed.add_field(
                    name="Member not told",
                    value="⚠️ I couldn't send them a DM. Please tell them yourself.",
                    inline=False,
                )
            await interaction.edit_original_response(
                embed=embed, view=purchase_view(purchase)
            )
        except Exception:
            logger.exception("Could not %s purchase %s", action, purchase_id)
            problem = (
                "Something went wrong. Use `/riddle-purchases` to see whether this "
                "purchase is still waiting."
            )
        if problem:
            await interaction.followup.send(problem, ephemeral=True)

    async def _tell_buyer(self, purchase: Dict[str, Any]) -> bool:
        """DM the member what staff did. Returns False if that wasn't possible."""
        name = f"**{item_name(purchase['item_key'])}**"
        if purchase["status"] == RiddlesModel.PURCHASE_CANCELLED:
            title = "↩️ Purchase Refunded"
            text = (
                f"Staff refunded your {name}. You got "
                f"**{count(purchase['cost'], 'point')}** back."
            )
        else:
            title = "✅ Purchase Delivered"
            text = f"Staff delivered your {name}. Enjoy!"
        embed = discord.Embed(title=title, description=text, color=EMBED_COLOR)
        embed.set_footer(text=f"{SHOP_FOOTER} • Purchase #{purchase['id']}")
        member_id = int(purchase["discord_id"])
        try:
            user = self.bot.get_user(member_id) or await self.bot.fetch_user(member_id)
            await user.send(embed=embed)
            return True
        except discord.HTTPException as error:
            logger.warning(
                "Could not tell member %s about purchase %s: %s",
                member_id,
                purchase["id"],
                error,
            )
            return False

    async def _change_purchase(
        self, interaction: discord.Interaction, action: str, purchase_id: int
    ) -> Optional[str]:
        """Returns what went wrong, or None if the purchase was updated."""
        already_handled = "This purchase was already handled."
        purchase = await self.model.get_purchase(purchase_id)
        if purchase["status"] != RiddlesModel.PURCHASE_PENDING:
            return already_handled

        staff_id = interaction.user.id
        if action == "refund":
            changed = await self.service.cancel_purchase(
                purchase_id, staff_id, utc_now()
            )
            return None if changed else already_handled

        if purchase["item_key"] == SOLVER_ROLE_ITEM and not (
            await self._grant_solver_role(
                interaction.guild, int(purchase["discord_id"])
            )
        ):
            return (
                "I still can't give this member the role. Give it by hand and press "
                "**Mark Delivered** again, or refund the purchase."
            )
        changed = await self.service.fulfill_purchase(purchase_id, staff_id)
        return None if changed else already_handled

    # ==================== STAFF COMMANDS ====================

    async def _require_staff(self, interaction: discord.Interaction) -> bool:
        return await require_staff(
            interaction, self.staff_roles, self.config.minimum_staff_role
        )

    async def _shop_embed(self) -> discord.Embed:
        stock = await self.service.stock_left()
        restock = timestamp(self.service.next_restock(utc_now()))
        embed = discord.Embed(
            title="🛍️ Riddle Shop",
            description=(
                "Solve the weekly riddle to earn points, then spend them here.\n"
                f"Every new riddle restocks the shop. Next one: {restock}"
            ),
            color=EMBED_COLOR,
        )
        for key, price in self.config.shop_prices.items():
            description = ITEMS.get(key, ("", ""))[1]
            left = f" · {_stock_text(stock[key])}" if key in stock else ""
            embed.add_field(
                name=item_name(key),
                value=f"**{count(price, 'point')}**{left}\n{description}",
                inline=False,
            )
        embed.set_footer(text=SHOP_FOOTER)
        return embed

    async def _post_shop_message(self) -> discord.Message:
        async with self._shop_message_lock:
            channel = await get_channel(self.bot, self.config.shop_channel_id)
            embed = await self._shop_embed()
            self._shop_message = await channel.send(embed=embed, view=ShopView(self))
            self._shown_shop = embed.to_dict()
            return self._shop_message

    @app_commands.command(
        name="riddle-shop-post",
        description="Staff: post the Riddle Shop, or update it after a price change",
    )
    @app_commands.guild_only()
    async def riddle_shop_post(self, interaction: discord.Interaction):
        if not await self._require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            # Look and edit again, even if the bot thinks nothing changed.
            self._shop_message = self._shown_shop = None
            self._searched_shop_message = False
            message = await self._update_shop_message()
            if message:
                text = f"Updated the Riddle Shop: {message.jump_url}"
            else:
                message = await self._post_shop_message()
                text = f"Posted the Riddle Shop: {message.jump_url}"
        except Exception:
            logger.exception("Could not post the Riddle Shop")
            text = (
                f"I couldn't post in <#{self.config.shop_channel_id}>. Check that I can "
                "view it, send messages, embed links and read its message history."
            )
        await interaction.followup.send(text, ephemeral=True)

    @app_commands.command(
        name="riddle-purchases",
        description="Staff: see Riddle Shop purchases waiting for delivery",
    )
    @app_commands.guild_only()
    async def riddle_purchases(self, interaction: discord.Interaction):
        if not await self._require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            pending = await self.model.get_pending_purchases()
            shown = pending[:PENDING_LIMIT]
            text = f"**{count(len(pending), 'purchase')}** waiting for delivery."
            if len(pending) > len(shown):
                text += f" These are the oldest {len(shown)}."
            await interaction.followup.send(text, ephemeral=True)
            for purchase in shown:
                await interaction.followup.send(
                    embed=await self._purchase_embed(purchase),
                    view=purchase_view(purchase),
                    ephemeral=True,
                )
        except Exception:
            logger.exception("Could not list pending Riddle Shop purchases")
            await interaction.followup.send(UNAVAILABLE_MESSAGE, ephemeral=True)


async def setup(bot: commands.Bot):
    if bot.riddle_service is None:
        logger.warning("The riddle settings are missing, so the shop is disabled.")
        return
    await bot.add_cog(RiddleShopCog(bot))
