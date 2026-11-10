import unittest
from unittest.mock import patch

from commands.battle_store import BattleStore
from commands.battles import battle_embed
from commands.game_store import GameStore
from utils.config import open_database


def drop(value):
    return {"name": f"Skin za {value}", "rarity": "milspec", "wear": "FT", "value": value,
            "stattrak": False, "float_value": 0.25, "pattern": 1}


class BattleEqualizationTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.store = BattleStore(self.core)
        self.sequence = 0

    def req(self):
        self.sequence += 1
        return f"eq-{self.sequence}"

    def full(self, format="2v2", *, mode="standard", rounds=1, bots=False):
        battle = self.store.create(1, 10, f"starter*{rounds}", format, mode, self.req(), bots=bots, now=100)
        if not bots:
            for seat in range(1, battle["capacity"]):
                self.store.join(1, 10 + seat, battle["id"], seat // battle["team_size"] + 1, self.req(), now=100)
        return self.store.get(1, battle["id"])

    def finish(self, battle, values, request=None):
        with patch("commands.battle_store.roll_drop", side_effect=[drop(value) for value in values]):
            return self.store.start(1, 10, battle["id"], request or self.req(), now=101)

    def assert_equal(self, battle):
        data = battle["result"]
        shares = data["allocations"]
        self.assertEqual({row["value"] for row in shares}, {data["equal_target_value"]})
        self.assertEqual(sum(row["value"] for row in shares), data["pool_value"] + data["bonus_value"])
        self.assertEqual(data["total_awarded_value"], sum(row["value"] for row in shares))
        for share in shares:
            if share["is_bot"]:
                self.assertEqual(share["item_ids"], [])
                continue
            actual = [self.core.item(1, share["user_id"], item_id) for item_id in share["item_ids"]]
            self.assertEqual(sum(item["value"] for item in actual), data["equal_target_value"])
            self.assertEqual(len(actual), share["count"])

    def test_two_human_winners_receive_exact_difference_as_a_separate_skin(self):
        battle = self.finish(self.full(), [100, 90, 1, 1])
        data = battle["result"]
        self.assertEqual((data["pool_value"], data["bonus_value"], data["equal_target_value"]), (192, 8, 100))
        self.assertEqual(len(data["pool"]), 4)
        self.assertEqual(len(data["equalization"]), 1)
        compensation = data["equalization"][0]
        actual = self.core.item(1, compensation["winner_id"], compensation["inventory_id"])
        self.assertEqual(actual["value"], 8)
        self.assertEqual(actual["source"], "battle_equalization")
        self.assertEqual(self.core.account(1, 10)["balance"], 900)
        self.assert_equal(battle)
        text = str(battle_embed(battle).to_dict())
        self.assertIn("Wyrównanie nagród", text)
        self.assertIn("100", text)

    def test_three_human_winners_each_get_exactly_the_highest_original_share(self):
        battle = self.finish(self.full("3v3"), [100, 40, 30, 1, 1, 1])
        data = battle["result"]
        self.assertEqual(data["pool_value"], 173)
        self.assertEqual(data["bonus_value"], 127)
        self.assertEqual(data["total_awarded_value"], 300)
        self.assertEqual(len(data["equalization"]), 2)
        self.assert_equal(battle)

    def test_solo_or_naturally_equal_shares_do_not_create_bonus_skins(self):
        for format, values in (("1v1", [100, 1]), ("2v2", [100, 100, 100, 100])):
            with self.subTest(format=format):
                finished = self.finish(self.full(format), values)
                self.assertEqual(finished["result"]["equalization"], [])
                self.assertEqual(finished["result"]["bonus_value"], 0)
                self.assert_equal(finished)

    def test_mixed_winning_team_is_equal_and_bot_compensation_is_never_minted(self):
        battle = self.finish(self.full(bots=True), [100, 90, 1, 1])
        data = battle["result"]
        self.assertEqual(data["bonus_value"], 8)
        self.assert_equal(battle)
        self.assertEqual(data["human_awarded_value"] + data["discarded_value"], data["total_awarded_value"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_accounts WHERE user_id<0").fetchone()[0], 0)
        for item in data["equalization"]:
            if item["is_bot"]:
                self.assertIsNone(item["inventory_id"])

    def test_all_bot_winners_discard_original_and_compensation_items(self):
        battle = self.finish(self.full(bots=True), [1, 1, 100, 90])
        data = battle["result"]
        self.assertEqual(data["winning_team"], 2)
        self.assertEqual(data["discarded_value"], 200)
        self.assertEqual(data["discarded_count"], 5)
        self.assertEqual(data["human_awarded_value"], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], 0)
        self.assert_equal(battle)

    def test_bonus_failure_rolls_back_original_items_and_retry_grants_once(self):
        battle = self.full()
        original = self.core.grant_item

        def grant(guild, user, item, source, reference):
            if source == "battle_equalization":
                raise RuntimeError("failed compensation")
            return original(guild, user, item, source, reference)

        request = self.req()
        with patch.object(self.core, "grant_item", side_effect=grant), self.assertRaisesRegex(RuntimeError, "compensation"):
            self.finish(battle, [100, 90, 1, 1], request)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], 0)
        self.assertEqual(self.store.get(1, battle["id"])["status"], "waiting")
        finished = self.finish(battle, [100, 90, 1, 1], request)
        count = self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0]
        reopened = BattleStore(GameStore(self.db))
        self.assertEqual(reopened.start(1, 10, battle["id"], request, now=102), finished)
        self.assertEqual(reopened.start(1, 10, battle["id"], self.req(), now=102), finished)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], count)
        self.assert_equal(finished)

    def test_equalization_never_changes_original_round_scores_or_mode_winner(self):
        values = [1000, 1000, 10, 10, 1, 1, 600, 600]
        for mode, expected in (("standard", 1), ("underdog", 2), ("terminal", 2), ("under_terminal", 1)):
            with self.subTest(mode=mode):
                battle = self.finish(self.full(mode=mode, rounds=2), values)
                data = battle["result"]
                self.assertEqual(data["winning_team"], expected)
                self.assertEqual([team["total"] for team in data["teams"]], [2002, 1220])
                self.assertEqual([team["final"] for team in data["teams"]], [2, 1200])
                self.assert_equal(battle)
