import asyncio
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from commands.battle_store import FORMATS, MODES
from commands.battles import BattlePanel, Battles, battle_animation_frames, battle_embed
from commands.game_store import GameStore
from commands.game_animation import MAX_FRAMES
from utils.common import UserError
from utils.config import open_database


class BattleAnimationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = open_database(":memory:")
        self.core = GameStore(self.db)
        self.edits = []

        async def edit(**kwargs):
            self.edits.append(kwargs)

        async def history(**kwargs):
            if False:
                yield None

        self.message = SimpleNamespace(id=30, edit=AsyncMock(side_effect=edit))
        self.channel = SimpleNamespace(id=20, guild=SimpleNamespace(id=1), history=history,
                                       fetch_message=AsyncMock(return_value=self.message), send=AsyncMock(return_value=self.message))
        self.bot = SimpleNamespace(game_store=self.core, user=SimpleNamespace(id=999), get_channel=lambda _: self.channel,
                                   settings=lambda _: {"cases_enabled": True})
        self.cog = Battles(self.bot)
        self.requests = 100

    async def asyncTearDown(self):
        await self.cog.cog_unload()
        self.db.close()

    def req(self):
        self.requests += 1
        return str(self.requests)

    def interaction(self, user_id=10, guild_id=1):
        return SimpleNamespace(id=int(self.req()), guild_id=guild_id, user=SimpleNamespace(id=user_id),
                               permissions=SimpleNamespace(administrator=False), client=self.bot)

    def create(self, format="1v1", mode="standard", rounds=2):
        battle = self.cog.store.create(1, 10, f"starter*{rounds}", format, mode, self.req(), channel_id=20, bots=True)
        self.cog.store.bind_message(1, battle["id"], 20, 30)
        return self.cog.store.get(1, battle["id"])

    async def test_public_animation_reveals_saved_rounds_then_restores_final_controls(self):
        battle = self.create()
        original_start = self.cog.store.start
        with patch("commands.battles.defer", new_callable=AsyncMock), patch("commands.battles.reply", new_callable=AsyncMock) as reply, \
                patch("commands.game_animation.asyncio.sleep", new_callable=AsyncMock), \
                patch.object(self.cog.store, "start", wraps=original_start) as start:
            await self.cog.perform(self.interaction(), "start", battle["id"])
        finished = self.cog.store.get(1, battle["id"])
        self.assertEqual(start.call_count, 1)
        self.assertEqual(finished["status"], "finished")
        self.assertEqual(len(self.edits), len(battle_animation_frames(finished)) + 1)
        self.assertTrue(all(edit["view"] is None for edit in self.edits[:-1]))
        self.assertEqual([item.custom_id for item in self.edits[-1]["view"].children], ["cases:battle:result"])
        self.assertIn("Zwycięzcy", str(self.edits[-1]["embed"].to_dict()))
        self.assertEqual(finished["dirty"], 0)
        self.assertEqual(self.cog.animations, {})
        self.assertEqual(reply.await_count, 2)

    async def test_duplicate_start_and_recovery_cannot_spoil_or_reroll_active_animation(self):
        battle = self.create()
        started, release = asyncio.Event(), asyncio.Event()

        async def blocked_frames(edit, frames, **kwargs):
            started.set()
            await release.wait()
            return True

        with patch("commands.battles.defer", new_callable=AsyncMock), patch("commands.battles.reply", new_callable=AsyncMock) as reply, \
                patch("commands.battles.animate_frames", side_effect=blocked_frames) as animate:
            first = asyncio.create_task(self.cog.perform(self.interaction(), "start", battle["id"]))
            await asyncio.wait_for(started.wait(), 1)
            count = self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0]
            finished = self.cog.store.get(1, battle["id"])
            self.assertFalse(await self.cog.publish(finished))
            await self.cog.show(self.interaction(), battle["id"])
            self.assertIn("Trwa odkrywanie", reply.call_args.args[1])
            await self.cog.perform(self.interaction(), "start", battle["id"])
            self.assertEqual(animate.await_count, 1)
            self.assertEqual(self.edits, [])
            release.set()
            await asyncio.wait_for(first, 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], count)
        self.assertEqual(len(self.edits), 1)

    async def test_failed_transient_edit_still_publishes_result_without_extra_awards(self):
        battle = self.create()
        self.message.edit.side_effect = [OSError("lost connection"), None]
        with patch("commands.battles.defer", new_callable=AsyncMock), patch("commands.battles.reply", new_callable=AsyncMock):
            await self.cog.perform(self.interaction(), "start", battle["id"])
        result = self.cog.store.get(1, battle["id"])
        actual = sum(len(allocation["item_ids"]) for allocation in result["result"]["allocations"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], actual)
        self.assertEqual(self.message.edit.await_count, 2)
        self.assertIsNotNone(self.message.edit.call_args.kwargs["view"])
        self.assertEqual(result["dirty"], 0)

    async def test_unload_cancels_animation_and_final_result_remains_recoverable(self):
        battle = self.create()
        started = asyncio.Event()

        async def never_finishes(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch("commands.battles.defer", new_callable=AsyncMock), patch("commands.battles.reply", new_callable=AsyncMock), \
                patch("commands.battles.animate_frames", side_effect=never_finishes):
            command = asyncio.create_task(self.cog.perform(self.interaction(), "start", battle["id"]))
            await asyncio.wait_for(started.wait(), 1)
            await self.cog.cog_unload()
            with self.assertRaises(asyncio.CancelledError):
                await command
        self.assertEqual(self.cog.animations, {})
        finished = self.cog.store.get(1, battle["id"])
        self.assertEqual(finished["status"], "finished")
        self.assertEqual(finished["dirty"], 0)
        self.assertEqual(len(self.edits), 1)

    async def test_network_loss_on_final_publication_keeps_dirty_for_restart(self):
        battle = self.create()
        self.message.edit.side_effect = OSError("offline")
        with patch("commands.battles.defer", new_callable=AsyncMock), patch("commands.battles.reply", new_callable=AsyncMock):
            await self.cog.perform(self.interaction(), "start", battle["id"])
        finished = self.cog.store.get(1, battle["id"])
        self.assertEqual(finished["status"], "finished")
        self.assertEqual(finished["dirty"], 1)
        self.assertIn(battle["id"], [row["id"] for row in self.cog.store.panels_to_refresh()])
        self.assertEqual(self.cog.animations, {})

    async def test_stalled_publication_times_out_and_remains_pending_for_recovery(self):
        battle = self.create()
        finished = self.cog.store.start(1, 10, battle["id"], self.req())

        async def stalled_edit(**kwargs):
            await asyncio.Event().wait()

        self.message.edit.side_effect = stalled_edit
        self.assertFalse(await self.cog.publish(finished, timeout=0.01))
        self.assertEqual(self.cog.store.get(1, battle["id"])["dirty"], 1)

    async def test_unload_during_defer_blocks_late_start_before_commit(self):
        battle = self.create()

        async def shutdown_while_deferred(interaction):
            await self.cog.cog_unload()

        with patch("commands.battles.defer", side_effect=shutdown_while_deferred):
            with self.assertRaisesRegex(UserError, "zamykany"):
                await self.cog.perform(self.interaction(), "start", battle["id"])
        self.assertEqual(self.cog.store.get(1, battle["id"])["status"], "waiting")
        self.assertEqual(self.cog.animations, {})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], 0)

    async def test_bot_controls_are_persistent_and_use_unique_ids(self):
        panel = BattlePanel(self.cog, teams=3)
        self.addCleanup(panel.stop)
        self.assertTrue(panel.is_persistent())
        self.assertEqual(len(panel.children), 8)
        self.assertEqual(len({item.custom_id for item in panel.children}), 8)
        self.assertEqual(len(panel.bot_team.options), 3)
        finished = BattlePanel(self.cog, teams=3, finished=True)
        self.addCleanup(finished.stop)
        self.assertEqual([item.custom_id for item in finished.children], ["cases:battle:result"])

    async def test_all_formats_modes_frames_and_bot_mentions_fit_discord_limits(self):
        self.core.adjust(1, 10, 1_000_000, 10, self.req())
        for format in FORMATS:
            for mode in MODES:
                with self.subTest(format=format, mode=mode):
                    battle = self.create(format, mode, rounds=10)
                    finished = self.cog.store.start(1, 10, battle["id"], self.req())
                    frames = battle_animation_frames(finished)
                    self.assertGreater(len(frames), 21)
                    self.assertLessEqual(len(frames), MAX_FRAMES)
                    self.assertEqual(sum((frame.footer.text or "").startswith("Odkryto rundę") for frame in frames), 10)
                    for embed in [*frames, battle_embed(finished)]:
                        data = str(embed.to_dict())
                        self.assertNotIn("<@-", data)
                        self.assertLessEqual(len(embed), 6000)
                        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
                    self.assertNotIn(finished["seed_reveal"], str([frame.to_dict() for frame in frames]))

    async def test_bot_only_winner_is_explained_as_discarded_rewards(self):
        battle = self.create(rounds=1)
        human_drop = {"name": "A", "rarity": "milspec", "wear": "FT", "value": 1,
                      "stattrak": False, "float_value": 0.2, "pattern": 0}
        bot_drop = {**human_drop, "value": 100}
        with patch("commands.battle_store.roll_drop", side_effect=[human_drop, bot_drop]):
            finished = self.cog.store.start(1, 10, battle["id"], self.req())
        data = str(battle_embed(finished).to_dict())
        self.assertIn("przepadają", data)
        self.assertNotIn("<@-", data)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], 0)

    async def test_legacy_saved_human_results_still_render(self):
        battle = self.cog.store.create(1, 10, "starter", "1v1", "standard", self.req())
        self.cog.store.join(1, 11, battle["id"], 2, self.req())
        finished = self.cog.store.start(1, 10, battle["id"], self.req())
        legacy = copy.deepcopy(finished)
        for row in [*legacy["result"]["allocations"], *legacy["result"]["pool"]]:
            row.pop("is_bot", None)
            row.pop("bot_name", None)
            row.pop("discarded", None)
        for round in legacy["result"]["rounds"]:
            for row in round["drops"]:
                row.pop("is_bot", None)
                row.pop("bot_name", None)
        self.assertLessEqual(len(battle_embed(legacy)), 6000)
        frames = battle_animation_frames(legacy)
        self.assertTrue(frames)
        self.assertIn("1/1", frames[-1].footer.text)
