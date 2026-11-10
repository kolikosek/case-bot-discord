import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from commands.battle_store import BattleStore, FORMATS, MODES, seeded_rng
from commands.battles import Battles, battle_animation_frames, battle_embed
from commands.game_store import GameStore
from utils.config import open_database


def drop(value):
    return {"name": f"Skin za {value}", "rarity": "milspec", "wear": "FT", "value": value,
            "stattrak": False, "float_value": 0.25, "pattern": 12}


class RushTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.store = BattleStore(self.core)
        self.sequence = 0

    def req(self):
        self.sequence += 1
        return f"rush-{self.sequence}"

    def create(self, mode="point_rush", format="1v1", rounds=3, *, bots=False, seed="11" * 32):
        self.core.adjust(1, 10, 100000, 900, self.req())
        with patch.dict(BattleStore.create.__globals__, {"secrets": Mock(token_hex=Mock(return_value=seed))}):
            battle = self.store.create(1, 10, f"starter*{rounds}", format, mode, self.req(), bots=bots, now=100)
        if not bots:
            teams, size = FORMATS[format]
            for seat in range(1, teams * size):
                self.core.adjust(1, 10 + seat, 100000, 900, self.req())
                self.store.join(1, 10 + seat, battle["id"], seat // size + 1, self.req(), now=100)
        return self.store.get(1, battle["id"])

    def finish(self, battle, values, request=None):
        with patch.dict(BattleStore.start.__globals__, {"roll_drop": Mock(side_effect=[drop(value) for value in values])}):
            return self.store.start(1, 10, battle["id"], request or self.req(), now=101)

    def test_point_rush_more_rounds_beats_much_more_total_value(self):
        result = self.finish(self.create(), [1000, 1, 1, 2, 1, 2])["result"]
        self.assertEqual(result["winning_team"], 2)
        self.assertEqual([team["total"] for team in result["teams"]], [1002, 5])
        self.assertEqual([team["points"] for team in result["teams"]], [1, 2])
        self.assertEqual([team["score"] for team in result["teams"]], [1, 2])
        self.assertEqual(result["pool_value"], 1007)
        self.assertEqual(result["allocations"][0]["value"], 1007)

    def test_crazy_rush_awards_lowest_round_and_still_uses_most_points(self):
        result = self.finish(self.create("crazy_rush"), [1, 1000, 2, 1, 2, 1])["result"]
        self.assertEqual(result["winning_team"], 2)
        self.assertEqual([team["total"] for team in result["teams"]], [5, 1002])
        self.assertEqual([team["points"] for team in result["teams"]], [1, 2])
        self.assertEqual([round["winning_teams"] for round in result["rounds"]], [[1], [2], [2]])

    def test_team_rounds_compare_sum_of_teammates_rather_than_single_best_drop(self):
        battle = self.finish(self.create(format="2v2"), [100, 1, 60, 60, 100, 1, 60, 60, 100, 100, 1, 1])
        result = battle["result"]
        self.assertEqual(result["winning_team"], 2)
        self.assertEqual([team["points"] for team in result["teams"]], [1, 2])
        self.assertEqual(result["rounds"][0]["scores"], [
            {"team": 1, "value": 101, "point": 0, "points": 0},
            {"team": 2, "value": 120, "point": 1, "points": 1},
        ])
        self.assertEqual(len({award["value"] for award in result["allocations"]}), 1)
        self.assertEqual(sum(award["value"] for award in result["allocations"]), result["pool_value"] + result["bonus_value"])

    def test_tied_round_awards_one_point_to_every_tied_team(self):
        for mode, values in (("point_rush", [50, 50, 1, 1, 60, 60]), ("crazy_rush", [1, 1, 50, 60, 1, 1])):
            with self.subTest(mode=mode):
                result = self.finish(self.create(mode, "1v1v1", 2), values)["result"]
                self.assertEqual(result["winning_team"], 2)
                self.assertEqual([round["winning_teams"] for round in result["rounds"]], [[1, 2], [2, 3]])
                self.assertEqual([team["points"] for team in result["teams"]], [1, 2, 1])
                self.assertEqual([row["points"] for row in result["rounds"][0]["scores"]], [1, 1, 0])

    def test_final_point_tie_uses_committed_seed_and_never_total_value(self):
        seed = next(f"{value:064x}" for value in range(100) if seeded_rng(f"{value:064x}", "battle:1:tie").choice([1, 2]) == 2)
        battle = self.finish(self.create(rounds=2, seed=seed), [1000, 1, 1, 2])
        result = battle["result"]
        self.assertEqual(result["tied_teams"], [1, 2])
        self.assertEqual(result["winning_team"], 2)
        self.assertEqual([team["total"] for team in result["teams"]], [1001, 3])
        self.assertEqual(battle["seed_commit"], hashlib.sha256(bytes.fromhex(seed)).hexdigest())
        self.assertIn("Remis", str(battle_embed(battle).to_dict()))

    def test_bots_and_all_formats_receive_normal_prizes_and_points(self):
        for mode in ("point_rush", "crazy_rush"):
            for format, (teams, size) in FORMATS.items():
                with self.subTest(mode=mode, format=format):
                    battle = self.create(mode, format, 1, bots=True)
                    finished = self.finish(battle, [10] * (teams * size))
                    result = finished["result"]
                    self.assertEqual([team["points"] for team in result["teams"]], [1] * teams)
                    self.assertEqual(result["tied_teams"], list(range(1, teams + 1)))
                    self.assertEqual(result["human_awarded_value"] + result["discarded_value"], result["total_awarded_value"])
                    self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_accounts WHERE user_id<0").fetchone()[0], 0)

    def test_round_and_animation_scoreboards_show_running_points_not_final_points_or_coins(self):
        battle = self.finish(self.create(), [1000, 1, 1, 2, 1, 2])
        frames = battle_animation_frames(battle)
        self.assertIn("Point Rush", frames[0].description)
        self.assertIn("1 pkt", frames[1].fields[-1].value)
        for index, expected in enumerate(((1, 0), (1, 1), (1, 2))):
            round_embed = battle_embed(battle, index + 1)
            scoreboard = next(field.value for field in round_embed.fields if field.name == "🏁 Punkty po tej rundzie")
            for team, value in enumerate(expected, 1):
                self.assertIn(f"Drużyna {team} · **{value} pkt**", scoreboard)
            reveal = frames[1 + index * 5 + 4]
            self.assertTrue(any(field.name == "🏁 Punkty po tej rundzie" for field in reveal.fields))
            self.assertFalse(any(field.name == "📊 Suma po tej rundzie" for field in reveal.fields))
        self.assertIn("Wygrane rundy · **2 pkt**", str(battle_embed(battle).to_dict()))

    def test_slash_choices_include_both_modes_without_extra_commands(self):
        choices = next(parameter.choices for parameter in Battles.create.parameters if parameter.name == "tryb")
        self.assertEqual({choice.value for choice in choices}, set(MODES))
        self.assertEqual(len(choices), 8)

    def test_real_file_restart_keeps_points_and_rewards_without_reroll(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "rush.sqlite3")
            database = open_database(path)
            old_db, old_core, old_store = self.db, self.core, self.store
            try:
                self.db, self.core = database, GameStore(database)
                self.store = BattleStore(self.core)
                battle = self.create("crazy_rush", "2v2", 3, bots=True)
                request = self.req()
                finished = self.finish(battle, [1, 1, 10, 10, 1, 1, 10, 10, 10, 10, 1, 1], request)
                count = database.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0]
                database.close()
                database = open_database(path)
                restarted = BattleStore(GameStore(database))
                self.assertEqual(restarted.get(1, battle["id"]), finished)
                with patch.dict(BattleStore.start.__globals__, {"roll_drop": Mock(side_effect=AssertionError("must not reroll"))}):
                    self.assertEqual(restarted.start(1, 10, battle["id"], request, now=102), finished)
                    self.assertEqual(restarted.start(1, 10, battle["id"], self.req(), now=103), finished)
                self.assertEqual(database.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], count)
            finally:
                database.close()
                self.db, self.core, self.store = old_db, old_core, old_store

    def test_old_saved_results_without_point_fields_still_render_and_are_not_rewritten(self):
        battle = self.finish(self.create("standard", rounds=1), [100, 1])
        saved = battle["result"]
        for team in saved["teams"]:
            team.pop("points")
        for round in saved["rounds"]:
            round.pop("winning_teams")
            round.pop("scores")
        with self.db:
            self.db.execute("UPDATE case_battles SET result_json=? WHERE id=?", (json.dumps(saved), battle["id"]))
        restarted = BattleStore(GameStore(self.db))
        restored = restarted.start(1, 10, battle["id"], self.req(), now=102)
        self.assertEqual(restored["result"], saved)
        self.assertLess(len(battle_embed(restored)), 6000)
        self.assertLess(len(battle_embed(restored, 1)), 6000)
        self.assertEqual(len(battle_animation_frames(restored)), 6)
