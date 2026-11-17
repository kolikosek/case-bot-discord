"""Private shop panels and restart-safe Discord role delivery."""
import asyncio
import logging

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.common import SafeModal, UserError, admin, defer, log_error, reply, require_module
from utils.style import ECONOMY, WARNING, card
from .game_ui import OwnedView, action_embed, coins, safe
from .game_store import MAX_BALANCE
from .shop_store import ShopStore


LOG = logging.getLogger("discordbot.shop")
STATES = {"pending": "⏳ Nadawanie rangi", "claim": "🎁 Do odbioru u administracji", "delivered": "✅ Zrealizowano", "refunded": "↩️ Zwrócono monety"}


def check(interaction, guild_id, owner_id, *, administrator=False):
    if interaction.guild_id != guild_id or interaction.user.id != owner_id:
        raise UserError("Ten panel sklepu należy do innej osoby lub serwera.")
    require_module(interaction, "economy")
    if administrator and not admin(interaction):
        raise UserError("Ofertami i odbiorem nagród zarządza administrator.")


def validate_role(guild, role, *, actor=None):
    if role is None or role.guild.id != guild.id or role.is_default() or role.managed:
        raise UserError("Wybierz zwykłą rangę tego serwera, inną niż @everyone i role integracji.")
    if role.permissions.administrator:
        raise UserError("Ranga z uprawnieniem Administrator nie może być sprzedawana w sklepie.")
    if guild.me is None or not guild.me.guild_permissions.manage_roles:
        raise UserError("Bot potrzebuje uprawnienia Zarządzanie rolami.")
    if role >= guild.me.top_role:
        raise UserError("Przenieś rolę bota wyżej niż rangę oferowaną w sklepie.")
    if actor is not None and actor.id != guild.owner_id and role >= actor.top_role:
        raise UserError("Możesz konfigurować tylko rangi poniżej swojej najwyższej roli.")
    return role


def offer_embed(offer, shop_balance=None):
    embed = card("Sklep", title=f"{'🏷️' if offer['kind'] == 'role' else '🎁'} {safe(offer['name'], 80)}",
                          description=safe(offer["description"], 500) or "Oferta sklepu serwerowego.", colour=ECONOMY)
    embed.add_field(name="🪙 Cena", value=f"**{coins(offer['price'])}**")
    embed.add_field(name="📌 Dostępność", value="🟢 W sprzedaży" if offer["enabled"] else "⚪ Wyłączona")
    if shop_balance is not None and offer["enabled"]:
        remaining = shop_balance - offer["price"]
        label = "Po zakupie do wydania" if remaining >= 0 else "Brakuje do zakupu"
        embed.add_field(name=f"🪙 {label}", value=f"**{coins(abs(remaining))}**")
    embed.add_field(name="🎁 Otrzymasz", value=f"<@&{offer['role_id']}> · ranga nadawana automatycznie" if offer["kind"] == "role" else safe(offer["reward"], 500), inline=False)
    embed.set_footer(text=f"Oferta #{offer['id']} • zakup wymaga potwierdzenia • monety serwerowe")
    return embed


def purchase_embed(purchase):
    embed = action_embed("Sklep", f"🧾 Zakup #{purchase['id']}", f"**{safe(purchase['name'], 80)}**\n"
                         f"Cena · **{coins(purchase['price'])}**\n{STATES[purchase['status']]}", colour=ECONOMY)
    embed.add_field(name="👤 Nabywca", value=f"<@{purchase['user_id']}> · `{purchase['user_id']}`", inline=False)
    if purchase["kind"] == "reward":
        embed.add_field(name="🎁 Nagroda", value=safe(purchase["reward"], 500), inline=False)
        embed.add_field(name="📋 Odbiór nagrody", value="Przekaż administracji numer tego zakupu. Nagrodę wydaje administrator.", inline=False)
    elif purchase["status"] == "pending":
        embed.add_field(name="⏳ Realizacja", value="Zakup jest zapisany. Bot sprawdzi nadanie rangi ponownie, również po restarcie. Nie kupuj jej drugi raz.", inline=False)
    return embed


class OfferSelect(discord.ui.Select):
    def __init__(self, rows, shop_balance):
        super().__init__(placeholder="Wybierz ofertę sklepu", row=0, options=[discord.SelectOption(
            label=f"#{offer['id']} · {offer['name']}"[:100], value=str(offer["id"]),
            description=f"{coins(offer['price'])} · {'ranga' if offer['kind'] == 'role' else 'nagroda'}"[:100],
            emoji="⏸️" if not offer["enabled"] else "🔒" if offer["price"] > shop_balance else "✅") for offer in rows])

    async def callback(self, interaction):
        view = self.view
        check(interaction, view.guild_id, view.owner_id)
        offer = view.cog.store.offer(view.guild_id, int(self.values[0]))
        detail = OfferView(view.cog, view.guild_id, view.owner_id, offer, admin(interaction))
        await interaction.response.edit_message(embed=detail.embed(), view=detail)


class ShopView(OwnedView):
    def __init__(self, cog, guild_id, owner_id, *, page=0, administrator=False, shop_balance=None):
        super().__init__(owner_id, module="economy", guild_id=guild_id)
        self.cog, self.page = cog, page
        rows, self.page, self.pages = cog.store.offers(guild_id, page=page, admin=administrator)
        if rows:
            if shop_balance is None:
                shop_balance = cog.bot.game_store.account(guild_id, owner_id)["shop_eligible"]
            self.add_item(OfferSelect(rows, shop_balance))
        self.previous.disabled, self.next.disabled = self.page == 0, self.page + 1 >= self.pages
        if not administrator:
            for child in (self.add_reward, self.add_role, self.claims):
                self.remove_item(child)

    @discord.ui.button(label="Poprzednia", emoji="◀️", row=1)
    async def previous(self, interaction, button):
        await self.cog.show(interaction, page=self.page - 1)

    @discord.ui.button(label="Następna", emoji="▶️", row=1)
    async def next(self, interaction, button):
        await self.cog.show(interaction, page=self.page + 1)

    @discord.ui.button(label="Moje zakupy", emoji="🧾", row=1)
    async def history(self, interaction, button):
        rows = self.cog.store.history(self.guild_id, self.owner_id)
        text = "\n\n".join(f"**#{row['id']} · {safe(row['name'], 60)}**\n{coins(row['price'])} · {STATES[row['status']]}" for row in rows)
        await reply(interaction, embed=action_embed("Sklep", "🧾 Twoje zakupy", text or "Nie masz jeszcze zakupów.", colour=ECONOMY), view=ShopView(self.cog, self.guild_id, self.owner_id, administrator=admin(interaction)))

    @discord.ui.button(label="Dodaj nagrodę", emoji="🎁", style=discord.ButtonStyle.success, row=2)
    async def add_reward(self, interaction, button):
        check(interaction, self.guild_id, self.owner_id, administrator=True)
        await interaction.response.send_modal(OfferModal(self.cog, self.guild_id, self.owner_id, "reward"))

    @discord.ui.button(label="Dodaj rangę", emoji="🏷️", style=discord.ButtonStyle.success, row=2)
    async def add_role(self, interaction, button):
        check(interaction, self.guild_id, self.owner_id, administrator=True)
        await reply(interaction, "Wybierz rangę do kupienia:", view=RoleChoiceView(self.cog, self.guild_id, self.owner_id))

    @discord.ui.button(label="Nagrody do wydania", emoji="📋", row=2)
    async def claims(self, interaction, button):
        check(interaction, self.guild_id, self.owner_id, administrator=True)
        rows = self.cog.store.claims(self.guild_id)
        view = ClaimView(self.cog, self.guild_id, self.owner_id, rows)
        await reply(interaction, embed=action_embed("Sklep", "📋 Nagrody do wydania", "Wybierz zakup, aby potwierdzić wydanie nagrody. Pokazuję 25 najstarszych." if rows else "Wszystkie nagrody zostały wydane.", colour=ECONOMY), view=view)


class OfferView(OwnedView):
    def __init__(self, cog, guild_id, owner_id, offer, administrator):
        super().__init__(owner_id, module="economy", guild_id=guild_id)
        self.cog, self.offer = cog, offer
        self.shop_balance = cog.bot.game_store.account(guild_id, owner_id)["shop_eligible"]
        self.buy.disabled = not offer["enabled"] or self.shop_balance < offer["price"]
        self.toggle.label = "Wyłącz ofertę" if offer["enabled"] else "Włącz ofertę"
        if not administrator:
            self.remove_item(self.edit)
            self.remove_item(self.toggle)

    def embed(self):
        return offer_embed(self.offer, self.shop_balance)

    @discord.ui.button(label="Kup", emoji="🛒", style=discord.ButtonStyle.success, row=0)
    async def buy(self, interaction, button):
        offer = self.cog.store.offer(self.guild_id, self.offer["id"])
        if offer["revision"] != self.offer["revision"] or not offer["enabled"]:
            raise UserError("Oferta się zmieniła. Wróć do sklepu i wybierz ją ponownie.")
        available = self.cog.bot.game_store.account(self.guild_id, self.owner_id)["shop_eligible"]
        remaining = available - offer["price"]
        if remaining < 0:
            raise UserError(f"Na ten zakup brakuje Ci {coins(-remaining)} z salda sklepowego.")
        text = (f"**{safe(offer['name'], 80)}**\nCena · **{coins(offer['price'])}**\n"
                f"Po zakupie zostanie w sklepie · **{coins(remaining)}**")
        await reply(interaction, embed=action_embed("Sklep", "🛒 Potwierdź zakup", text, colour=WARNING),
                    view=BuyConfirmation(self.cog, self.guild_id, self.owner_id, self.offer))

    @discord.ui.button(label="Wróć do sklepu", emoji="↩️", row=0)
    async def back(self, interaction, button):
        await self.cog.show(interaction)

    @discord.ui.button(label="Edytuj", emoji="✏️", row=1)
    async def edit(self, interaction, button):
        check(interaction, self.guild_id, self.owner_id, administrator=True)
        if self.offer["kind"] == "role":
            await reply(interaction, "Wybierz rangę dla aktualizowanej oferty:", view=RoleChoiceView(self.cog, self.guild_id, self.owner_id, self.offer))
        else:
            await interaction.response.send_modal(OfferModal(self.cog, self.guild_id, self.owner_id, "reward", offer=self.offer))

    @discord.ui.button(label="Wyłącz ofertę", emoji="⏯️", row=1)
    async def toggle(self, interaction, button):
        check(interaction, self.guild_id, self.owner_id, administrator=True)
        offer = self.cog.store.toggle(self.guild_id, self.owner_id, self.offer["id"], self.offer["revision"], str(interaction.id))
        detail = OfferView(self.cog, self.guild_id, self.owner_id, offer, True)
        await reply(interaction, embed=detail.embed(), view=detail)


class BuyConfirmation(OwnedView):
    def __init__(self, cog, guild_id, owner_id, offer):
        super().__init__(owner_id, module="economy", guild_id=guild_id, timeout=90)
        self.cog, self.offer, self.used = cog, offer, False

    @discord.ui.button(label="Potwierdzam zakup", emoji="🛒", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        check(interaction, self.guild_id, self.owner_id)
        if self.used:
            raise UserError("To potwierdzenie zostało już wykorzystane. Sprawdź Moje zakupy.")
        self.used = True
        await defer(interaction)
        purchase = await self.cog.purchase(interaction, self.offer["id"], self.offer["revision"])
        await reply(interaction, embed=purchase_embed(purchase), view=ShopView(self.cog, self.guild_id, self.owner_id, administrator=admin(interaction)))

    @discord.ui.button(label="Anuluj")
    async def cancel(self, interaction, button):
        check(interaction, self.guild_id, self.owner_id)
        if self.used:
            raise UserError("To potwierdzenie jest już rozliczane. Sprawdź Moje zakupy.")
        self.used = True
        await interaction.response.edit_message(content="Zakup anulowany.", embed=None, view=None)
        self.stop()


class OfferModal(SafeModal):
    def __init__(self, cog, guild_id, owner_id, kind, *, role_id=None, offer=None):
        super().__init__(title="🏷️ Oferta rangi" if kind == "role" else "🎁 Oferta nagrody", timeout=300)
        self.cog, self.guild_id, self.owner_id, self.kind, self.role_id, self.offer = cog, guild_id, owner_id, kind, role_id, offer
        self.used = False
        draft = offer or {}
        self.name = discord.ui.TextInput(label="Nazwa oferty", max_length=80, default=draft.get("name", ""))
        self.description = discord.ui.TextInput(label="Opis", max_length=500, style=discord.TextStyle.paragraph, required=False, default=draft.get("description", ""))
        self.price = discord.ui.TextInput(label="Cena w monetach", max_length=19, default=str(draft.get("price", 100)))
        for item in (self.name, self.description, self.price):
            self.add_item(item)
        self.reward = None
        if kind == "reward":
            self.reward = discord.ui.TextInput(label="Nagroda i sposób odbioru u administracji", max_length=500, style=discord.TextStyle.paragraph, default=draft.get("reward", ""))
            self.add_item(self.reward)

    async def on_submit(self, interaction):
        check(interaction, self.guild_id, self.owner_id, administrator=True)
        if self.used:
            raise UserError("Ten formularz został już wykorzystany.")
        raw = self.price.value.strip().replace(" ", "")
        if not 1 <= len(raw) <= 19 or not raw.isascii() or not raw.isdecimal() or not 1 <= int(raw) <= MAX_BALANCE:
            raise UserError("Podaj dodatnią całkowitą cenę w zakresie zapisu monet.")
        if self.kind == "role":
            validate_role(interaction.guild, interaction.guild.get_role(self.role_id), actor=interaction.user)
        self.used = True
        offer = self.cog.store.save(self.guild_id, self.owner_id, str(interaction.id), kind=self.kind,
                                    name=self.name.value, description=self.description.value, price=int(raw),
                                    reward=self.reward.value if self.reward else "", role_id=self.role_id,
                                    offer_id=self.offer["id"] if self.offer else None, revision=self.offer["revision"] if self.offer else None)
        detail = OfferView(self.cog, self.guild_id, self.owner_id, offer, True)
        await reply(interaction, embed=detail.embed(), view=detail)


class RoleChoice(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(placeholder="Wybierz rangę oferowaną w sklepie", min_values=1, max_values=1)

    async def callback(self, interaction):
        view = self.view
        check(interaction, view.guild_id, view.owner_id, administrator=True)
        role = validate_role(interaction.guild, self.values[0], actor=interaction.user)
        await interaction.response.send_modal(OfferModal(view.cog, view.guild_id, view.owner_id, "role", role_id=role.id, offer=view.offer))


class RoleChoiceView(OwnedView):
    def __init__(self, cog, guild_id, owner_id, offer=None):
        super().__init__(owner_id, module="economy", guild_id=guild_id)
        self.cog, self.offer = cog, offer
        self.add_item(RoleChoice())


class ClaimSelect(discord.ui.Select):
    def __init__(self, rows):
        super().__init__(placeholder="Wybierz wydaną nagrodę", options=[discord.SelectOption(label=f"#{row['id']} · {row['name']}"[:100],
                           value=str(row["id"]), description=f"Gracz {row['user_id']} · {coins(row['price'])}"[:100]) for row in rows])

    async def callback(self, interaction):
        view = self.view
        check(interaction, view.guild_id, view.owner_id, administrator=True)
        purchase = view.cog.store.get(view.guild_id, int(self.values[0]))
        if purchase["status"] != "claim":
            raise UserError("Ta nagroda nie oczekuje już na wydanie.")
        await reply(interaction, embed=purchase_embed(purchase), view=FulfillView(view.cog, view.guild_id, view.owner_id, purchase))


class ClaimView(OwnedView):
    def __init__(self, cog, guild_id, owner_id, rows):
        super().__init__(owner_id, module="economy", guild_id=guild_id)
        self.cog = cog
        if rows:
            self.add_item(ClaimSelect(rows))


class FulfillView(OwnedView):
    def __init__(self, cog, guild_id, owner_id, purchase):
        super().__init__(owner_id, module="economy", guild_id=guild_id)
        self.cog, self.purchase = cog, purchase

    @discord.ui.button(label="Potwierdź wydanie nagrody", emoji="✅", style=discord.ButtonStyle.success)
    async def fulfill(self, interaction, button):
        check(interaction, self.guild_id, self.owner_id, administrator=True)
        purchase = self.cog.store.finish(self.guild_id, self.purchase["id"], actor=self.owner_id)
        await reply(interaction, embed=purchase_embed(purchase), view=None)


class Shop(commands.Cog):
    def __init__(self, bot):
        self.bot, self.store = bot, ShopStore(bot.game_store)
        self.active = set()
        self.jobs = set()
        self.closing = False

    async def cog_load(self):
        self.recover.start()

    async def cog_unload(self):
        self.closing = True
        task = self.recover.get_task()
        self.recover.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        running = [job for job in self.jobs if job is not asyncio.current_task()]
        for job in running:
            job.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)

    @app_commands.command(name="sklep", description="Kup nagrody i rangi za serwerowe monety")
    @app_commands.guild_only()
    async def shop(self, interaction: discord.Interaction):
        await self.show(interaction)

    async def show(self, interaction, *, page=0):
        require_module(interaction, "economy")
        await defer(interaction)
        account = self.bot.game_store.account(interaction.guild_id, interaction.user.id)
        view = ShopView(self, interaction.guild_id, interaction.user.id, page=page, administrator=admin(interaction),
                        shop_balance=account["shop_eligible"])
        text = (f"Portfel · **{coins(account['balance'])}**\n"
                f"Dostępne w sklepie · **{coins(account['shop_eligible'])}**\n"
                "✅ W zasięgu salda · 🔒 brakuje monet sklepowych · ⏸️ oferta wyłączona\n\n")
        if admin(interaction):
            text += "Administracja: dodawaj oferty przyciskami. Edytowanie i wyłączanie znajdziesz po wybraniu oferty."
        embed = action_embed("Sklep", "🛒 Sklep serwerowy", text, colour=ECONOMY)
        embed.set_footer(text=f"Strona {view.page + 1}/{view.pages} • rangi automatyczne, nagrody wydaje administracja")
        await reply(interaction, embed=embed, view=view)

    async def purchase(self, interaction, offer_id, revision):
        if self.closing:
            raise UserError("Sklep jest wyłączany. Spróbuj za chwilę.")
        require_module(interaction, "economy")
        previous = self.store.by_request(interaction.guild_id, interaction.id)
        owned = False
        if previous is None:
            offer = self.store.offer(interaction.guild_id, offer_id)
            if offer["kind"] == "role":
                role = validate_role(interaction.guild, interaction.guild.get_role(offer["role_id"]))
                async with asyncio.timeout(8):
                    member = await interaction.guild.fetch_member(interaction.user.id)
                owned = any(current.id == role.id for current in member.roles)
        if self.closing:
            raise UserError("Sklep jest wyłączany. Spróbuj za chwilę.")
        purchase = self.store.reserve(interaction.guild_id, interaction.user.id, offer_id, revision, str(interaction.id), owned=owned)
        if purchase["status"] == "pending":
            purchase = await self.deliver(purchase)
        return purchase

    async def deliver(self, purchase):
        key = purchase["id"]
        if key in self.active or self.closing:
            return self.store.get(purchase["guild_id"], key)
        self.active.add(key)
        task = asyncio.current_task()
        self.jobs.add(task)
        try:
            purchase = self.store.get(purchase["guild_id"], key)
            if purchase["status"] != "pending":
                return purchase
            guild = self.bot.get_guild(purchase["guild_id"])
            if guild is None:
                return purchase
            try:
                async with asyncio.timeout(8):
                    member = await guild.fetch_member(purchase["user_id"])
                if any(role.id == purchase["role_id"] for role in member.roles):
                    return self.store.finish(guild.id, key)
                role = guild.get_role(purchase["role_id"])
                if role is None:
                    async with asyncio.timeout(8):
                        roles = await guild.fetch_roles()
                    role = next((entry for entry in roles if entry.id == purchase["role_id"]), None)
                validate_role(guild, role)
                async with asyncio.timeout(8):
                    await member.add_roles(role, reason=f"Sklep: zakup #{key}", atomic=True)
                return self.store.finish(guild.id, key)
            except UserError:
                return self.store.finish(guild.id, key, refund=True)
            except discord.HTTPException as error:
                if 400 <= error.status < 500 and error.status != 429:
                    return self.store.finish(guild.id, key, refund=True)
                self.store.retry_later(purchase["guild_id"], key, error)
                log_error(LOG, "Nadanie rangi wymaga ponownego sprawdzenia", error)
            except (TimeoutError, OSError, aiohttp.ClientError) as error:
                self.store.retry_later(purchase["guild_id"], key, error)
                log_error(LOG, "Nadanie rangi wymaga ponownego sprawdzenia", error)
            return self.store.get(purchase["guild_id"], key)
        finally:
            self.active.discard(key)
            self.jobs.discard(task)

    @tasks.loop(seconds=60)
    async def recover(self):
        if self.closing:
            return
        for purchase in self.store.pending():
            try:
                await self.deliver(purchase)
            except Exception as error:
                log_error(LOG, "Nie udało się sprawdzić zakupu rangi", error)

    @recover.before_loop
    async def wait_ready(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Shop(bot))
