import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from utils.common import SafeView, UserError, admin, defer, has_role, migrate, reply
from utils.style import ACCENT, MUTED, SUCCESS, card


DEFAULT_TITLE = "🔐 Weryfikacja"
DEFAULT_DESCRIPTION = "Kliknij przycisk poniżej, aby otrzymać rolę zweryfikowanego członka."
DEFAULT_BUTTON = "Zweryfikuj się"
PRIVILEGED = discord.Permissions(
    administrator=True, manage_guild=True, manage_roles=True, manage_channels=True,
    manage_webhooks=True, manage_messages=True, manage_threads=True, manage_nicknames=True,
    manage_events=True, manage_expressions=True, view_audit_log=True, kick_members=True,
    ban_members=True, moderate_members=True, mute_members=True, deafen_members=True,
    move_members=True, mention_everyone=True,
)


def validate_role(guild, role, *, actor=None):
    if role is None or role.guild.id != guild.id or role.is_default() or role.managed:
        raise UserError("Wybierz zwykłą rolę z tego serwera, inną niż @everyone lub rola integracji.")
    if role.permissions.value & PRIVILEGED.value:
        raise UserError("Rola weryfikacji nie może mieć uprawnień administracyjnych ani moderacyjnych.")
    if guild.me is None or not guild.me.guild_permissions.manage_roles:
        raise UserError("Bot potrzebuje uprawnienia Zarządzanie rolami.")
    if role >= guild.me.top_role:
        raise UserError("Przenieś rolę bota wyżej niż rolę weryfikacji.")
    if actor is not None and actor.id != guild.owner_id and role >= actor.top_role:
        raise UserError("Wybierz rolę poniżej swojej najwyższej roli.")


class VerificationView(SafeView):
    def __init__(self, cog, label=DEFAULT_BUTTON):
        super().__init__(timeout=None)
        self.cog = cog
        self.verify_button.label = label

    @discord.ui.button(label=DEFAULT_BUTTON, emoji="✅", style=discord.ButtonStyle.success,
                       custom_id="verification:grant:v1")
    async def verify_button(self, interaction, button):
        await self.cog.verify(interaction)


class Verification(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.locks = {}
        self.view = VerificationView(self)
        migrate(bot.db, "verification", 1, """
            CREATE TABLE verification_settings (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                role_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                button_label TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1))
            );
        """)

    async def cog_load(self):
        self.bot.add_view(self.view)

    async def cog_unload(self):
        self.view.stop()

    def settings(self, guild_id):
        return self.bot.db.execute("SELECT * FROM verification_settings WHERE guild_id = ?", (guild_id,)).fetchone()

    async def show_settings(self, interaction):
        guild = interaction.guild
        settings = self.settings(guild.id)
        embed = card("Weryfikacja", title="🔐 Panel weryfikacji", colour=ACCENT)
        if settings is None:
            embed.description = "Wybierz kanał i rolę w komendzie `/config weryfikacja`, aby opublikować panel."
            await reply(interaction, embed=embed)
            return
        enabled = bool(settings["enabled"])
        embed.colour = SUCCESS if enabled else MUTED
        embed.add_field(name="Stan", value="🟢 Włączony" if enabled else "⚪ Wstrzymany")
        channel = guild.get_channel(settings["channel_id"])
        role = guild.get_role(settings["role_id"])
        embed.add_field(name="Kanał", value=f"<#{channel.id}>" if channel else "⚠️ Kanał niedostępny")
        embed.add_field(name="Nadawana rola", value=f"<@&{role.id}>" if role else "⚠️ Brak roli")
        if enabled:
            try:
                validate_role(guild, role)
            except UserError as error:
                embed.add_field(name="Sprawdź konfigurację", value=str(error), inline=False)
        view = None
        if channel:
            view = discord.ui.View()
            url = f"https://discord.com/channels/{guild.id}/{channel.id}/{settings['message_id']}"
            view.add_item(discord.ui.Button(label="Otwórz panel weryfikacji", url=url))
        await reply(interaction, embed=embed, view=view)

    async def verify(self, interaction):
        guild = interaction.guild
        member = interaction.user
        if guild is None or interaction.message is None or getattr(member, "bot", False):
            raise UserError("Weryfikacja jest dostępna dla członków serwera z panelu weryfikacji.")
        if getattr(member, "pending", False):
            raise UserError("Najpierw zaakceptuj zasady serwera w Discordzie, a potem kliknij ponownie.")
        await defer(interaction)
        async with self.locks.setdefault(guild.id, asyncio.Lock()):
            settings = self.settings(guild.id)
            if (settings is None or not settings["enabled"] or settings["channel_id"] != interaction.channel_id
                    or settings["message_id"] != interaction.message.id):
                raise UserError("Ten panel weryfikacji jest nieaktywny. Użyj aktualnego panelu serwera.")
            role = guild.get_role(settings["role_id"])
            validate_role(guild, role)
            already_verified = has_role(interaction, role.id)
            if not already_verified:
                try:
                    await member.add_roles(role, reason="Weryfikacja z panelu serwera")
                except discord.Forbidden as error:
                    raise UserError("Discord odmówił nadania roli. Poproś administrację o sprawdzenie uprawnień bota.") from error
        embed = card("Weryfikacja", title="✅ Masz już dostęp" if already_verified else "✅ Weryfikacja ukończona",
                              description=f"Twoja rola weryfikacji: <@&{role.id}>.", colour=SUCCESS)
        community = self.bot.get_cog("Community")
        await reply(interaction, embed=embed, view=community.after_verification_view(interaction) if community else None)

    @app_commands.command(name="weryfikacja", description="Ustaw lub wyłącz panel weryfikacji nadający rolę")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(kanal="Kanał tekstowy dla panelu", rola="Rola nadawana po kliknięciu",
                           tytul="Tytuł wiadomości", opis="Treść wiadomości", przycisk="Napis na przycisku",
                           wlaczone="Włącz i opublikuj panel ponownie albo wyłącz weryfikację")
    async def configure(self, interaction: discord.Interaction, kanal: discord.TextChannel | None = None,
                        rola: discord.Role | None = None, tytul: app_commands.Range[str, 1, 100] | None = None,
                        opis: app_commands.Range[str, 1, 1000] | None = None,
                        przycisk: app_commands.Range[str, 1, 80] | None = None, wlaczone: bool | None = None):
        guild = interaction.guild
        if guild is None or not admin(interaction):
            raise UserError("Panelem weryfikacji zarządza administrator serwera.")
        changed = any(value is not None for value in (kanal, rola, tytul, opis, przycisk))
        if not changed and wlaczone is None:
            await self.show_settings(interaction)
            return
        if wlaczone is False and changed:
            raise UserError("Aby wyłączyć weryfikację, podaj samo `wlaczone:false`.")
        await defer(interaction)
        async with self.locks.setdefault(guild.id, asyncio.Lock()):
            if wlaczone is False:
                with self.bot.db:
                    self.bot.db.execute("UPDATE verification_settings SET enabled = 0 WHERE guild_id = ?", (guild.id,))
                result = "⏸️ Weryfikacja została wyłączona. Użyj `wlaczone:true`, aby ponownie opublikować panel."
            else:
                result = await self.publish(interaction, kanal, rola, tytul, opis, przycisk)
        await reply(interaction, result)

    async def publish(self, interaction, channel, role, title, description, label):
        guild = interaction.guild
        settings = self.settings(guild.id)
        if settings is not None:
            channel = channel or guild.get_channel(settings["channel_id"])
            role = role or guild.get_role(settings["role_id"])
        if channel is None or channel.guild.id != guild.id:
            raise UserError("Wybierz kanał tekstowy do opublikowania panelu.")
        validate_role(guild, role, actor=interaction.user)
        permissions = channel.permissions_for(guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
            raise UserError("Bot musi widzieć kanał, wysyłać w nim wiadomości i osadzać linki.")

        values = []
        for key, supplied, default, limit in (
            ("title", title, DEFAULT_TITLE, 100), ("description", description, DEFAULT_DESCRIPTION, 1000),
            ("button_label", label, DEFAULT_BUTTON, 80),
        ):
            value = supplied.strip() if supplied is not None else settings[key] if settings is not None else default
            if not 1 <= len(value) <= limit:
                raise UserError("Tytuł, opis i napis przycisku muszą mieścić się w limitach komendy.")
            values.append(value)
        title, description, label = values
        panel = VerificationView(self, label)
        try:
            message = await channel.send(embed=card("Weryfikacja", title=title, description=description, colour=ACCENT),
                                         view=panel, allowed_mentions=discord.AllowedMentions.none())
            with self.bot.db:
                self.bot.db.execute("""INSERT INTO verification_settings
                    (guild_id, channel_id, role_id, message_id, title, description, button_label, enabled)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, role_id=excluded.role_id,
                    message_id=excluded.message_id, title=excluded.title, description=excluded.description,
                    button_label=excluded.button_label, enabled=1
                """, (guild.id, channel.id, role.id, message.id, title, description, label))
        finally:
            # The globally registered view handles clicks on all published panels.
            panel.stop()
        return f"✅ Opublikowano panel w <#{channel.id}>. Przycisk nadaje rolę <@&{role.id}>."


async def setup(bot):
    await bot.add_cog(Verification(bot))
