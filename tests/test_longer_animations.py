import copy
import random
import unittest
from unittest.mock import AsyncMock, patch

import discord

from commands.battle_store import BattleStore, FORMATS, MODES
from commands.battles import battle_embed, money, participant
from commands.case_catalog import CASES, roll_drop
from commands.game_animation import AnimationFrame, MAX_FRAMES, animate_frames, animation_duration, frame_delay
from commands.game_reels import opening_frames, battle_frames
from commands.game_store import GameStore
from commands.game_ui import coins, item_name, safe
from utils.config import open_database


def opening(case_id="starter", count=1):
    items = [dict(roll_drop(case_id, random.Random(index)), id=index + 1) for index in range(count)]
    return {"case_id": case_id, "count": count, "request_id": "test-opening", "items": items,
            "cost": CASES[case_id]["price"] * count, "total_value": sum(item["value"] for item in items)}


def assert_limits(test, embed):
    test.assertIsInstance(embed, discord.Embed)
    test.assertLessEqual(len(embed), 6000)
    test.assertLessEqual(len(embed.title or ""), 256)
    test.assertLessEqual(len(embed.description or ""), 4096)
    test.assertLessEqual(len(embed.fields), 25)
    test.assertLessEqual(len(embed.footer.text or ""), 2048)
    for field in embed.fields:
        test.assertLessEqual(len(field.name), 256)
        test.assertLessEqual(len(field.value), 1024)


class LongerOpeningTests(unittest.TestCase):
    def test_every_case_and_batch_has_longer_bounded_slowing_reel(self):
        for case_id in CASES:
            for count in (1, 10):
                with self.subTest(case=case_id, count=count):
                    result = opening(case_id, count)
                    before = copy.deepcopy(result)
                    frames = opening_frames(result)
                    self.assertEqual(len(frames), 9)
                    self.assertAlmostEqual(animation_duration(frames), 10.6)
                    delays = [frame_delay(frame) for frame in frames]
                    self.assertEqual(delays, sorted(delays))
                    self.assertGreater(delays[-1], delays[0])
                    self.assertEqual(result, before)
                    self.assertGreater(len({frame.description for frame in frames[:-2]}), 4)
                    for frame in frames:
                        assert_limits(self, frame)
                        self.assertNotIn("duration", frame.to_dict())
                        self.assertIn(f"{count} ×", frame.fields[0].value)
                        self.assertIn(coins(result["cost"]), frame.fields[1].value)

    def test_reel_lands_on_real_stattrak_item_and_its_actual_wear_value(self):
        result = opening(count=3)
        best = dict(result["items"][0], name="AK-47 | Wyjątkowy traf", stattrak=True, wear="FN", value=98765)
        result["items"][0] = best
        frames = opening_frames(result)
        for frame in frames[-2:]:
            pointer = next(line for line in frame.description.splitlines() if line.startswith("**➤"))
            self.assertIn(safe(item_name(best), 76), pointer)
            detail = next(field.value for field in frame.fields if "Najlepszy drop" in field.name)
            self.assertIn("FN", detail)
            self.assertIn(coins(best["value"]), detail)
            self.assertIn("StatTrak", detail)
        balance = sum(item["value"] for item in result["items"]) - result["cost"]
        summary = next(field.value for field in frames[-1].fields if "bilans" in field.name)
        self.assertIn(f"+{coins(balance)}", summary)


class LongerBattleTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.store = BattleStore(self.core)
        self.sequence = 0
        self.core.adjust(1, 10, 1_000_000, 900, "fund")

    def battle(self, format="2v2v2", mode="standard", rounds=10):
        self.sequence += 1
        battle = self.store.create(1, 10, f"starter*{rounds}", format, mode, f"create-{self.sequence}", bots=True)
        return self.store.start(1, 10, battle["id"], f"start-{self.sequence}")

    def frames(self, battle):
        return battle_frames(battle, reveal_round=battle_embed, participant=participant, money=money)

    def test_all_formats_and_modes_reveal_all_ten_rounds_below_ninety_seconds(self):
        for format in FORMATS:
            for mode in MODES:
                with self.subTest(format=format, mode=mode):
                    battle = self.battle(format, mode)
                    before = copy.deepcopy(battle)
                    item_count = self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0]
                    frames = self.frames(battle)
                    jackpot = mode in {"jackpot", "under_jackpot"}
                    self.assertEqual(len(frames), 54 if jackpot else 51)
                    self.assertLessEqual(len(frames), MAX_FRAMES)
                    self.assertAlmostEqual(animation_duration(frames), 74.0 if jackpot else 70.2)
                    self.assertLess(animation_duration(frames), 90)
                    self.assertIn("Runda 10/10", frames[-4 if jackpot else -1].title)
                    if jackpot:
                        self.assertIn("Finałowe losowanie", frames[-1].title)
                    self.assertEqual(battle, before)
                    self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], item_count)
                    for frame in frames:
                        assert_limits(self, frame)
                        self.assertNotIn("<@-", str(frame.to_dict()))
                        self.assertNotIn(battle["seed_reveal"], str(frame.to_dict()))
                        self.assertNotIn("**Zwycięzcy**", str(frame.to_dict()))

    def test_last_spin_in_each_round_lands_on_each_saved_player_drop(self):
        battle = self.battle(rounds=2)
        frames = self.frames(battle)
        for index, round_result in enumerate(battle["result"]["rounds"]):
            landed = frames[1 + index * 5 + 3]
            for field, entry in zip(landed.fields, round_result["drops"]):
                pointer = next(line for line in field.value.splitlines() if line.startswith("**➤"))
                self.assertIn(safe(item_name(entry["item"]), 52), pointer)

    def test_terminal_round_score_is_not_mislabeled_as_cumulative_score(self):
        battle = self.battle(mode="terminal", rounds=2)
        frames = self.frames(battle)
        for index, round_result in enumerate(battle["result"]["rounds"]):
            reveal = frames[1 + index * 5 + 4]
            scores = next(field.value for field in reveal.fields if field.name == "🏁 Wynik tej rundy")
            for team in range(1, battle["team_count"] + 1):
                expected = sum(entry["item"]["value"] for entry in round_result["drops"] if entry["team"] == team)
                self.assertIn(f"Drużyna {team} · **{money(expected)}**", scores)
            self.assertFalse(any(field.name == "📊 Suma po tej rundzie" for field in reveal.fields))


class FramePacingTests(unittest.IsolatedAsyncioTestCase):
    async def test_pacing_uses_frame_durations_and_clamps_unsafe_values(self):
        frames = [AnimationFrame(duration=value) for value in (0.1, 1.6, 500, float("nan"), "bad")]
        with patch("commands.game_animation.asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.assertTrue(await animate_frames(AsyncMock(), frames))
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [0.8, 1.6, 3.0, 0.8, 0.8])

    async def test_full_ten_round_animation_is_not_cut_off_at_old_limit(self):
        db = open_database(":memory:")
        self.addCleanup(db.close)
        core = GameStore(db)
        store = BattleStore(core)
        battle = store.create(1, 10, "starter*10", "3v3", "under_terminal", "create", bots=True)
        finished = store.start(1, 10, battle["id"], "start")
        frames = battle_frames(finished, reveal_round=battle_embed, participant=participant, money=money)
        edit = AsyncMock()
        with patch("commands.game_animation.asyncio.sleep", new_callable=AsyncMock):
            self.assertTrue(await animate_frames(edit, frames))
        self.assertEqual(edit.await_count, 51)
        self.assertIn("Runda 10/10", edit.call_args.kwargs["embed"].title)
