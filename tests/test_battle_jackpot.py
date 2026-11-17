from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from commands.battle_store import BattleStore, FORMATS, jackpot_distribution, seeded_rng
from commands.battles import battle_animation_frames, battle_embed
from commands.game_store import GameStore
from utils.config import open_database


def drop(value):
    return {"name": f"Skin {value}", "rarity": "milspec", "wear": "FT", "value": value,
            "stattrak": False, "float_value": 0.25, "pattern": 1}


class JackpotTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.store = BattleStore(self.core)
        self.sequence = 0

    def request(self):
        self.sequence += 1
        return f"jackpot-{self.sequence}"

    def lobby(self, mode="jackpot", format="1v1", rounds=1):
        self.core.adjust(1, 10, 10000, 99, self.request())
        return self.store.create(1, 10, f"starter*{rounds}", format, mode, self.request(), bots=True, now=100)

    def finish(self, battle, values, *, ticket=None, request=None):
        original = seeded_rng

        def rng(seed, label):
            return SimpleNamespace(randrange=lambda total: ticket) if ticket is not None and label.endswith(":jackpot") else original(seed, label)

        with patch.dict(BattleStore.start.__globals__, {"roll_drop": Mock(side_effect=[drop(value) for value in values]), "seeded_rng": rng}):
            return self.store.start(1, 10, battle["id"], request or self.request(), now=101)

    def test_exact_proportional_inverse_weights_and_ticket_boundaries(self):
        for mode, weights in (("jackpot", (100, 300)), ("under_jackpot", (300, 100))):
            distribution = jackpot_distribution({1: 100, 2: 300}, mode)
            self.assertEqual([entry["weight"] for entry in distribution["entries"]], list(weights))
            self.assertEqual(distribution["total_weight"], 400)
            for ticket, winner in ((0, 1), (weights[0] - 1, 1), (weights[0], 2), (399, 2)):
                with self.subTest(mode=mode, ticket=ticket):
                    finished = self.finish(self.lobby(mode), [100, 300], ticket=ticket)
                    self.assertEqual(finished["result"]["winning_team"], winner)
                    self.assertEqual(finished["result"]["tied_teams"], [])
                    self.assertEqual(finished["result"]["jackpot"]["ticket"], ticket)
        huge = jackpot_distribution({1: 2**53 + 1, 2: 2**53 + 3, 3: 2**53 + 5}, "under_jackpot")
        entries = huge["entries"]
        self.assertTrue(entries[0]["weight"] > entries[1]["weight"] > entries[2]["weight"])
        self.assertTrue(all(type(entry["weight"]) is int for entry in entries))

    def test_cumulative_percentages_in_round_pages_and_final_animation(self):
        for mode in ("jackpot", "under_jackpot"):
            finished = self.finish(self.lobby(mode, rounds=2), [10, 30, 90, 10])
            result = finished["result"]
            first = result["rounds"][0]["jackpot"]["entries"]
            self.assertEqual([entry["percent"] for entry in first],
                             ["25,0000%", "75,0000%"] if mode == "jackpot" else ["75,0000%", "25,0000%"])
            final = result["jackpot"]["entries"]
            self.assertEqual([entry["value"] for entry in final], [100, 40])
            self.assertGreater(final[0]["weight"], final[1]["weight"]) if mode == "jackpot" else self.assertLess(final[0]["weight"], final[1]["weight"])
            self.assertIn(first[0]["percent"], str(battle_embed(finished, 1).to_dict()))
            frames = battle_animation_frames(finished)
            self.assertIn(first[0]["percent"], str(frames[5].to_dict()))
            self.assertIn(f"Drużyna {result['winning_team']}", frames[-1].description)
            self.assertIn(f"bilet **{result['jackpot']['ticket']}**", frames[-1].description)
            for frame in frames[-3:]:
                pointer = int(frame.description.rsplit("**", 2)[1])
                expected_team = next(entry["team"] for entry in final
                                     if entry["range_start"] <= pointer < entry["range_end"])
                self.assertIn(f"D{expected_team} ◂**", frame.description)
            self.assertIn("Finałowe losowanie", str(battle_embed(finished).to_dict()))

    def test_all_formats_bots_keep_same_pool_and_exact_equalization(self):
        for mode in ("jackpot", "under_jackpot"):
            for format, (teams, size) in FORMATS.items():
                with self.subTest(mode=mode, format=format):
                    finished = self.finish(self.lobby(mode, format), list(range(1, teams * size + 1)))
                    result = finished["result"]
                    self.assertEqual(sum(entry["weight"] for entry in result["jackpot"]["entries"]), result["jackpot"]["total_weight"])
                    self.assertEqual(result["human_awarded_value"] + result["discarded_value"], result["total_awarded_value"])
                    self.assertEqual(len({entry["value"] for entry in result["allocations"]}), 1)
                    self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_accounts WHERE user_id<0").fetchone()[0], 0)

    def test_real_restart_retries_keep_seed_ticket_and_rewards(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "jackpot.sqlite3")
            original = self.db, self.core, self.store
            db = open_database(path)
            try:
                self.db, self.core = db, GameStore(db)
                self.store = BattleStore(self.core)
                lobby = self.lobby("under_jackpot", "2v2v2", 2)
                request = self.request()
                finished = self.finish(lobby, list(range(1, 13)), request=request)
                lottery = finished["result"]["jackpot"]
                self.assertEqual(seeded_rng(finished["seed_reveal"], lottery["seed_label"]).randrange(lottery["total_weight"]), lottery["ticket"])
                count = db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0]
                db.close()
                db = open_database(path)
                store = BattleStore(GameStore(db))
                with patch.dict(BattleStore.start.__globals__, {"roll_drop": Mock(side_effect=AssertionError("reroll"))}):
                    self.assertEqual(store.start(1, 10, lobby["id"], request, now=102), finished)
                    self.assertEqual(store.start(1, 10, lobby["id"], self.request(), now=103), finished)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], count)
            finally:
                db.close()
                self.db, self.core, self.store = original
