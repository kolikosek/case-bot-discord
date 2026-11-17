import asyncio
import logging
from contextlib import suppress

import discord
from discord.ext import commands

from utils.common import UserError, log_error, migrate
from utils.style import ACCENT, SUCCESS, card

from .audit_activity import ActivityEvents
from .audit_moderation import ModerationEvents


log = logging.getLogger("discordbot.server_logs")


def validate_channel(guild, channel):
    if not isinstance(channel, discord.TextChannel) or channel.type != discord.ChannelType.text or channel.guild.id != guild.id:
        raise UserError("Wybierz prywatny kanał tekstowy na tym serwerze.")
    me = guild.me
    if me is None:
        raise UserError("Nie udało się sprawdzić uprawnień bota na serwerze.")
    permissions = channel.permissions_for(me)
    if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
        raise UserError("Na kanale logów bot potrzebuje uprawnień Wyświetlanie kanału, Wysyłanie wiadomości i Osadzanie linków.")
    if channel.permissions_for(guild.default_role).view_channel:
        raise UserError("Ukryj kanał logów przed rolą @everyone. Może zawierać treść prywatnych wiadomości z kanałów serwera.")
    for target, overwrite in channel.overwrites.items():
        if overwrite.view_channel is not True or target.id == me.id:
            continue
        if isinstance(target, discord.Role) and target.permissions.administrator:
            continue
        raise UserError("W kanałach logów przyznaj widoczność wyłącznie rolom Administrator i bezpośrednio botowi.")
    return channel


class ServerLogs(ModerationEvents, ActivityEvents, commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.queue = asyncio.Queue(maxsize=512)
        self.worker = None
        self.next_warning = 0.0
        migrate(bot.db, "server_logs", 1, """
            CREATE TABLE server_log_settings (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                enabled INTEGER NOT NULL CHECK(enabled IN (0, 1))
            );
        """)

    async def cog_load(self):
        self.worker = asyncio.create_task(self.deliver())

    async def cog_unload(self):
        if self.worker is not None:
            self.worker.cancel()
            with suppress(asyncio.CancelledError):
                await self.worker
            self.worker = None

    def settings(self, guild_id):
        row = self.bot.db.execute(
            "SELECT channel_id, enabled FROM server_log_settings WHERE guild_id=?", (guild_id,),
        ).fetchone()
        return (row["channel_id"], bool(row["enabled"])) if row else (None, False)

    def enabled(self, guild_id):
        return guild_id is not None and self.settings(guild_id)[1]

    def configure(self, guild, channel, enabled):
        previous_id, previous_enabled = self.settings(guild.id)
        channel_id = channel.id if channel else previous_id
        if channel is None and enabled is None:
            return
        active = enabled if enabled is not None else bool(channel) or previous_enabled
        if channel_id is None:
            if active:
                raise UserError("Najpierw wybierz kanał logów w opcji kanał.")
            return
        if channel is not None or active:
            validate_channel(guild, channel or guild.get_channel(channel_id))
        if active and not guild.me.guild_permissions.view_audit_log:
            raise UserError("Nadaj roli bota uprawnienie Wyświetlanie dziennika audytu, aby zapisywać wykonawców moderacji.")
        with self.bot.db:
            self.bot.db.execute("""INSERT INTO server_log_settings VALUES (?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, enabled=excluded.enabled""",
                (guild.id, channel_id, int(active)))

    def status_embed(self, guild, *, changed=False):
        channel_id, enabled = self.settings(guild.id)
        embed = card("Logi serwera",
            title="✅ Zapisano logi serwera" if changed else "📋 Logi serwera",
            description="Zdarzenia są zapisywane na prywatnym kanale dostępnym dla administracji.",
            colour=SUCCESS if changed else ACCENT,
        )
        embed.add_field(name="Stan", value="🟢 Włączone" if enabled else "⚪ Wyłączone")
        embed.add_field(name="Kanał", value=f"<#{channel_id}>" if channel_id else "Wybierz przez `/config logs`")
        embed.add_field(name="Dziennik audytu",
                        value="✅ Dostępny" if guild.me and guild.me.guild_permissions.view_audit_log else "⚠️ Brak dostępu")
        if enabled and channel_id:
            try:
                validate_channel(guild, guild.get_channel(channel_id))
            except UserError as error:
                embed.add_field(name="⚠️ Wysyłanie wstrzymane", value=str(error), inline=False)
        if not self.bot.intents.members:
            embed.add_field(name="Członkowie", value="Do logów dołączeń i wyjść włącz Server Members Intent w portalu i `DISCORD_MEMBERS_INTENT=true`.", inline=False)
        if not self.bot.intents.message_content:
            embed.add_field(name="Wiadomości", value="Do podglądu treści włącz Message Content Intent i `DISCORD_MESSAGE_CONTENT=true`.", inline=False)
        return embed

    def warn(self, message, error=None):
        now = asyncio.get_running_loop().time()
        if now < self.next_warning:
            return
        self.next_warning = now + 60
        if error:
            log_error(log, message, error)
        else:
            log.warning("%s", message)

    async def emit(self, guild, embed, source_id=None):
        if guild is None:
            return
        channel_id, enabled = self.settings(guild.id)
        if not enabled or source_id == channel_id:
            return
        try:
            self.queue.put_nowait((guild.id, channel_id, embed))
        except asyncio.QueueFull:
            self.warn("Kolejka logów serwera jest pełna. Część zdarzeń została pominięta.")

    async def deliver(self):
        while True:
            guild_id, channel_id, embed = await self.queue.get()
            try:
                guild = self.bot.get_guild(guild_id)
                if guild is None or self.settings(guild_id) != (channel_id, True):
                    continue
                channel = validate_channel(guild, guild.get_channel(channel_id))
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), silent=True)
            except UserError:
                self.warn("Wstrzymano zapis zdarzeń. Sprawdź prywatność kanału logów i uprawnienia bota.")
            except discord.HTTPException as error:
                self.warn("Nie udało się wysłać logu serwera.", error)
            except Exception as error:
                self.warn("Nie udało się przygotować logu serwera.", error)
            finally:
                self.queue.task_done()


async def setup(bot):
    await bot.add_cog(ServerLogs(bot))
