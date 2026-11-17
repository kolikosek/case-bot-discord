import asyncio
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import discord

from commands.case_catalog import CASES
from commands.cases import Cases, OpeningView, opening_frames
from commands.game_animation import MAX_FRAMES, animate_frames
from commands.game_store import GameStore
from utils.common import UserError


class Response:
    def __init__(self):
        self.done = False
        self.type = None

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done = True
        self.type = discord.InteractionResponseType.deferred_channel_message


class FrameAnimationTests(unittest.IsolatedAsyncioTestCase):
    async def test_frame_rate_is_bounded_and_every_frame_hides_controls_and_mentions(self):
        edit = AsyncMock()
        frames = [discord.Embed(title=str(index)) for index in range(MAX_FRAMES + 7)]
        with patch("commands.game_animation.asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.assertTrue(await animate_frames(edit, frames, delay=0))
        self.assertEqual(edit.await_count, MAX_FRAMES)
        self.assertEqual(sleep.await_count, MAX_FRAMES)
        self.assertTrue(all(call.args[0] >= 0.8 for call in sleep.await_args_list))
        for call in edit.await_args_list:
            self.assertIsNone(call.kwargs["view"])
            self.assertFalse(call.kwargs["allowed_mentions"].everyone)
            self.assertFalse(call.kwargs["allowed_mentions"].users)

    async def test_network_failure_stops_frames_and_log_has_no_webhook_or_secret(self):
        secret = "https://discord.com/api/webhooks/123/token-value-secret"
        edit = AsyncMock(side_effect=OSError(secret))
        with self.assertLogs("discordbot.game.animation", level="WARNING") as logs:
            self.assertFalse(await animate_frames(edit, [discord.Embed()] * 3))
        self.assertEqual(edit.await_count, 1)
        self.assertNotIn(secret, "\n".join(logs.output))
        self.assertIn("OSError", "\n".join(logs.output))

    async def test_identical_frames_keep_their_display_time_without_extra_edits(self):
        first, second = discord.Embed(title="Start"), discord.Embed(title="Wynik")
        edit = AsyncMock()
        with patch("commands.game_animation.asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.assertTrue(await animate_frames(edit, [first, first.copy(), second], first_frame_shown=True))
        edit.assert_awaited_once()
        self.assertIs(edit.call_args.kwargs["embed"], second)
        self.assertEqual(sleep.await_count, 3)

    async def test_cancellation_does_not_get_swallowed_as_network_error(self):
        started = asyncio.Event()

        async def edit(**kwargs):
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(animate_frames(edit, [discord.Embed()]))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_stalled_frame_edit_times_out_and_stops_the_reel(self):
        async def stalled(**kwargs):
            await asyncio.Event().wait()

        edit = AsyncMock(side_effect=stalled)
        with patch("commands.game_animation.FRAME_EDIT_TIMEOUT", 0.01), \
                self.assertLogs("discordbot.game.animation", level="WARNING") as logs:
            self.assertFalse(await animate_frames(edit, [discord.Embed()] * 3))
        self.assertEqual(edit.await_count, 1)
        self.assertIn("TimeoutError", "\n".join(logs.output))


class CaseAnimationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.db.close)
        self.store = GameStore(self.db)
        self.bot = SimpleNamespace(game_store=self.store, settings=lambda _: {"cases_enabled": True})
        self.cog = Cases(self.bot)
        self.sequence = 100

    def interaction(self, user=20):
        self.sequence += 1
        interaction = SimpleNamespace(id=self.sequence, guild_id=10, user=SimpleNamespace(id=user), client=self.bot,
                                      response=Response(), edit_original_response=AsyncMock(),
                                      followup=SimpleNamespace(send=AsyncMock()))
        self.addCleanup(self.stop_views, interaction)
        return interaction

    @staticmethod
    def stop_views(interaction):
        for call in interaction.edit_original_response.call_args_list:
            if (view := call.kwargs.get("view")) is not None:
                view.stop()

    async def test_reel_then_actual_result_and_items_are_committed_before_first_frame(self):
        interaction = self.interaction()
        observed = []

        async def edit(**kwargs):
            self.assertEqual(self.store.inventory(10, 20)["total"], 3)
            self.assertEqual(self.store.account(10, 20)["balance"], 700)
            observed.append(kwargs)

        interaction.edit_original_response.side_effect = edit
        with patch("commands.game_animation.asyncio.sleep", new_callable=AsyncMock):
            await self.cog.open_for(interaction, "starter", 3)
        self.assertEqual(len(observed), len(opening_frames(observed[-1]["view"].result)) + 1)
        self.assertTrue(all(frame["view"] is None for frame in observed[:-1]))
        self.assertIsInstance(observed[-1]["view"], OpeningView)
        result = observed[-1]["view"].result
        self.assertEqual(result["count"], 3)
        self.assertEqual(result["balance"], 700)
        self.assertIn(result["seed"], observed[-1]["embed"].fields[-1].value)
        self.assertEqual(set(item["id"] for item in result["items"]),
                         set(item["id"] for item in self.store.inventory(10, 20)["items"]))
        self.assertFalse(self.cog.opening_users)
        self.assertFalse(self.cog.animation_tasks)

    async def test_duplicate_interaction_shows_saved_result_without_second_animation_or_debit(self):
        interaction = self.interaction()
        with patch("commands.cases.animate_frames", new_callable=AsyncMock, return_value=True) as animate:
            await self.cog.open_for(interaction, "starter", 2)
            first_ids = [item["id"] for item in self.store.inventory(10, 20)["items"]]
            await self.cog.open_for(interaction, "starter", 2)
        self.assertEqual(animate.await_count, 1)
        self.assertEqual(self.store.account(10, 20)["balance"], 800)
        self.assertEqual(first_ids, [item["id"] for item in self.store.inventory(10, 20)["items"]])

    async def test_second_request_during_animation_cannot_charge_or_create_another_opening(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def animate(*args, **kwargs):
            started.set()
            await release.wait()
            return True

        with patch("commands.cases.animate_frames", side_effect=animate):
            task = asyncio.create_task(self.cog.open_for(self.interaction(), "starter", 2))
            try:
                await started.wait()
                with self.assertRaisesRegex(UserError, "otwierane"):
                    await self.cog.open_for(self.interaction(), "starter", 2)
                self.assertEqual(self.store.inventory(10, 20)["total"], 2)
            finally:
                release.set()
                await task
        self.assertEqual(self.store.account(10, 20)["balance"], 800)

    async def test_user_is_reserved_before_discord_acknowledgement(self):
        interaction = self.interaction()
        started, release = asyncio.Event(), asyncio.Event()
        original = interaction.response.defer

        async def defer(**kwargs):
            started.set()
            await release.wait()
            await original(**kwargs)

        interaction.response.defer = defer
        with patch("commands.cases.animate_frames", new_callable=AsyncMock, return_value=True):
            task = asyncio.create_task(self.cog.open_for(interaction, "starter", 1))
            try:
                await started.wait()
                with self.assertRaisesRegex(UserError, "otwierane"):
                    await self.cog.open_for(self.interaction(), "starter", 1)
            finally:
                release.set()
                await task
        self.assertEqual(self.store.account(10, 20)["balance"], 900)

    async def test_frame_network_failure_still_attempts_final_result_and_preserves_items(self):
        interaction = self.interaction()
        interaction.edit_original_response.side_effect = [OSError("unavailable"), None]
        with self.assertLogs("discordbot.game.animation", level="WARNING"):
            await self.cog.open_for(interaction, "starter", 1)
        self.assertEqual(interaction.edit_original_response.await_count, 2)
        self.assertIsInstance(interaction.edit_original_response.call_args.kwargs["view"], OpeningView)
        self.assertEqual(self.store.inventory(10, 20)["total"], 1)
        self.assertEqual(self.store.account(10, 20)["balance"], 900)

    async def test_cog_unload_cancels_only_child_animation_and_keeps_committed_result(self):
        started = asyncio.Event()
        interaction = self.interaction()

        async def animate(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch("commands.cases.animate_frames", side_effect=animate):
            task = asyncio.create_task(self.cog.open_for(interaction, "starter", 1))
            await started.wait()
            await self.cog.cog_unload()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.store.inventory(10, 20)["total"], 1)
        self.assertEqual(self.store.account(10, 20)["balance"], 900)
        self.assertIsInstance(interaction.edit_original_response.call_args.kwargs["view"], OpeningView)
        self.assertFalse(self.cog.animation_tasks)
        self.assertFalse(self.cog.opening_users)
        with self.assertRaisesRegex(UserError, "wyłączany"):
            await self.cog.open_for(self.interaction(), "starter", 1)

    async def test_unload_while_acknowledgement_is_pending_cannot_charge_after_unload(self):
        interaction = self.interaction()
        started, release = asyncio.Event(), asyncio.Event()

        async def defer(**kwargs):
            started.set()
            await release.wait()

        interaction.response.defer = defer
        task = asyncio.create_task(self.cog.open_for(interaction, "starter", 1))
        try:
            await started.wait()
            await self.cog.cog_unload()
        finally:
            release.set()
        with self.assertRaisesRegex(UserError, "wyłączany"):
            await task
        self.assertEqual(self.store.inventory(10, 20)["total"], 0)
        self.assertEqual(self.store.account(10, 20)["balance"], 1000)

    async def test_insufficient_funds_starts_no_frames_and_releases_user_reservation(self):
        with patch("commands.cases.animate_frames", new_callable=AsyncMock) as animate:
            with self.assertRaisesRegex(UserError, "Brakuje"):
                await self.cog.open_for(self.interaction(), "diamond", 10)
        animate.assert_not_awaited()
        self.assertFalse(self.cog.opening_users)
        self.assertFalse(self.cog.animation_tasks)
        self.assertEqual(self.store.inventory(10, 20)["total"], 0)

    async def test_stalled_final_edit_releases_admission_and_keeps_committed_items(self):
        interaction = self.interaction()

        async def stalled(**kwargs):
            await asyncio.Event().wait()

        interaction.edit_original_response.side_effect = stalled
        with patch("commands.cases.animate_frames", new_callable=AsyncMock, return_value=True), \
                patch("commands.cases.RESULT_EDIT_TIMEOUT", 0.01), \
                self.assertLogs("discordbot.cases", level="WARNING") as logs:
            await self.cog.open_for(interaction, "starter", 1)
            self.assertFalse(self.cog.opening_users)
            self.assertFalse(self.cog.animation_tasks)
            self.assertEqual(self.store.inventory(10, 20)["total"], 1)
            self.assertEqual(self.store.account(10, 20)["balance"], 900)
            await self.cog.open_for(self.interaction(), "starter", 1)
        self.assertIn("TimeoutError", "\n".join(logs.output))
        self.assertEqual(self.store.inventory(10, 20)["total"], 2)
        self.assertEqual(self.store.account(10, 20)["balance"], 800)

    async def test_unexpected_final_render_failure_is_not_hidden_as_network_error(self):
        interaction = self.interaction()
        interaction.edit_original_response.side_effect = ValueError("unexpected bug")
        with patch("commands.cases.animate_frames", new_callable=AsyncMock, return_value=True):
            with self.assertRaisesRegex(ValueError, "unexpected bug"):
                await self.cog.open_for(interaction, "starter", 1)
        self.assertFalse(self.cog.opening_users)
        self.assertFalse(self.cog.animation_tasks)
        self.assertEqual(self.store.inventory(10, 20)["total"], 1)

    def test_all_catalogue_reels_fit_embed_limits_and_do_not_expose_result_seed(self):
        for key, case in CASES.items():
            item = {**case["drops"][0], "id": 1, "wear": "FT", "stattrak": False, "float_value": 0.2, "pattern": 1}
            frames = opening_frames({"case_id": key, "count": 10, "cost": case["price"] * 10, "request_id": "demo", "items": [item]})
            self.assertGreater(len(frames), 4)
            for frame in frames:
                self.assertLessEqual(len(frame), 6000)
                self.assertTrue(all(len(field.value) <= 1024 for field in frame.fields))
                self.assertIn(case["name"], frame.title)
                self.assertNotIn("Seed", str(frame.to_dict()))
