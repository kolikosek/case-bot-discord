import asyncio
from dataclasses import replace
import json
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from commands.music_provider import (MusicConfig, MusicProvider, PublicResolver, find_ffmpeg,
                                     normalize_youtube_url, validate_https_url)
from utils.common import UserError


VIDEO = "https://www.youtube.com/watch?v=BaW_jenozKc"


class Stream:
    def __init__(self, body):
        self.body = body

    async def iter_chunked(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]


class Response:
    def __init__(self, body=b"", status=200, headers=None):
        self.content, self.status = Stream(body), status
        self.headers = headers or {"Content-Type": "audio/mpeg"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class Session:
    def __init__(self, *, post=None, gets=()):
        self.post_result = post
        self.gets, self.calls = iter(gets), []

    def post(self, endpoint, **kwargs):
        self.calls.append(("post", endpoint, kwargs))
        return self.post_result

    def get(self, endpoint, **kwargs):
        self.calls.append(("get", endpoint, kwargs))
        return next(self.gets)


class MusicProviderTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_root = Path(__file__).resolve().parents[1] / ".test-music-provider"
        cls.test_root.mkdir(exist_ok=True)
        cls.directory = TemporaryDirectory(dir=cls.test_root)
        cls.ffmpeg = find_ffmpeg()
        fixture = Path(cls.directory.name) / "tone.mp3"
        subprocess.run([cls.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=0.2", "-c:a", "libmp3lame", "-b:a", "64k", str(fixture)],
                       check=True, capture_output=True, timeout=15)
        cls.mp3 = fixture.read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def setUp(self):
        self.temp = TemporaryDirectory(dir=self.test_root)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "audio"
        self.config = MusicConfig(temp_dir=self.root, ffmpeg_executable=self.ffmpeg)

    def provider(self, session, config=None):
        result = MusicProvider(config or self.config, session=session)
        self.addAsyncCleanup(result.close)
        return result

    async def test_url_normalization_and_dns_pinning_reject_private_destinations(self):
        for url in (VIDEO + "&list=PL123", "https://youtu.be/BaW_jenozKc?si=tracking",
                    "https://m.youtube.com/shorts/BaW_jenozKc", "https://www.youtube.com/live/BaW_jenozKc"):
            self.assertEqual(normalize_youtube_url(url), VIDEO)
        for url in ("http://youtu.be/BaW_jenozKc", "https://youtube.com.evil.test/watch?v=BaW_jenozKc",
                    "https://youtube.com/playlist?list=abc", "https://user@youtu.be/BaW_jenozKc",
                    "https://127.0.0.1/a.mp3", "https://[::1]/a.mp3", "https://example.org:8443/a.mp3"):
            with self.subTest(url=url), self.assertRaises(UserError):
                normalize_youtube_url(url) if "youtu" in url else validate_https_url(url)
        loop = asyncio.get_running_loop()
        public = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))
        private = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))
        with patch.object(loop, "getaddrinfo", new=AsyncMock(return_value=[public])):
            records = await PublicResolver().resolve("public.example", 443)
        self.assertEqual(records[0]["host"], "93.184.216.34")
        self.assertEqual(records[0]["flags"], socket.AI_NUMERICHOST)
        with patch.object(loop, "getaddrinfo", new=AsyncMock(return_value=[public, private])):
            with self.assertRaises(UserError):
                await PublicResolver().resolve("rebind.example", 443)

    async def test_samplecut_real_mp3_retained_until_owner_cleanup(self):
        reply = json.dumps({"download_url": "https://audio.example/file.mp3", "title": "Próba", "format": "mp3", "track_duration_sec": 0.2}).encode()
        session = Session(post=Response(reply, 201), gets=[Response(self.mp3)])
        provider = self.provider(session)
        track = await provider.youtube("https://youtu.be/BaW_jenozKc")
        self.assertTrue(track.path.exists())
        self.assertGreater(track.duration, 0)
        self.assertEqual(track.webpage_url, VIDEO)
        self.assertEqual(session.calls[0][2]["json"], {"url": VIDEO, "format": "mp3", "response": "url"})
        track.cleanup()
        track.cleanup()
        self.assertFalse(track.path.exists())

    async def test_signed_uppercase_attachment_works_and_expired_cdn_is_clear(self):
        attachment = SimpleNamespace(filename="Piosenka.MP3", size=len(self.mp3),
                                     url="https://cdn.discordapp.com/attachments/1/2/Piosenka.MP3?ex=123&hm=signature")
        provider = self.provider(Session(gets=[Response(self.mp3), Response(status=403)]))
        track = await provider.attachment(attachment)
        self.assertTrue(track.path.exists())
        track.cleanup()
        with self.assertRaisesRegex(UserError, "Prześlij plik ponownie"):
            await provider.attachment(attachment)
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_bad_download_redirect_size_and_corrupt_audio_leave_no_files(self):
        examples = [([Response(status=302, headers={"Location": "https://127.0.0.1/private.mp3"})], self.config),
                    ([Response(self.mp3, headers={"Content-Length": "99999999"})], self.config),
                    ([Response(b"<html>not audio</html>")], self.config),
                    ([Response(self.mp3)], replace(self.config, max_media_bytes=10))]
        for replies, config in examples:
            provider = self.provider(Session(gets=replies), config)
            with self.assertRaises(UserError):
                await provider.direct_mp3("https://public.example/audio.mp3")
            self.assertEqual(list(self.root.iterdir()), [])

    async def test_cancellation_cleans_partial_download(self):
        started, never = asyncio.Event(), asyncio.Event()

        class BlockingStream:
            async def iter_chunked(self, size):
                yield b"ID3partial"
                started.set()
                await never.wait()

        response = Response()
        response.content = BlockingStream()
        provider = self.provider(Session(gets=[response]))
        task = asyncio.create_task(provider.direct_mp3("https://public.example/audio.mp3"))
        await started.wait()
        self.assertTrue(list(self.root.iterdir()))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_startup_cleanup_preserves_active_and_unrelated_files(self):
        provider = self.provider(Session(gets=[Response(self.mp3)]))
        track = await provider.direct_mp3("https://public.example/audio.mp3")
        stale = self.root / ("music-" + "a" * 32 + ".mp3.part")
        stale.write_bytes(b"partial")
        unrelated = self.root / "keep.mp3"
        unrelated.write_bytes(b"keep")
        provider.startup_cleanup()
        self.assertFalse(stale.exists())
        self.assertTrue(track.path.exists())
        self.assertTrue(unrelated.exists())
        track.cleanup()

    async def test_provider_rate_limit_bad_json_and_alternate_contract(self):
        for response in (Response(b"{}", 429, {"Retry-After": "60"}), Response(b"<html>error</html>", 200)):
            provider = self.provider(Session(post=response))
            with self.assertRaises(UserError):
                await provider.youtube(VIDEO)
        with patch.dict("os.environ", {"MUSIC_PROVIDER": "ytmp3ge"}):
            self.assertEqual(MusicConfig.from_env().provider, "ytmp3_ge")
        session = Session(post=Response(json.dumps({"success": True, "downloadUrl": "https://public.example/a.mp3", "duration": "0:01"}).encode()),
                          gets=[Response(self.mp3)])
        provider = self.provider(session, replace(self.config, provider="ytmp3_ge"))
        track = await provider.youtube(VIDEO)
        self.assertEqual(session.calls[0][2]["data"]["youtube_url"], VIDEO)
        track.cleanup()


if __name__ == "__main__":
    unittest.main()
