"""Slash controls for downloaded MP3 playback on one voice connection per guild."""
import logging
from pathlib import Path
import shutil

import discord
from discord import app_commands
from discord.ext import commands

from utils.common import SafeView, UserError, defer, reply
from utils.style import ACCENT, card
from .music_engine import MusicManager
from .music_provider import MusicConfig, MusicProvider, is_youtube_url
from .music_voice import voice_dependency_state


STATES = {"preparing": "⏳ przygotowywanie MP3", "queued": "📋 w kolejce", "playing": "▶️ odtwarzanie", "failed": "⚠️ błąd"}
LOG = logging.getLogger("discordbot.music")


def safe(value, limit=100):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)[:limit]))


def track_text(entry):
    text = f"**{safe(entry.get('title') or 'Plik audio')}**"
    if entry.get("requester_id"):
        text += f" · <@{entry['requester_id']}>"
    duration = entry.get("duration")
    length = ""
    if duration is not None:
        minutes, seconds = divmod(int(duration), 60)
        length = f" · {minutes}:{seconds:02d}"
    return text + f"\n{STATES.get(entry.get('state'), '🎵 MP3')}{length}"


def queue_embed(snapshot, *, title="🎵 Muzyka na serwerze"):
    current, queued = snapshot.get("current"), snapshot.get("queue", [])
    embed = card("Muzyka", title=title, colour=ACCENT)
    if current:
        embed.description = f"**{len(queued)}** w kolejce"
        embed.add_field(name="⏸️ Wstrzymane" if snapshot.get("paused") else "🎧 Aktualny utwór", value=track_text(current), inline=False)
    else:
        embed.description = ("Przygotowuję pliki…"
                             if snapshot.get("preparing") else "Dodaj utwór przez `/music link` lub `/music plik`.")
    if queued:
        lines = [f"**{index}.** {track_text(entry)}" for index, entry in enumerate(queued[:10], 1)]
        for offset in range(0, len(lines), 3):
            embed.add_field(name=f"📋 Oczekujące · {len(queued)}" if offset == 0 else "📋 Kolejne utwory",
                            value="\n\n".join(lines[offset:offset + 3]), inline=False)
        if len(queued) > 10:
            embed.add_field(name="Pozostałe utwory", value=f"Jeszcze {len(queued) - 10} w kolejce.", inline=False)
    if snapshot.get("voice_channel_id"):
        embed.add_field(name="🔊 Kanał głosowy", value=f"<#{snapshot['voice_channel_id']}>")
    embed.set_footer(text="Sterowanie z kanału bota • z listy możesz usunąć oczekujące utwory")
    return embed


class RemoveTrackSelect(discord.ui.Select):
    def __init__(self, tracks):
        super().__init__(placeholder="Usuń utwór oczekujący z kolejki", row=2, options=[
            discord.SelectOption(label=f"{position}. {entry['title']}"[:100], value=entry["id"])
            for position, entry in tracks[:25]
        ])

    async def callback(self, interaction):
        await self.view.cog.remove(interaction, self.values[0])


class MusicControls(SafeView):
    def __init__(self, cog, guild_id, *, viewer=None):
        super().__init__(timeout=300)
        self.cog, self.guild_id = cog, guild_id
        snapshot = cog.manager.snapshot(guild_id)
        self.pause.disabled = (snapshot.get("current") or {}).get("state") != "playing" or snapshot.get("paused", False)
        self.resume.disabled = not snapshot.get("paused", False)
        empty = not snapshot.get("current") and not snapshot.get("queue")
        self.skip.disabled = not snapshot.get("current")
        self.stop_button.disabled = empty and not snapshot.get("connected", False)
        if viewer is not None:
            tracks = [(position, entry) for position, entry in enumerate(snapshot["queue"], 1)
                      if entry["requester_id"] == viewer.user.id or viewer.permissions.manage_guild]
            if tracks:
                self.add_item(RemoveTrackSelect(tracks))

    async def interaction_check(self, interaction):
        if not await super().interaction_check(interaction):
            return False
        if interaction.guild_id != self.guild_id:
            raise UserError("Ten panel muzyki należy do innego serwera.")
        self.cog.require_manager()
        return True

    @discord.ui.button(label="Pauza", emoji="⏸️", style=discord.ButtonStyle.secondary, row=0)
    async def pause(self, interaction, button):
        await self.cog.control(interaction, "pause")

    @discord.ui.button(label="Wznów", emoji="▶️", style=discord.ButtonStyle.success, row=0)
    async def resume(self, interaction, button):
        await self.cog.control(interaction, "resume")

    @discord.ui.button(label="Pomiń", emoji="⏭️", style=discord.ButtonStyle.primary, row=0)
    async def skip(self, interaction, button):
        await self.cog.control(interaction, "skip")

    @discord.ui.button(label="Stop i wyczyść", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def stop_button(self, interaction, button):
        await self.cog.control(interaction, "stop")

    @discord.ui.button(label="Odśwież kolejkę", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, interaction, button):
        await self.cog.show_queue(interaction)


class Music(commands.Cog):
    music = app_commands.Group(name="music", description="Muzyka z YouTube i plików MP3", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.config = MusicConfig.from_env()
        self.provider = MusicProvider(self.config)
        self.manager = MusicManager(bot, self.provider, self.config)
        self.closing = False

    async def cog_load(self):
        self.provider.startup_cleanup()
        stack = voice_dependency_state()
        LOG.info("music.voice.dependencies %s compatible=%s", stack["versions"], stack["compatible"])
        if stack["error"]:
            # Keep giveaways, tickets and the rest of the bot available.
            LOG.error("music.voice.incompatible %s", stack["error"])

    async def cog_unload(self):
        self.closing = True
        try:
            await self.manager.shutdown()
        finally:
            await self.provider.close()

    def require_manager(self):
        if self.closing:
            raise UserError("Moduł muzyki jest wyłączany. Spróbuj ponownie za chwilę.")
        return self.manager

    async def render(self, interaction, *, title="🎵 Muzyka na serwerze"):
        snapshot = self.manager.snapshot(interaction.guild_id)
        await reply(interaction, embed=queue_embed(snapshot, title=title),
                    view=MusicControls(self, interaction.guild_id, viewer=interaction))

    async def remove(self, interaction, entry_id):
        manager = self.require_manager()
        await defer(interaction)
        await manager.remove_queued(interaction, entry_id)
        await self.render(interaction, title="🗑️ Utwór usunięty z kolejki")

    async def add(self, interaction, kind, value):
        self.require_manager()
        await defer(interaction)
        await self.manager.enqueue(interaction, kind, value)
        await self.render(interaction, title="✅ MP3 przygotowane i dodane do kolejki")

    @music.command(name="link", description="Odtwórz pojedynczy film YouTube lub bezpośredni link HTTPS do MP3")
    @app_commands.describe(link="Link YouTube albo HTTPS do pliku MP3")
    async def play_link(self, interaction: discord.Interaction, link: str):
        await self.add(interaction, "youtube" if is_youtube_url(link) else "direct", link)

    @music.command(name="plik", description="Pobierz i odtwórz załączony plik MP3")
    async def play_file(self, interaction: discord.Interaction, plik: discord.Attachment):
        await self.add(interaction, "attachment", plik)

    async def control(self, interaction, action):
        manager = self.require_manager()
        await defer(interaction)
        await getattr(manager, action)(interaction)
        await self.render(interaction, title={"pause": "⏸️ Odtwarzanie wstrzymane", "resume": "▶️ Odtwarzanie wznowione",
                                             "skip": "⏭️ Pominięto utwór", "stop": "⏹️ Zatrzymano i wyczyszczono kolejkę"}[action])

    @music.command(name="pauza", description="Wstrzymaj odtwarzanie na swoim kanale głosowym")
    async def pause(self, interaction: discord.Interaction):
        await self.control(interaction, "pause")

    @music.command(name="wznow", description="Wznów wstrzymany utwór")
    async def resume(self, interaction: discord.Interaction):
        await self.control(interaction, "resume")

    @music.command(name="pomin", description="Pomiń bieżący utwór i odtwórz następny")
    async def skip(self, interaction: discord.Interaction):
        await self.control(interaction, "skip")

    @music.command(name="stop", description="Zatrzymaj muzykę, usuń pliki kolejki i rozłącz bota")
    async def stop(self, interaction: discord.Interaction):
        await self.control(interaction, "stop")

    async def show_queue(self, interaction):
        self.require_manager()
        await defer(interaction)
        await self.render(interaction, title="📋 Wspólna kolejka muzyki")

    @music.command(name="kolejka", description="Pokaż bieżący utwór, przygotowywane MP3 i kolejkę")
    async def queue(self, interaction: discord.Interaction):
        await self.show_queue(interaction)

    @music.command(name="status", description="Sprawdź źródło MP3, zależności głosowe i uprawnienia")
    async def status(self, interaction: discord.Interaction):
        self.require_manager()
        await defer(interaction)
        embed = queue_embed(self.manager.snapshot(interaction.guild_id), title="📊 Status muzyki")
        provider = "Samplecut" if self.config.provider == "samplecut" else "YTMP3.GE"
        embed.add_field(name="🌐 Źródło konwersji", value=provider + " · odpowiedź API sprawdzana przy dodawaniu utworu", inline=False)
        stack = voice_dependency_state()
        versions = " · ".join(f"{name}: {version or 'brak'}" for name, version in stack["versions"].items())
        embed.add_field(name="🔐 Biblioteki głosowe", value=versions + "\n" +
                        ("✅ Zgodny zestaw bibliotek" if stack["compatible"] else
                         "❌ Niezgodne wersje. Zainstaluj aktualny requirements.txt i uruchom bota ponownie."), inline=False)
        info = self.manager.voice_status(interaction.guild_id)
        if info["connected"]:
            if info["dave_protocol"] == 0:
                encryption = "Serwer wynegocjował tryb bez DAVE (protokół 0)."
            else:
                encryption = (f"DAVE: {info['dave_protocol']} · sesja: "
                              f"{'gotowa' if info['dave_ready'] else 'oczekuje'} · szyfrowanie: "
                              f"{'gotowe' if info['dave_can_encrypt'] else 'oczekuje'}")
            embed.add_field(name="📡 Bieżące połączenie", value=encryption, inline=False)
            embed.add_field(name="🎶 MP3 → Opus", value=f"Odczytane pakiety: **{info['audio_packets']}** · "
                            f"{info['audio_bytes']} bajtów audio.\n"
                            "Ten licznik potwierdza odczyt audio; słyszalność sprawdź na kanale.", inline=False)
        executable = self.config.ffmpeg_executable
        located = Path(executable).is_file() or shutil.which(executable) is not None
        embed.add_field(name="🎛️ FFmpeg", value="✅ Program znaleziony; pliki są sprawdzane przed odtwarzaniem" if located else
                        "⚠️ Program nie został znaleziony. Zainstaluj imageio-ffmpeg lub ustaw FFMPEG_PATH.", inline=False)
        channel = getattr(getattr(interaction.user, "voice", None), "channel", None)
        if channel is not None and interaction.guild.me is not None:
            permissions = channel.permissions_for(interaction.guild.me)
            labels = (("view_channel", "Widoczność"), ("connect", "Łączenie"), ("speak", "Mówienie"))
            embed.add_field(name="🔊 Uprawnienia na Twoim kanale", value=" · ".join(
                f"{'✅' if getattr(permissions, key) else '❌'} {label}" for key, label in labels), inline=False)
        state = getattr(interaction.guild.me, "voice", None)
        if state and (state.mute or state.suppress):
            embed.add_field(name="⚠️ Wyciszenie bota", value="Bot jest wyciszony lub ma zablokowane mówienie na serwerze.", inline=False)
        embed.add_field(name="📦 Limity plików", value=f"Do {self.config.max_media_bytes // (1024 * 1024)} MB i {self.config.max_media_seconds // 60} minut. "
                        "Pliki kolejki są tymczasowe; restart zatrzymuje odtwarzanie.", inline=False)
        await reply(interaction, embed=embed, view=MusicControls(self, interaction.guild_id, viewer=interaction))

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if self.bot.user is not None and member.id == self.bot.user.id and before.channel is not None and after.channel is None:
            await self.manager.disconnected(member.guild.id, channel_id=before.channel.id)


async def setup(bot):
    await bot.add_cog(Music(bot))
