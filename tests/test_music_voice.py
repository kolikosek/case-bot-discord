import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import discord

from commands.music_engine import MusicManager
from commands.music_voice import require_voice_dependencies, voice_runtime_state
from utils.common import UserError


class MusicVoiceTests(unittest.IsolatedAsyncioTestCase):
    def test_supported_versions_and_breaking_dave_api_are_checked_without_io(self):
        versions = {"discord.py": "2.7.1", "davey": "0.1.7", "PyNaCl": "1.5.0"}
        with patch("commands.music_voice.metadata.version", side_effect=versions.get):
            self.assertTrue(require_voice_dependencies()["compatible"])
            versions["davey"] = "0.2.0"
            with self.assertRaisesRegex(UserError, "davey 0.2"):
                require_voice_dependencies()

    def test_runtime_report_contains_safe_flags_not_session_secrets(self):
        session = SimpleNamespace(ready=True, key="secret-key", token="secret-token")
        connection = SimpleNamespace(dave_session=session, dave_protocol_version=1, can_encrypt=True)
        voice = SimpleNamespace(is_connected=Mock(return_value=True), _connection=connection,
                                mode="aead_xchacha20_poly1305_rtpsize")
        state = voice_runtime_state(voice)
        self.assertEqual(state, {"connected": True, "dave_protocol": 1, "dave_ready": True,
                                "dave_can_encrypt": True, "transport_mode": voice.mode})
        self.assertNotIn("secret", str(state))
        self.assertFalse(voice_runtime_state(None)["connected"])

    async def test_playback_waits_for_dave_keys_and_reports_timeout_instead_of_silent_play(self):
        voice = Mock(spec=discord.VoiceClient)
        voice.is_connected.return_value = True
        voice._connection = SimpleNamespace(dave_session=SimpleNamespace(ready=False),
                                            dave_protocol_version=1, can_encrypt=False)
        # The transport can be connected while MLS is still preparing keys.
        with self.assertRaisesRegex(UserError, "kluczy DAVE"):
            await MusicManager._wait_for_voice_keys(voice, timeout=0.01)
        asyncio.get_running_loop().call_soon(setattr, voice._connection, "can_encrypt", True)
        await MusicManager._wait_for_voice_keys(voice, timeout=1)
        voice._connection.can_encrypt = False
        voice._connection.dave_protocol_version = 0
        await MusicManager._wait_for_voice_keys(voice, timeout=0.01)
