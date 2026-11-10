"""Exercise the real MP3 -> Discord Opus -> PCM path without a Discord login."""

from array import array
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import discord
import imageio_ffmpeg

from commands.music_engine import MusicManager


class MusicAudioSignalTests(unittest.TestCase):
    def test_all_encoded_packets_decode_to_audible_twenty_ms_stereo(self):
        # Decoder loads the platform's Opus library, including discord.py's
        # bundled DLL on Windows. The bot's FFmpeg encoder does not require it.
        discord.opus.Decoder.get_opus_version()
        executable = imageio_ffmpeg.get_ffmpeg_exe()
        # Keep the fixture in the workspace so an external FFmpeg process can
        # access it even when the system temporary directory is virtualised.
        with TemporaryDirectory(prefix="audio-signal-", dir=Path(__file__).parent) as directory:
            path = Path(directory) / "tone.mp3"
            subprocess.run(
                [executable, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                 "sine=frequency=440:sample_rate=48000", "-t", "0.4", "-ac", "2",
                 "-c:a", "libmp3lame", str(path)],
                check=True, capture_output=True, timeout=15,
            )
            manager = MusicManager(None, None, SimpleNamespace(
                ffmpeg_executable=executable, max_media_seconds=3600))
            entry = SimpleNamespace(track=SimpleNamespace(path=path), source=None)
            source = manager._create_source(entry)
            try:
                packets = list(iter(source.read, b""))
                self.assertTrue(source.is_opus())
                self.assertTrue(path.exists())
            finally:
                source.cleanup()

            vanilla = discord.FFmpegOpusAudio(
                str(path), executable=executable, bitrate=128, stderr=subprocess.DEVNULL,
                before_options="-nostdin -protocol_whitelist file,pipe -f mp3",
                options="-vn -map 0:a:0 -t 3600",
            )
            vanilla_stdout = vanilla._process.stdout
            try:
                expected = [packet for packet in iter(vanilla.read, b"")
                            if not packet.startswith((b"OpusHead", b"OpusTags"))]
            finally:
                vanilla.cleanup()
                if vanilla_stdout is not None:
                    vanilla_stdout.close()
            self.assertEqual(packets, expected, "Wrapper must preserve all encoded audio packets")

            decoder = discord.opus.Decoder()
            decoded = []
            for packet in packets:
                self.assertEqual(decoder.packet_get_nb_channels(packet), 2)
                samples = (decoder.packet_get_nb_frames(packet)
                           * decoder.packet_get_samples_per_frame(packet))
                self.assertEqual(samples, 960, "Each Discord packet must contain 20 ms at 48 kHz")
                pcm = decoder.decode(packet)
                self.assertEqual(len(pcm), 3840, "Expected stereo signed 16-bit PCM")
                decoded.append(pcm)
            pcm = b"".join(decoded)
            samples = array("h", pcm)
            rms = math.sqrt(sum(value * value for value in samples) / len(samples))
            duration = len(pcm) / (48000 * 2 * 2)
            self.assertGreaterEqual(duration, 0.4)
            self.assertLessEqual(duration, 0.44)
            self.assertGreater(rms, 500, "The complete decoded stream must contain audible signal")
            self.assertTrue(source.cleaned.is_set())
            print(f"Audio round trip: {len(packets)} packets, {duration:.3f}s, "
                  f"48 kHz stereo, 20 ms/packet, RMS {rms:.1f}/32768; "
                  "all audio packets identical to vanilla FFmpegOpusAudio")


if __name__ == "__main__":
    unittest.main()
