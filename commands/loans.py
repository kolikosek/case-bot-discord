import discord

from utils.common import SafeModal, UserError, defer, reply, require_module
from utils.style import ECONOMY, WARNING, card
from .game_ui import OwnedView, action_embed, coins


def loan_embed(status):
    loan = status["loan"]
    embed = card("Pożyczki", title="🏦 Pożyczki serwerowe", description=(
        "Pożycz od **100 do 5 000 monet**. Jednorazowa opłata wynosi **10%** (do pełnej monety w górę), a termin spłaty **7 dni**. "
        "Możesz mieć jedną aktywną pożyczkę. Kolejne przyznanie jest możliwe co 24 godziny, po spłacie poprzedniej."
    ), colour=WARNING if status["overdue"] else ECONOMY)
    embed.add_field(name="🪙 Dostępne monety", value=coins(status["balance"]))
    if loan:
        embed.add_field(name="💳 Pozostało do spłaty", value=f"**{coins(loan['remaining'])}**")
        embed.add_field(name="📅 Termin", value=f"<t:{loan['due_at']}:f>\n{'🔴 Po terminie' if status['overdue'] else '🟢 W trakcie spłaty'}")
        embed.add_field(name="🧾 Warunki Twojej pożyczki", value=f"Otrzymano · {coins(loan['principal'])}\nOpłata · {coins(loan['fee'])}", inline=False)
        missing = loan["remaining"] - status["balance"]
        if missing > 0:
            embed.add_field(name="🪙 Do pełnej spłaty brakuje", value=coins(missing))
    else:
        embed.add_field(name="✅ Zadłużenie", value="Brak aktywnej pożyczki")
        if status["next_at"]:
            embed.add_field(name="⏱️ Kolejna pożyczka", value=f"<t:{status['next_at']}:R>")
        else:
            embed.add_field(name="⏱️ Dostępność", value="🟢 Możesz złożyć wniosek")
    embed.set_footer(text="Wyłącznie wirtualne monety serwera • opłata jest stała i nie narasta po terminie")
    return embed


class LoanAmountModal(SafeModal):
    def __init__(self, cog, guild_id, user_id, mode, *, loan_id=None):
        super().__init__(title="🏦 Weź pożyczkę" if mode == "borrow" else "↩️ Spłać część pożyczki", timeout=180)
        self.cog, self.guild_id, self.user_id, self.mode, self.used = cog, guild_id, user_id, mode, False
        if mode == "repay" and loan_id is None:
            active = cog.loans.status(guild_id, user_id)["loan"]
            if active is None:
                raise UserError("Nie masz pożyczki do spłaty.")
            loan_id = active["id"]
        self.loan_id = loan_id
        self.amount = discord.ui.TextInput(label="Liczba monet", placeholder="100–5000" if mode == "borrow" else "Kwota spłaty",
                                          min_length=1, max_length=12)
        self.add_item(self.amount)

    async def on_submit(self, interaction):
        if interaction.guild_id != self.guild_id or interaction.user.id != self.user_id:
            raise UserError("Ten formularz pożyczki należy do innej osoby lub serwera.")
        require_module(interaction, "economy")
        if self.used:
            raise UserError("Ten formularz został już wykorzystany.")
        raw = self.amount.value.replace(" ", "").strip()
        if not raw.isascii() or not raw.isdecimal() or not 0 < int(raw) <= 1000000000:
            raise UserError("Wpisz dodatnią, całkowitą liczbę monet.")
        store = self.cog.loans
        amount = int(raw)
        if self.mode == "borrow":
            fee = store.fee(amount)
            self.used = True
            embed = action_embed("Pożyczki", "🏦 Potwierdź pożyczkę", "Masz 7 dni na spłatę od chwili potwierdzenia.", colour=WARNING)
            embed.add_field(name="Otrzymasz", value=coins(amount))
            embed.add_field(name="Opłata", value=coins(fee))
            embed.add_field(name="Do spłaty", value=f"**{coins(amount + fee)}**")
            await reply(interaction, embed=embed, view=LoanConfirmation(self.cog, self.guild_id, self.user_id, amount))
            return
        self.used = True
        await defer(interaction)
        result = store.repay(self.guild_id, self.user_id, amount, str(interaction.id), expected_loan_id=self.loan_id)
        text = f"Spłacono · **{coins(result['paid'])}**\nPozostało · **{coins(result['remaining'])}**"
        await reply(interaction, embed=action_embed("Pożyczki", "✅ Spłata zapisana", text),
                    view=LoanView(self.cog, self.guild_id, self.user_id))


class LoanConfirmation(OwnedView):
    def __init__(self, cog, guild_id, user_id, amount):
        super().__init__(user_id, module="economy", guild_id=guild_id, timeout=90)
        self.cog, self.amount, self.used = cog, amount, False

    @discord.ui.button(label="Zaciągam pożyczkę", emoji="🏦", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        if self.used:
            raise UserError("Ten wniosek został już rozpatrzony.")
        self.used = True
        await defer(interaction)
        result = self.cog.loans.borrow(self.guild_id, self.owner_id, self.amount, str(interaction.id))
        text = (f"Otrzymano · **{coins(result['amount'])}**\nDo spłaty · **{coins(result['remaining'])}**\n"
                f"Termin · <t:{result['due_at']}:f>")
        await reply(interaction, embed=action_embed("Pożyczki", "🏦 Pożyczka zapisana", text),
                    view=LoanView(self.cog, self.guild_id, self.owner_id))
        self.stop()

    @discord.ui.button(label="Wróć do pożyczek", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if self.used:
            raise UserError("Ten wniosek został już rozpatrzony.")
        self.used = True
        status = self.cog.loans.status(self.guild_id, self.owner_id)
        await interaction.response.edit_message(embed=loan_embed(status), view=LoanView(self.cog, self.guild_id, self.owner_id))
        self.stop()


class LoanView(OwnedView):
    def __init__(self, cog, guild_id, user_id, *, status=None):
        super().__init__(user_id, module="economy", guild_id=guild_id)
        self.cog = cog
        status = status if status is not None else cog.loans.status(guild_id, user_id)
        loan = status["loan"]
        self.loan_id = loan["id"] if loan else None
        self.borrow.disabled = bool(loan or status["next_at"])
        self.repay.disabled = loan is None or status["balance"] == 0
        self.repay_all.disabled = loan is None or status["balance"] < loan["remaining"]

    @discord.ui.button(label="Weź pożyczkę", emoji="🏦", style=discord.ButtonStyle.primary)
    async def borrow(self, interaction, button):
        await interaction.response.send_modal(LoanAmountModal(self.cog, interaction.guild_id, interaction.user.id, "borrow"))

    @discord.ui.button(label="Spłać część", emoji="↩️", style=discord.ButtonStyle.secondary)
    async def repay(self, interaction, button):
        if self.loan_id is None:
            raise UserError("Otwórz aktualny panel pożyczek.")
        await interaction.response.send_modal(LoanAmountModal(self.cog, interaction.guild_id, interaction.user.id, "repay", loan_id=self.loan_id))

    @discord.ui.button(label="Spłać całość", emoji="✅", style=discord.ButtonStyle.success)
    async def repay_all(self, interaction, button):
        require_module(interaction, "economy")
        if self.loan_id is None:
            raise UserError("Otwórz aktualny panel pożyczek.")
        await defer(interaction)
        result = self.cog.loans.repay(interaction.guild_id, interaction.user.id, None, str(interaction.id), expected_loan_id=self.loan_id)
        await reply(interaction, embed=action_embed("Pożyczki", "✅ Pożyczka spłacona", f"Spłacono **{coins(result['paid'])}**. Saldo · **{coins(result['balance'])}**"),
                    view=LoanView(self.cog, interaction.guild_id, interaction.user.id))

    @discord.ui.button(label="Odśwież", emoji="🔄", style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction, button):
        await self.cog.show_loans(interaction)
