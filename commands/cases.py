import asyncio
from collections import OrderedDict
from contextlib import suppress
import logging

import discord
from discord import app_commands
from discord.ext import commands

from utils.common import UserError, defer, reply, require_module
from utils.style import CASES, WARNING, card
from .case_catalog import CASES as CATALOG, WEARS, get_case
from .game_animation import NETWORK_ERRORS, animate_frames
from .game_reels import opening_frames
from .game_ui import OwnedView, action_embed, coins, item_embed, item_line, item_name, rarity_data, safe


log = logging.getLogger("discordbot.cases")
RESULT_EDIT_TIMEOUT = 8
CATALOGUE_PAGE_SIZE = 20


def case_embed(case, balance=None):
    embed = card("Skrzynki", title=f"{case['emoji']} {case['name']}", description=case["description"], colour=CASES)
    embed.add_field(name="🪙 Cena otwarcia", value=f"**{coins(case['price'])}**")
    embed.add_field(name="📦 Kod skrzynki", value=f"`{case['id']}`")
    if balance is not None:
        embed.add_field(name="👛 Saldo", value=coins(balance))
    break_even = 0
    for drop in case["drops"]:
        variants = ((100, 9), (120, 1)) if drop["stattrak_eligible"] else ((100, 10),)
        for _, _, weight, _, _, wear_multiplier in WEARS:
            for multiplier, frequency in variants:
                value = max(1, drop["value"] * wear_multiplier * multiplier // 10_000)
                if value >= case["price"]:
                    break_even += drop["weight"] * weight * frequency
    chance = f"{break_even / 10_000_000:.2f}".replace(".", ",")
    embed.add_field(name="📈 Szansa na zwrot kosztu", value=f"**{chance}%** na skin wart co najmniej tyle, ile jedno otwarcie.", inline=False)
    rows = []
    for drop in case["drops"]:
        rarity = rarity_data(drop["rarity"])
        rows.append(f"{rarity['emoji']} **{safe(drop['name'], 55)}**\n"
                    f"`{drop['weight'] / 100:g}%` · wartość bazowa {coins(drop['value'])}")
    for offset in range(0, len(rows), 4):
        embed.add_field(name="🎯 Możliwe dropy i szanse" if offset == 0 else "💎 Pozostałe dropy",
                        value="\n\n".join(rows[offset:offset + 4]), inline=False)
    embed.add_field(name="🔬 Warianty skina", value=" · ".join(f"{wear[0]} {wear[2] / 100:g}%" for wear in WEARS) +
                    "\nStatTrak™ · 10% dla modeli z tą opcją, wartość ×1,2.", inline=False)
    embed.set_footer(text="Szanse dotyczą modelu skina • stan i StatTrak zmieniają wartość • wirtualne przedmioty")
    return embed


class CaseSelect(discord.ui.Select):
    def __init__(self, selected, group=0):
        catalogue = sorted(CATALOG.items(), key=lambda item: item[1]["price"])
        start = group * CATALOGUE_PAGE_SIZE
        end = min(start + CATALOGUE_PAGE_SIZE, len(catalogue))
        super().__init__(placeholder=f"Skrzynki {start + 1}–{end} · {'tańsze' if group == 0 else 'droższe i premium'}", row=group, options=[
            discord.SelectOption(label=case["name"][:100], value=key, emoji=case["emoji"],
                                 description=f"Otwarcie · {coins(case['price'])}", default=key == selected)
            for key, case in catalogue[start:end]
        ])

    async def callback(self, interaction):
        if self.values[0] not in {option.value for option in self.options}:
            raise UserError("Wybierz skrzynkę z tego menu katalogu.")
        view = self.view
        view.case_id = self.values[0]
        view.refresh_catalogue()
        await interaction.response.edit_message(embed=view.embed(), view=view)


class CatalogueView(OwnedView):
    def __init__(self, cog, owner_id, case_id, *, guild_id=None):
        super().__init__(owner_id, guild_id=guild_id)
        self.cog = cog
        self.case_id = case_id
        self.refresh_catalogue()

    def refresh_catalogue(self):
        for child in tuple(self.children):
            if isinstance(child, CaseSelect):
                self.remove_item(child)
        for group in range((len(CATALOG) + CATALOGUE_PAGE_SIZE - 1) // CATALOGUE_PAGE_SIZE):
            self.add_item(CaseSelect(self.case_id, group))
        price = get_case(self.case_id)["price"]
        self.balance = (self.cog.store.account(self.guild_id, self.owner_id)["balance"]
                        if self.guild_id is not None else None)
        for button, count in ((self.open_one, 1), (self.open_three, 3), (self.open_five, 5)):
            total = price * count
            button.label = f"{count} × · {coins(total)}"
            button.disabled = self.balance is not None and self.balance < total

    def embed(self):
        return case_embed(get_case(self.case_id), balance=self.balance)

    @discord.ui.button(label="Odśwież saldo", emoji="🔄", style=discord.ButtonStyle.secondary, row=3)
    async def refresh_balance(self, interaction, button):
        self.refresh_catalogue()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Otwórz 1", emoji="📦", style=discord.ButtonStyle.primary, row=2)
    async def open_one(self, interaction, button):
        await self.cog.open_for(interaction, self.case_id, 1)

    @discord.ui.button(label="Otwórz 3", emoji="✨", style=discord.ButtonStyle.secondary, row=2)
    async def open_three(self, interaction, button):
        await self.cog.open_for(interaction, self.case_id, 3)

    @discord.ui.button(label="Otwórz 5", emoji="💎", style=discord.ButtonStyle.secondary, row=2)
    async def open_five(self, interaction, button):
        await self.cog.open_for(interaction, self.case_id, 5)

    @discord.ui.button(label="Mój plecak", emoji="🎒", style=discord.ButtonStyle.secondary, row=3)
    async def inventory(self, interaction, button):
        await self.cog.show_inventory(interaction)

    @discord.ui.button(label="Warsztat", emoji="🛠️", style=discord.ButtonStyle.secondary, row=3)
    async def workshop(self, interaction, button):
        cog = self.cog.bot.get_cog("Workshop")
        if cog is None:
            raise UserError("Warsztat jest chwilowo niedostępny.")
        await cog.show(interaction)


class SellConfirmation(OwnedView):
    def __init__(self, cog, owner_id, ids, *, guild_id=None):
        super().__init__(owner_id, timeout=90, guild_id=guild_id)
        self.cog = cog
        self.ids = tuple(ids)
        self.used = False

    @discord.ui.button(label="Potwierdź sprzedaż", emoji="💰", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self.used:
            raise UserError("To potwierdzenie zostało już wykorzystane.")
        self.used = True
        await interaction.response.defer()
        try:
            result = self.cog.store.sell(interaction.guild_id, interaction.user.id, None, str(interaction.id), expected_ids=self.ids)
        except Exception:
            self.used = False
            raise
        await interaction.edit_original_response(embed=action_embed("Plecak", "💰 Skiny sprzedane", f"Sprzedano · **{result['count']}**\n"
                                                  f"Otrzymujesz · **{coins(result['amount'])}**\nSaldo · **{coins(result['balance'])}**"), view=None)
        self.stop()

    @discord.ui.button(label="Zostaw w plecaku", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if self.used:
            raise UserError("To potwierdzenie zostało już wykorzystane.")
        self.used = True
        await interaction.response.edit_message(content="🎒 Skiny pozostają w plecaku.", embed=None, view=None)
        self.stop()


class InventorySelect(discord.ui.Select):
    def __init__(self, items, selected):
        super().__init__(placeholder="Wybierz skina, żeby zobaczyć szczegóły", row=0, options=[
            discord.SelectOption(label=f"#{item['id']} · {item_name(item)}"[:100], value=str(item["id"]),
                                 emoji=rarity_data(item["rarity"])["emoji"],
                                 description=f"{item['wear']} · {coins(item['value'])} · {'🔒 zablokowany' if item['locked'] else '🔓 do sprzedaży'}"[:100],
                                 default=item["id"] == selected)
            for item in items
        ])

    async def callback(self, interaction):
        self.view.selected = int(self.values[0])
        self.view.refresh()
        await interaction.response.edit_message(embed=self.view.embed(), view=self.view)


class InventoryView(OwnedView):
    def __init__(self, cog, guild_id, owner_id, page=1, locked=None):
        super().__init__(owner_id, guild_id=guild_id)
        self.cog = cog
        self.guild_id = guild_id
        self.page = page
        self.locked = locked
        self.order = "newest"
        self.selected = None
        self.sale = None
        self.refresh()

    def refresh(self):
        self.data = self.cog.store.inventory(
            self.guild_id, self.owner_id, self.page, page_size=8, locked=self.locked, order=self.order,
        )
        self.page = self.data["page"]
        items = self.data["items"]
        for child in tuple(self.children):
            if isinstance(child, discord.ui.Select):
                self.remove_item(child)
        if self.selected not in {item["id"] for item in items}:
            self.selected = items[0]["id"] if items else None
        if items:
            self.add_item(InventorySelect(items, self.selected))
        selected = next((item for item in items if item["id"] == self.selected), None)
        self.previous.disabled = self.page <= 1
        self.next_page.disabled = self.page >= self.data["pages"]
        self.lock_item.disabled = selected is None
        self.sell_item.disabled = selected is None or bool(selected["locked"])
        self.details.disabled = selected is None
        self.sale = self.cog.store.sale_preview(self.guild_id, self.owner_id)
        self.sell_all.disabled = not self.sale["ids"]
        self.filter_items.label = {None: "Filtr: wszystkie", False: "Filtr: do sprzedaży", True: "Filtr: zablokowane"}[self.locked]
        self.sort_items.label = {"newest": "Najnowsze", "highest": "Najdroższe", "lowest": "Najtańsze"}[self.order]
        self.lock_item.label = "Odblokuj" if selected and selected["locked"] else "Zablokuj"
        self.lock_item.emoji = "🔓" if selected and selected["locked"] else "🔒"

    def embed(self):
        items = self.data["items"]
        empty = ("Ten filtr nie zawiera skinów. Zmień filtr, aby zobaczyć pozostałe przedmioty." if self.locked is not None
                 else "Plecak jest pusty. Sprawdź `/skrzynki lista` i otwórz pierwszą skrzynkę.")
        embed = card("Plecak", title="🎒 Twój plecak", description="\n".join(item_line(item) for item in items) or empty, colour=CASES)
        selected = next((item for item in items if item["id"] == self.selected), None)
        if selected:
            embed.add_field(name=f"🔎 Wybrany skin · #{selected['id']}", value=f"**{safe(item_name(selected), 100)}**\n"
                            f"{selected['wear']} · Float `{selected['float_value']:.6f}` · Pattern `{selected['pattern']}`\n"
                            f"{'🔒 Chroniony przed sprzedażą' if selected['locked'] else '🔓 Możesz sprzedać lub zablokować'}", inline=False)
        embed.add_field(name="💰 Sprzedaj wszystko", value=(
            f"Cały plecak · **{self.sale['count']} odblokowanych skinów** · **{coins(self.sale['value'])}**\n"
            "Sprzedaż obejmuje wszystkie strony, niezależnie od filtra. Zablokowane skiny są pomijane."
        ), inline=False)
        embed.set_footer(text=f"Strona {self.page}/{self.data['pages']} • {self.data['total']} skinów w tym filtrze • zablokowane skiny są chronione")
        return embed

    async def update(self, interaction):
        self.refresh()
        await interaction.edit_original_response(embed=self.embed(), view=self)

    @discord.ui.button(label="Poprzednia", emoji="◀️", style=discord.ButtonStyle.secondary, row=2)
    async def previous(self, interaction, button):
        self.page = max(1, self.page - 1)
        self.refresh()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Następna", emoji="▶️", style=discord.ButtonStyle.secondary, row=2)
    async def next_page(self, interaction, button):
        self.page += 1
        self.refresh()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Zablokuj", emoji="🔒", style=discord.ButtonStyle.primary, row=1)
    async def lock_item(self, interaction, button):
        item = next((item for item in self.data["items"] if item["id"] == self.selected), None)
        if item is None:
            raise UserError("Wybierz skina z aktualnej strony ekwipunku.")
        item_id, desired_lock = item["id"], not bool(item["locked"])
        await interaction.response.defer()
        self.cog.store.set_locked(self.guild_id, self.owner_id, item_id, desired_lock, str(interaction.id))
        await self.update(interaction)

    @discord.ui.button(label="Sprzedaj wybrany", emoji="💰", style=discord.ButtonStyle.danger, row=1)
    async def sell_item(self, interaction, button):
        item = next((item for item in self.data["items"] if item["id"] == self.selected), None)
        if item is None:
            raise UserError("Wybierz skina z aktualnej strony ekwipunku.")
        if item["locked"]:
            raise UserError("Ten skin jest zablokowany. Odblokuj go przed sprzedażą.")
        item_id = item["id"]
        await interaction.response.defer()
        self.cog.store.sell(self.guild_id, self.owner_id, item_id, str(interaction.id))
        await self.update(interaction)

    @discord.ui.button(label="Szczegóły skina", emoji="🔎", style=discord.ButtonStyle.secondary, row=1)
    async def details(self, interaction, button):
        item_id = self.selected
        if item_id is None:
            raise UserError("Wybierz skina z aktualnej strony plecaka.")
        await self.cog.skin(interaction, item_id)

    @discord.ui.button(label="Sprzedaj wszystko", emoji="💸", style=discord.ButtonStyle.danger, row=3)
    async def sell_all(self, interaction, button):
        await self.cog.confirm_sale(interaction)

    @discord.ui.button(label="Statystyki", emoji="📊", style=discord.ButtonStyle.secondary, row=3)
    async def statistics(self, interaction, button):
        await self.cog.stats(interaction)

    @discord.ui.button(label="Kontrakty", emoji="📜", style=discord.ButtonStyle.secondary, row=3)
    async def contracts(self, interaction, button):
        cog = self.cog.bot.get_cog("Workshop")
        if cog is None:
            raise UserError("Warsztat jest chwilowo niedostępny.")
        await cog.show(interaction, mode="contract")

    @discord.ui.button(label="Ulepszanie", emoji="✨", style=discord.ButtonStyle.secondary, row=3)
    async def upgrades(self, interaction, button):
        cog = self.cog.bot.get_cog("Workshop")
        if cog is None:
            raise UserError("Warsztat jest chwilowo niedostępny.")
        await cog.show(interaction, mode="upgrade")

    @discord.ui.button(label="Filtr: wszystkie", emoji="🧰", style=discord.ButtonStyle.secondary, row=2)
    async def filter_items(self, interaction, button):
        self.locked = {None: False, False: True, True: None}[self.locked]
        self.page, self.selected = 1, None
        self.refresh()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Odśwież", emoji="🔄", style=discord.ButtonStyle.secondary, row=2)
    async def reload(self, interaction, button):
        self.refresh()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Najnowsze", emoji="↕️", style=discord.ButtonStyle.secondary, row=2)
    async def sort_items(self, interaction, button):
        self.order = {"newest": "highest", "highest": "lowest", "lowest": "newest"}[self.order]
        self.page, self.selected = 1, None
        self.refresh()
        await interaction.response.edit_message(embed=self.embed(), view=self)


class OpeningView(OwnedView):
    def __init__(self, cog, owner_id, result):
        super().__init__(owner_id)
        self.cog = cog
        self.result = result

    @discord.ui.button(label="Otwórz ponownie", emoji="📦", style=discord.ButtonStyle.primary)
    async def again(self, interaction, button):
        await self.cog.open_for(interaction, self.result["case_id"], self.result["count"])

    @discord.ui.button(label="Sprzedaj te dropy", emoji="💰", style=discord.ButtonStyle.secondary)
    async def sell(self, interaction, button):
        await self.cog.confirm_sale(interaction, [item["id"] for item in self.result["items"]])

    @discord.ui.button(label="Zablokuj najlepszy", emoji="🔒", style=discord.ButtonStyle.secondary)
    async def lock(self, interaction, button):
        await defer(interaction)
        item = max(self.result["items"], key=lambda item: item["value"])
        self.cog.store.set_locked(interaction.guild_id, interaction.user.id, item["id"], True, str(interaction.id))
        await reply(interaction, embed=action_embed("Plecak", "🔒 Skin zabezpieczony", f"**{safe(item_name(item))}**\nNie zostanie sprzedany przez akcję zbiorczą."))

    @discord.ui.button(label="Plecak", emoji="🎒", style=discord.ButtonStyle.secondary)
    async def inventory(self, interaction, button):
        await self.cog.show_inventory(interaction)


class Cases(commands.Cog):
    cases = app_commands.Group(name="skrzynki", description="Skrzynki, skiny, ekwipunek i bitwy", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.store = bot.game_store
        self.opening_users = set()
        self.animation_tasks = set()
        self.presented_openings = OrderedDict()
        self.closing = False

    async def cog_unload(self):
        self.closing = True
        tasks = tuple(self.animation_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def begin(self, interaction):
        require_module(interaction, "cases")
        await defer(interaction)

    async def autocomplete_case(self, interaction, current):
        text = current.casefold()
        return [app_commands.Choice(name=f"{case['name']} · {coins(case['price'])}"[:100], value=key)
                for key, case in CATALOG.items() if text in f"{key} {case['name']}".casefold()][:25]

    @cases.command(name="lista", description="Wybierz skrzynkę, sprawdź dropy i otwórz ją z panelu")
    async def catalogue(self, interaction: discord.Interaction):
        await self.begin(interaction)
        case_id = next(iter(CATALOG))
        view = CatalogueView(self, interaction.user.id, case_id, guild_id=interaction.guild_id)
        await reply(interaction, embed=view.embed(), view=view)

    async def preview(self, interaction: discord.Interaction, skrzynka: str):
        await self.begin(interaction)
        case = get_case(skrzynka)
        view = CatalogueView(self, interaction.user.id, case["id"], guild_id=interaction.guild_id)
        await reply(interaction, embed=view.embed(), view=view)

    @cases.command(name="otworz", description="Otwórz od 1 do 10 skrzynek i odbierz skiny do ekwipunku")
    @app_commands.autocomplete(skrzynka=autocomplete_case)
    async def open(self, interaction: discord.Interaction, skrzynka: str, ilosc: app_commands.Range[int, 1, 10] = 1):
        await self.open_for(interaction, skrzynka, ilosc)

    async def open_for(self, interaction, case_id, count):
        key = (interaction.guild_id, interaction.user.id)
        if self.closing:
            raise UserError("Moduł skrzynek jest wyłączany. Spróbuj ponownie za chwilę.")
        if key in self.opening_users:
            raise UserError("Twoje skrzynki są właśnie otwierane. Zaczekaj na pokazanie dropów.")
        # Reserve before deferring: simultaneous component requests must not
        # both pass the admission check while Discord acknowledges the first.
        self.opening_users.add(key)
        try:
            await self.begin(interaction)
            if self.closing:
                raise UserError("Moduł skrzynek jest wyłączany. Spróbuj ponownie za chwilę.")
            result = self.store.open_cases(interaction.guild_id, interaction.user.id, case_id, count, str(interaction.id))
            identity = (*key, str(interaction.id))
            animate = identity not in self.presented_openings
            self.presented_openings[identity] = None
            self.presented_openings.move_to_end(identity)
            while len(self.presented_openings) > 512:
                self.presented_openings.popitem(last=False)
            task = asyncio.create_task(self.present_opening(interaction, result, animate=animate))
            self.animation_tasks.add(task)
            try:
                await task
            finally:
                self.animation_tasks.discard(task)
        finally:
            self.opening_users.discard(key)

    def opening_result(self, result):
        case_id, count = result["case_id"], result["count"]
        best = max(result["items"], key=lambda item: item["value"])
        embed = item_embed(best, title=f"✨ Otwarto {count} × {get_case(case_id)['name']}")
        if count > 1:
            rows = [item_line(item) for item in result["items"]]
            for offset in range(0, len(rows), 5):
                embed.add_field(name="📦 Twoje dropy" if offset == 0 else "📦 Kolejne dropy", value="\n".join(rows[offset:offset + 5]), inline=False)
        net = result["total_value"] - result["cost"]
        embed.add_field(name="🧾 Podsumowanie", value=f"Koszt · **{coins(result['cost'])}**\nWartość dropów · **{coins(result['total_value'])}**\n"
                        f"Wynik po sprzedaży · **{'+' if net >= 0 else '−'}{coins(abs(net))}**\n"
                        f"Saldo · **{coins(result['balance'])}**", inline=False)
        embed.add_field(name="🔎 Zapis losowania", value=f"Seed · `{result['seed']}`\nSHA-256 · `{result['seed_hash']}`", inline=False)
        embed.set_footer(text="Skiny są już w plecaku • sprzedaż i blokada przyciskami poniżej")
        return embed

    async def present_opening(self, interaction, result, *, animate):
        # Debit and all item grants are committed before the first animated edit.
        # A failed edit or interrupted animation therefore cannot reroll a drop.
        try:
            if animate:
                await animate_frames(interaction.edit_original_response, opening_frames(result))
        except asyncio.CancelledError:
            # Best effort result during a cog reload, without delaying shutdown.
            with suppress(*NETWORK_ERRORS):
                async with asyncio.timeout(2):
                    await reply(interaction, embed=self.opening_result(result),
                                view=OpeningView(self, interaction.user.id, result))
            raise
        view = OpeningView(self, interaction.user.id, result)
        try:
            async with asyncio.timeout(RESULT_EDIT_TIMEOUT):
                await reply(interaction, embed=self.opening_result(result), view=view)
        except NETWORK_ERRORS as error:
            view.stop()
            log.warning("opening.result.failed type=%s", type(error).__name__)

    async def show_inventory(self, interaction, page=1, locked=None):
        await self.begin(interaction)
        view = InventoryView(self, interaction.guild_id, interaction.user.id, page, locked)
        await reply(interaction, embed=view.embed(), view=view)

    @app_commands.command(name="plecak", description="Otwórz plecak, sprzedawaj i blokuj swoje skiny")
    @app_commands.guild_only()
    @app_commands.choices(filtr=[app_commands.Choice(name="Wszystkie skiny", value="all"),
                               app_commands.Choice(name="Tylko zablokowane", value="locked"),
                               app_commands.Choice(name="Tylko odblokowane", value="unlocked")])
    async def inventory(self, interaction: discord.Interaction, strona: app_commands.Range[int, 1, 10000] = 1,
                        filtr: app_commands.Choice[str] | None = None):
        locked = None if filtr is None or filtr.value == "all" else filtr.value == "locked"
        await self.show_inventory(interaction, strona, locked)

    async def skin(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        await self.begin(interaction)
        await reply(interaction, embed=item_embed(self.store.item(interaction.guild_id, interaction.user.id, numer)))

    async def sell(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        await self.begin(interaction)
        result = self.store.sell(interaction.guild_id, interaction.user.id, numer, str(interaction.id))
        await reply(interaction, embed=action_embed("Plecak", "💰 Skin sprzedany", f"Otrzymujesz · **{coins(result['amount'])}**\nSaldo · **{coins(result['balance'])}**"))

    async def confirm_sale(self, interaction, ids=None):
        await self.begin(interaction)
        preview = self.store.sale_preview(interaction.guild_id, interaction.user.id, ids)
        if not preview["ids"]:
            raise UserError("Nie ma odblokowanych skinów do sprzedaży. Sprzedane i zablokowane przedmioty są pomijane.")
        heading = "💸 Sprzedaj wszystko z plecaka" if ids is None else "💰 Potwierdź sprzedaż dropów"
        scope = "Cały plecak, wszystkie strony" if ids is None else "Wybrane dropy"
        embed = action_embed("Plecak", heading, f"{scope} · **{preview['count']} odblokowanych skinów**\n"
                             f"Otrzymasz · **{coins(preview['value'])}**\n\n🔒 Zablokowane skiny pozostają w ekwipunku. "
                             "Potwierdzenie obejmuje tylko przedmioty wybrane w tej chwili.", colour=WARNING)
        await reply(interaction, embed=embed, view=SellConfirmation(self, interaction.user.id, preview["ids"], guild_id=interaction.guild_id))

    async def sell_all(self, interaction: discord.Interaction):
        await self.confirm_sale(interaction)

    async def lock(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        await self.begin(interaction)
        self.store.set_locked(interaction.guild_id, interaction.user.id, numer, True, str(interaction.id))
        await reply(interaction, embed=action_embed("Plecak", "🔒 Skin zablokowany", f"Skin **#{numer}** jest chroniony przed sprzedażą pojedynczą i zbiorczą."))

    async def unlock(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        await self.begin(interaction)
        self.store.set_locked(interaction.guild_id, interaction.user.id, numer, False, str(interaction.id))
        await reply(interaction, embed=action_embed("Plecak", "🔓 Skin odblokowany", f"Skin **#{numer}** można ponownie sprzedać."))

    async def stats(self, interaction: discord.Interaction):
        await self.begin(interaction)
        data = self.store.stats(interaction.guild_id, interaction.user.id)
        embed = card("Skrzynki", title="📊 Twoje statystyki skrzynek", colour=CASES)
        embed.add_field(name="📦 Otwarte skrzynki", value=str(data["opened"]))
        embed.add_field(name="🪙 Wydane na otwieranie", value=coins(data["spent_cases"]))
        embed.add_field(name="🎒 Plecak", value=f"{data['inventory_count']} skinów · {coins(data['inventory_value'])}")
        embed.add_field(name="🔒 Zablokowane", value=str(data["locked_count"]))
        embed.add_field(name="💰 Sprzedane", value=f"{data['sold_items']} skinów · {coins(data['sales_income'])}")
        embed.add_field(name="🪙 Portfel", value=coins(data["balance"]))
        await reply(interaction, embed=embed)


async def setup(bot):
    await bot.add_cog(Cases(bot))
