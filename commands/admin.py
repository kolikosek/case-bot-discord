import discord
from discord import app_commands
from discord.ext import commands

from utils.common import UserError, admin, defer, reply
from utils.style import ACCENT, SUCCESS, command_ref, card
from .help_menu import HelpView


def settings_embed(bot, settings, message_content, *, changed=False):
    def status(key):
        return "🟢 Włączony" if settings[key] else "⚪ Wyłączony"

    def role(key, fallback):
        return f"<@&{settings[key]}>" if settings[key] else fallback

    embed = card("Administracja",
        title="✅ Zapisano ustawienia" if changed else "⚙️ Ustawienia serwera",
        description="Ustawienia dotyczą tego serwera. Moduły włączysz przez `/config setup`.",
        colour=SUCCESS if changed else ACCENT,
    )
    embed.add_field(name="🎁 Giveawaye", value=(
        f"{status('giveaways_enabled')}\n"
        f"**Organizatorzy** · {role('giveaway_role_id', 'administratorzy')}"
    ), inline=True)
    embed.add_field(name="🪙 Ekonomia", value=status("economy_enabled"), inline=True)
    embed.add_field(name="📦 Skrzynki i bitwy", value=status("cases_enabled"), inline=True)
    embed.add_field(name="🎫 Tickety", value=status("tickets_enabled"), inline=True)
    if settings["tickets_enabled"]:
        category = command_ref(bot, "ticket", "category")
        panel = command_ref(bot, "ticket", "panel")
        embed.add_field(name="📌 Panel zgłoszeń", value=f"Dodaj kategorię przez {category}, a potem użyj {panel}.",
                        inline=False)
        if not message_content:
            embed.add_field(name="⚠️ Transkrypty", value="Włącz **Message Content Intent**, aby zapisywać rozmowy.",
                            inline=False)
    return embed


class Administration(commands.Cog):
    config = app_commands.Group(name="config", description="Sprawdź ustawienia bota.", guild_only=True,
                                default_permissions=discord.Permissions(administrator=True))

    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="setup", description="Włącz moduły i ustaw role na tym serwerze.")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(giveawaye="Włącz giveawaye", tickety="Włącz tickety",
                           ekonomia="Włącz ekonomię serwerową", skrzynki="Włącz skrzynki i bitwy",
                           organizator="Rola organizatora", usun_organizatora="Usuń przypisaną rolę organizatora")
    async def setup_server(self, interaction: discord.Interaction, giveawaye: bool | None = None,
                           tickety: bool | None = None, ekonomia: bool | None = None,
                           skrzynki: bool | None = None, organizator: discord.Role | None = None,
                           usun_organizatora: bool = False):
        if not admin(interaction):
            raise UserError("Ta komenda wymaga uprawnienia Administrator.")
        changes = {key: value for key, value in {
            "giveaways_enabled": giveawaye, "tickets_enabled": tickety,
            "economy_enabled": ekonomia, "cases_enabled": skrzynki,
        }.items() if value is not None}
        for key, role, remove in (("giveaway_role_id", organizator, usun_organizatora),):
            if role and (remove or role.is_default()):
                raise UserError("Wybierz osobną rolę albo usuń jej przypisanie.")
            if role or remove:
                changes[key] = role.id if role else None
        if changes:
            await defer(interaction)
            settings = self.bot.save_settings(interaction.guild_id, changes)
            if skrzynki is False:
                battles = self.bot.get_cog("Battles")
                if battles:
                    await battles.cancel_guild(interaction.guild_id, interaction.user.id, str(interaction.id))
        else:
            settings = self.bot.settings(interaction.guild_id)
        await reply(interaction, embed=settings_embed(
            self.bot, settings, self.bot.intents.message_content, changed=bool(changes),
        ))

    @config.command(name="show", description="Pokaż włączone moduły i przypisane role.")
    async def show_config(self, interaction: discord.Interaction):
        if not admin(interaction):
            raise UserError("Ta komenda wymaga uprawnienia Administrator.")
        embed = settings_embed(
            self.bot, self.bot.settings(interaction.guild_id), self.bot.intents.message_content,
        )
        logs = self.bot.get_cog("ServerLogs")
        channel_id, enabled = logs.settings(interaction.guild_id)
        status = f"🟢 Włączone · <#{channel_id}>" if enabled else "⚪ Wyłączone"
        embed.add_field(name="📋 Logi serwera", value=f"{status} · {command_ref(self.bot, 'config', 'logs')}", inline=False)
        voice = self.bot.get_cog("TempVoice")
        if voice:
            settings = voice.service.store.settings(interaction.guild_id)
            state = f"🟢 Włączone · <#{settings['hub_id']}>" if settings["enabled"] else "⚪ Wyłączone"
            embed.add_field(name="🔊 Kanały tymczasowe", value=f"{state} · {command_ref(self.bot, 'config', 'voice')}", inline=False)
        reputation = self.bot.get_cog("Reputation")
        if reputation:
            settings = reputation.store.settings(interaction.guild_id)
            state = f"🟢 Włączone · <#{settings['channel_id']}>" if settings["enabled"] else "⚪ Wyłączone"
            embed.add_field(name="➕➖ Plusy i minusy", value=f"{state} · {command_ref(self.bot, 'config', 'oceny')}", inline=False)
        discipline = self.bot.get_cog("Discipline")
        if discipline:
            settings = discipline.store.settings(interaction.guild_id)
            state = "🟢 Włączone" if settings["enabled"] else "⚪ Wymagają konfiguracji"
            embed.add_field(name="📣 Odczyty i rangi", value=f"{state} · {command_ref(self.bot, 'config', 'odczyt')}", inline=False)
        verification = self.bot.get_cog("Verification")
        if verification:
            config = verification.settings(interaction.guild_id)
            if config is None:
                state = "⚪ Wymaga konfiguracji"
            elif config["enabled"]:
                state = f"🟢 Włączona · <#{config['channel_id']}> · <@&{config['role_id']}>"
            else:
                state = "⚪ Wyłączona"
            embed.add_field(name="🔐 Weryfikacja", value=f"{state} · {command_ref(self.bot, 'config', 'weryfikacja')}", inline=False)
        embed.set_footer(text="W /help znajdziesz opis i pola każdej komendy")
        await reply(interaction, embed=embed)

    @config.command(name="logs", description="Ustaw prywatny kanał logów aktywności i moderacji.")
    @app_commands.describe(kanal="Prywatny kanał tekstowy administracji", wlaczone="Włącz albo wyłącz logi")
    async def configure_logs(self, interaction: discord.Interaction, kanal: discord.TextChannel | None = None,
                             wlaczone: bool | None = None):
        if not admin(interaction):
            raise UserError("Ta komenda wymaga uprawnienia Administrator.")
        logs = self.bot.get_cog("ServerLogs")
        logs.configure(interaction.guild, kanal, wlaczone)
        await reply(interaction, embed=logs.status_embed(
            interaction.guild, changed=kanal is not None or wlaczone is not None,
        ))

    @app_commands.command(name="help", description="Wybierz komendę i zobacz, jak jej używać.")
    @app_commands.guild_only()
    async def help(self, interaction: discord.Interaction):
        view = HelpView(self.bot, interaction)
        await reply(interaction, embed=view.embed(), view=view)


async def setup(bot):
    await bot.add_cog(Administration(bot))
