"""Join-to-create channels and administrator configuration."""
import asyncio
import logging
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.common import UserError, admin, defer, log_error, reply
from utils.style import ACCENT, SUCCESS, card
from .temp_voice_service import TempVoiceService
from .temp_voice_ui import NO_MENTIONS, RoomPanel, room_embed


log = logging.getLogger("discordbot.tempvoice")
NETWORK_ERRORS = (discord.HTTPException, OSError, TimeoutError)


def settings_embed(settings, *, changed=False):
    settings = settings or {}
    enabled = bool(settings.get("enabled"))
    hub = settings.get("hub_id")
    category = settings.get("category_id")
    limit = settings.get("limit", settings.get("default_limit", settings.get("user_limit", 0)))
    private = settings.get("private", settings.get("default_private", False))
    embed = card("Kanały głosowe", title="✅ Zapisano tworzenie kanałów" if changed else "🔊 Kanały tworzone po dołączeniu",
                          description="Wejście na wskazany kanał utworzy własny pokój i panel w czacie kanału głosowego.",
                          colour=SUCCESS if changed else ACCENT)
    embed.add_field(name="Stan", value="🟢 Włączone" if enabled else "⚪ Wyłączone")
    embed.add_field(name="🚪 Kanał wejściowy", value=f"<#{hub}>" if hub else "Wybierz w opcji `kanal`.")
    embed.add_field(name="📁 Kategoria pokoi", value=f"<#{category}>" if category else "Bez kategorii")
    embed.add_field(name="👥 Domyślny limit", value=str(limit) if limit else "Bez limitu")
    embed.add_field(name="🔐 Domyślny dostęp", value="Tylko zaproszeni" if private else "Zgodnie z kategorią")
    embed.set_footer(text="Wyłączenie zatrzymuje tworzenie nowych pokoi • istniejące nadal działają i są sprzątane")
    return embed


class TempVoice(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.service = TempVoiceService(bot)
        self.service.publish_panel = self.publish_panel
        self.persistent = RoomPanel(self)
        self.publish_locks = WeakValueDictionary()
        self.closing = False

    async def cog_load(self):
        self.bot.add_view(self.persistent)
        self.recover.start()

    async def cog_unload(self):
        self.closing = True
        running = self.recover.get_task()
        self.recover.cancel()
        if running:
            await asyncio.gather(running, return_exceptions=True)
        self.persistent.stop()
        await self.service.close()

    async def publish_panel(self, channel, room):
        """Publish on the voice channel itself, never on a separate text channel."""
        if self.closing:
            return None
        lock = self.publish_locks.setdefault(channel.id, asyncio.Lock())
        async with lock:
            current = self.service.store.room(channel.id)
            if current is None:
                return None
            room = current
            message = None
            if room.get("panel_id"):
                try:
                    message = await channel.fetch_message(room["panel_id"])
                except discord.NotFound:
                    pass
            if message is None:
                marker = f"tempvoice:{channel.id}"
                async for previous in channel.history(limit=30):
                    if previous.author.id != self.bot.user.id:
                        continue
                    if any((embed.footer.text or "").endswith(marker) for embed in previous.embeds):
                        message = previous
                        break
            view = RoomPanel(self, room)
            try:
                async with asyncio.timeout(12):
                    if message is None:
                        message = await channel.send(embed=room_embed(channel, room), view=view, allowed_mentions=NO_MENTIONS)
                    else:
                        await message.edit(embed=room_embed(channel, room), view=view, allowed_mentions=NO_MENTIONS)
                self.service.store.set_panel(channel.id, message.id)
                return message
            except BaseException:
                view.stop()
                raise

    @tasks.loop(seconds=60)
    async def recover(self):
        try:
            await self.service.recover()
        except Exception as error:
            log_error(log, "Nie udało się odtworzyć paneli kanałów głosowych", error)

    @recover.before_loop
    async def before_recover(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if not self.closing:
            try:
                await self.service.handle_voice(member, before, after)
            except Exception as error:
                log_error(log, "Błąd obsługi tymczasowego kanału głosowego", error)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        if not self.closing:
            try:
                await self.service.handle_channel_delete(channel)
            except Exception as error:
                log_error(log, "Nie udało się rozliczyć usunięcia kanału głosowego", error)

    @app_commands.command(name="voice", description="Ustaw kanał wejściowy tworzący własne pokoje głosowe")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(kanal="Kanał głosowy dołącz, aby utworzyć", kategoria="Kategoria nowych pokoi",
                           wlaczone="Włącz lub wyłącz tworzenie nowych pokoi", limit="Domyślny limit osób, 0 bez limitu",
                           prywatny="Nowe pokoje zamknięte dla osób bez zaproszenia")
    async def configure(self, interaction: discord.Interaction, kanal: discord.VoiceChannel | None = None,
                        kategoria: discord.CategoryChannel | None = None, wlaczone: bool | None = None,
                        limit: app_commands.Range[int, 0, 99] | None = None, prywatny: bool | None = None):
        if not admin(interaction):
            raise UserError("Konfigurację kanałów głosowych zmienia administrator serwera.")
        await defer(interaction)
        previous = self.service.store.settings(interaction.guild_id) or {}
        changed = any(value is not None for value in (kanal, kategoria, wlaczone, limit, prywatny))
        if not changed:
            return await reply(interaction, embed=settings_embed(previous))
        hub = kanal or interaction.guild.get_channel(previous.get("hub_id"))
        if kategoria is not None:
            category = kategoria
        elif kanal is not None:
            category = kanal.category
        else:
            category = interaction.guild.get_channel(previous.get("category_id")) if previous.get("category_id") else getattr(hub, "category", None)
        enabled = wlaczone if wlaczone is not None else (True if kanal is not None else bool(previous.get("enabled")))
        old_limit = previous.get("limit", previous.get("default_limit", previous.get("user_limit", 0)))
        old_private = previous.get("private", previous.get("default_private", False))
        settings = await self.service.configure(interaction.guild, hub, category=category, enabled=enabled,
                                                limit=old_limit if limit is None else limit,
                                                private=old_private if prywatny is None else prywatny)
        await reply(interaction, embed=settings_embed(settings, changed=True))


async def setup(bot):
    await bot.add_cog(TempVoice(bot))
