import asyncio
import json
import re
from contextlib import suppress

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from commands.ticket_service import NO_MENTIONS, PRIORITIES, TicketService, is_text, log
from commands.ticket_store import now_seconds
from utils.common import SafeModal, SafeView, UserError, admin, defer, has_role, log_error, reply, require_module
from utils.style import MUTED, SUCCESS, TICKET, WARNING, command_ref, command_refs, card


CONTROL_ICONS = {
    "claim": "🙋", "transfer": "🔄", "add": "➕", "remove": "➖", "category-change": "📁",
    "priority": "📌", "close": "🔒", "reopen": "🔓", "delete": "🗑️",
}
PRIORITY_ICONS = {"niski": "🔹", "normalny": "🔵", "wysoki": "🟠", "pilny": "🔴"}
OPTION_PROMPTS = {
    "category-change": "Wybierz nową kategorię zgłoszenia.",
    "priority": "Wybierz priorytet zgłoszenia.",
    "transfer": "Wybierz osobę, która przejmie zgłoszenie.",
    "add": "Wybierz osobę, której chcesz nadać dostęp.",
    "remove": "Wybierz osobę, której chcesz odebrać dostęp.",
}


def key_for(value):
    key = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}", key):
        raise UserError("Klucz kategorii może zawierać małe litery łacińskie, cyfry i łączniki.")
    return key


class TicketGroup(app_commands.Group):
    async def interaction_check(self, interaction):
        require_module(interaction, "ticket")
        return True


class TicketForm(SafeModal):
    def __init__(self, cog, form, category):
        super().__init__(title=f"🎫 {category['label'][:40]}", custom_id=f"ticket:form:{form['id']}", timeout=600)
        self.cog = cog
        self.form_id = form["id"]
        self.cat_key = category["cat_key"]
        self.inputs = []
        for question in json.loads(form["questions"]):
            field = discord.ui.TextInput(
                style=discord.TextStyle.paragraph, placeholder="Wpisz swoją odpowiedź…", min_length=1, max_length=500,
            )
            self.add_item(discord.ui.Label(text=question, component=field))
            self.inputs.append(field)

    async def on_submit(self, interaction):
        require_module(interaction, "ticket")
        await defer(interaction)
        ticket = await self.cog.service.recover_opening(interaction.guild, interaction.user.id, self.cat_key)
        if ticket is None:
            reserved = self.cog.service.store.reserve(
                self.form_id, interaction.guild_id, interaction.user.id, [field.value.strip() for field in self.inputs], now_seconds()
            )
            ticket = await self.cog.service.open(interaction.guild, reserved)
        if ticket["status"] not in {"open", "closing", "closed"}:
            raise UserError("Ten formularz został już wykorzystany. Otwórz nowy z panelu.")
        await reply(interaction, embed=card("Tickety",
            title=f"✅ Zgłoszenie #{ticket['number']} jest gotowe",
            description=f"Przejdź do <#{ticket['channel_id']}>, aby kontynuować rozmowę z zespołem.",
            colour=SUCCESS,
        ))


class CloseForm(SafeModal):
    def __init__(self, cog, ticket):
        super().__init__(title=f"🔒 Zamknij zgłoszenie #{ticket['number']}", timeout=600)
        self.cog = cog
        self.ticket_id = ticket["id"]
        self.reason = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, placeholder="Np. problem został rozwiązany", min_length=1, max_length=500,
        )
        self.add_item(discord.ui.Label(text="Powód zamknięcia", component=self.reason))

    async def on_submit(self, interaction):
        await self.cog.run(interaction, self.ticket_id, "close", self.reason.value.strip())


class PanelSelect(discord.ui.Select):
    def __init__(self, cog, categories):
        options = [discord.SelectOption(label=cat["label"], value=cat["cat_key"], emoji="📁") for cat in categories]
        super().__init__(custom_id="ticket:panel", placeholder="Wybierz temat, aby otworzyć zgłoszenie…",
                         options=options or [discord.SelectOption(label="Pomoc", value="placeholder", emoji="🛟")])
        self.cog = cog

    async def callback(self, interaction):
        require_module(interaction, "ticket")
        store = self.cog.service.store
        if not interaction.message or not store.is_panel(interaction.guild_id, interaction.channel_id, interaction.message.id):
            raise UserError("Panel jest niedostępny. Poproś administratora o opublikowanie aktualnego panelu.")
        category = store.category(interaction.guild_id, self.values[0])
        if category is None:
            raise UserError("Ta kategoria jest niedostępna.")
        form = store.form_for(interaction.guild_id, interaction.user.id, category, now_seconds())
        await interaction.response.send_modal(TicketForm(self.cog, form, category))


class NewTicketSelect(discord.ui.Select):
    """A fresh private picker avoids Discord retaining the public menu value."""
    def __init__(self, categories):
        super().__init__(placeholder="Wybierz temat nowego zgłoszenia…", options=[
            discord.SelectOption(label=category["label"], value=category["cat_key"], emoji="📁")
            for category in categories
        ])

    async def callback(self, interaction):
        view = self.view
        require_module(interaction, "ticket")
        if interaction.guild_id != view.guild_id or interaction.user.id != view.author_id:
            raise UserError("Otwórz własne zgłoszenie przyciskiem na panelu.")
        if view.used:
            raise UserError("Ten wybór został już wykorzystany. Kliknij Nowe zgłoszenie na panelu.")
        store = view.cog.service.store
        if not store.is_panel(view.guild_id, view.channel_id, view.message_id):
            raise UserError("Panel zgłoszeń jest nieaktualny. Otwórz nowe zgłoszenie z aktualnego panelu.")
        category = store.category(interaction.guild_id, self.values[0])
        if category is None:
            raise UserError("Ta kategoria jest niedostępna.")
        form = store.form_for(interaction.guild_id, interaction.user.id, category, now_seconds())
        view.used = True
        try:
            await interaction.response.send_modal(TicketForm(view.cog, form, category))
        except Exception:
            view.used = False
            raise
        view.stop()


class NewTicketPicker(SafeView):
    def __init__(self, cog, interaction, categories):
        super().__init__(timeout=180)
        self.cog = cog
        self.guild_id, self.author_id = interaction.guild_id, interaction.user.id
        self.channel_id, self.message_id = interaction.channel_id, interaction.message.id
        self.used = False
        self.add_item(NewTicketSelect(categories))


class NewTicketButton(discord.ui.Button):
    def __init__(self, cog):
        super().__init__(label="Nowe zgłoszenie", emoji="✉️", style=discord.ButtonStyle.primary,
                         custom_id="ticket:new", row=1)
        self.cog = cog

    async def callback(self, interaction):
        require_module(interaction, "ticket")
        store = self.cog.service.store
        if not interaction.message or not store.is_panel(interaction.guild_id, interaction.channel_id, interaction.message.id):
            raise UserError("Panel jest niedostępny. Poproś administratora o aktualny panel zgłoszeń.")
        categories = store.categories(interaction.guild_id)
        if not categories:
            raise UserError("Na tym serwerze nie ma dostępnych kategorii zgłoszeń.")
        await reply(interaction, "🎫 Wybierz temat nowego zgłoszenia. Każde kliknięcie otwiera świeży wybór kategorii.",
                    view=NewTicketPicker(self.cog, interaction, categories))


class TicketPanel(SafeView):
    def __init__(self, cog, categories, *, legacy=False):
        super().__init__(timeout=None)
        # Keep the legacy handler registered until old messages are upgraded,
        # but new public panels never reuse a client-selected dropdown.
        if legacy:
            self.add_item(PanelSelect(cog, categories))
        self.add_item(NewTicketButton(cog))


class ControlButton(discord.ui.Button):
    def __init__(self, cog, action, label, row):
        style = (discord.ButtonStyle.danger if action in {"close", "delete"} else
                 discord.ButtonStyle.primary if action in {"claim", "reopen"} else discord.ButtonStyle.secondary)
        super().__init__(label=label, emoji=CONTROL_ICONS[action], custom_id=f"ticket:{action}", row=row, style=style)
        self.cog, self.action = cog, action

    async def callback(self, interaction):
        require_module(interaction, "ticket")
        ticket = self.cog.current(interaction)
        if not interaction.message or interaction.message.id != ticket["controls_id"]:
            raise UserError("Użyj aktualnego panelu zgłoszenia lub komendy /ticket.")
        if self.action == "close":
            await self.cog.ask_close(interaction, ticket)
        elif self.action == "delete":
            await self.cog.ask_delete(interaction, ticket)
        elif self.action in {"claim", "reopen"}:
            await self.cog.run(interaction, ticket["id"], self.action)
        else:
            await self.cog.ask_option(interaction, ticket, self.action)


class TicketControls(SafeView):
    OPEN = [
        ("claim", "Przejmij", 0), ("transfer", "Przekaż", 0), ("add", "Dodaj osobę", 0),
        ("remove", "Usuń osobę", 0), ("category-change", "Zmień kategorię", 1),
        ("priority", "Zmień priorytet", 1), ("close", "Zamknij", 1),
    ]
    CLOSED = [("reopen", "Otwórz ponownie", 2), ("delete", "Usuń kanał", 2)]

    def __init__(self, cog, status):
        super().__init__(timeout=None)
        rows = {
            "all": self.OPEN + self.CLOSED,
            "open": self.OPEN,
            "closing": [("close", "Ponów zapis", 0)],
            "closed": self.CLOSED,
        }.get(status, [])
        for action, label, row in rows:
            self.add_item(ControlButton(cog, action, label, row))


class OptionMenu(SafeView):
    def __init__(self, cog, ticket, action, actor_id, item):
        super().__init__(timeout=120)
        self.cog, self.ticket_id, self.action, self.actor_id = cog, ticket["id"], action, actor_id
        self.add_item(item)
        item.callback = self.selected
        self.select = item

    async def selected(self, interaction):
        if interaction.user.id != self.actor_id:
            raise UserError("Otwórz własne menu z panelu zgłoszenia.")
        value = self.select.values[0]
        await self.cog.run(interaction, self.ticket_id, self.action, getattr(value, "id", value))


class DeleteConfirmation(SafeView):
    def __init__(self, cog, ticket, actor_id):
        super().__init__(timeout=120)
        self.cog, self.ticket_id, self.archive_id, self.actor_id = cog, ticket["id"], ticket["archive_id"], actor_id

    @discord.ui.button(label="Usuń kanał na stałe", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if interaction.user.id != self.actor_id:
            raise UserError("Otwórz własne potwierdzenie usunięcia.")
        await self.cog.run(interaction, self.ticket_id, "delete", self.archive_id)
        self.stop()


class Tickets(commands.Cog):
    ticket = app_commands.guild_only(TicketGroup(name="ticket", description="Prywatne zgłoszenia do supportu"))

    def __init__(self, bot):
        self.bot = bot
        self.service = TicketService(bot, self.render_controls)
        self.persistent_views = ()
        self.next_entry_refresh = 0

    async def cog_load(self):
        self.persistent_views = (TicketPanel(self, [], legacy=True), TicketControls(self, "all"))
        for view in self.persistent_views:
            self.bot.add_view(view)
        self.maintenance.start()

    async def cog_unload(self):
        for view in self.persistent_views:
            view.stop()
        task = self.maintenance.get_task()
        self.maintenance.cancel()
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task

    @tasks.loop(seconds=30)
    async def maintenance(self):
        try:
            await self.service.sweep()
            if now_seconds() >= self.next_entry_refresh:
                self.next_entry_refresh = now_seconds() + 300
                await self.refresh_entry_panels()
        except Exception as error:
            log_error(log, "Nie udało się przetworzyć zgłoszeń", error)

    @maintenance.before_loop
    async def before_maintenance(self):
        await self.bot.wait_until_ready()

    async def refresh_entry_panels(self):
        """Upgrade registered public panels without asking users to restart Discord."""
        rows = self.bot.db.execute("SELECT * FROM ticket_panels").fetchall()
        for row in rows:
            guild = self.bot.get_guild(row["guild_id"])
            if guild is None:
                continue
            categories = self.service.store.categories(guild.id)
            if not categories:
                continue
            try:
                async with asyncio.timeout(10):
                    channel = self.bot.get_channel(row["channel_id"]) or await self.bot.fetch_channel(row["channel_id"])
                    if getattr(getattr(channel, "guild", None), "id", None) != guild.id:
                        continue
                    message = await channel.fetch_message(row["message_id"])
                    if len(message.components) == 1 and isinstance(message.components[0], discord.ActionRow):
                        children = message.components[0].children
                        if (len(children) == 1 and isinstance(children[0], discord.Button)
                                and children[0].custom_id == "ticket:new" and not children[0].disabled):
                            continue
                    await message.edit(view=TicketPanel(self, categories))
            except discord.NotFound:
                with self.bot.db:
                    self.bot.db.execute("DELETE FROM ticket_panels WHERE message_id=?", (row["message_id"],))
            except (discord.HTTPException, OSError, TimeoutError, aiohttp.ClientError) as error:
                log_error(log, "Nie udało się odświeżyć wejściowego panelu ticketów", error)

    @commands.Cog.listener()
    async def on_message(self, message):
        self.service.on_message(message)

    def current(self, interaction):
        ticket = self.service.store.by_channel(interaction.guild_id, interaction.channel_id)
        if ticket is None or ticket["status"] in {"creating", "deleted", "failed"}:
            raise UserError("Wykonaj tę operację w kanale zgłoszenia.")
        return ticket

    async def run(self, interaction, ticket_id, action, value=None):
        require_module(interaction, "ticket")
        await defer(interaction)
        result = await self.service.manage(interaction, ticket_id, action, value)
        await reply(interaction, f"✅ {result}")

    def render_controls(self, ticket, category):
        state, note, colour = {
            "open": ("🟢 Otwarte", "Opisz sprawę poniżej. Zespół odpowie w tym kanale.", TICKET),
            "closing": ("🟠 Zapis rozmowy", "Trwa zapisywanie transkryptu. Jeśli zapis się nie uda, użyj przycisku **Ponów zapis**.", WARNING),
            "closed": ("⚪ Zamknięte", "Rozmowa została zapisana. W okresie archiwizacji możesz ponownie otworzyć zgłoszenie.", MUTED),
        }.get(ticket["status"], ("⚪ W trakcie", "Przygotowuję zgłoszenie.", MUTED))
        priority = ticket["priority"]
        embed = card("Tickety",
            title=f"🎫 Zgłoszenie #{ticket['number']}",
            description=f"**{state}**\n{note}",
            colour=colour,
        )
        embed.add_field(name="📁 Kategoria", value=discord.utils.escape_markdown(category["label"]))
        embed.add_field(name="📌 Priorytet", value=f"{PRIORITY_ICONS.get(priority, '⚪')} {priority.capitalize()}")
        embed.add_field(name="👤 Zgłaszający", value=f"<@{ticket['author_id']}>")
        embed.add_field(name="🛟 Opiekun", value=f"<@{ticket['assigned_id']}>" if ticket["assigned_id"] else "Oczekuje na przydział")
        embed.set_footer(text="Prywatny kanał zgłoszenia")
        return embed, TicketControls(self, ticket["status"])

    def require_admin(self, interaction):
        if not admin(interaction):
            raise UserError("Do tej operacji potrzebujesz uprawnienia Administrator.")

    def is_support(self, interaction):
        return admin(interaction) or any(
            has_role(interaction, category["role_id"])
            for category in self.service.store.categories(interaction.guild_id)
        )

    def help_text(self, interaction):
        lines = [
            "Kliknij Nowe zgłoszenie w panelu, a potem wybierz temat formularza.",
            command_ref(self.bot, "ticket", "categories"),
        ]
        if self.is_support(interaction):
            lines.append(command_ref(self.bot, "ticket", "stats"))
        if admin(interaction):
            lines.append("**Konfiguracja** · " + command_refs(self.bot, "ticket", "panel", "category", "settings"))
        try:
            ticket = self.current(interaction)
            self.service.authorize(ticket, interaction, owner_ok=True)
        except UserError:
            return "\n".join(lines)
        lines.append("**W zgłoszeniu** · Zamknij lub otwórz ponownie przyciskami w panelu tego ticketu.")
        if admin(interaction) or has_role(interaction, self.service.category(ticket)["role_id"]):
            lines.append("**Zarządzanie** · Panel ticketu pozwala przejąć lub przekazać zgłoszenie, zarządzać osobami, kategorią, priorytetem i usunięciem.")
        return "\n".join(lines)

    async def ask_close(self, interaction, ticket, reason=None):
        self.service.authorize(ticket, interaction, owner_ok=True)
        if not self.bot.intents.message_content:
            raise UserError("Włącz Message Content Intent, aby zapisać transkrypt.")
        if ticket["status"] == "closing":
            return await self.run(interaction, ticket["id"], "close")
        if ticket["status"] != "open":
            raise UserError("To zgłoszenie nie jest otwarte.")
        if reason is None:
            return await interaction.response.send_modal(CloseForm(self, ticket))
        return await self.run(interaction, ticket["id"], "close", reason.strip())

    async def ask_delete(self, interaction, ticket):
        self.service.authorize(ticket, interaction)
        archive = self.service.store.archive(ticket["archive_id"])
        if ticket["status"] != "closed" or not archive or not archive["log_message_id"]:
            raise UserError("Usuń kanał po zamknięciu zgłoszenia i zapisaniu transkryptu.")
        archive_status = ("Okres retencji transkryptu już minął." if archive["purged_at"]
                          else "Transkrypt pozostanie w logach do końca retencji.")
        embed = card("Tickety",
            title=f"⚠️ Usuń kanał zgłoszenia #{ticket['number']}?",
            description=f"Kanał i jego wiadomości zostaną trwale usunięte. {archive_status}",
            colour=WARNING,
        )
        await reply(interaction, embed=embed, view=DeleteConfirmation(self, ticket, interaction.user.id))

    async def ask_option(self, interaction, ticket, action):
        self.service.authorize(ticket, interaction)
        if ticket["status"] != "open":
            raise UserError("Ta operacja jest dostępna dla otwartego zgłoszenia.")
        if action == "category-change":
            options = [discord.SelectOption(label=item["label"], value=item["cat_key"], emoji="📁")
                       for item in self.service.store.categories(ticket["guild_id"]) if item["cat_key"] != ticket["cat_key"]]
            if not options:
                raise UserError("Skonfiguruj drugą kategorię zgłoszeń.")
            item = discord.ui.Select(placeholder="Wybierz kategorię", options=options)
        elif action == "priority":
            item = discord.ui.Select(placeholder="Wybierz priorytet", options=[
                discord.SelectOption(label=value.capitalize(), value=value, emoji=PRIORITY_ICONS[value]) for value in PRIORITIES
            ])
        else:
            item = discord.ui.UserSelect(placeholder="Wybierz osobę")
        await reply(interaction, f"{CONTROL_ICONS[action]} {OPTION_PROMPTS[action]}",
                    view=OptionMenu(self, ticket, action, interaction.user.id, item))

    @ticket.command(name="panel", description="Opublikuj panel prywatnych zgłoszeń")
    async def panel(self, interaction: discord.Interaction, kanal: discord.TextChannel | None = None,
                    tytul: app_commands.Range[str, 1, 80] = "Kontakt z zespołem",
                    opis: app_commands.Range[str, 1, 500] = "Potrzebujesz pomocy? Kliknij Nowe zgłoszenie, wybierz temat i krótko opisz sprawę."):
        self.require_admin(interaction)
        channel = kanal or interaction.channel
        categories = self.service.store.categories(interaction.guild_id)
        if not categories:
            raise UserError("Dodaj co najmniej jedną kategorię przez /ticket category.")
        if not is_text(channel) or not all(
            getattr(channel.permissions_for(interaction.guild.me), key)
            for key in ("view_channel", "send_messages", "embed_links")
        ):
            raise UserError("Wybierz kanał tekstowy, w którym bot może pisać i wysyłać osadzone treści.")
        if not (tytul.strip() and opis.strip()):
            raise UserError("Uzupełnij tytuł i opis panelu.")
        await defer(interaction)
        embed = card("Tickety", title=f"🎫 {tytul.strip()}", description=opis.strip(), colour=TICKET)
        embed.add_field(
            name="🔐 Prywatna rozmowa",
            value="Po wysłaniu formularza otworzy się kanał dla Ciebie i zespołu. Po zamknięciu rozmowa trafi do logów zespołu.",
            inline=False,
        )
        message = await channel.send(embed=embed, view=TicketPanel(self, categories), allowed_mentions=NO_MENTIONS)
        self.service.store.save_panel(interaction.guild_id, channel.id, message.id)
        await reply(interaction, f"✅ Panel zgłoszeń jest dostępny w {channel.mention}.")

    @ticket.command(name="category", description="Utwórz lub zmień kategorię zgłoszeń")
    async def category(self, interaction: discord.Interaction, klucz: app_commands.Range[str, 1, 24],
                       nazwa: app_commands.Range[str, 1, 45], rola: discord.Role, kategoria: discord.CategoryChannel,
                       logi: discord.TextChannel, limit: app_commands.Range[int, 1, 5] = 1,
                       formularz: app_commands.Range[str, 1, 229] = "Opisz swoje zgłoszenie"):
        self.require_admin(interaction)
        key = key_for(klucz)
        questions = [question.strip() for question in formularz.split("|")]
        if len(questions) > 5 or any(not 1 <= len(question) <= 45 for question in questions):
            raise UserError("Podaj od 1 do 5 pytań do 45 znaków. Rozdziel je znakiem |.")
        if not nazwa.strip() or rola.is_default():
            raise UserError("Podaj nazwę kategorii i odrębną rolę supportu.")
        permissions = kategoria.permissions_for(interaction.guild.me)
        if not (permissions.view_channel and permissions.manage_channels and permissions.manage_roles):
            raise UserError("Wybierz kategorię kanałów, w której bot ma dostęp i może zarządzać kanałami oraz uprawnieniami.")
        await defer(interaction)
        await self.service.logs(interaction.guild, logi.id, rola.id)
        self.service.store.save_category(interaction.guild_id, key, nazwa.strip(), rola.id, kategoria.id, logi.id, limit, questions)
        panel = command_ref(self.bot, "ticket", "panel")
        await reply(interaction, f"✅ Zapisano kategorię `{key}`. Użyj {panel}, aby opublikować aktualną listę.")

    @ticket.command(name="categories", description="Wyświetl kategorie zgłoszeń")
    async def categories(self, interaction: discord.Interaction):
        rows = self.service.store.categories(interaction.guild_id)
        content = "\n".join(f"**{discord.utils.escape_markdown(item['label'])}** · `{item['cat_key']}`" for item in rows)
        await reply(interaction, embed=card("Tickety",
            title="📁 Kategorie zgłoszeń",
            description=content or "Zespół nie dodał jeszcze kategorii.",
            colour=TICKET,
        ))

    @ticket.command(name="settings", description="Pokaż lub zmień przypomnienia, archiwizację i retencję")
    async def settings(self, interaction: discord.Interaction,
                       upomnienie_godziny: app_commands.Range[int, 0, 720] = None,
                       auto_zamkniecie_godziny: app_commands.Range[int, 0, 720] = None,
                       archiwum_dni: app_commands.Range[int, 1, 365] = None,
                       retencja_dni: app_commands.Range[int, 1, 365] = None):
        self.require_admin(interaction)
        changes = dict(warn_hours=upomnienie_godziny, auto_close_hours=auto_zamkniecie_godziny,
                       archive_days=archiwum_dni, retention_days=retencja_dni)
        changes = {key: value for key, value in changes.items() if value is not None}
        store = self.service.store
        values = store.save_preferences(interaction.guild_id, changes) if changes else store.preferences(interaction.guild_id)
        embed = card("Tickety", title="✅ Zapisano ustawienia zgłoszeń" if changes else "⚙️ Ustawienia zgłoszeń",
                              colour=SUCCESS if changes else TICKET)
        warn, close = values["warn_hours"], values["auto_close_hours"]
        embed.add_field(name="🔔 Przypomnienie", value=f"Po **{warn} godz.** bezczynności" if warn else "Wyłączone")
        embed.add_field(name="🔒 Automatyczne zamknięcie",
                        value=f"Po **{close} godz.** od wysłanego przypomnienia" if close else "Wyłączone")
        embed.add_field(name="🔓 Ponowne otwarcie", value=f"Przez **{values['archive_days']} dni**")
        embed.add_field(name="📁 Retencja transkryptów", value=f"**{values['retention_days']} dni** dla nowych zapisów")
        await reply(interaction, embed=embed)

    @ticket.command(name="stats", description="Pokaż liczbę zgłoszeń i czas pierwszej odpowiedzi supportu")
    async def stats(self, interaction: discord.Interaction):
        if not self.is_support(interaction):
            raise UserError("Statystyki są dostępne dla supportu i administratorów.")
        stats = self.service.store.stats(interaction.guild_id)
        seconds = stats["average_seconds"]
        average = "brak danych" if seconds is None else f"{round(seconds / 60)} min"
        embed = card("Tickety", title="📊 Statystyki zgłoszeń", colour=TICKET)
        embed.add_field(name="🟢 Otwarte", value=str(stats["open"]))
        embed.add_field(name="⚪ Zamknięte", value=str(stats["closed"]))
        embed.add_field(name="⏱️ Średni czas pierwszej odpowiedzi", value=average, inline=False)
        await reply(interaction, embed=embed)

    @ticket.command(name="claim", description="Przejmij to zgłoszenie")
    async def claim(self, interaction: discord.Interaction):
        await self.run(interaction, self.current(interaction)["id"], "claim")

    @ticket.command(name="transfer", description="Przekaż zgłoszenie osobie z supportu")
    async def transfer(self, interaction: discord.Interaction, osoba: discord.Member):
        await self.run(interaction, self.current(interaction)["id"], "transfer", osoba.id)

    @ticket.command(name="add", description="Dodaj uczestnika do zgłoszenia")
    async def add(self, interaction: discord.Interaction, osoba: discord.Member):
        await self.run(interaction, self.current(interaction)["id"], "add", osoba.id)

    @ticket.command(name="remove", description="Usuń dodatkowego uczestnika")
    async def remove(self, interaction: discord.Interaction, osoba: discord.User):
        await self.run(interaction, self.current(interaction)["id"], "remove", osoba.id)

    @ticket.command(name="category-change", description="Przenieś zgłoszenie do innej kategorii")
    async def category_change(self, interaction: discord.Interaction, klucz: app_commands.Range[str, 1, 24]):
        await self.run(interaction, self.current(interaction)["id"], "category-change", key_for(klucz))

    @ticket.command(name="priority", description="Zmień priorytet zgłoszenia")
    @app_commands.choices(poziom=[app_commands.Choice(name=value, value=value) for value in PRIORITIES])
    async def priority(self, interaction: discord.Interaction, poziom: str):
        await self.run(interaction, self.current(interaction)["id"], "priority", poziom)

    @ticket.command(name="close", description="Zamknij zgłoszenie i zapisz transkrypt")
    async def close(self, interaction: discord.Interaction, powod: app_commands.Range[str, 1, 500] = None):
        await self.ask_close(interaction, self.current(interaction), powod)

    @ticket.command(name="reopen", description="Otwórz zgłoszenie ponownie w okresie archiwizacji")
    async def reopen(self, interaction: discord.Interaction):
        await self.run(interaction, self.current(interaction)["id"], "reopen")

    @ticket.command(name="delete", description="Poproś o potwierdzenie usunięcia kanału")
    async def delete(self, interaction: discord.Interaction):
        await self.ask_delete(interaction, self.current(interaction))


async def setup(bot):
    await bot.add_cog(Tickets(bot))
