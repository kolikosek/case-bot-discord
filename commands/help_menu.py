"""Private command guide built from the current slash command tree."""
import unicodedata

import discord
from discord import app_commands

from utils.common import SafeModal, SafeView, UserError, admin, has_role
from utils.style import ACCENT, card


LABELS = {
    "help": ("🧭", "Pomoc"), "config": ("⚙️", "Administracja"),
    "giveaway": ("🎁", "Giveawaye"), "ekonomia": ("🪙", "Ekonomia"),
    "skrzynki": ("📦", "Skrzynki i bitwy"), "plecak": ("🎒", "Plecak"),
    "ticket": ("🎫", "Tickety"), "kasyno": ("🎰", "Kasyno"),
    "ocena": ("➕", "Plusy i minusy"), "warsztat": ("⚒️", "Warsztat"),
    "sklep": ("🛍️", "Sklep"), "odczyt": ("📣", "Potwierdzenia ogłoszeń"),
    "music": ("🎵", "Muzyka"),
    "start": ("🧭", "Przewodnik po serwerze"), "moje": ("📌", "Moje sprawy"),
    "gramy": ("🎮", "Szukam ekipy"), "wydarzenia": ("📅", "Wydarzenia"),
    "pomysl": ("💡", "Pomysły"),
    "turniej": ("🏆", "Turnieje"),
}
FLAGS = {"giveaway": "giveaways_enabled", "ticket": "tickets_enabled",
         "ekonomia": "economy_enabled", "kasyno": "economy_enabled", "sklep": "economy_enabled",
         "skrzynki": "cases_enabled", "plecak": "cases_enabled", "warsztat": "cases_enabled"}
HINTS = {
    "help": "Wybierz kategorię, a potem konkretną komendę w menu poniżej.",
    "ekonomia": "Komenda otwiera portfel. Przycisk Napady pozwala wybrać miejsce i zagrać w minigrę o monety. W panelu są też nagrody, praca, przelewy, ranking i pożyczki.",
    "skrzynki": "W katalogu wybierasz skrzynkę i sprawdzasz dropy. W lobby bitwy możesz zaprosić graczy lub dodać boty.",
    "plecak": "Wybierz skina, aby zobaczyć szczegóły, sprzedać go lub zablokować. Przycisk Sprzedaj wszystko pomija zablokowane skiny.",
    "kasyno": "Wybierz grę w panelu i podaj stawkę. Do gry używasz wirtualnych monet z portfela serwera.",
    "warsztat": "Kontrakt zużywa pięć skinów. Przy ulepszaniu sprawdź pokazaną szansę; nieudana próba zużywa wybrany skin.",
    "sklep": "Kupuj nagrody i role za monety. Administrator zarządza ofertami z panelu sklepu.",
    "ticket": "Nowe zgłoszenie otwierasz przyciskiem w panelu ticketów. Zarządzanie rozmową jest w panelu danego zgłoszenia.",
    "music": "Najpierw wejdź na zwykły kanał głosowy. Dodaj YouTube, link HTTPS do MP3 lub plik MP3. Panel obsługuje pauzę, wznowienie, pomijanie i stop.",
    "giveaway": "Udział bierzesz przyciskiem w wiadomości konkursu. Organizator ustawia nagrodę, czas i warunki w komendzie lub formularzu.",
    "odczyt": "Domyślnie uczestnicy mają 24 godziny na reakcję. Użyj /odczyt sprawdz, aby zakończyć czekanie wcześniej. Po przypomnieniu nadal są 2 godziny.",
    "ocena": "Administrator przyznaje plus lub minus z powodem. Rangi i awanse wynikają z konfiguracji systemu ocen.",
    "config": "Te komendy są dla administratorów. Ustawienia obowiązują na bieżącym serwerze.",
    "start": "Otwórz zasady, pomoc, kanał ekip i preferencje powiadomień.",
    "moje": "Sprawdź swoje otwarte zgłoszenia, bitwy w poczekalni i ogłoszenia do potwierdzenia.",
    "gramy": "Wybierz tryb, liczbę wolnych miejsc i godzinę. Bez opcji otworzysz ustawienia powiadomień o ekipach.",
    "wydarzenia": "Zobacz kalendarz i zapisz się z karty wydarzenia. Przy pełnej liście trafisz do rezerwy.",
    "pomysl": "Wyślij pomysł do omówienia. Członkowie głosują pod jego kartą, a administracja ustawia status.",
    "turniej": "Wybierz turniej w /turniej lista. /turniej panel pokazuje informacje i drabinkę, a organizatorowi także przyciski edycji.",
}


def available_commands(bot, interaction):
    settings = bot.settings(interaction.guild_id)
    is_admin = admin(interaction)
    result = {}
    for command in bot.tree.walk_commands():
        if not isinstance(command, app_commands.Command):
            continue
        path = command.qualified_name
        root = path.split()[0]
        if root in FLAGS and not settings.get(FLAGS[root], False):
            continue
        if root in {"config", "ocena", "odczyt"} and not is_admin:
            continue
        if root == "wydarzenia" and command.name in {"utworz", "odwolaj"}:
            if not (is_admin or getattr(interaction.permissions, "manage_guild", False)):
                continue
        if root == "giveaway" and command.name not in {"list", "history"}:
            if not (is_admin or has_role(interaction, settings.get("giveaway_role_id"))):
                continue
        if root == "ticket":
            if command.name in {"panel", "category", "settings"} and not is_admin:
                continue
            tickets = bot.get_cog("Tickets")
            if command.name == "stats" and not (is_admin or tickets and tickets.is_support(interaction)):
                continue
        # Honor the admin-only flag also for future commands and parent groups.
        parent = command
        forbidden = False
        while parent is not None:
            permissions = getattr(parent, "default_permissions", None)
            if permissions and permissions.administrator and not is_admin:
                forbidden = True
                break
            parent = parent.parent
        if not forbidden:
            result.setdefault(root, []).append(command)
    return {key: sorted(rows, key=lambda item: item.qualified_name) for key, rows in sorted(result.items())}


def search_words(text):
    folded = unicodedata.normalize("NFKD", text.casefold().replace("ł", "l"))
    return "".join(char for char in folded if not unicodedata.combining(char)).replace("/", " ").split()


def command_embed(command):
    root = command.qualified_name.split()[0]
    emoji = LABELS.get(root, ("📖", root))[0]
    embed = card("Pomoc", title=f"{emoji} /{command.qualified_name}",
                          description=command.description, colour=ACCENT)
    parameters = command.parameters
    usage = "/" + command.qualified_name + "".join(
        f" <{param.display_name}>" if param.required else f" [{param.display_name}]" for param in parameters)
    embed.add_field(name="⌨️ Jak użyć", value=f"`{usage}`\nWpisz komendę na czacie i uzupełnij wskazane pola.", inline=False)
    if parameters:
        lines = []
        for param in parameters:
            kind = "wymagane" if param.required else "opcjonalne"
            choices = ", ".join(str(choice.name) for choice in param.choices)
            line = f"**{param.display_name}** · {kind}\n{param.description[:120]}"
            if choices:
                line += f"\nDo wyboru: {choices[:180]}"
            lines.append(line)
        for offset in range(0, len(lines), 2):
            embed.add_field(name="📝 Pola komendy" if offset == 0 else "📝 Kolejne pola",
                            value="\n\n".join(lines[offset:offset + 2]), inline=False)
    else:
        embed.add_field(name="📝 Pola komendy", value="Ta komenda nie wymaga dodatkowych pól.", inline=False)
    if root in HINTS:
        embed.add_field(name="💡 Wskazówka", value=HINTS[root], inline=False)
    embed.set_footer(text="<pole> wymagane • [pole] opcjonalne • wybór w menu wyświetla tylko instrukcję")
    return embed


class GuideSelect(discord.ui.Select):
    def __init__(self, view, *, categories):
        self.categories = categories
        if categories:
            options = [discord.SelectOption(label=LABELS.get(root, ("📖", root))[1], value=root,
                         emoji=LABELS.get(root, ("📖", root))[0], default=root == view.root)
                       for root in view.commands]
            placeholder = "1. Wybierz kategorię"
        else:
            rows = view.commands[view.root][view.page * 25:(view.page + 1) * 25]
            options = [discord.SelectOption(label="/" + command.qualified_name, value=command.qualified_name,
                         description=command.description[:100], default=command.qualified_name == view.selected)
                       for command in rows]
            placeholder = "2. Wybierz komendę"
        super().__init__(placeholder=placeholder, options=options, row=0 if categories else 1)

    async def callback(self, interaction):
        view = self.view
        if self.categories:
            view.root, view.page, view.selected = self.values[0], 0, None
        else:
            view.selected = self.values[0]
        view.refresh(interaction)
        await interaction.response.edit_message(embed=view.embed(), view=view)


class HelpView(SafeView):
    def __init__(self, bot, interaction):
        super().__init__(timeout=300)
        self.bot, self.owner_id, self.guild_id = bot, interaction.user.id, interaction.guild_id
        self.root, self.selected, self.page = None, None, 0
        self.query = ""
        self.refresh(interaction)

    def refresh(self, interaction):
        self.commands = available_commands(self.bot, interaction)
        if self.query:
            terms = search_words(self.query)
            matches = {}
            for root, commands in self.commands.items():
                label = LABELS.get(root, ("", root))[1]
                for command in commands:
                    haystack = " ".join(search_words(f"{label} {command.qualified_name} {command.description}"))
                    if all(term in haystack for term in terms):
                        matches.setdefault(root, []).append(command)
            self.commands = matches
        if self.root not in self.commands:
            self.root = next(iter(self.commands), None)
            self.selected, self.page = None, 0
        self.clear_items()
        if self.root is not None:
            pages = (len(self.commands[self.root]) + 24) // 25
            self.page = min(self.page, pages - 1)
            self.add_item(GuideSelect(self, categories=True))
            self.add_item(GuideSelect(self, categories=False))
        self.add_item(self.search)
        if self.query:
            self.add_item(self.clear_search)
        if self.root is None:
            return
        if pages > 1:
            for step, label in ((-1, "◀️ Poprzednie"), (1, "Następne ▶️")):
                button = discord.ui.Button(label=label, row=2, disabled=not 0 <= self.page + step < pages)
                async def paginate(interaction, step=step):
                    self.page += step
                    self.selected = None
                    self.refresh(interaction)
                    await interaction.response.edit_message(embed=self.embed(), view=self)
                button.callback = paginate
                self.add_item(button)

    async def apply_search(self, interaction, query):
        self.query = query
        self.root, self.selected, self.page = None, None, 0
        self.refresh(interaction)
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Szukaj komendy", emoji="🔎", row=3)
    async def search(self, interaction, button):
        await interaction.response.send_modal(HelpSearch(self))

    @discord.ui.button(label="Wyczyść wyszukiwanie", emoji="↩️", row=3)
    async def clear_search(self, interaction, button):
        await self.apply_search(interaction, "")

    def embed(self):
        command = next((row for row in self.commands.get(self.root, []) if row.qualified_name == self.selected), None)
        if command is not None:
            return command_embed(command)
        rows = self.commands.get(self.root, [])[self.page * 25:(self.page + 1) * 25]
        embed = card("Pomoc", title="🧭 Centrum pomocy", description=
            "Wybierz **kategorię**, a następnie **komendę**, aby zobaczyć opis, pola i sposób użycia.", colour=ACCENT)
        if self.query:
            count = sum(map(len, self.commands.values()))
            embed.description = (f"Znalezione komendy: **{count}**. Wybierz wynik z menu."
                                 if count else "Brak wyników. Spróbuj innego hasła.")
        if rows:
            title = LABELS.get(self.root, ("📖", self.root))
            for offset in range(0, len(rows), 9):
                names = "\n".join(f"`/{row.qualified_name}`" for row in rows[offset:offset + 9])
                embed.add_field(name=f"{title[0]} {title[1]}" if offset == 0 else "Kolejne komendy", value=names,
                                inline=False)
        embed.set_footer(text=f"Strona {self.page + 1} • pokazuję funkcje dostępne dla Ciebie na tym serwerze")
        return embed

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id:
            raise UserError("Otwórz własne menu przez /help.")
        return True


class HelpSearch(SafeModal, title="🔎 Szukaj komendy"):
    query = discord.ui.TextInput(label="Nazwa lub fragment opisu", placeholder="np. bitwy lub sklep", max_length=60)

    def __init__(self, view):
        super().__init__(timeout=120)
        self.guide = view

    async def on_submit(self, interaction):
        if interaction.user.id != self.guide.owner_id or interaction.guild_id != self.guide.guild_id:
            raise UserError("Otwórz własne menu przez /help.")
        query = self.query.value.strip()
        if not search_words(query):
            raise UserError("Podaj nazwę komendy lub słowo z opisu.")
        await self.guide.apply_search(interaction, query)
