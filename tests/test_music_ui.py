from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from commands.music import Music, MusicControls, queue_embed
from utils.common import UserError


class MusicUiTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_queue_and_untrusted_titles_fit_discord_limits(self):
        rows = [{"id": str(index), "title": "*@everyone`" * 30, "requester_id": 123456789012345678,
                 "state": "preparing", "webpage_url": "https://example.org/private?token=do-not-display"} for index in range(20)]
        snapshot = {"current": rows[0], "queue": rows[1:], "voice_channel_id": 20, "connected": True, "paused": False}
        embed = queue_embed(snapshot)
        self.assertLessEqual(len(embed), 6000)
        self.assertNotIn("do-not-display", str(embed.to_dict()))
        for field in embed.fields:
            self.assertLessEqual(len(field.value), 1024)
        manager = SimpleNamespace(snapshot=lambda _: snapshot)
        cog = SimpleNamespace(manager=manager, require_manager=lambda: manager)
        view = MusicControls(cog, 1)
        self.addCleanup(view.stop)
        self.assertLessEqual(len(view.to_components()), 5)
        with self.assertRaisesRegex(UserError, "innego serwera"):
            await view.interaction_check(SimpleNamespace(guild_id=2, client=SimpleNamespace()))

    async def test_add_acknowledges_before_long_preparation_and_leaves_control_to_manager(self):
        response = SimpleNamespace(done=False)
        response.is_done = lambda: response.done

        async def acknowledge(**kwargs):
            response.done = True
        response.defer = AsyncMock(side_effect=acknowledge)
        interaction = SimpleNamespace(guild_id=1, response=response)
        manager = SimpleNamespace()

        async def enqueue(*args):
            self.assertTrue(response.done)
        manager.enqueue = AsyncMock(side_effect=enqueue)
        cog = SimpleNamespace(require_manager=lambda: manager, manager=manager, render=AsyncMock())
        await Music.add(cog, interaction, "youtube", "https://youtu.be/abcdefghijk")
        manager.enqueue.assert_awaited_once()
        cog.render.assert_awaited_once()
