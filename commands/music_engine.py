"""One native Discord voice owner and FIFO music queue per server."""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass, field
import logging
import re
import threading
from typing import Any

import discord
from utils.style import card

from utils.common import UserError, log_error
from .music_voice import require_voice_dependencies, voice_runtime_state


LOG = logging.getLogger("discordbot.music")


class _StderrTail:
    """A continuously drained, bounded FFmpeg stderr destination."""
    def __init__(self, maximum=8192):
        self.maximum, self.data, self.lock = maximum, bytearray(), threading.Lock()

    def write(self, data):
        with self.lock:
            self.data.extend(data)
            if len(self.data) > self.maximum:
                del self.data[:-self.maximum]
        return len(data)

    def text(self):
        with self.lock:
            result = bytes(self.data).decode("utf-8", "replace")
        return re.sub(r"https?://\S+", "<url>", result)[-1500:]


class _OpusSource(discord.AudioSource):
    """Opus packets with Ogg metadata removed and observable cleanup."""
    def __init__(self, original, stderr):
        self.original, self.stderr = original, stderr
        self.first = None
        self.packets_read = 0
        self.opus_bytes = 0
        self.cleaned = threading.Event()
        self.cleanup_lock = threading.Lock()

    @property
    def _current_error(self):
        return getattr(self.original, "_current_error", None)

    def is_opus(self):
        return True

    def _next_audio(self):
        packet = self.original.read()
        while packet.startswith((b"OpusHead", b"OpusTags")):
            packet = self.original.read()
        return packet

    def prime(self):
        self.first = self._next_audio()
        if not self.first:
            raise UserError("FFmpeg nie odczytał audio z MP3. Plik jest uszkodzony albo nie zawiera dźwięku.")

    def read(self):
        if self.first is not None:
            packet, self.first = self.first, None
        else:
            packet = self._next_audio()
        if packet:
            self.packets_read += 1
            self.opus_bytes += len(packet)
        return packet

    def cleanup(self):
        with self.cleanup_lock:
            if not self.cleaned.is_set():
                process = getattr(self.original, "_process", None)
                pipes = [getattr(process, name, None) for name in ("stdin", "stdout", "stderr")]
                readers = [getattr(self.original, name, None) for name in ("_pipe_reader_thread", "_pipe_writer_thread")]
                try:
                    self.original.cleanup()
                finally:
                    for thread in readers:
                        if thread and thread is not threading.current_thread():
                            thread.join(1)
                    for pipe in pipes:
                        if pipe is not None:
                            try:
                                pipe.close()
                            except (OSError, ValueError):
                                pass
                    self.cleaned.set()


@dataclass(eq=False)
class _Entry:
    id: str
    kind: str
    value: Any
    requester_id: int
    text_channel_id: int
    voice_channel_id: int
    generation: int
    ready: asyncio.Future
    title: str
    state: str = "preparing"
    track: Any = None
    cancelled: bool = False
    error: str | None = None
    preparation: asyncio.Task | None = None
    source: Any = None
    source_job: asyncio.Task | None = None
    player: Any = None
    after: asyncio.Future | None = None

    def public(self):
        return {"id": self.id, "title": self.track.title if self.track else self.title,
                "requester_id": self.requester_id, "webpage_url": getattr(self.track, "webpage_url", None),
                "duration": getattr(self.track, "duration", None), "state": self.state, "error": self.error}


@dataclass
class _Guild:
    guild: Any
    channel_id: int | None = None
    voice: Any = None
    generation: int = 0
    entries: deque = field(default_factory=deque)
    current: _Entry | None = None
    requests: OrderedDict = field(default_factory=OrderedDict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    worker: asyncio.Task | None = None
    stopping: bool = False
    intentional_disconnect: bool = False


class MusicManager:
    def __init__(self, bot, provider, config):
        self.bot, self.provider, self.config = bot, provider, config
        self.guilds = {}
        self.closing = False
        self.late_cleanups = set()

    def _guild(self, guild):
        return self.guilds.setdefault(guild.id, _Guild(guild))

    @staticmethod
    def _voice_channel(interaction):
        if interaction.guild is None:
            raise UserError("Muzyka działa na serwerze Discord.")
        voice = getattr(interaction.user, "voice", None)
        channel = getattr(voice, "channel", None)
        if channel is None:
            raise UserError("Najpierw dołącz do kanału głosowego.")
        if isinstance(channel, discord.StageChannel):
            raise UserError("Wybierz zwykły kanał głosowy. Kanały sceniczne nie są obsługiwane.")
        return channel

    @staticmethod
    def _permissions(guild, channel):
        if guild.me is None:
            raise UserError("Nie można sprawdzić uprawnień bota na głosie.")
        permissions = channel.permissions_for(guild.me)
        labels = {"view_channel": "Wyświetlanie kanału", "connect": "Łączenie", "speak": "Mówienie"}
        missing = [label for key, label in labels.items() if not getattr(permissions, key, False)]
        if missing:
            raise UserError("Na głosie bot potrzebuje uprawnień: " + ", ".join(missing) + ".")
        voice = getattr(guild.me, "voice", None)
        if voice and (getattr(voice, "mute", False) or getattr(voice, "self_mute", False) or getattr(voice, "suppress", False)):
            raise UserError("Bot jest wyciszony albo nie ma prawa mówić na tym kanale. Zdejmij wyciszenie bota.")

    def check_control(self, interaction):
        channel = self._voice_channel(interaction)
        state = self.guilds.get(interaction.guild_id)
        if state is None or state.channel_id is None:
            raise UserError("Na tym serwerze nie ma aktywnej kolejki muzycznej.")
        if state.channel_id != channel.id:
            raise UserError("Sterowanie jest dostępne osobom na tym samym kanale głosowym co bot.")
        return state

    def snapshot(self, guild_id):
        state = self.guilds.get(guild_id)
        if state is None:
            return {"current": None, "queue": [], "voice_channel_id": None, "connected": False,
                    "paused": False, "preparing": False}
        voice = state.voice
        queued = [entry.public() for entry in state.entries if not entry.cancelled]
        current = state.current.public() if state.current and not state.current.cancelled else None
        return {"current": current, "queue": queued, "voice_channel_id": state.channel_id,
                "connected": bool(voice and voice.is_connected()),
                "paused": bool(voice and voice.is_paused()),
                "preparing": bool(current and current["state"] == "preparing" or any(row["state"] == "preparing" for row in queued))}

    def voice_status(self, guild_id):
        state = self.guilds.get(guild_id)
        result = voice_runtime_state(state.voice if state else None)
        source = getattr(state.current, "source", None) if state else None
        result["audio_packets"] = getattr(source, "packets_read", 0)
        result["audio_bytes"] = getattr(source, "opus_bytes", 0)
        return result

    async def enqueue(self, interaction, source_kind, value):
        if self.closing:
            raise UserError("Muzyka jest wyłączana. Spróbuj ponownie za chwilę.")
        if source_kind not in {"youtube", "attachment", "direct"}:
            raise UserError("Nieobsługiwane źródło muzyki.")
        # Reject an incompatible DAVE installation before downloading any MP3.
        require_voice_dependencies()
        channel = self._voice_channel(interaction)
        self._permissions(interaction.guild, channel)
        state = self._guild(interaction.guild)
        async with state.lock:
            if self.closing:
                raise UserError("Muzyka jest wyłączana.")
            if state.stopping:
                raise UserError("Trwa zatrzymywanie poprzedniej kolejki. Spróbuj ponownie za chwilę.")
            entry = state.requests.get(str(interaction.id))
            if entry is None:
                existing = interaction.guild.voice_client
                if existing is not None and existing is not state.voice:
                    raise UserError("Połączenie głosowe jest używane przez inny moduł. Najpierw je zakończ.")
                if state.channel_id is not None and state.channel_id != channel.id:
                    raise UserError("Bot ma już kolejkę na innym kanale. Dołącz do niego albo zatrzymaj tam muzykę.")
                if len(state.entries) + int(state.current is not None) >= self.config.queue_limit:
                    raise UserError(f"Kolejka jest pełna ({self.config.queue_limit} utworów).")
                ready = asyncio.get_running_loop().create_future()
                ready.add_done_callback(lambda future: None if future.cancelled() else future.exception())
                entry = _Entry(str(interaction.id), source_kind, value, interaction.user.id,
                               interaction.channel_id, channel.id, state.generation, ready,
                               str(getattr(value, "filename", "YouTube · przygotowywanie MP3"))[:200])
                state.channel_id = channel.id
                state.entries.append(entry)
                state.requests[entry.id] = entry
                while len(state.requests) > 512:
                    state.requests.popitem(last=False)
                entry.preparation = asyncio.create_task(self._prepare(state, entry), name=f"music-download:{state.guild.id}:{entry.id}")
                if state.worker is None or state.worker.done():
                    state.worker = asyncio.create_task(self._run(state), name=f"music-player:{state.guild.id}")
                state.wake.set()
            elif entry.requester_id != interaction.user.id:
                raise UserError("Ten identyfikator zgłoszenia należy do innej osoby.")
        try:
            await asyncio.shield(entry.ready)
        except asyncio.CancelledError:
            await self._cancel_entry(state, entry)
            raise
        async with state.lock:
            all_entries = ([state.current] if state.current else []) + list(state.entries)
            position = next((index + 1 for index, value in enumerate(all_entries) if value is entry), 0)
            return {"entry": entry.public(), "position": position, "snapshot": self.snapshot(state.guild.id)}

    async def _prepare(self, state, entry):
        track = None
        try:
            method = {"youtube": self.provider.youtube, "attachment": self.provider.attachment,
                      "direct": self.provider.direct_mp3}[entry.kind]
            track = await method(entry.value)
            async with state.lock:
                if entry.cancelled or entry.generation != state.generation or self.closing:
                    track.cleanup()
                    return
                entry.track, entry.state = track, "queued"
                if not entry.ready.done():
                    entry.ready.set_result(track)
                state.wake.set()
        except asyncio.CancelledError:
            if track is not None and entry.track is not track:
                track.cleanup()
            if not entry.ready.done():
                entry.ready.set_exception(UserError("Przygotowanie utworu zostało anulowane."))
            raise
        except Exception as error:
            if track is not None and entry.track is not track:
                track.cleanup()
            entry.state, entry.error = "failed", str(error) if isinstance(error, UserError) else "Nie udało się przygotować MP3."
            if not isinstance(error, UserError):
                log_error(LOG, "Błąd przygotowania utworu", error)
            if not entry.ready.done():
                entry.ready.set_exception(UserError(entry.error))

    async def _ensure_voice_locked(self, state, entry):
        require_voice_dependencies()
        channel = state.guild.get_channel(entry.voice_channel_id)
        if channel is None:
            raise UserError("Kanał głosowy już nie istnieje.")
        self._permissions(state.guild, channel)
        existing = state.guild.voice_client
        if existing is not None and existing is not state.voice:
            raise UserError("Inny moduł przejął połączenie głosowe. Muzyka nie uruchomi drugiego połączenia.")
        if state.voice is not None and state.voice.is_connected():
            if state.voice.channel.id != channel.id:
                raise UserError("Połączenie głosowe zostało przeniesione. Zatrzymaj kolejkę i uruchom ją ponownie.")
            return state.voice
        if state.voice is not None:
            await self._disconnect_locked(state)
        try:
            async with asyncio.timeout(25):
                state.voice = await channel.connect(timeout=20, reconnect=True, self_deaf=True)
        except (RuntimeError, discord.ClientException) as error:
            raise UserError("Nie można połączyć z głosem. Zainstaluj zależności discord.py[voice] z obsługą DAVE.") from error
        self._permissions(state.guild, channel)
        return state.voice

    @staticmethod
    async def _wait_for_voice_keys(voice, *, timeout=10):
        # The transport handshake alone does not establish the DAVE keys.
        # Protocol 0 is a legitimate server-negotiated unencrypted session.
        if not isinstance(voice, discord.VoiceClient):
            return
        try:
            async with asyncio.timeout(timeout):
                while voice.is_connected():
                    info = voice_runtime_state(voice)
                    if info["dave_protocol"] == 0 or info["dave_can_encrypt"]:
                        return
                    await asyncio.sleep(0.1)
        except TimeoutError:
            pass
        raise UserError("Połączenie głosowe nie przygotowało kluczy DAVE. Użyj /music stop, "
                        "zainstaluj aktualne requirements.txt i uruchom bota ponownie. "
                        "Szczegóły są w /music status i logu hostingu.")

    def _create_source(self, entry):
        tail = _StderrTail()
        # Omitting codec is intentional: discord.py treats 'libopus' as a hint
        # to COPY existing Opus. MP3 must instead be encoded by FFmpeg.
        raw = discord.FFmpegOpusAudio(str(entry.track.path), executable=self.config.ffmpeg_executable,
                                      bitrate=128, stderr=tail,
                                      before_options="-nostdin -protocol_whitelist file,pipe -f mp3",
                                      options=f"-vn -map 0:a:0 -t {int(self.config.max_media_seconds)}")
        source = _OpusSource(raw, tail)
        entry.source = source
        try:
            source.prime()
        except BaseException:
            source.cleanup()
            raise
        return source

    async def _play(self, state, entry):
        async with state.lock:
            if entry.cancelled or entry.generation != state.generation:
                return
            voice = await self._ensure_voice_locked(state, entry)
        await self._wait_for_voice_keys(voice)
        LOG.info("music.voice.ready guild=%s channel=%s %s", state.guild.id, entry.voice_channel_id,
                 voice_runtime_state(voice))
        entry.source_job = asyncio.create_task(asyncio.to_thread(self._create_source, entry))
        try:
            source = await asyncio.wait_for(asyncio.shield(entry.source_job), timeout=20)
        except BaseException:
            if entry.source is not None:
                await asyncio.to_thread(entry.source.cleanup)
            try:
                await asyncio.wait_for(asyncio.shield(entry.source_job), timeout=3)
            except BaseException:
                pass
            raise
        loop = asyncio.get_running_loop()
        entry.after = loop.create_future()

        def ended(error):
            def finish():
                if not entry.after.done():
                    entry.after.set_result(error)
            try:
                loop.call_soon_threadsafe(finish)
            except RuntimeError:
                pass

        async with state.lock:
            if entry.cancelled or entry.generation != state.generation:
                return
            self._permissions(state.guild, voice.channel)
            if not voice.is_connected():
                raise UserError("Bot stracił połączenie z kanałem głosowym.")
            voice.play(source, after=ended)
            entry.player = getattr(voice, "_player", None)
            entry.state = "playing"
        LOG.info("music.play guild=%s entry=%s source=%s duration=%s opus=48000Hz/stereo/20ms",
                 state.guild.id, entry.id, entry.kind, entry.track.duration)
        await self._notify(entry, "▶️ Odtwarzanie uruchomione", entry.track.title)
        error = await entry.after
        if error:
            raise error

    async def _notify(self, entry, title, text):
        channel = self.bot.get_channel(entry.text_channel_id)
        if channel is None:
            return
        try:
            async with asyncio.timeout(5):
                safe = discord.utils.escape_mentions(discord.utils.escape_markdown(str(text)[:500]))
                await channel.send(embed=card("Muzyka", title=title, description=safe, colour=0x5865F2),
                                   allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, OSError, TimeoutError) as error:
            log_error(LOG, "Nie udało się pokazać stanu muzyki", error)

    async def _run(self, state):
        try:
            while not self.closing:
                async with state.lock:
                    if state.entries:
                        entry = state.entries.popleft()
                        state.current = entry
                    else:
                        entry = None
                        state.wake.clear()
                if entry is None:
                    try:
                        await asyncio.wait_for(state.wake.wait(), timeout=self.config.idle_seconds)
                    except asyncio.TimeoutError:
                        async with state.lock:
                            if not state.entries:
                                await self._disconnect_locked(state)
                                state.channel_id = None
                                return
                    continue
                try:
                    await asyncio.shield(entry.ready)
                    if not entry.cancelled and entry.generation == state.generation:
                        await self._play(state, entry)
                    entry.state = "finished" if not entry.cancelled else "cancelled"
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    entry.state = "failed"
                    entry.error = str(error) if isinstance(error, UserError) else "Odtwarzacz nie odczytał utworu lub stracił połączenie."
                    log_error(LOG, "Muzyka: błąd utworu, przechodzę do kolejnego", error)
                    if entry.source is not None:
                        LOG.warning("music.ffmpeg.stderr %s", entry.source.stderr.text())
                    if not entry.cancelled:
                        await self._notify(entry, "⚠️ Nie udało się odtworzyć", entry.error)
                finally:
                    await self._dispose(entry)
                    LOG.info("music.track.end guild=%s entry=%s state=%s opus_packets_read=%s opus_bytes=%s",
                             state.guild.id, entry.id, entry.state,
                             getattr(entry.source, "packets_read", 0), getattr(entry.source, "opus_bytes", 0))
                    async with state.lock:
                        if state.current is entry:
                            state.current = None
        finally:
            async with state.lock:
                if state.worker is asyncio.current_task():
                    state.worker = None

    async def _dispose(self, entry):
        if entry.source_job is not None and not entry.source_job.done():
            try:
                await asyncio.wait_for(asyncio.shield(entry.source_job), timeout=5)
            except asyncio.TimeoutError:
                job = asyncio.create_task(self._after_factory_cleanup(entry))
                self.late_cleanups.add(job)
                job.add_done_callback(self.late_cleanups.discard)
                return
            except Exception:
                pass
        player = entry.player
        if player is not None:
            await asyncio.to_thread(player.join, 5)
            if player.is_alive():
                if entry.source is not None:
                    await asyncio.to_thread(entry.source.cleanup)
                await asyncio.to_thread(player.join, 2)
            if player.is_alive():
                LOG.warning("music.cleanup.deferred request=%s", entry.id)
                job = asyncio.create_task(self._late_cleanup(entry))
                self.late_cleanups.add(job)
                job.add_done_callback(self.late_cleanups.discard)
                return
        if entry.source is not None and not entry.source.cleaned.is_set():
            await asyncio.to_thread(entry.source.cleanup)
        if entry.track is not None:
            try:
                entry.track.cleanup()
            except OSError as error:
                log_error(LOG, "MP3 pozostaje do sprzątnięcia po restarcie", error)

    async def _late_cleanup(self, entry):
        await asyncio.to_thread(entry.player.join, 30)
        if not entry.player.is_alive():
            await self._dispose(entry)

    async def _after_factory_cleanup(self, entry):
        try:
            await asyncio.shield(entry.source_job)
        except Exception:
            pass
        await self._dispose(entry)

    async def _cancel_entry(self, state, entry, *, queued_only=False):
        async with state.lock:
            if queued_only and entry not in state.entries:
                raise UserError("Tego utworu nie ma już wśród oczekujących.")
            entry.cancelled = True
            if entry in state.entries:
                state.entries.remove(entry)
            if not entry.ready.done():
                entry.ready.set_exception(UserError("Przygotowanie utworu zostało anulowane."))
            if entry.preparation and not entry.preparation.done():
                entry.preparation.cancel()
            if state.current is entry and state.voice:
                state.voice.stop()
            state.wake.set()
        if entry.preparation:
            await asyncio.gather(entry.preparation, return_exceptions=True)
        if entry.source is not None and entry.state != "playing":
            await asyncio.to_thread(entry.source.cleanup)
        if state.current is not entry:
            await self._dispose(entry)

    async def pause(self, interaction):
        state = self.check_control(interaction)
        async with state.lock:
            if not state.voice or not state.voice.is_playing():
                raise UserError("Nie ma odtwarzanego utworu do wstrzymania.")
            state.voice.pause()
        return self.snapshot(state.guild.id)

    async def resume(self, interaction):
        state = self.check_control(interaction)
        async with state.lock:
            if not state.voice or not state.voice.is_paused():
                raise UserError("Odtwarzanie nie jest wstrzymane.")
            state.voice.resume()
        return self.snapshot(state.guild.id)

    async def skip(self, interaction):
        state = self.check_control(interaction)
        entry = state.current
        if entry is None:
            raise UserError("Nie ma utworu do pominięcia.")
        await self._cancel_entry(state, entry)
        return self.snapshot(state.guild.id)

    async def remove_queued(self, interaction, entry_id):
        state = self.check_control(interaction)
        entry = state.requests.get(entry_id)
        if entry is None:
            raise UserError("Tego utworu nie ma już wśród oczekujących.")
        if entry.requester_id != interaction.user.id and not interaction.permissions.manage_guild:
            raise UserError("Możesz usunąć swoje utwory. Całą kolejką zarządza administracja.")
        await self._cancel_entry(state, entry, queued_only=True)
        return self.snapshot(state.guild.id)

    async def _disconnect_locked(self, state):
        voice = state.voice
        if voice is None:
            return
        state.intentional_disconnect = True
        try:
            async with asyncio.timeout(10):
                await voice.disconnect(force=True)
        except (discord.HTTPException, OSError, TimeoutError) as error:
            log_error(LOG, "Rozłączenie muzyki wymagało zakończenia lokalnego połączenia", error)
            voice.cleanup()
        finally:
            state.voice = None
            state.intentional_disconnect = False

    async def _stop_state(self, state, *, disconnect=True):
        async with state.lock:
            if state.stopping:
                return
            state.stopping = True
            state.generation += 1
            entries = list(state.entries)
            if state.current is not None:
                entries.append(state.current)
            state.entries.clear()
            for entry in entries:
                entry.cancelled, entry.state = True, "cancelled"
                if not entry.ready.done():
                    entry.ready.set_exception(UserError("Zatrzymano kolejkę. Przygotowanie MP3 anulowano."))
                if entry.preparation and not entry.preparation.done():
                    entry.preparation.cancel()
            if state.voice:
                state.voice.stop()
            worker = state.worker
            if worker and worker is not asyncio.current_task():
                worker.cancel()
            state.wake.set()
        await asyncio.gather(*(entry.preparation for entry in entries if entry.preparation), return_exceptions=True)
        if worker and worker is not asyncio.current_task():
            await asyncio.gather(worker, return_exceptions=True)
        for entry in entries:
            await self._dispose(entry)
        async with state.lock:
            state.current = None
            if disconnect:
                await self._disconnect_locked(state)
            state.channel_id = None
            state.stopping = False

    async def stop(self, interaction):
        state = self.check_control(interaction)
        await self._stop_state(state)
        return self.snapshot(state.guild.id)

    async def disconnected(self, guild_id, *, channel_id=None):
        state = self.guilds.get(guild_id)
        if state is not None and not state.intentional_disconnect:
            async with state.lock:
                if state.voice is None or channel_id is not None and state.channel_id != channel_id:
                    return
            # The gateway event is authoritative: is_connected() may still be
            # true until discord.py finishes processing this same disconnect.
            await self._stop_state(state)

    async def shutdown(self):
        self.closing = True
        try:
            async with asyncio.timeout(30):
                await asyncio.gather(*(self._stop_state(state) for state in tuple(self.guilds.values())), return_exceptions=True)
        except TimeoutError:
            LOG.warning("music.shutdown.timeout: pozostałe pliki będą sprzątnięte po restarcie")
        for task in tuple(self.late_cleanups):
            task.cancel()
        if self.late_cleanups:
            await asyncio.gather(*tuple(self.late_cleanups), return_exceptions=True)
