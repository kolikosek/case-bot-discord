"""Administrator commands and an owned role-configuration wizard."""
import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from utils.common import SafeView, UserError, admin, defer, reply
from utils.style import ACCENT, SUCCESS, card


SLOTS = (
    ("warn_roles", 0, "Warn 1/3"), ("warn_roles", 1, "Warn 2/3"),
    ("minus_roles", 0, "Minus 1/3"), ("minus_roles", 1, "Minus 2/3"),
    ("plus_roles", 0, "Plus 1/3"), ("plus_roles", 1, "Plus 2/3"),
)


def require_admin(interaction):
    if interaction.guild_id is None or not admin(interaction):
        raise UserError("Potwierdzeniami ogłoszeń i rangami zarządza administrator serwera.")


def manageable(guild, actor, role):
    return (role is not None and not role.is_default() and not role.managed
            and not role.permissions.administrator and guild.me is not None
            and role < guild.me.top_role and (actor.id == guild.owner_id or role < actor.top_role))


def config_embed(view, *, saved=False):
    embed = card("Ogłoszenia", title="✅ Zapisano rangi i zasady" if saved else "📣 Potwierdzanie ogłoszeń i rangi",
                          description=("**3 warny → 1 minus · 3 minusy → degradacja**\n"
                                       "Plus usuwa najpierw jeden aktywny minus. Bez minusów nalicza się jako plus; **3 plusy → awans**.\n\n"
                                       "Przygotuj role postępu, wybierz drabinkę rang i zapisz ustawienia. "
                                       "Bot zmienia wyłącznie role wskazane tutaj."), colour=SUCCESS if saved else ACCENT)
    for key, title in (("warn_roles", "⚠️ Warny"), ("minus_roles", "➖ Minusy"), ("plus_roles", "➕ Plusy")):
        values = view.draft[key]
        embed.add_field(name=title, value="\n".join(f"{index + 1}/3 · <@&{value}>" if value else f"{index + 1}/3 · wybierz rolę"
                                                     for index, value in enumerate(values)))
    ranks = view.draft["rank_roles"]
    embed.add_field(name="🪜 Drabinka: od najwyższej do najniższej", value=(
        " → ".join(f"<@&{value}>" for value in ranks) if ranks else
        "Wybierz co najmniej dwie rangi. Kolejność wynika z ich pozycji na serwerze."), inline=False)
    embed.add_field(name="Stan zapisu", value="🟢 Włączony" if view.enabled else "⚪ Wyłączony", inline=False)
    members = bool(getattr(getattr(view.bot, "intents", None), "members", False))
    embed.add_field(name="👥 Pobieranie członków", value="🟢 Server Members Intent włączony w konfiguracji bota" if members else
                    "⚠️ Włącz Server Members Intent w Developer Portal i `DISCORD_MEMBERS_INTENT=true`, potem zrestartuj bota.", inline=False)
    embed.add_field(name="📌 Ważne", value=(
        "Rola bota musi być powyżej wszystkich wybranych ról. Drabinka nie może zawierać rang z uprawnieniem Administrator. "
        "Każdy oceniany członek powinien mieć rangę z drabinki. Na jej końcu bot zgłasza brak dalszej rangi zamiast odbierać pozostałe role.\n"
        "Ogłoszenia: `/odczyt start` · kanał ocen: `/config oceny` · ręczna ocena: `/ocena`."), inline=False)
    embed.set_footer(text="Zmiany wyboru są szkicem aż do Zapisz i włącz • stare sumy ocen pozostają historią")
    return embed


class AdminView(SafeView):
    def __init__(self, guild_id, owner_id, *, timeout=600):
        super().__init__(timeout=timeout)
        self.guild_id, self.owner_id = guild_id, owner_id

    def check(self, interaction):
        require_admin(interaction)
        if interaction.guild_id != self.guild_id or interaction.user.id != self.owner_id:
            raise UserError("Ten panel konfiguracji należy do innego administratora lub serwera.")

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        self.check(interaction)
        return True


class SlotSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="Zmień istniejącą rolę postępu", row=2, options=[
            discord.SelectOption(label=label, value=str(index)) for index, (_, _, label) in enumerate(SLOTS)])

    async def callback(self, interaction):
        parent = self.view
        parent.check(interaction)
        await reply(interaction, f"Wybierz rolę **{SLOTS[int(self.values[0])][2]}**:",
                    view=RolePickerView(parent, slot=int(self.values[0])))


class RolePicker(discord.ui.RoleSelect):
    def __init__(self, *, ladder=False):
        super().__init__(placeholder="Wybierz rangi drabinki" if ladder else "Wybierz rolę postępu",
                         min_values=2 if ladder else 1, max_values=25 if ladder else 1)

    async def callback(self, interaction):
        view = self.view
        parent = view.parent
        parent.check(interaction)
        if parent.is_finished():
            raise UserError("Panel konfiguracji wygasł. Otwórz ponownie `/config odczyt`.")
        if parent.busy:
            raise UserError("Trwa zapisywanie tego panelu. Zaczekaj chwilę.")
        roles = list(self.values)
        if any(not manageable(interaction.guild, interaction.user, role) for role in roles):
            raise UserError("Wybierz zwykłe role bez Administratora, poniżej roli bota oraz swojej najwyższej rangi.")
        if view.slot is None:
            parent.draft["rank_roles"] = [role.id for role in sorted(roles, reverse=True)]
        else:
            key, index, _ = SLOTS[view.slot]
            parent.draft[key][index] = roles[0].id
        await reply(interaction, embed=config_embed(parent), view=parent)
        view.stop()


class RolePickerView(AdminView):
    def __init__(self, parent, *, slot=None):
        super().__init__(parent.guild_id, parent.owner_id, timeout=300)
        self.parent, self.slot = parent, slot
        self.add_item(RolePicker(ladder=slot is None))


class ReadSettingsView(AdminView):
    def __init__(self, bot, guild_id, owner_id):
        super().__init__(guild_id, owner_id)
        self.bot = bot
        settings = self.engine.store.settings(guild_id)
        self.enabled, self.busy = settings.get("enabled", False), False
        self.draft = {key: (list(settings.get(key, [])) + [None, None])[:2]
                      for key in ("warn_roles", "minus_roles", "plus_roles")}
        self.draft["rank_roles"] = list(settings.get("rank_roles", []))
        self.add_item(SlotSelect())

    @property
    def engine(self):
        cog = self.bot.get_cog("Discipline")
        if cog is None:
            raise UserError("Moduł rang jest chwilowo niedostępny.")
        return cog

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        if self.busy:
            raise UserError("Trwa przygotowanie lub zapis ról. Zaczekaj chwilę.")
        return True

    @discord.ui.button(label="Przygotuj role postępu", emoji="🛠️", style=discord.ButtonStyle.primary, row=0)
    async def prepare(self, interaction, button):
        self.check(interaction)
        guild = interaction.guild
        if guild.me is None or not guild.me.guild_permissions.manage_roles:
            raise UserError("Bot potrzebuje uprawnienia Zarządzanie rolami.")
        if self.busy:
            raise UserError("Role są już przygotowywane.")
        self.busy = True
        try:
            await defer(interaction)
            front = self.bot.get_cog("ReadConfirmations")
            if front is None:
                raise UserError("Panel konfiguracji jest przeładowywany. Otwórz go ponownie.")
            async with front.role_setup_locks.setdefault(guild.id, asyncio.Lock()):
                async with asyncio.timeout(15):
                    roles = await guild.fetch_roles()
                for key, index, label in SLOTS:
                    configured = next((role for role in roles if role.id == self.draft[key][index]), None)
                    if configured is not None and manageable(guild, interaction.user, configured):
                        continue
                    matches = [role for role in roles if role.name == label and manageable(guild, interaction.user, role)]
                    if len(matches) > 1:
                        raise UserError(f"Jest kilka dostępnych ról „{label}”. Wskaż właściwą przez listę zmiany roli postępu.")
                    role = matches[0] if matches else None
                    if role is None:
                        async with asyncio.timeout(12):
                            role = await guild.create_role(name=label, permissions=discord.Permissions.none(),
                                                           hoist=False, mentionable=False,
                                                           reason="Konfiguracja rang za ogłoszenia i oceny")
                        roles.append(role)
                    self.draft[key][index] = role.id
            await reply(interaction, embed=config_embed(self), view=self)
        finally:
            self.busy = False

    @discord.ui.button(label="Wybierz drabinkę rang", emoji="🪜", style=discord.ButtonStyle.secondary, row=0)
    async def ladder(self, interaction, button):
        self.check(interaction)
        await reply(interaction, "Wybierz od 2 do 25 rang. Bot uporządkuje je według pozycji na serwerze, od najwyższej do najniższej.",
                    view=RolePickerView(self))

    @discord.ui.button(label="Zapisz i włącz", emoji="✅", style=discord.ButtonStyle.success, row=1)
    async def save(self, interaction, button):
        self.check(interaction)
        if self.busy:
            raise UserError("Trwa już zapis ustawień.")
        self.busy = True
        try:
            await defer(interaction)
            await self.engine.configure(interaction.guild, interaction.user, **self.draft, enabled=True)
            self.enabled = True
            await reply(interaction, embed=config_embed(self, saved=True), view=self)
        finally:
            self.busy = False

    @discord.ui.button(label="Wyłącz automatyczne rangi", emoji="⏸️", style=discord.ButtonStyle.secondary, row=1)
    async def disable(self, interaction, button):
        self.check(interaction)
        if self.busy:
            raise UserError("Trwa już zapis ustawień.")
        self.busy = True
        try:
            await defer(interaction)
            settings = self.engine.store.settings(self.guild_id)
            await self.engine.configure(interaction.guild, interaction.user,
                                        **{key: settings.get(key, []) for key in self.draft}, enabled=False)
            self.enabled = False
            await reply(interaction, embed=config_embed(self, saved=True), view=self)
        finally:
            self.busy = False


class ReadConfirmations(commands.Cog):
    reads = app_commands.Group(name="odczyt", description="Potwierdzanie zapoznania się z ogłoszeniem", guild_only=True,
                               default_permissions=discord.Permissions(administrator=True))

    def __init__(self, bot):
        self.bot = bot
        self.role_setup_locks = {}

    def watcher(self):
        cog = self.bot.get_cog("Acknowledgements")
        if cog is None:
            raise UserError("Moduł potwierdzeń ogłoszeń jest chwilowo niedostępny.")
        return cog

    @reads.command(name="start", description="Ustaw reakcję na wiadomość: 24 h, przypomnienie i dodatkowe 2 h")
    @app_commands.describe(wiadomosc="Odnośnik do wiadomości na tym serwerze", kanal="Kanał raportów z oznaczeniami",
                           rola="Opcjonalnie obejmij tylko członków tej roli", emotka="Reakcja potwierdzająca, domyślnie ✅")
    async def start(self, interaction: discord.Interaction, wiadomosc: str, kanal: discord.TextChannel,
                    rola: discord.Role | None = None, emotka: str = "✅"):
        require_admin(interaction)
        await self.watcher().start(interaction, wiadomosc, kanal, role=rola, emoji=emotka)

    @reads.command(name="lista", description="Pokaż śledzone ogłoszenia i ich terminy")
    async def list(self, interaction: discord.Interaction, strona: app_commands.Range[int, 1] = 1):
        require_admin(interaction)
        await self.watcher().show(interaction, page=strona)

    @reads.command(name="sprawdz", description="Sprawdź reakcje od razu i rozpocznij 2-godzinne przypomnienia")
    @app_commands.describe(numer="Numer aktywnego odczytu z /odczyt lista")
    async def check_now(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        require_admin(interaction)
        await self.watcher().check_now(interaction, numer)

    @reads.command(name="anuluj", description="Anuluj śledzenie ogłoszenia i dalsze konsekwencje")
    async def cancel(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        require_admin(interaction)
        await self.watcher().cancel(interaction, numer)

    @app_commands.command(name="odczyt-ustawienia", description="Skonfiguruj role warnów, plusów, minusów i drabinkę rang")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def settings(self, interaction: discord.Interaction):
        require_admin(interaction)
        await defer(interaction)
        view = ReadSettingsView(self.bot, interaction.guild_id, interaction.user.id)
        await reply(interaction, embed=config_embed(view), view=view)


async def setup(bot):
    await bot.add_cog(ReadConfirmations(bot))
