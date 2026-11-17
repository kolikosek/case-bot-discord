"""One private workshop panel for contracts and skin upgrades."""
import asyncio
import logging
import re

import discord
from discord import app_commands
from discord.ext import commands

from utils.common import SafeModal, UserError, defer, log_error, reply, require_module
from utils.style import CASES, WARNING, label_card
from .game_animation import AnimationFrame, NETWORK_ERRORS, animate_frames, progress_bar
from .game_ui import OwnedView, action_embed, coins, item_embed, item_line, item_name, rarity_data
from .workshop_store import WorkshopStore


LOG = logging.getLogger("discordbot.workshop")


def guard(interaction, guild_id, owner_id):
    if interaction.guild_id != guild_id or interaction.user.id != owner_id:
        raise UserError("Ten warsztat należy do innej osoby lub serwera.")
    require_module(interaction, "cases")


def percentage(bps):
    return f"{bps // 100},{bps % 100:02d}%"


def preview_embed(preview):
    contract = preview["mode"] == "contract"
    embed = action_embed("Warsztat", "📜 Podgląd kontraktu" if contract else "⚒️ Podgląd ulepszenia",
                         "\n".join(item_line(item) for item in preview["items"]), colour=WARNING)
    embed.add_field(name="🪙 Łączna wartość wkładu", value=coins(preview["value"]), inline=False)
    if contract:
        embed.add_field(name="🎯 Możliwe wartości nowego skina", value="\n".join(
            f"**{coins(row['value'])}** · szansa **{row['chance']}%**" for row in preview["pool"]), inline=False)
        chance_loss = sum(row["chance"] for row in preview["pool"] if row["value"] < preview["value"])
        embed.add_field(name="📉 Szansa utraty wartości", value=f"**{chance_loss}%**")
        warning = "Po potwierdzeniu wszystkie **5 skinów zostanie zużytych**. Otrzymasz jeden nowy skin z powyższej puli."
    else:
        embed.add_field(name="✨ Docelowy skin", value=f"Wartość · **{coins(preview['target_value'])}**\n"
                        f"Szansa sukcesu · **{percentage(preview['chance_bps'])}**\n"
                        f"Szansa utraty skina · **{percentage(10000 - preview['chance_bps'])}**", inline=False)
        warning = "Po potwierdzeniu **skin zostanie zużyty**. Przy sukcesie dostajesz ulepszenie; przy porażce nie otrzymasz przedmiotu."
    embed.add_field(name="⚠️ Przed potwierdzeniem", value=warning, inline=False)
    embed.set_footer(text="Tylko wskazane skiny • zablokowane przedmioty są chronione • wynik zapisuje się przed animacją")
    return embed


def result_embed(result):
    if result["success"]:
        embed = item_embed(result["item"], title="✨ Kontrakt zakończony" if result["mode"] == "contract" else "🏆 Ulepszenie udane!")
        label_card(embed, "Warsztat")
    else:
        embed = action_embed("Warsztat", "💥 Ulepszenie nieudane", "Wskazany skin został zużyty. Tym razem nie trafił do Ciebie nowy przedmiot.", colour=WARNING)
    embed.add_field(name="📜 Zużyte skiny", value=", ".join(f"`#{value}`" for value in result["consumed_ids"]), inline=False)
    net = (result["item"]["value"] if result["item"] else 0) - result["value"]
    embed.add_field(name="📊 Zmiana wartości ekwipunku", value=f"**{'+' if net > 0 else '−' if net < 0 else ''}{coins(abs(net))}**")
    embed.add_field(name="🔎 Zapis losowania", value=f"Seed · `{result['seed']}`\nLos · **{result['roll']}** "
                    + ("z zakresu 0–99" if result["mode"] == "contract" else
                       f"z zakresu 0–9999 · sukces poniżej **{result['chance_bps']}**"), inline=False)
    return embed


def workshop_frames(result):
    contract = result["mode"] == "contract"
    labels = "📜 Kontrakt" if contract else "⚒️ Ulepszenie"
    items = result["items"]
    if contract:
        icons = "  ".join(rarity_data(item["rarity"])["emoji"] for item in items)
        stages = (
            ("📦 Wkład przyjęty", f"{icons}\n**{len(items)} skinów** · razem **{coins(result['value'])}**", 0.8),
            ("🎯 Pula kontraktu", " · ".join(coins(row["value"]) for row in result["pool"]), 1.2),
            ("📜 Kontrakt zapieczętowany", "Za chwilę zobaczysz wylosowany przedmiot.", 1.4),
        )
    else:
        item = items[0]
        stages = (
            ("🛠️ Skin w komorze", item_line(item), 0.8),
            ("⚡ Ustawiono cel", f"Docelowa wartość **{coins(result['target_value'])}**\n"
                                  f"Szansa powodzenia **{percentage(result['chance_bps'])}**", 1.2),
            ("✨ Komora się otwiera", "Za chwilę zobaczysz wynik ulepszenia.", 1.4),
        )
    return [
        AnimationFrame(section="Warsztat", title=title, colour=CASES, duration=duration,
                       description=f"**{labels}** · {progress_bar(index, len(stages))}\n\n{text}")
        for index, (title, text, duration) in enumerate(stages, 1)
    ]


class WorkshopInput(SafeModal):
    def __init__(self, cog, guild_id, owner_id, mode):
        contract = mode == "contract"
        super().__init__(title="📜 Nowy kontrakt" if contract else "⚒️ Ulepsz skina", timeout=180)
        self.cog, self.guild_id, self.owner_id, self.mode = cog, guild_id, owner_id, mode
        self.used = False
        self.ids = discord.ui.TextInput(label="Numery 5 skinów z plecaka" if contract else "Numer skina z plecaka",
                                       placeholder="12, 15, 18, 21, 25" if contract else "12", max_length=120 if contract else 20)
        self.add_item(self.ids)
        self.multiplier = None
        if not contract:
            self.multiplier = discord.ui.TextInput(label="Mnożnik: 1,5 / 2 / 3 / 5", default="2", max_length=3)
            self.add_item(self.multiplier)

    async def on_submit(self, interaction):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        if self.used:
            raise UserError("Ten formularz został już wykorzystany. Otwórz nowy w warsztacie.")
        raw_ids = [part.removeprefix("#") for part in re.split(r"[,;\s]+", self.ids.value.strip()) if part]
        if not raw_ids or any(not 1 <= len(part) <= 19 or not part.isascii() or not part.isdecimal() for part in raw_ids):
            raise UserError("Podaj numery skinów, np. 12, 15, 18, 21, 25.")
        multiplier = None
        if self.multiplier is not None:
            multiplier = {"1.5": 150, "2": 200, "3": 300, "5": 500}.get(self.multiplier.value.strip().replace(",", "."))
            if multiplier is None:
                raise UserError("Wybierz mnożnik 1,5, 2, 3 albo 5.")
        self.used = True
        await defer(interaction)
        preview = self.cog.store.preview(self.guild_id, self.owner_id, self.mode, [int(part) for part in raw_ids], multiplier)
        await reply(interaction, embed=preview_embed(preview), view=WorkshopConfirmation(self.cog, self.guild_id, self.owner_id, preview))


class WorkshopConfirmation(OwnedView):
    def __init__(self, cog, guild_id, owner_id, preview):
        super().__init__(owner_id, guild_id=guild_id, timeout=120)
        self.cog, self.preview, self.used = cog, preview, False

    @discord.ui.button(label="Potwierdź i zużyj skiny", emoji="✅", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        if self.used:
            raise UserError("To potwierdzenie zostało już wykorzystane.")
        self.used = True
        try:
            await self.cog.execute(interaction, self.preview)
        except Exception:
            self.used = False
            raise
        self.stop()

    @discord.ui.button(label="Zostaw skiny", emoji="🎒", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        if self.used:
            raise UserError("To potwierdzenie zostało już wykorzystane.")
        self.used = True
        await interaction.response.edit_message(embed=action_embed("Warsztat", "🎒 Skiny pozostają w plecaku", "Anulowano operację warsztatu."), view=None)
        self.stop()


class WorkshopSkinPicker(OwnedView):
    def __init__(self, cog, guild_id, owner_id, mode, items):
        super().__init__(owner_id, guild_id=guild_id, timeout=120)
        self.cog, self.mode = cog, mode
        count = 5 if mode == "contract" else 1
        self.items = {item["id"] for item in items}
        self.select = discord.ui.Select(placeholder="Wybierz 5 skinów" if count == 5 else "Wybierz skina",
                                        min_values=count, max_values=count, options=[
            discord.SelectOption(label=f"#{item['id']} · {item_name(item)}"[:100], value=str(item["id"]),
                                 description=coins(item["value"]), emoji=rarity_data(item["rarity"])["emoji"])
            for item in items
        ], row=0)
        self.select.callback = self.choose
        self.add_item(self.select)

    async def choose(self, interaction):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        ids = [int(value) for value in self.select.values]
        if not set(ids) <= self.items:
            raise UserError("Wybierz skiny z tej listy.")
        if self.mode == "upgrade":
            item = self.cog.store.core.item(self.guild_id, self.owner_id, ids[0])
            if item["locked"]:
                raise UserError("Skin jest zablokowany. Odblokuj go w plecaku.")
            view = WorkshopMultiplierPicker(self.cog, self.guild_id, self.owner_id, item["id"])
            embed = action_embed("Warsztat", "✨ Wybierz cel ulepszenia", f"{item_line(item)}\n\nWybierz mnożnik, aby zobaczyć szanse i wartość celu.", colour=CASES)
        else:
            preview = self.cog.store.preview(self.guild_id, self.owner_id, self.mode, ids)
            view = WorkshopConfirmation(self.cog, self.guild_id, self.owner_id, preview)
            embed = preview_embed(preview)
        await interaction.response.edit_message(embed=embed, view=view)
        self.stop()

    @discord.ui.button(label="Wpisz numery ręcznie", emoji="⌨️", row=1)
    async def manual(self, interaction, button):
        await interaction.response.send_modal(WorkshopInput(self.cog, self.guild_id, self.owner_id, self.mode))


class WorkshopMultiplierPicker(OwnedView):
    def __init__(self, cog, guild_id, owner_id, item_id):
        super().__init__(owner_id, guild_id=guild_id, timeout=120)
        self.cog, self.item_id = cog, item_id

    @discord.ui.select(placeholder="Mnożnik wartości", options=[
        discord.SelectOption(label=label, value=str(multiplier))
        for label, multiplier in (("1,5×", 150), ("2×", 200), ("3×", 300), ("5×", 500))
    ])
    async def choose(self, interaction, select):
        self.cog.ensure_open()
        preview = self.cog.store.preview(self.guild_id, self.owner_id, "upgrade", [self.item_id], int(select.values[0]))
        await interaction.response.edit_message(embed=preview_embed(preview),
            view=WorkshopConfirmation(self.cog, self.guild_id, self.owner_id, preview))
        self.stop()


class WorkshopView(OwnedView):
    def __init__(self, cog, guild_id, owner_id):
        super().__init__(owner_id, guild_id=guild_id)
        self.cog = cog

    @discord.ui.button(label="Kontrakt z 5 skinów", emoji="📜", style=discord.ButtonStyle.primary)
    async def contract(self, interaction, button):
        await self.cog.show(interaction, mode="contract")

    @discord.ui.button(label="Ulepsz skina", emoji="⚒️", style=discord.ButtonStyle.primary)
    async def upgrade(self, interaction, button):
        await self.cog.show(interaction, mode="upgrade")

    @discord.ui.button(label="Plecak", emoji="🎒", style=discord.ButtonStyle.secondary)
    async def inventory(self, interaction, button):
        cog = self.cog.bot.get_cog("Cases")
        if cog is None:
            raise UserError("Plecak jest chwilowo niedostępny.")
        await cog.show_inventory(interaction)


class Workshop(commands.Cog):
    def __init__(self, bot):
        self.bot, self.store = bot, WorkshopStore(bot.game_store)
        self.busy, self.tasks, self.closing = set(), set(), False

    def ensure_open(self):
        if self.closing:
            raise UserError("Warsztat jest wyłączany. Spróbuj ponownie za chwilę.")

    async def cog_unload(self):
        self.closing = True
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @app_commands.command(name="warsztat", description="Wymieniaj skiny w kontraktach albo próbuj je ulepszyć")
    @app_commands.guild_only()
    async def workshop(self, interaction: discord.Interaction):
        await self.show(interaction)

    async def show(self, interaction, mode=None):
        require_module(interaction, "cases")
        self.ensure_open()
        if mode in {"contract", "upgrade"}:
            guild_id, owner_id = interaction.guild_id, interaction.user.id
            count = 5 if mode == "contract" else 1
            inventory = self.store.core.inventory(guild_id, owner_id, page_size=25, locked=False)
            if inventory["total"] < count:
                raise UserError(f"Potrzebujesz odblokowanych skinów: {inventory['total']} z wymaganych {count}.")
            embed = action_embed("Warsztat", "🎒 Wybierz wkład do warsztatu",
                                 "Lista pokazuje do 25 najnowszych odblokowanych skinów. Starsze skiny wybierzesz przez wpisanie numerów.", colour=CASES)
            return await reply(interaction, embed=embed, view=WorkshopSkinPicker(self, guild_id, owner_id, mode, inventory["items"]))
        await defer(interaction)
        embed = action_embed("Warsztat", "⚒️ Warsztat skinów", "**📜 Kontrakt** · oddaj 5 odblokowanych skinów za jeden losowy przedmiot. "
                             "Pula i szanse pojawią się przed potwierdzeniem.\n\n**✨ Ulepszanie** · wybierz skina i cel 1,5×, 2×, 3× albo 5×. "
                             "Większy mnożnik oznacza mniejszą szansę powodzenia.\n\n"
                             "Wybierz skiny z listy. Kolejny ekran pokaże ryzyko i przycisk potwierdzenia.", colour=CASES)
        await reply(interaction, embed=embed, view=WorkshopView(self, interaction.guild_id, interaction.user.id))

    async def execute(self, interaction, preview):
        require_module(interaction, "cases")
        self.ensure_open()
        key = (interaction.guild_id, interaction.user.id)
        if key in self.busy:
            raise UserError("Trwa już Twoja animacja warsztatu. Zaczekaj na wynik.")
        self.busy.add(key)
        try:
            await defer(interaction)
            self.ensure_open()
            result = self.store.execute(*key, preview, str(interaction.id))
            task = asyncio.create_task(self.present(interaction, result))
            self.tasks.add(task)
            try:
                await task
            finally:
                self.tasks.discard(task)
        finally:
            self.busy.discard(key)

    async def present(self, interaction, result):
        try:
            await animate_frames(interaction.edit_original_response, workshop_frames(result))
        finally:
            try:
                async with asyncio.timeout(2 if self.closing else 8):
                    await reply(interaction, embed=result_embed(result), view=WorkshopView(self, interaction.guild_id, interaction.user.id))
            except NETWORK_ERRORS as error:
                log_error(LOG, "Nie udało się pokazać zapisanego wyniku warsztatu", error)


async def setup(bot):
    await bot.add_cog(Workshop(bot))
