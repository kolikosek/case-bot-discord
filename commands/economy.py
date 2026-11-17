import asyncio
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from utils.common import UserError, admin, defer, reply, require_module
from utils.style import ECONOMY, card
from .game_ui import OwnedView, action_embed, coins, safe
from .loan_store import LoanStore
from .loans import LoanView, loan_embed


LEDGER_LABELS = {
    "start": "🎁 Środki startowe",
    "initial": "🎁 Środki startowe", "starter": "🎁 Środki startowe", "daily": "📅 Nagroda dzienna",
    "work": "🛠️ Praca", "transfer_in": "📥 Otrzymany przelew", "transfer_out": "📤 Wysłany przelew",
    "case_open": "📦 Otwarcie skrzynek", "open": "📦 Otwarcie skrzynek", "sale": "💰 Sprzedaż skinów",
    "sell": "💰 Sprzedaż skinów", "battle_entry": "⚔️ Wpisowe do bitwy", "battle_refund": "↩️ Zwrot wpisowego",
    "admin": "🛡️ Korekta administracji", "adjust": "🛡️ Korekta administracji",
    "loan_credit": "🏦 Wypłata pożyczki", "loan_repayment": "↩️ Spłata pożyczki",
    "casino_bet": "🎲 Stawka w kasynie", "casino_payout": "🎰 Wypłata z kasyna",
    "heist_entry": "🎒 Koszt napadu", "heist_payout": "💰 Łup z napadu",
    "shop_purchase": "🛍️ Zakup w sklepie", "shop_refund": "↩️ Zwrot ze sklepu",
}


def next_reward(account, key, interval, now):
    previous = account.get(key)
    return int(previous + interval) if previous is not None and now < previous + interval else None


def history_embed(rows, direction):
    lines = []
    for row in rows:
        delta = row.get("delta", row.get("amount", 0))
        if direction == "income" and delta <= 0 or direction == "expenses" and delta >= 0:
            continue
        label = LEDGER_LABELS.get(row["kind"], safe(row["kind"], 50))
        sign = "+" if delta > 0 else "−"
        lines.append(f"{label} · **{sign}{coins(abs(delta))}** · <t:{int(row['created_at'])}:R>\n"
                     f"Saldo po operacji: {coins(row['balance_after'])}")
    embed = action_embed("Ekonomia", "🧾 Historia portfela", "\n\n".join(lines) or "Brak operacji pasujących do filtra.", colour=ECONOMY)
    embed.set_footer(text="Filtr obejmuje 25 ostatnich operacji portfela")
    return embed


class WalletHistory(OwnedView):
    def __init__(self, guild_id, user_id, rows):
        super().__init__(user_id, module="economy", guild_id=guild_id)
        self.rows = rows

    @discord.ui.select(placeholder="Pokaż operacje", options=[
        discord.SelectOption(label="Wszystkie", value="all", default=True),
        discord.SelectOption(label="Wpływy", value="income", emoji="📥"),
        discord.SelectOption(label="Wydatki", value="expenses", emoji="📤"),
    ])
    async def filter(self, interaction, select):
        direction = select.values[0]
        for option in select.options:
            option.default = option.value == direction
        await interaction.response.edit_message(embed=history_embed(self.rows, direction), view=self)


class Economy(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self.store = bot.game_store
        self.loans = LoanStore(self.store)

    async def begin(self, interaction):
        require_module(interaction, "economy")
        await defer(interaction)

    async def respond(self, interaction, *args, **kwargs):
        if "view" not in kwargs:
            kwargs["view"] = WalletView(self, interaction.guild_id, interaction.user.id, admin(interaction))
        return await reply(interaction, *args, **kwargs)

    @app_commands.command(name="ekonomia", description="Otwórz portfel, odbierz nagrody i zarządzaj monetami")
    @app_commands.guild_only()
    async def balance(self, interaction: discord.Interaction, gracz: discord.Member | None = None):
        await self.begin(interaction)
        target = gracz or interaction.user
        if target.bot:
            raise UserError("Konta botów nie uczestniczą w ekonomii.")
        account = self.store.account(interaction.guild_id, target.id)
        stats = self.store.stats(interaction.guild_id, target.id)
        embed = card("Ekonomia", title="🪙 Portfel" if target.id == interaction.user.id else "👤 Portfel gracza",
                              description=f"<@{target.id}>\nSaldo · **{coins(account['balance'])}**", colour=ECONOMY)
        embed.add_field(name="🛍️ Dostępne w sklepie", value=f"**{coins(account['shop_eligible'])}**")
        embed.add_field(name="🎒 Ekwipunek", value=f"{stats.get('inventory_count', 0)} skinów\n{coins(stats.get('inventory_value', 0))}")
        now = time.time()
        daily_at = next_reward(account, "daily_at", 86400, now)
        work_at = next_reward(account, "work_at", 3600, now)
        daily_ready = f"<t:{daily_at}:R>" if daily_at is not None else "✅ Do odebrania"
        work_ready = f"<t:{work_at}:R>" if work_at is not None else "✅ Dostępna"
        embed.add_field(name="📅 Nagroda dzienna", value=f"Seria · **{account.get('daily_streak', 0)}**\n{daily_ready}")
        embed.add_field(name="🛠️ Praca", value=work_ready)
        held = self.store.battle_held_balance(interaction.guild_id, target.id)
        if held:
            embed.add_field(name="⚔️ Wpisowe w lobby", value=f"{coins(held)}\nWróci po opuszczeniu lub anulowaniu bitwy.")
        embed.set_footer(text="Monety i skiny obowiązują tylko na tym serwerze • start 1 000 monet")
        view = WalletView(self, interaction.guild_id, interaction.user.id, admin(interaction),
                          cooldowns=(daily_at, work_at) if target.id == interaction.user.id else None)
        await self.respond(interaction, embed=embed, view=view)

    async def show_loans(self, interaction):
        await self.begin(interaction)
        status = self.loans.status(interaction.guild_id, interaction.user.id)
        await reply(interaction, embed=loan_embed(status), view=LoanView(self, interaction.guild_id, interaction.user.id, status=status))

    async def daily(self, interaction: discord.Interaction):
        await self.begin(interaction)
        result = self.store.daily(interaction.guild_id, interaction.user.id, str(interaction.id))
        embed = action_embed("Ekonomia", "📅 Nagroda dzienna odebrana", f"Do portfela trafiło **{coins(result['amount'])}**.\n"
                             f"🔥 Seria · **{result.get('streak', 1)} dni**\n🪙 Saldo · **{coins(result['balance'])}**")
        await self.respond(interaction, embed=embed)

    async def work(self, interaction: discord.Interaction):
        await self.begin(interaction)
        result = self.store.work(interaction.guild_id, interaction.user.id, str(interaction.id))
        await self.respond(interaction, embed=action_embed("Ekonomia", "🛠️ Zlecenie wykonane", f"Zarobek · **{coins(result['amount'])}**\n"
                                                   f"Saldo · **{coins(result['balance'])}**\nKolejne zlecenie będzie dostępne za godzinę."))

    async def transfer(self, interaction: discord.Interaction, gracz: discord.Member,
                       kwota: app_commands.Range[int, 1, 1000000000]):
        await self.begin(interaction)
        if gracz.bot or gracz.id == interaction.user.id:
            raise UserError("Wybierz innego gracza, który nie jest botem.")
        result = self.store.transfer(interaction.guild_id, interaction.user.id, gracz.id, kwota, str(interaction.id))
        await self.respond(interaction, embed=action_embed("Ekonomia", "📤 Przelew wysłany", f"Odbiorca · <@{gracz.id}>\n"
                                                   f"Kwota · **{coins(kwota)}**\nTwoje saldo · **{coins(result['balance'])}**\n"
                                                   "Odbiorca może wykorzystać przelew w grze. Zakupy w sklepie mają osobne saldo."))

    async def leaderboard(self, interaction: discord.Interaction):
        await self.begin(interaction)
        rows = self.store.leaderboard(interaction.guild_id)
        badges = ("🥇", "🥈", "🥉")
        lines = [f"{badges[index] if index < 3 else f'`{index + 1}.`'} <@{row['user_id']}> · **{coins(row['balance'])}**"
                 for index, row in enumerate(rows)]
        embed = card("Ekonomia", title="🏆 Ranking portfeli", description="\n".join(lines) or "Jeszcze nikt nie założył portfela. Użyj `/ekonomia`.", colour=ECONOMY)
        embed.set_footer(text="Ranking salda monet • wartość niesprzedanych skinów jest widoczna w ekwipunku")
        await self.respond(interaction, embed=embed)

    async def history(self, interaction: discord.Interaction):
        await self.begin(interaction)
        rows = self.store.history(interaction.guild_id, interaction.user.id, limit=25)
        await reply(interaction, embed=history_embed(rows, "all"),
                    view=WalletHistory(interaction.guild_id, interaction.user.id, rows))

    async def adjust(self, interaction: discord.Interaction, gracz: discord.Member,
                     kwota: app_commands.Range[int, -1000000000, 1000000000]):
        await self.begin(interaction)
        if not admin(interaction):
            raise UserError("Korektę salda może wykonać administrator serwera.")
        if gracz.bot or kwota == 0:
            raise UserError("Wybierz gracza i kwotę różną od zera.")
        result = self.store.adjust(interaction.guild_id, gracz.id, kwota, interaction.user.id, str(interaction.id))
        await self.respond(interaction, embed=action_embed("Ekonomia", "🛡️ Korekta zapisana", f"Gracz · <@{gracz.id}>\nZmiana · **{'+' if kwota > 0 else '−'}{coins(abs(kwota))}**\n"
                                                   f"Saldo · **{coins(result['balance'])}**\nWykonawca i kwota pozostają w historii operacji."))



def check_wallet(interaction, guild_id, actor_id):
    if interaction.guild_id != guild_id or interaction.user.id != actor_id:
        raise UserError("Ten panel portfela należy do innej osoby lub serwera.")
    require_module(interaction, "economy")


class AmountModal(discord.ui.Modal):
    def __init__(self, cog, guild_id, actor_id, target, *, correction=False):
        super().__init__(title="🛡️ Korekta salda" if correction else "📤 Przelew monet", timeout=180)
        self.cog, self.guild_id, self.actor_id, self.target = cog, guild_id, actor_id, target
        self.correction = correction
        self.used = False
        self.amount = discord.ui.TextInput(label="Kwota zmiany, np. 100 lub -100" if correction else "Liczba monet do wysłania",
                                          placeholder="Wpisz całkowitą kwotę", min_length=1, max_length=16)
        self.add_item(self.amount)

    async def on_submit(self, interaction):
        check_wallet(interaction, self.guild_id, self.actor_id)
        if self.correction and not admin(interaction):
            raise UserError("Korektę salda może wykonać administrator serwera.")
        if self.used:
            raise UserError("Ten formularz został już wykorzystany.")
        raw = self.amount.value.strip().replace(" ", "")
        if not re.fullmatch(r"-?[0-9]{1,10}" if self.correction else r"[0-9]{1,10}", raw):
            raise UserError("Wpisz całkowitą liczbę monet.")
        amount = int(raw)
        if not (-1000000000 <= amount <= 1000000000 and amount != 0) or (not self.correction and amount < 1):
            raise UserError("Kwota musi mieścić się w zakresie do miliarda monet i być różna od zera.")
        self.used = True
        await defer(interaction)
        target = interaction.guild.get_member(self.target.id)
        if target is None:
            try:
                async with asyncio.timeout(5):
                    target = await interaction.guild.fetch_member(self.target.id)
            except discord.NotFound as error:
                raise UserError("Ta osoba nie jest już członkiem tego serwera.") from error
        if self.correction:
            await self.cog.adjust(interaction, target, amount)
        else:
            await self.cog.transfer(interaction, target, amount)

    async def on_error(self, interaction, error):
        from utils.common import report_error
        await report_error(interaction, error)


class WalletMemberSelect(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(placeholder="Wybierz gracza", min_values=1, max_values=1)

    async def callback(self, interaction):
        view = self.view
        check_wallet(interaction, view.guild_id, view.owner_id)
        if view.used:
            raise UserError("Ten wybór został już wykorzystany. Otwórz nowy z portfela.")
        target = self.values[0]
        if getattr(getattr(target, "guild", None), "id", None) != view.guild_id:
            raise UserError("Wybierz gracza należącego do tego serwera.")
        if target.bot:
            raise UserError("Konta botów nie uczestniczą w ekonomii.")
        if view.mode == "inspect":
            return await view.cog.balance.callback(view.cog, interaction, target)
        if view.mode == "adjust" and not admin(interaction):
            raise UserError("Korektę salda może wykonać administrator serwera.")
        if view.mode == "transfer" and target.id == interaction.user.id:
            raise UserError("Wybierz inną osobę jako odbiorcę przelewu.")
        view.used = True
        await interaction.response.send_modal(AmountModal(view.cog, view.guild_id, view.owner_id, target,
                                                         correction=view.mode == "adjust"))


class WalletMemberView(OwnedView):
    def __init__(self, cog, guild_id, owner_id, mode):
        super().__init__(owner_id, module="economy", guild_id=guild_id, timeout=120)
        self.cog, self.mode, self.used = cog, mode, False
        self.add_item(WalletMemberSelect())


class WalletView(OwnedView):
    def __init__(self, cog, guild_id, owner_id, administrator=False, *, cooldowns=None):
        super().__init__(owner_id, module="economy", guild_id=guild_id)
        self.cog = cog
        if cooldowns is not None:
            self.daily.disabled, self.work.disabled = (value is not None for value in cooldowns)
        if not administrator:
            self.remove_item(self.correct)

    async def member_picker(self, interaction, mode, title):
        await reply(interaction, embed=action_embed("Ekonomia", title, "Wybierz gracza z listy poniżej.", colour=ECONOMY),
                    view=WalletMemberView(self.cog, interaction.guild_id, interaction.user.id, mode))

    @discord.ui.button(label="Nagroda dzienna", emoji="📅", style=discord.ButtonStyle.success, row=0)
    async def daily(self, interaction, button):
        await self.cog.daily(interaction)

    @discord.ui.button(label="Praca", emoji="🛠️", style=discord.ButtonStyle.primary, row=0)
    async def work(self, interaction, button):
        await self.cog.work(interaction)

    @discord.ui.button(label="Przelew", emoji="📤", style=discord.ButtonStyle.secondary, row=0)
    async def transfer(self, interaction, button):
        await self.member_picker(interaction, "transfer", "📤 Wyślij monety")

    @discord.ui.button(label="Plecak", emoji="🎒", style=discord.ButtonStyle.secondary, row=0)
    async def backpack(self, interaction, button):
        cog = self.cog.bot.get_cog("Cases")
        if cog is None:
            raise UserError("Plecak jest chwilowo niedostępny.")
        await cog.show_inventory(interaction)

    @discord.ui.button(label="Ranking", emoji="🏆", style=discord.ButtonStyle.secondary, row=1)
    async def ranking(self, interaction, button):
        await self.cog.leaderboard(interaction)

    @discord.ui.button(label="Historia", emoji="🧾", style=discord.ButtonStyle.secondary, row=1)
    async def history(self, interaction, button):
        await self.cog.history(interaction)

    @discord.ui.button(label="Portfel gracza", emoji="👤", style=discord.ButtonStyle.secondary, row=1)
    async def inspect(self, interaction, button):
        await self.member_picker(interaction, "inspect", "👤 Sprawdź portfel")

    @discord.ui.button(label="Mój portfel", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction, button):
        await self.cog.balance.callback(self.cog, interaction)

    @discord.ui.button(label="Kasyno", emoji="🎰", style=discord.ButtonStyle.primary, row=2)
    async def casino(self, interaction, button):
        cog = self.cog.bot.get_cog("Casino")
        if cog is None:
            raise UserError("Kasyno jest chwilowo niedostępne.")
        await cog.show(interaction)

    @discord.ui.button(label="Pożyczki", emoji="🏦", style=discord.ButtonStyle.secondary, row=2)
    async def loans(self, interaction, button):
        await self.cog.show_loans(interaction)

    @discord.ui.button(label="Sklep", emoji="🛍️", style=discord.ButtonStyle.primary, row=2)
    async def shop(self, interaction, button):
        cog = self.cog.bot.get_cog("Shop")
        if cog is None:
            raise UserError("Sklep jest chwilowo niedostępny.")
        await cog.show(interaction)

    @discord.ui.button(label="Warsztat", emoji="⚒️", style=discord.ButtonStyle.secondary, row=2)
    async def workshop(self, interaction, button):
        cog = self.cog.bot.get_cog("Workshop")
        if cog is None:
            raise UserError("Warsztat jest chwilowo niedostępny.")
        await cog.show(interaction)

    @discord.ui.button(label="Napady", emoji="🕵️", style=discord.ButtonStyle.primary, row=2)
    async def heists(self, interaction, button):
        cog = self.cog.bot.get_cog("Heists")
        if cog is None:
            raise UserError("Napady są chwilowo niedostępne.")
        await cog.show(interaction)

    @discord.ui.button(label="Korekta salda", emoji="🛡️", style=discord.ButtonStyle.secondary, row=3)
    async def correct(self, interaction, button):
        if not admin(interaction):
            raise UserError("Korektę salda może wykonać administrator serwera.")
        await self.member_picker(interaction, "adjust", "🛡️ Korekta administracyjna")

async def setup(bot):
    await bot.add_cog(Economy(bot))
