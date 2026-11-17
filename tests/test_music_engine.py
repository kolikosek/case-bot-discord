import asyncio
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from commands.music_engine import MusicManager, _Entry, _StderrTail
from utils.common import UserError


class Track:
    def __init__(self, path):
        self.path, self.title, self.webpage_url, self.duration = path, path.stem, None, 1.0
        self.reader_closed = None
        self.cleanups = 0

    def cleanup(self):
        if self.reader_closed is not None:
            assert self.reader_closed.is_set(), "MP3 deleted before its audio reader closed"
        self.path.unlink(missing_ok=True)
        self.cleanups += 1


class Source:
    def __init__(self, track):
        self.cleaned, self.stderr = threading.Event(), _StderrTail()
        self.track = track
        track.reader_closed = self.cleaned

    def cleanup(self):
        self.cleaned.set()


class Player(threading.Thread):
    def __init__(self, source, after):
        super().__init__(daemon=True)
        self.source, self.after = source, after
        self.release = threading.Event()
        self.error = None
        self.file_present_after_callback = False

    def run(self):
        self.release.wait(5)
        self.after(self.error)
        self.file_present_after_callback = self.source.track.path.is_file()
        self.source.cleanup()


class Voice:
    def __init__(self, guild, channel):
        self.guild, self.channel, self.connected, self.paused = guild, channel, True, False
        self._player = None
        self.players = []

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return bool(self._player and self._player.is_alive() and not self.paused)

    def is_paused(self):
        return bool(self._player and self.paused)

    def play(self, source, *, after):
        self._player = Player(source, after)
        self.players.append(self._player)
        self._player.start()

    def stop(self):
        if self._player:
            self._player.release.set()
            self._player = None

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    async def disconnect(self, **kwargs):
        self.stop()
        self.connected = False
        self.guild.voice_client = None

    def cleanup(self):
        self.connected = False


class Provider:
    def __init__(self, directory):
        self.directory, self.calls, self.started, self.gates, self.tracks = Path(directory), [], {}, {}, []

    async def youtube(self, value):
        self.calls.append(value)
        self.started.setdefault(value, asyncio.Event()).set()
        if value == "bad":
            raise UserError("Uszkodzony plik")
        path = self.directory / f"{len(self.calls)}-{value}.mp3"
        path.write_bytes(b"fake MP3")
        track = Track(path)
        self.tracks.append(track)
        try:
            if value in self.gates:
                await self.gates[value].wait()
            return track
        except asyncio.CancelledError:
            track.cleanup()
            raise

    attachment = direct_mp3 = youtube


async def until(predicate):
    for _ in range(300):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("expected state was not reached")


class MusicEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.provider = Provider(self.directory.name)
        self.guild = SimpleNamespace(id=1, voice_client=None, me=SimpleNamespace(voice=None))
        self.channel = SimpleNamespace(id=5, permissions_for=lambda _: SimpleNamespace(view_channel=True, connect=True, speak=True))
        self.voice = Voice(self.guild, self.channel)
        self.connections = 0

        async def connect(**kwargs):
            self.connections += 1
            self.voice.connected = True
            self.guild.voice_client = self.voice
            return self.voice

        self.channel.connect = connect
        self.guild.get_channel = lambda number: self.channel if number == 5 else None
        self.text = SimpleNamespace(send=AsyncMock())
        self.bot = SimpleNamespace(get_channel=lambda _: self.text)
        self.config = SimpleNamespace(queue_limit=20, idle_seconds=60, ffmpeg_executable="ffmpeg", max_media_seconds=3600)
        self.manager = MusicManager(self.bot, self.provider, self.config)

        def create_source(entry):
            entry.source = Source(entry.track)
            return entry.source

        self.manager._create_source = create_source

    async def asyncTearDown(self):
        await self.manager.shutdown()

    def interaction(self, request=100, *, channel=None):
        return SimpleNamespace(id=request, guild=self.guild, guild_id=1, channel_id=9,
                               user=SimpleNamespace(id=10, voice=SimpleNamespace(channel=channel or self.channel)))

    async def test_file_lasts_through_audio_thread_callback_then_deletes_and_retry_does_not_replay(self):
        interaction = self.interaction()
        result = await self.manager.enqueue(interaction, "youtube", "first")
        await until(lambda: len(self.voice.players) == 1)
        track, player = self.provider.tracks[0], self.voice.players[0]
        self.assertTrue(track.path.is_file())
        self.assertEqual(result["entry"]["requester_id"], 10)
        player.release.set()
        await until(lambda: not track.path.exists())
        self.assertTrue(player.file_present_after_callback)
        self.assertTrue(track.reader_closed.is_set())
        repeated = await self.manager.enqueue(interaction, "youtube", "first")
        self.assertEqual(repeated["entry"]["state"], "finished")
        self.assertEqual(self.provider.calls, ["first"])

    async def test_prepare_error_advances_to_next_track(self):
        results = await asyncio.gather(self.manager.enqueue(self.interaction(1), "youtube", "bad"),
                                       self.manager.enqueue(self.interaction(2), "youtube", "good"), return_exceptions=True)
        self.assertIsInstance(results[0], UserError)
        await until(lambda: len(self.voice.players) == 1)
        self.assertEqual(self.manager.snapshot(1)["current"]["title"], "2-good")
        self.voice.players[-1].release.set()
        await until(lambda: self.manager.snapshot(1)["current"] is None)
        self.assertFalse(any(Path(self.directory.name).iterdir()))

    async def test_stop_during_download_cleans_partial_file_and_cannot_resurrect_old_queue(self):
        self.provider.gates["slow"] = asyncio.Event()
        task = asyncio.create_task(self.manager.enqueue(self.interaction(), "youtube", "slow"))
        await until(lambda: "slow" in self.provider.started)
        await self.manager.stop(self.interaction(2))
        with self.assertRaises(UserError):
            await task
        self.provider.gates["slow"].set()
        self.assertFalse(any(Path(self.directory.name).iterdir()))
        self.assertEqual(self.manager.snapshot(1)["queue"], [])
        self.assertFalse(self.voice.players)
        await self.manager.enqueue(self.interaction(3), "youtube", "fresh")
        await until(lambda: len(self.voice.players) == 1)

    async def test_remove_queued_track_checks_ownership_and_keeps_current_track(self):
        await self.manager.enqueue(self.interaction(1), "youtube", "current")
        await until(lambda: self.voice.is_playing())
        queued = await self.manager.enqueue(self.interaction(2), "youtube", "queued")
        stranger = self.interaction(3)
        stranger.user.id = 11
        stranger.permissions = SimpleNamespace(manage_guild=False)
        with self.assertRaisesRegex(UserError, "swoje utwory"):
            await self.manager.remove_queued(stranger, queued["entry"]["id"])
        result = await self.manager.remove_queued(self.interaction(4), queued["entry"]["id"])
        self.assertFalse(result["queue"])
        self.assertEqual(result["current"]["id"], "1")
        self.assertTrue(self.voice.is_playing())
        self.assertFalse(self.provider.tracks[1].path.exists())
        with self.assertRaisesRegex(UserError, "oczekujących"):
            await self.manager.remove_queued(self.interaction(5), "1")

    async def test_parallel_preparations_keep_fifo_and_skip_releases_file_before_next_play(self):
        self.provider.gates["slow"] = asyncio.Event()
        first = asyncio.create_task(self.manager.enqueue(self.interaction(1), "youtube", "slow"))
        await until(lambda: "slow" in self.provider.started)
        second = await self.manager.enqueue(self.interaction(2), "attachment", "quick")
        self.assertEqual(second["position"], 2)
        self.assertEqual(self.connections, 0)
        self.provider.gates["slow"].set()
        await first
        await until(lambda: len(self.voice.players) == 1)
        await self.manager.skip(self.interaction(3))
        await until(lambda: len(self.voice.players) == 2)
        self.assertFalse(self.provider.tracks[0].path.exists())
        self.assertEqual(self.connections, 1)
        self.assertEqual(self.manager.snapshot(1)["current"]["title"], "2-quick")

    async def test_single_voice_owner_and_same_channel_controls_and_disconnect_cleanup(self):
        self.guild.voice_client = object()
        with self.assertRaisesRegex(UserError, "inny moduł"):
            await self.manager.enqueue(self.interaction(), "youtube", "first")
        self.assertFalse(self.provider.calls)
        self.guild.voice_client = None
        await self.manager.enqueue(self.interaction(), "youtube", "first")
        await until(lambda: len(self.voice.players) == 1)
        await self.manager.pause(self.interaction())
        self.assertTrue(self.manager.snapshot(1)["paused"])
        with self.assertRaisesRegex(UserError, "tym samym"):
            await self.manager.resume(self.interaction(channel=SimpleNamespace(id=6)))
        await self.manager.resume(self.interaction())
        await self.manager.disconnected(1, channel_id=999)
        self.assertTrue(self.voice.connected)
        await self.manager.disconnected(1, channel_id=5)
        self.assertFalse(any(Path(self.directory.name).iterdir()))
        self.assertIsNone(self.manager.snapshot(1)["voice_channel_id"])

    async def test_real_mp3_decodes_to_actual_opus_without_local_opus_encoder(self):
        import imageio_ffmpeg
        executable = imageio_ffmpeg.get_ffmpeg_exe()
        path = Path(self.directory.name) / "actual.mp3"
        command = [executable, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                   "-t", "0.12", "-c:a", "libmp3lame", str(path)]
        await asyncio.to_thread(subprocess.run, command, check=True, timeout=10, capture_output=True)
        manager = MusicManager(self.bot, self.provider, SimpleNamespace(ffmpeg_executable=executable, max_media_seconds=3600))
        entry = _Entry("actual", "attachment", None, 10, 9, 5, 0, asyncio.get_running_loop().create_future(), "Actual")
        entry.track = Track(path)
        try:
            source = await asyncio.to_thread(manager._create_source, entry)
            packet = await asyncio.to_thread(source.read)
            self.assertTrue(packet)
            self.assertFalse(packet.startswith((b"OpusHead", b"OpusTags")))
            self.assertTrue(source.is_opus())
            self.assertTrue(path.exists())
            await asyncio.to_thread(source.cleanup)
            entry.track.reader_closed = source.cleaned
            entry.track.cleanup()
            self.assertFalse(path.exists())
        finally:
            if entry.source:
                await asyncio.to_thread(entry.source.cleanup)


if __name__ == "__main__":
    unittest.main()
