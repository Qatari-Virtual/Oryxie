import discord
from discord import app_commands
from discord.ext import commands
import asyncio
import os
from database.shop_model import ShopModel


SHOP_ITEM_RULES = {
    24: {"action": "ticket_exchange"},
    26: {"require_christmas_flight": True},
}
CHRISTMAS_FLYER_ROLE_ID = 1452248090546274385


def is_christmas_flyer_role_item(item: dict) -> bool:
    """Return True when the item grants the Christmas Flyer Discord role."""
    if int(item.get("id") or 0) == 26:
        return True
    name = str(item.get("name") or "").strip().lower()
    return "christmas flyer" in name


def is_special_gift_box_item(item: dict) -> bool:
    """Return True when the item should trigger the animated Gift Box reveal."""
    name = str(item.get("name") or "").strip().lower()
    return "gift box" in name


def is_christmas_2026_shop(shop_name: str) -> bool:
    """Return True when the shop belongs to Christmas Operations 2026."""
    name = str(shop_name or "").lower()
    return "2026" in name or ("christmas" in name and "2025" not in name)


def is_ticket_exchanger_item(item: dict) -> bool:
    """Return True when a shop item opens the Ticket -> Cookie exchanger."""
    if not item:
        return False
    rule = SHOP_ITEM_RULES.get(int(item.get("id") or 0), {})
    if rule.get("action") == "ticket_exchange":
        return True
    name = str(item.get("name") or "").lower()
    return "exchange tickets" in name and int(item.get("price") or 0) == 0


class ItemSelect(discord.ui.Select):
    def __init__(self, cog, items, shop_name):
        options = []
        for item in items:
            if item['stock'] == 0:
                continue
            desc = (
                "Convert your Christmas Tickets into Cookies"
                if is_ticket_exchanger_item(item)
                else f"Cost: {item['price']} Cookies"
            )
            options.append(discord.SelectOption(label=item['name'][:100], value=str(item['id']), description=desc[:100]))
        if not options:
            options = [discord.SelectOption(label="No items available", value="0")]
        super().__init__(placeholder="Select an item to purchase...", options=options)
        self.cog = cog
        self.shop_name = shop_name

    async def callback(self, interaction: discord.Interaction):
        if self.values[0] == "0":
            return await interaction.response.send_message("No items available.", ephemeral=True)
        item_id = int(self.values[0])
        item = await self.cog.shop_model.get_item(item_id)
        if is_ticket_exchanger_item(item):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.cog.handle_exchange_tickets_click(interaction, self.shop_name)
            return
        await ConfirmView(self.cog, item_id, self.shop_name).send_confirmation(interaction)

class ManagementSelect(discord.ui.Select):
    def __init__(self, cog, shop_name):
        options = [
            discord.SelectOption(label="Add Item", value="add_item", description="Add new item to shop"),
            discord.SelectOption(label="Edit Item", value="edit_item", description="Edit existing item"),
            discord.SelectOption(label="Delete Item", value="delete_item", description="Remove item from shop"),
            discord.SelectOption(label="Edit Shop", value="edit_shop", description="Edit shop design"),
            discord.SelectOption(label="Refresh Shop", value="refresh", description="Update shop embed")
        ]
        super().__init__(placeholder="Choose management action...", options=options)
        self.cog, self.shop_name = cog, shop_name

    async def callback(self, interaction: discord.Interaction):
        action = self.values[0]
        
        if action == "add_item":
            return await interaction.response.send_modal(ItemModal(self.cog, self.shop_name))
        
        if action == "edit_shop":
            shop = await self.cog.shop_model.get_shop(self.shop_name)
            return await interaction.response.send_modal(ShopModal(self.cog, shop)) if shop else None
        
        if action == "refresh":
            await self.cog.refresh_shop_embed(interaction.guild, self.shop_name)
            return await interaction.response.send_message("✅ Shop refreshed!", ephemeral=True)
        
        # Handle edit_item and delete_item
        items = await self.cog.shop_model.get_items(self.shop_name)
        if not items:
            return await interaction.response.send_message(f"No items to {action.split('_')[0]}.", ephemeral=True)
        
        view = discord.ui.View(timeout=180)
        item_select = discord.ui.Select(
            placeholder=f"Select item to {action.split('_')[0]}...",
            options=[discord.SelectOption(label=item['name'][:100], value=str(item['id'])) for item in items[:25]]
        )
        
        async def item_callback(edit_interaction):
            item_id = int(item_select.values[0])
            item = await self.cog.shop_model.get_item(item_id)
            if not item:
                return
            
            if action == "edit_item":
                await edit_interaction.response.send_modal(ItemModal(self.cog, self.shop_name, item))
            else:  # delete_item
                success = await self.cog.shop_model.delete_item(item_id)
                if success:
                    await self.cog.refresh_shop_embed(edit_interaction.guild, self.shop_name)
                msg = f"✅ Deleted {item['name']}" if success else "❌ Failed to delete item"
                await edit_interaction.response.send_message(msg, ephemeral=True)
        
        item_select.callback = item_callback
        view.add_item(item_select)
        await interaction.response.send_message(f"Select item to {action.split('_')[0]}:", view=view, ephemeral=True)

class ConfirmView(discord.ui.View):
    def __init__(self, cog, item_id, shop_name):
        super().__init__(timeout=180)
        self.cog, self.item_id, self.shop_name = cog, item_id, shop_name

    async def send_confirmation(self, interaction: discord.Interaction):
        item = await self.cog.shop_model.get_item(self.item_id)
        if not item or item['shop_name'] != self.shop_name:
            return await interaction.response.send_message("Item not found or not available in this shop.", ephemeral=True)
        if item['stock'] == 0:
            return await interaction.response.send_message("This item is sold out.", ephemeral=True)
        
        await interaction.response.send_message(
            f"Are you sure you want to purchase **{item['name']}** for **{item['price']} Cookies**?",
            view=self, ephemeral=True
        )

    @discord.ui.button(label="Confirm Purchase", style=discord.ButtonStyle.success)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(view=self)

        async with self.cog.db_lock:
            pilot_result = await self.cog.bot.pilots_model.identify_pilot(interaction.user)
            if not pilot_result['success']:
                return await interaction.followup.send(pilot_result['error_message'], ephemeral=True)
            
            pilot_record = pilot_result['pilot_data']
            pilot_id, callsign = pilot_record['id'], pilot_record['callsign']

            item = await self.cog.shop_model.get_item(self.item_id)
            if not item or item['stock'] == 0 or item['shop_name'] != self.shop_name:
                return await interaction.followup.send("Sorry, this item is not available!", ephemeral=True)

            is_xmas_2026 = is_christmas_2026_shop(self.shop_name)
            xmas_svc = getattr(self.cog.bot, "christmas_service", None)
            xmas_event_name = xmas_svc._event_name() if xmas_svc is not None else "christmas_2026_live"

            rule_error = await self.cog.validate_item_purchase(item, pilot_id)
            if rule_error:
                return await interaction.followup.send(rule_error, ephemeral=True)

            et_model = self.cog.bot.event_transaction_model
            if is_xmas_2026:
                balance = await et_model.get_strict_balance(
                    pilot_id,
                    event_name=xmas_event_name,
                    currency_name="Cookies",
                )
            else:
                balance = await et_model.get_balance(pilot_id)

            if balance < item['price']:
                return await interaction.followup.send(f"You don't have enough Cookies! You need {item['price']}, but you only have {balance}.", ephemeral=True)

            if is_xmas_2026:
                deducted = await et_model.add_strict_transaction(
                    pilot_id,
                    -item['price'],
                    f"Shop Purchase: {item['name']}",
                    event_name=xmas_event_name,
                    currency_name="Cookies",
                )
            else:
                deducted = await et_model.add_transaction(pilot_id, -item['price'], f"Shop Purchase: {item['name']}")

            if not deducted:
                return await interaction.followup.send("Transaction failed. Please try again.", ephemeral=True)
            
            if item['stock'] != -1 and not await self.cog.shop_model.decrease_item_stock(self.item_id):
                if is_xmas_2026:
                    await et_model.add_strict_transaction(
                        pilot_id,
                        item['price'],
                        f"Shop Refund: {item['name']} (sold out)",
                        event_name=xmas_event_name,
                        currency_name="Cookies",
                    )
                else:
                    await et_model.add_transaction(pilot_id, item['price'], f"Shop Refund: {item['name']} (sold out)")
                return await interaction.followup.send("Item sold out during purchase. Your cookies have been refunded.", ephemeral=True)

            try:
                await self.cog.log_to_thread(interaction.guild, interaction.user, item)
            except Exception as e:
                print(f"Shop purchase log error: {e}")
            try:
                await self.cog.refresh_shop_embed(interaction.guild, item['shop_name'])
            except Exception as e:
                print(f"Shop refresh error: {e}")

            extra_notes = []
            if is_christmas_flyer_role_item(item) and interaction.guild is not None:
                role = interaction.guild.get_role(CHRISTMAS_FLYER_ROLE_ID)
                if role is not None and isinstance(interaction.user, discord.Member):
                    try:
                        if role not in interaction.user.roles:
                            await interaction.user.add_roles(
                                role,
                                reason=f"Purchased {item['name']} in {item['shop_name']}",
                            )
                        extra_notes.append(f"🎄 Role granted: **{role.name}**")
                    except (discord.Forbidden, discord.HTTPException) as exc:
                        print(f"Failed granting Christmas Flyer role {CHRISTMAS_FLYER_ROLE_ID}: {exc}")
                        extra_notes.append("⚠️ Could not assign the Christmas Flyer role automatically; please contact staff.")
                else:
                    extra_notes.append("⚠️ Christmas Flyer role not found in this server; please contact staff.")

            if is_special_gift_box_item(item):
                try:
                    from cogs.gift_box import PersistentGiftView

                    gift_embed = discord.Embed(
                        title="🎁 SPECIAL GIFT BOX DELIVERY",
                        description="*Click the button below to open your gift!*",
                        color=0xFF6B6B,
                    )
                    gift_embed.add_field(name="Recipient", value=interaction.user.mention, inline=True)
                    gift_embed.add_field(name="Item", value=f"**{item['name']}**", inline=True)
                    gift_embed.set_footer(text="This gift box expires in 72 hours • Christmas 2026")
                    gift_view = PersistentGiftView(interaction.user.id)

                    sent_public = False
                    if interaction.channel is not None:
                        try:
                            await interaction.channel.send(
                                content=f"🎁 {interaction.user.mention} purchased a **{item['name']}**!",
                                embed=gift_embed,
                                view=gift_view,
                            )
                            sent_public = True
                        except (discord.Forbidden, discord.HTTPException) as exc:
                            print(f"Could not post gift box in channel: {exc}")
                    if not sent_public:
                        await interaction.followup.send(
                            content=f"🎁 {interaction.user.mention}, open your **{item['name']}** below!",
                            embed=gift_embed,
                            view=gift_view,
                            ephemeral=True,
                        )
                except Exception as exc:
                    print(f"Failed sending Special Gift Box view: {exc}")
                    extra_notes.append("⚠️ Could not open the Gift Box animation automatically; please contact staff.")

            suffix = ("\n" + "\n".join(extra_notes)) if extra_notes else ""
            delivery_note = "\n🎄 Hours and all items will be delivered by staff on **25th December (Christmas)**!"
            await interaction.followup.send(
                f"✅ Purchase successful! You bought **{item['name']}**.{suffix}{delivery_note}",
                ephemeral=True,
            )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="Purchase cancelled.", view=self)

class ShopView(discord.ui.View):
    def __init__(self, cog, shop_name):
        super().__init__(timeout=None)
        self.cog, self.shop_name = cog, shop_name

    @discord.ui.button(label="🛒 Buy Item", style=discord.ButtonStyle.success, custom_id="shop_buy")
    async def buy_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            items = await self.cog.shop_model.get_available_items(self.shop_name)
            if not items:
                return await interaction.response.send_message("The shop is currently empty or all items are sold out.", ephemeral=True)
            
            view = discord.ui.View(timeout=180)
            view.add_item(ItemSelect(self.cog, items, self.shop_name))
            await interaction.response.send_message("Please select an item from the menu below.", view=view, ephemeral=True)
        except Exception as e:
            print(f"Shop buy error: {e}")
            await interaction.response.send_message("❌ Shop temporarily unavailable. Please try again.", ephemeral=True)
    
    @discord.ui.button(label="ℹ️ Item Info", style=discord.ButtonStyle.secondary, custom_id="shop_info")
    async def info_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        items = await self.cog.shop_model.get_items(self.shop_name)
        if not items:
            return await interaction.response.send_message("The shop is currently empty.", ephemeral=True)

        embed = discord.Embed(title="🍬 Shop Item Descriptions", color=discord.Color.blue())
        for item in items:
            embed.add_field(name=item['name'], value=f"> {item['description']}", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="🛍️ Purchase History", style=discord.ButtonStyle.secondary, custom_id="shop_history")
    async def history_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_purchase_history_click(interaction, self.shop_name)

    @discord.ui.button(label="🍪 My Cookie Balance", style=discord.ButtonStyle.secondary, custom_id="shop_cookie_balance")
    async def cookie_balance_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_cookie_balance_click(interaction, self.shop_name)
    
    @discord.ui.button(label="⚙️ Management", style=discord.ButtonStyle.primary, custom_id="shop_manage")
    async def manage_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("❌ Only Excutives can use this .", ephemeral=True)
        
        view = discord.ui.View(timeout=180)
        view.add_item(ManagementSelect(self.cog, self.shop_name))
        await interaction.response.send_message("Choose a management action:", view=view, ephemeral=True)

class ShopModal(discord.ui.Modal):
    def __init__(self, cog, shop_data=None):
        super().__init__(title="Create Shop" if not shop_data else "Edit Shop")
        self.cog, self.shop_data = cog, shop_data
        
        inputs = [
            ("Shop Name (ID)", "halloween_2025", shop_data['shop_name'] if shop_data else "", 100),
            ("Shop Title", "🎁 QRV HALLOWEEN SHOP – 2025", shop_data['title'] if shop_data else "", 200),
            ("Description", "Welcome! Use the buttons below...", shop_data['description'] if shop_data else "", 1000),
            ("Footer Text", "QRV Halloween 2025 | Candy Shop System", shop_data['footer_text'] if shop_data else "", 200),
            ("Color", "orange, red, blue, or #FFD700", shop_data['color'] if shop_data else "orange", 50)
        ]
        
        self.inputs = []
        for i, (label, placeholder, default, max_len) in enumerate(inputs):
            text_input = discord.ui.TextInput(
                label=label, placeholder=placeholder, default=default, max_length=max_len,
                style=discord.TextStyle.paragraph if i == 2 else discord.TextStyle.short,
                required=i < 2
            )
            self.inputs.append(text_input)
            self.add_item(text_input)
    
    async def on_submit(self, interaction: discord.Interaction):
        values = [inp.value.strip() for inp in self.inputs]
        shop_info = {
            'shop_name': values[0], 'title': values[1], 'description': values[2],
            'footer_text': values[3] or None, 'color': values[4] or 'orange',
            'created_by': interaction.user.id
        }
        
        if not shop_info['shop_name'] or not shop_info['title']:
            return await interaction.response.send_message("❌ Shop name and title are required.", ephemeral=True)
        
        if self.shop_data:
            success = await self.cog.shop_model.update_shop(self.shop_data['shop_name'], shop_info)
            msg = f"✅ Updated shop '{shop_info['title']}'." if success else "❌ Failed to update shop."
        else:
            success = await self.cog.shop_model.create_shop(shop_info)
            msg = f"✅ Created shop '{shop_info['title']}'." if success else "❌ Failed to create shop."
        
        await interaction.response.send_message(msg, ephemeral=True)

class ItemModal(discord.ui.Modal):
    def __init__(self, cog, shop_name, item_data=None):
        super().__init__(title="Add Item" if not item_data else "Edit Item")
        self.cog, self.shop_name, self.item_data = cog, shop_name, item_data
        
        inputs = [
            ("Item Name", "5 Hours Bonus", item_data['name'] if item_data else "", 100),
            ("Description", "Get **+5 hours** to your Account.", item_data['description'] if item_data else "", 1000),
            ("Price (Cookies)", "250", str(item_data['price']) if item_data else "", 10),
            ("Stock (-1 for unlimited)", "10", str(item_data['stock']) if item_data else "", 10)
        ]
        
        self.inputs = []
        for i, (label, placeholder, default, max_len) in enumerate(inputs):
            text_input = discord.ui.TextInput(
                label=label, placeholder=placeholder, default=default, max_length=max_len,
                style=discord.TextStyle.paragraph if i == 1 else discord.TextStyle.short
            )
            self.inputs.append(text_input)
            self.add_item(text_input)
    
    async def on_submit(self, interaction: discord.Interaction):
        try:
            values = [inp.value.strip() for inp in self.inputs]
            name, description, price, stock = values[0], values[1], int(values[2]), int(values[3])
            
            if not name or not description or price < 0 or stock < -1:
                return await interaction.response.send_message("❌ Invalid input.", ephemeral=True)
        except ValueError:
            return await interaction.response.send_message("❌ Price and stock must be valid numbers.", ephemeral=True)
        
        item_info = {'name': name, 'description': description, 'price': price, 'stock': stock}
        
        if self.item_data:
            success = await self.cog.shop_model.update_item(self.item_data['id'], item_info)
            msg = f"✅ Updated item '{name}'." if success else "❌ Failed to update item."
        else:
            success = await self.cog.shop_model.add_item(self.shop_name, item_info)
            msg = f"✅ Added item '{name}' to shop." if success else "❌ Failed to add item."
        
        if success:
            refresh_success = await self.cog.refresh_shop_embed(interaction.guild, self.shop_name)
            if not refresh_success:
                msg += " (Warning: Could not update shop display)"
        await interaction.response.send_message(msg, ephemeral=True)

class ShopCog(commands.Cog, name="Shop"):
    def __init__(self, bot):
        self.bot = bot
        self.shop_model = bot.shop_model
        self.db_lock = asyncio.Lock()
        
    async def cog_load(self):
        """Called when cog is loaded - restore persistent views"""
        await self.restore_persistent_views()
        
    async def restore_persistent_views(self):
        """Restore all shop views after bot restart"""
        try:
            shops = await self.shop_model.get_all_shops()
            for shop in shops:
                if shop.get('message_id'):
                    view = ShopView(self, shop['shop_name'])
                    self.bot.add_view(view, message_id=shop['message_id'])
        except Exception as e:
            print(f"Error restoring shop views: {e}")

    async def validate_item_purchase(self, item: dict, pilot_id: int) -> str | None:
        """Check item-specific purchase rules keyed by item ID (with name fallback)."""
        rule = SHOP_ITEM_RULES.get(int(item.get("id") or 0), {})
        needs_xmas_flight = bool(rule.get("require_christmas_flight")) or (
            "christmas flyer" in str(item.get("name") or "").lower()
        )
        if needs_xmas_flight:
            xmas_model = getattr(self.bot, "christmas_model", None)
            if xmas_model is not None and hasattr(xmas_model, "has_pilot_flown_christmas"):
                has_flown = await xmas_model.has_pilot_flown_christmas(pilot_id)
                if not has_flown:
                    return (
                        "❌ You must complete at least **1 Christmas Operations flight (or co-pilot flight)** "
                        "to purchase the **Christmas Flyer Role**!"
                    )
        return None

    async def _build_shop_embed_and_file(self, shop_name: str):
        shop = await self.shop_model.get_shop(shop_name)
        if not shop:
            return None, None
        
        embed = discord.Embed(title=shop['title'], description=shop['description'], color=self._parse_color(shop['color']))
        image_file = None
        image_url = str(shop.get('image_url') or '').strip()
        if image_url:
            if image_url.startswith(("http://", "https://")):
                embed.set_image(url=image_url)
            elif os.path.isfile(image_url):
                filename = os.path.basename(image_url)
                image_file = discord.File(image_url, filename=filename)
                embed.set_image(url=f"attachment://{filename}")
        
        items = await self.shop_model.get_items(shop_name)
        if not items:
            embed.add_field(name="Shop is Empty", value="No items available yet.")
        else:
            for item in items:
                stock_str = "Unlimited" if item['stock'] == -1 else "SOLD OUT" if item['stock'] == 0 else str(item['stock'])
                if is_ticket_exchanger_item(item):
                    val = f"> `Action: Convert Tickets → Cookies | Stock: {stock_str}`"
                else:
                    val = f"> `Price: {item['price']} 🍪 | Stock: {stock_str}`"
                embed.add_field(name=item['name'], value=val, inline=False)
        
        if shop['footer_text']:
            embed.set_footer(text=shop['footer_text'])
        return embed, image_file

    async def build_shop_embed(self, shop_name: str):
        embed, _ = await self._build_shop_embed_and_file(shop_name)
        return embed

    def _parse_color(self, color_str):
        color_map = {"red": discord.Color.red(), "blue": discord.Color.blue(), "green": discord.Color.green(),
                    "gold": discord.Color.gold(), "purple": discord.Color.purple(), "orange": discord.Color.orange(),
                    "yellow": discord.Color.yellow(), "pink": discord.Color.magenta(), "teal": discord.Color.teal()}
        
        if color_str and color_str.lower() in color_map:
            return color_map[color_str.lower()]
        if color_str and color_str.startswith('#'):
            try:
                return discord.Color(int(color_str[1:], 16))
            except ValueError:
                pass
        return discord.Color.orange()

    async def refresh_shop_embed(self, guild: discord.Guild, shop_name: str):
        shop = await self.shop_model.get_shop(shop_name)
        if not shop or not shop['message_id']:
            return False
        try:
            channel = guild.get_channel(shop['channel_id'])
            if not channel:
                return False
            message = await channel.fetch_message(shop['message_id'])
            new_embed, image_file = await self._build_shop_embed_and_file(shop_name)
            if new_embed:
                view = ShopView(self, shop_name)
                if image_file is not None:
                    await message.edit(embed=new_embed, attachments=[image_file], view=view)
                else:
                    await message.edit(embed=new_embed, view=view)
                return True
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            print(f"Failed to refresh shop embed: {e}")
        return False

    async def _get_shop_thread(self, guild: discord.Guild, shop_name: str):
        shop = await self.shop_model.get_shop(shop_name)
        if not shop or not shop.get("thread_id"):
            return None
        thread_id = int(shop["thread_id"])
        thread = guild.get_thread(thread_id) if guild else self.bot.get_channel(thread_id)
        if thread is None:
            try:
                thread = await (guild.fetch_channel(thread_id) if guild else self.bot.fetch_channel(thread_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
                print(f"Failed to fetch shop log thread {thread_id}: {e}")
                return None
        if thread is not None and getattr(thread, "archived", False):
            try:
                await thread.edit(archived=False)
            except (discord.Forbidden, discord.HTTPException) as e:
                print(f"Failed to unarchive shop log thread {thread_id}: {e}")
        return thread

    async def log_to_thread(self, guild: discord.Guild, user: discord.User, item: dict):
        try:
            thread = await self._get_shop_thread(guild, item['shop_name'])
            if thread:
                await thread.send(f"**New Purchase!** {user.mention} just bought **{item['name']}**.")
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            print(f"Failed to log shop purchase to thread: {e}")

    async def log_exchange_to_thread(
        self,
        guild: discord.Guild,
        user: discord.User,
        shop_name: str,
        pilot: dict,
        class_label: str,
        tickets_exchanged: int,
        cookies_awarded: int,
    ):
        """Log ticket-to-cookie exchanges to the shop's purchase log thread."""
        try:
            thread = await self._get_shop_thread(guild, shop_name)
            if thread:
                await thread.send(
                    f"🍪 **Ticket Exchange!** {user.mention} (`{pilot.get('callsign')}`) exchanged "
                    f"**{tickets_exchanged:,} {class_label} Tickets** → **+{cookies_awarded:,} Cookies**."
                )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            print(f"Failed to log ticket exchange to thread: {e}")

    async def handle_exchange_tickets_click(self, interaction: discord.Interaction, shop_name: str):
        """Open the Christmas Ticket -> Cookie Exchanger from the Shop."""
        try:
            from cogs.christmas_operations import TicketExchangeView

            svc = getattr(self.bot, "christmas_service", None)
            if svc is None:
                return await interaction.followup.send("❌ Christmas Operations service is unavailable.", ephemeral=True)

            pilot, error = await svc.resolve_pilot_by_discord_id(interaction.user.id)
            if error or not pilot:
                return await interaction.followup.send(f"❌ {error}", ephemeral=True)

            pid = int(pilot["id"])
            info = await svc.get_pilot_ticket_summary(pid)
            cookie_bal = await self.bot.event_transaction_model.get_strict_balance(
                pid,
                event_name=svc._event_name(),
                currency_name=svc._cookie_currency(),
            )
            balances = {
                "FIRST": int(info.get("first_balance") or 0),
                "BUSINESS": int(info.get("business_balance") or 0),
                "ECONOMY": int(info.get("economy_balance") or 0),
            }
            view = TicketExchangeView(
                self.bot,
                pilot,
                interaction.user.id,
                balances,
                int(cookie_bal or 0),
                xmas_cog=self.bot.get_cog("ChristmasOperationsCog"),
                shop_cog=self,
                shop_name=shop_name,
            )
            await interaction.followup.send(embed=view.build_embed(), view=view, ephemeral=True)
        except Exception as exc:
            print(f"Shop exchange tickets error: {exc}")
            await interaction.followup.send(f"❌ Could not open Ticket Exchanger right now: {exc}", ephemeral=True)

    async def handle_cookie_balance_click(self, interaction: discord.Interaction, shop_name: str):
        """Show only the pilot's current Cookie balance."""
        try:
            pilot_result = await self.bot.pilots_model.identify_pilot(interaction.user)
            if not pilot_result.get("success"):
                return await interaction.followup.send(pilot_result["error_message"], ephemeral=True)

            pilot = pilot_result["pilot_data"]
            pilot_id = int(pilot["id"])

            et_model = self.bot.event_transaction_model
            if is_christmas_2026_shop(shop_name):
                xmas_svc = getattr(self.bot, "christmas_service", None)
                event_name = xmas_svc._event_name() if xmas_svc is not None else "christmas_2026_live"
                currency_name = xmas_svc._cookie_currency() if xmas_svc is not None else "Cookies"
            else:
                event_name = et_model.event_name
                currency_name = et_model.currency_name

            cookie_bal = await et_model.get_strict_balance(
                pilot_id,
                event_name=event_name,
                currency_name=currency_name,
            )
            await interaction.followup.send(
                f"🍪 **Your Cookie Balance:** **{int(cookie_bal or 0):,} {currency_name}**",
                ephemeral=True,
            )
        except Exception as exc:
            print(f"Shop cookie balance error: {exc}")
            await interaction.followup.send(f"❌ Could not load your Cookie balance right now: {exc}", ephemeral=True)

    async def handle_purchase_history_click(self, interaction: discord.Interaction, shop_name: str):
        """Show the pilot's Cookie balance and shop purchase history."""
        try:
            pilot_result = await self.bot.pilots_model.identify_pilot(interaction.user)
            if not pilot_result.get("success"):
                return await interaction.followup.send(pilot_result["error_message"], ephemeral=True)

            pilot = pilot_result["pilot_data"]
            pilot_id = int(pilot["id"])

            et_model = self.bot.event_transaction_model
            if is_christmas_2026_shop(shop_name):
                xmas_svc = getattr(self.bot, "christmas_service", None)
                event_name = xmas_svc._event_name() if xmas_svc is not None else "christmas_2026_live"
                currency_name = xmas_svc._cookie_currency() if xmas_svc is not None else "Cookies"
            else:
                event_name = et_model.event_name
                currency_name = et_model.currency_name

            rows = await et_model.get_strict_purchase_history(
                pilot_id,
                limit=None,
                event_name=event_name,
                currency_name=currency_name,
            )

            total_spent = 0
            if rows:
                grouped_items: dict[tuple[str, int], dict[str, int]] = {}
                for r in rows:
                    item_label = str(r.get("reason") or "").replace("Shop Purchase:", "", 1).strip()
                    unit_cost = abs(int(r.get("amount") or 0))
                    total_spent += unit_cost
                    key = (item_label, unit_cost)
                    if key not in grouped_items:
                        grouped_items[key] = {"count": 0, "total": 0}
                    grouped_items[key]["count"] += 1
                    grouped_items[key]["total"] += unit_cost

                history_lines = [
                    f"• **{item_label}** : `{unit_cost:,}` : `{data['count']:,}` : `{data['total']:,}` cookies"
                    for (item_label, unit_cost), data in grouped_items.items()
                ]
                history_text = "\n".join(history_lines)
            else:
                history_text = "No shop purchases yet."

            shop = await self.shop_model.get_shop(shop_name)
            color = self._parse_color(shop["color"]) if shop else discord.Color.red()
            title = shop["title"] if shop and shop.get("title") else "🎄 QRV Christmas Shop - 2026 🎁🍪"

            embed = discord.Embed(
                title=f"🛍️ Purchase History — {title}",
                description=f"**Total Spent:** `🍪 {total_spent:,} {currency_name}`",
                color=color,
            )
            embed.add_field(
                name="Purchases (Item : Unit Cost : Qty : Total)",
                value=history_text[:1024],
                inline=False,
            )

            if is_christmas_2026_shop(shop_name):
                exchange_rows = await et_model.get_strict_ticket_exchanges(
                    pilot_id,
                    event_name=event_name,
                    currency_name=currency_name,
                )
                class_order = ("FIRST", "BUSINESS", "ECONOMY")
                class_specs = (
                    xmas_svc._ticket_class_specs()
                    if xmas_svc is not None
                    else {
                        "FIRST": {"label": "First Class", "cookie_rate": 3, "currency_name": "ChristmasTickets_First"},
                        "BUSINESS": {"label": "Business Class", "cookie_rate": 2, "currency_name": "ChristmasTickets_Business"},
                        "ECONOMY": {"label": "Economy Class", "cookie_rate": 1, "currency_name": "ChristmasTickets_Economy"},
                    }
                )
                curr_to_key = {
                    str(spec.get("currency_name") or "").strip().lower(): key
                    for key, spec in class_specs.items()
                }
                grouped_exchanges: dict[str, dict[str, int]] = {}
                for r in exchange_rows:
                    reason = str(r.get("reason") or "")
                    cookies = abs(int(r.get("amount") or 0))
                    payload = reason.split("<-", 1)[1].strip() if "<-" in reason else ""
                    parts = payload.split(None, 1)
                    if len(parts) != 2:
                        continue
                    try:
                        tickets_qty = int(parts[0].replace(",", ""))
                    except ValueError:
                        continue
                    ticket_curr = parts[1].strip().lower()
                    cls_key = curr_to_key.get(ticket_curr)
                    if not cls_key:
                        if "first" in ticket_curr:
                            cls_key = "FIRST"
                        elif "business" in ticket_curr:
                            cls_key = "BUSINESS"
                        else:
                            cls_key = "ECONOMY"
                    if cls_key not in grouped_exchanges:
                        grouped_exchanges[cls_key] = {"count": 0, "cookies": 0, "tickets": 0}
                    grouped_exchanges[cls_key]["count"] += 1
                    grouped_exchanges[cls_key]["cookies"] += cookies
                    grouped_exchanges[cls_key]["tickets"] += tickets_qty

                if grouped_exchanges:
                    ex_lines = []
                    for cls_key in class_order:
                        data = grouped_exchanges.get(cls_key)
                        if not data:
                            continue
                        spec = class_specs.get(cls_key, {})
                        label = spec.get("label") or cls_key.title()
                        rate = int(spec.get("cookie_rate") or 1)
                        ex_lines.append(
                            f"• **{label}** : `{rate}` : `{data['count']:,}` : "
                            f"`{data['cookies']:,}` cookies : `{data['tickets']:,}` tickets"
                        )
                    ex_text = "\n".join(ex_lines) if ex_lines else "No ticket exchanges yet."
                else:
                    ex_text = "No ticket exchanges yet."

                embed.add_field(
                    name="Ticket Exchanges (Class : Rate : Times : Cookies : Tickets)",
                    value=ex_text[:1024],
                    inline=False,
                )

            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:
            print(f"Shop purchase history error: {exc}")
            await interaction.followup.send(f"❌ Could not load purchase history right now: {exc}", ephemeral=True)

    async def shop_autocomplete(self, interaction: discord.Interaction, current: str):
        shops = await self.shop_model.get_all_shops()
        return [app_commands.Choice(name=f"{shop['title']} ({shop['shop_name']})", value=shop['shop_name'])
                for shop in shops if current.lower() in shop['shop_name'].lower() or current.lower() in shop['title'].lower()][:25]

    @app_commands.command(name="shop", description="Manage shops and items")
    @app_commands.describe(action="What to do", shop_name="Shop to work with")
    @app_commands.choices(action=[
        app_commands.Choice(name="Create Shop", value="create"),
        app_commands.Choice(name="Deploy Shop", value="deploy"),
        app_commands.Choice(name="List Shops", value="list"),
        app_commands.Choice(name="Delete Shop", value="delete")
    ])
    @app_commands.autocomplete(shop_name=shop_autocomplete)
    @app_commands.checks.has_permissions(administrator=True)
    async def shop_command(self, interaction: discord.Interaction, action: str, shop_name: str = None):
        if action == "create":
            return await interaction.response.send_modal(ShopModal(self))
        
        if action == "list":
            shops = await self.shop_model.get_all_shops()
            if not shops:
                return await interaction.response.send_message("No shops found.", ephemeral=True)
            
            embed = discord.Embed(title="🏪 All Shops", color=discord.Color.blue())
            for shop in shops:
                items_count = len(await self.shop_model.get_items(shop['shop_name']))
                embed.add_field(name=shop['title'], value=f"ID: `{shop['shop_name']}`\nItems: {items_count}", inline=True)
            return await interaction.response.send_message(embed=embed, ephemeral=True)
        
        if not shop_name:
            return await interaction.response.send_message("❌ Shop name is required.", ephemeral=True)
        
        if action == "deploy":
            await interaction.response.defer(ephemeral=True)
            embed, image_file = await self._build_shop_embed_and_file(shop_name)
            if not embed:
                return await interaction.followup.send("❌ Shop not found.", ephemeral=True)
            
            view = ShopView(self, shop_name)
            if image_file is not None:
                shop_message = await interaction.channel.send(embed=embed, file=image_file, view=view)
            else:
                shop_message = await interaction.channel.send(embed=embed, view=view)
            log_thread = await shop_message.create_thread(name=f"{shop_name} Purchase Log")
            
            success = await self.shop_model.update_shop_deployment(shop_name, interaction.channel.id, shop_message.id, log_thread.id)
            msg = "✅ Shop deployed successfully!" if success else "❌ Failed to save deployment info."
            await interaction.followup.send(msg, ephemeral=True)
        
        elif action == "delete":
            try:
                success = await self.shop_model.delete_shop(shop_name)
                if success:
                    msg = f"✅ Deleted shop '{shop_name}' successfully."
                else:
                    msg = f"❌ Shop '{shop_name}' not found or already deleted."
            except Exception as e:
                print(f"Error deleting shop {shop_name}: {e}")
                msg = f"❌ Error deleting shop: {str(e)}"
            await interaction.response.send_message(msg, ephemeral=True)

    @shop_command.error
    async def on_shop_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        msg = "❌ You need administrator permissions to use this command." if isinstance(error, app_commands.MissingPermissions) else f"❌ An error occurred: {error}"
        await interaction.response.send_message(msg, ephemeral=True)

async def setup(bot):
    cog = ShopCog(bot)
    await bot.add_cog(cog)