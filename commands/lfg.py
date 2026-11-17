"""CS2 recruitment cards and opt-in pings."""
import asyncio
from contextlib import suppress
import logging
import time
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.common import SafeView, UserError, admin, defer, log_error, reply
from utils.style import MUTED, SUCCESS, card
from .lfg_store import LfgStore
from .verification import PRIVILEGED


LOG = logging.getLogger("discordbot.lfg")
SECTION = "Szukam ekipy"
MODES = {
    "Premier": 4, "Matchmaking": 4, "FACEIT": 4, "Skrzydłowy": 1, "Casual": 9, "Trening / sparing": 9,
}
NO_MENTIONS = discord.AllowedMentions.none()
NETWORK_ERRORS = (discord.HTTPException, OSError, TimeoutError)


def group_card(group, roster):
    used, places = len(roster), group["places"]
    state = {
        "closed": "🔒 Rekrutacja zamknięta", "expired": "⌛ Nabór zakończony",
        "open": "✅ Komplet" if used == places else f"🟢 Wolne miejsca: **{places - used}**",
    }[group["status"]]
    colour = MUTED if group["status"] != "open" else SUCCESS if used == places else None
    start = group["starts_at"]
    embed = card(SECTION, title=f"🎯 CS2 · {group['mode']}", description=state, colour=colour)
    embed.add_field(name="🕒 Start", value=f"<t:{start}:F>\n<t:{start}:R>")
    embed.add_field(name="👥 Skład", value=f"**{used + 1} / {places + 1}**")
    embed.add_field(name="Organizator", value=f"<@{group['owner_id']}>", inline=False)
    embed.add_field(name="Zapisani gracze", value=" · ".join(f"<@{user_id}>" for user_id in roster)
                    or "Czekamy na pierwszego gracza.", inline=False)
    if group["status"] == "open":
        embed.set_footer(text="Zapisy kończą się 30 minut po planowanym starcie.")
    return embed


class GroupView(SafeView):
    def __init__(self, cog, *, full=False):
        super().__init__(timeout=None)
        self.cog = cog
        self.join.disabled = full

    @discord.ui.button(label="Dołącz", emoji="➕", custom_id="lfg:join:v1", style=discord.ButtonStyle.success)
    async def join(self, interaction, button):
        await self.cog.group_action(interaction, "join")

    @discord.ui.button(label="Wypisz się", custom_id="lfg:leave:v1", style=discord.ButtonStyle.secondary)
    async def leave(self, interaction, button):
        await self.cog.group_action(interaction, "leave")

    @discord.ui.button(label="Pokój głosowy", emoji="🎙️", custom_id="lfg:voice:v1", style=discord.ButtonStyle.primary)
    async def voice(self, interaction, button):
        await self.cog.group_action(interaction, "voice")

    @discord.ui.button(label="Zamknij", custom_id="lfg:close:v1", style=discord.ButtonStyle.danger)
    async def close(self, interaction, button):
        await self.cog.group_action(interaction, "close")


class NotificationView(SafeView):
    def __init__(self, cog):
        super().__init__(timeout=600)
        self.cog = cog

    @discord.ui.button(label="Włącz powiadomienia", emoji="🔔", style=discord.ButtonStyle.success)
    async def enable(self, interaction, button):
        await self.cog.set_notifications(interaction, True)

    @discord.ui.button(label="Wyłącz", style=discord.ButtonStyle.secondary)
    async def disable(self, interaction, button):
        await self.cog.set_notifications(interaction, False)


class LookingForGroup(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.store = LfgStore(bot.db)
        self.locks = WeakValueDictionary()
        self.view = GroupView(self)

    def lock(self, guild_id):
        return self.locks.setdefault(guild_id, asyncio.Lock())

    async def cog_load(self):
        self.bot.add_view(self.view)
        self.refresh.start()

    async def cog_unload(self):
        task = self.refresh.get_task()
        self.refresh.cancel()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        self.view.stop()

    def get_settings(self, guild_id):
        return self.store.settings(guild_id)

    def notification_role(self, guild):
        settings = self.get_settings(guild.id)
        return guild.get_role(settings["role_id"]) if settings and settings["role_id"] else None

    @staticmethod
    def check_notification_role(guild, role, *, enabling=True):
        if (role is None or role.is_default() or role.managed
                or guild.me is None or not guild.me.guild_permissions.manage_roles or role >= guild.me.top_role):
            raise UserError("Powiadomienia wymagają zwykłej roli poniżej roli bota i uprawnienia Zarządzanie rolami.")
        if enabling and role.permissions.value & PRIVILEGED.value:
            raise UserError("Rola powiadomień nie może mieć uprawnień administracyjnych ani moderacyjnych.")

    @staticmethod
    def posting_permissions(channel, guild):
        if guild.me is None:
            raise UserError("Nie udało się odczytać uprawnień bota na tym serwerze.")
        permissions = channel.permissions_for(guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
            raise UserError("Bot potrzebuje dostępu do kanału ekip oraz uprawnień do wysyłania wiadomości i osadzania linków.")
        return permissions

    async def notifications(self, interaction):
        role = self.notification_role(interaction.guild)
        active = role is not None and any(member_role.id == role.id for member_role in interaction.user.roles)
        description = (
            f"Powiadomienia o nowych ekipach są **{'włączone' if active else 'wyłączone'}**. Wybierz poniżej."
            if role else "Administracja może włączyć powiadomienia przez `/config gramy`."
        )
        embed = card(SECTION, title="🔔 Powiadomienia o ekipach", description=description)
        await reply(interaction, embed=embed, view=NotificationView(self) if role else None)

    async def set_notifications(self, interaction, enabled):
        await defer(interaction)
        async with self.lock(interaction.guild_id):
            role = self.notification_role(interaction.guild)
            self.check_notification_role(interaction.guild, role, enabling=enabled)
            change = interaction.user.add_roles if enabled else interaction.user.remove_roles
            await change(role, reason="Wybór powiadomień o ekipach CS2")
        await reply(interaction, "🔔 Włączono powiadomienia o ekipach." if enabled else "🔕 Wyłączono powiadomienia o ekipach.")

    @app_commands.command(name="gramy", description="Zbierz ekipę do CS2 lub ustaw powiadomienia o ekipach")
    @app_commands.guild_only()
    @app_commands.describe(tryb="Tryb gry w CS2", miejsca="Liczba wolnych miejsc bez organizatora",
                           za_minut="Za ile minut gracie? 0 oznacza teraz")
    @app_commands.choices(tryb=[app_commands.Choice(name=mode, value=mode) for mode in MODES])
    async def play(self, interaction: discord.Interaction, tryb: str | None = None,
                   miejsca: app_commands.Range[int, 1, 9] | None = None,
                   za_minut: app_commands.Range[int, 0, 10080] = 0):
        if tryb is None and miejsca is None and not za_minut:
            return await self.notifications(interaction)
        if tryb not in MODES or miejsca is None:
            raise UserError("Wybierz tryb i podaj liczbę wolnych miejsc.")
        if not 1 <= miejsca <= MODES[tryb]:
            raise UserError(f"Liczba wolnych miejsc w trybie {tryb}: od 1 do {MODES[tryb]}.")
        await defer(interaction)
        guild = interaction.guild
        async with self.lock(guild.id):
            settings = self.get_settings(guild.id)
            channel = guild.get_channel(settings["channel_id"]) if settings and settings["channel_id"] else interaction.channel
            if not isinstance(channel, discord.TextChannel) or not channel.permissions_for(interaction.user).view_channel:
                raise UserError("Użyj zwykłego kanału tekstowego albo poproś o sprawdzenie kanału ustawionego w `/config gramy`.")
            permissions = self.posting_permissions(channel, guild)
            now = int(time.time())
            self.store.check_creation(guild.id, interaction.user.id, now)
            starts = now + za_minut * 60
            group = dict(guild_id=guild.id, owner_id=interaction.user.id, channel_id=channel.id, mode=tryb,
                         places=miejsca, created_at=now, starts_at=starts, expires_at=starts + 1800, status="open")
            role = self.notification_role(guild)
            try:
                self.check_notification_role(guild, role)
            except UserError:
                role = None
            ping = role if role and (role.mentionable or permissions.mention_everyone) else None
            mentions = discord.AllowedMentions(everyone=False, users=False, roles=[ping], replied_user=False) if ping else NO_MENTIONS
            async with asyncio.timeout(12):
                message = await channel.send(content=ping.mention if ping else None, embed=group_card(group, []),
                                             view=GroupView(self), allowed_mentions=mentions)
            try:
                self.store.create(message.id, group)
            except Exception:
                with suppress(*NETWORK_ERRORS):
                    await message.delete()
                raise
        await reply(interaction, f"✅ [Otwórz kartę swojej ekipy]({message.jump_url}).")

    def get_group(self, interaction):
        message = interaction.message
        group = self.store.group(message.id) if message is not None else None
        if not group or group["guild_id"] != interaction.guild_id or group["channel_id"] != interaction.channel_id:
            raise UserError("Ta karta ekipy jest niedostępna.")
        if group["status"] != "open" or group["expires_at"] <= time.time():
            raise UserError("Rekrutacja tej ekipy się zakończyła.")
        return group

    async def group_action(self, interaction, action):
        await defer(interaction)
        async with self.lock(interaction.guild_id):
            group = self.get_group(interaction)
            user_id = interaction.user.id
            if action == "voice":
                if user_id != group["owner_id"] and user_id not in self.store.roster(group["message_id"]):
                    raise UserError("Najpierw dołącz do ekipy, aby zobaczyć jej pokój.")
                return await self.show_voice(interaction, group["owner_id"])
            if action == "close":
                if user_id != group["owner_id"] and not admin(interaction):
                    raise UserError("Ekipę może zamknąć jej organizator lub administrator.")
                self.store.finish(group["message_id"], "closed")
                info = "🔒 Rekrutacja zamknięta."
            else:
                self.store.update_roster(group, user_id, joining=action == "join", now=int(time.time()))
                info = "✅ Dołączono do ekipy." if action == "join" else "Wypisano Cię z ekipy."
            if not await self.render(self.store.group(group["message_id"]), interaction.channel):
                info += " Karta jest chwilowo niedostępna."
        await reply(interaction, info)

    async def show_voice(self, interaction, owner_id):
        voice = self.bot.get_cog("TempVoice")
        if voice is None:
            raise UserError("Serwer nie ma aktywnego modułu pokoi głosowych.")
        guild = interaction.guild
        room = voice.service.store.by_owner(guild.id, owner_id)
        channel = guild.get_channel(room["channel_id"]) if room and room["status"] == "active" else None
        if isinstance(channel, discord.VoiceChannel):
            permissions = channel.permissions_for(interaction.user)
            if permissions.view_channel and permissions.connect:
                extra = " Jeśli pokój jest zamknięty, zaproś graczy przyciskiem w panelu na jego czacie." if interaction.user.id == owner_id else ""
                return await reply(interaction, f"🎙️ Pokój ekipy: {channel.mention}.{extra}")
            return await reply(interaction, f"🔐 Organizator <@{owner_id}> ma prywatny pokój. Poproś go o zaproszenie z panelu pokoju.")
        settings = voice.service.store.settings(guild.id)
        hub = guild.get_channel(settings["hub_id"]) if settings["enabled"] else None
        if not isinstance(hub, discord.VoiceChannel):
            raise UserError("Organizator nie ma pokoju, a serwer nie ustawił kanału wejściowego dla nowych pokoi.")
        if interaction.user.id == owner_id:
            return await reply(interaction, f"🎙️ Wejdź na {hub.mention}, żeby utworzyć pokój. Gracze znajdą go potem pod tym przyciskiem.")
        await reply(interaction, f"🎙️ Organizator <@{owner_id}> może utworzyć pokój przez {hub.mention}. Gdy to zrobi, wróć do tego przycisku.")

    async def render(self, group, channel):
        message_id = group["message_id"]
        roster = self.store.roster(message_id)
        view = GroupView(self, full=len(roster) >= group["places"]) if group["status"] == "open" else None
        try:
            async with asyncio.timeout(12):
                await channel.get_partial_message(message_id).edit(embed=group_card(group, roster), view=view,
                                                                   allowed_mentions=NO_MENTIONS)
        except discord.NotFound:
            self.store.finish(message_id, "missing")
            return False
        except NETWORK_ERRORS as error:
            if isinstance(error, discord.Forbidden):
                self.store.tidy(message_id)
            log_error(LOG, "Nie udało się odświeżyć karty ekipy", error)
            return False
        self.store.tidy(message_id)
        return True

    @tasks.loop(minutes=1)
    async def refresh(self):
        now = int(time.time())
        for row in self.store.pending(now):
            async with self.lock(row["guild_id"]):
                group = self.store.group(row["message_id"])
                if group["status"] == "open" and group["expires_at"] <= now:
                    self.store.finish(group["message_id"], "expired")
                    group = self.store.group(group["message_id"])
                if group["dirty"]:
                    channel = self.bot.get_partial_messageable(group["channel_id"], guild_id=group["guild_id"])
                    await self.render(group, channel)

    @refresh.before_loop
    async def before_refresh(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        if payload.guild_id and self.store.group(payload.message_id):
            self.store.forget(payload.guild_id, (payload.message_id,))

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        if payload.guild_id:
            self.store.forget(payload.guild_id, payload.message_ids)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload):
        async with self.lock(payload.guild_id):
            self.store.member_left(payload.guild_id, payload.user.id)

    @app_commands.command(name="gramy-ustawienia", description="Ustaw kanał ekip i rolę powiadomień o grze")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(kanal="Kanał publikacji kart ekip", rola="Osobna rola wyłącznie do powiadomień",
                           bez_powiadomien="Usuń konfigurację roli powiadomień",
                           bez_kanalu="Publikuj karty na kanale użycia komendy")
    async def configure(self, interaction: discord.Interaction, kanal: discord.TextChannel | None = None,
                        rola: discord.Role | None = None, bez_powiadomien: bool = False, bez_kanalu: bool = False):
        if not admin(interaction):
            raise UserError("Ekipy konfiguruje administrator serwera.")
        if (bez_powiadomien and rola) or (bez_kanalu and kanal):
            raise UserError("Wybierz ustawienie albo czyszczenie dla każdej opcji.")
        guild = interaction.guild
        if rola is not None:
            self.check_notification_role(guild, rola)
            if interaction.user.id != guild.owner_id and rola >= interaction.user.top_role:
                raise UserError("Wybierz rolę poniżej swojej najwyższej roli.")
        if kanal is not None:
            self.posting_permissions(kanal, guild)
        await defer(interaction)
        async with self.lock(guild.id):
            current = self.get_settings(guild.id)
            channel_id = kanal.id if kanal else current["channel_id"] if current and not bez_kanalu else None
            role_id = rola.id if rola else current["role_id"] if current and not bez_powiadomien else None
            channel = guild.get_channel(channel_id) if channel_id else None
            role = guild.get_role(role_id) if role_id else None
            if (kanal or rola) and channel and role and not (
                    role.mentionable or channel.permissions_for(guild.me).mention_everyone):
                raise UserError("Bot musi móc oznaczyć rolę powiadomień na kanale ekip.")
            self.store.configure(guild.id, channel_id, role_id)
        embed = card(SECTION, title="⚙️ Ustawienia ekip")
        embed.add_field(name="Kanał ekip", value=f"<#{channel_id}>" if channel_id else "Kanał użycia komendy")
        embed.add_field(name="Rola powiadomień", value=f"<@&{role_id}>" if role_id else "Wyłączone")
        await reply(interaction, embed=embed)


async def setup(bot):
    await bot.add_cog(LookingForGroup(bot))
