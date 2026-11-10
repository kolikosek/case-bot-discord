import hashlib
import json
import unittest
from unittest.mock import patch

from commands.battle_store import BattleStore, FORMATS, MODES, SCHEMA, seeded_rng
from commands.game_store import GameStore
from utils.common import UserError, migrate
from utils.config import open_database


def drop(value):
    return {"name": f"Testowy skin {value}", "rarity": "milspec", "wear": "FT", "value": value,
            "stattrak": False, "float_value": 0.25, "pattern": 12}


class BattleBotsTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.store = BattleStore(self.core)
        self.requests = 0

    def req(self):
        self.requests += 1
        return f"bots-{self.requests}"

    def create(self, format="1v1", mode="standard", bots=False, owner=10, cases="starter"):
        return self.store.create(1, owner, cases, format, mode, self.req(), bots=bots, now=100)

    def test_fill_and_remove_bots_never_change_accounts_fees_or_human_seats(self):
        battle = self.create("3v3")
        before_accounts = [tuple(row) for row in self.db.execute("SELECT * FROM game_accounts")]
        before_ledger = [tuple(row) for row in self.db.execute("SELECT * FROM game_ledger")]
        request = self.req()
        filled = self.store.add_bots(1, 10, battle["id"], request, now=101)
        self.assertEqual((filled["human_count"], filled["bot_count"]), (1, 5))
        self.assertEqual(len(filled["players"]), 6)
        self.assertEqual(len({p["user_id"] for p in filled["players"]}), 6)
        self.assertEqual([p["user_id"] for p in filled["players"] if not p["is_bot"]], [10])
        self.assertTrue(all(p["user_id"] < 0 and p["bot_name"] for p in filled["players"] if p["is_bot"]))
        self.assertEqual([tuple(row) for row in self.db.execute("SELECT * FROM game_accounts")], before_accounts)
        self.assertEqual([tuple(row) for row in self.db.execute("SELECT * FROM game_ledger")], before_ledger)
        self.assertEqual(self.store.add_bots(1, 10, battle["id"], request, now=102), filled)
        with self.assertRaises(UserError):
            self.store.add_bots(1, 10, battle["id"], self.req(), now=102)
        remove_request = self.req()
        removed = self.store.remove_bots(1, 10, battle["id"], remove_request, team=1, now=102)
        self.assertEqual((removed["human_count"], removed["bot_count"]), (1, 3))
        self.assertEqual(self.store.remove_bots(1, 10, battle["id"], remove_request, team=1, now=102), removed)
        removed = self.store.remove_bots(1, 10, battle["id"], self.req(), now=102)
        self.assertEqual([p["user_id"] for p in removed["players"]], [10])
        self.assertEqual(self.core.account(1, 10)["balance"], 900)

    def test_specific_team_counts_and_human_replacement_require_free_seats(self):
        battle = self.create("2v2")
        battle = self.store.add_bots(1, 10, battle["id"], self.req(), team=2, count=1, now=101)
        self.assertEqual([(p["seat"], p["team"]) for p in battle["players"] if p["is_bot"]], [(2, 2)])
        with self.assertRaises(UserError):
            self.store.add_bots(1, 10, battle["id"], self.req(), team=2, count=2, now=101)
        self.assertEqual(self.store.get(1, battle["id"])["bot_count"], 1)
        self.store.add_bots(1, 10, battle["id"], self.req(), team=1, count=1, now=101)
        with self.assertRaises(UserError):
            self.store.join(1, 20, battle["id"], 1, self.req(), now=101)
        self.store.remove_bots(1, 10, battle["id"], self.req(), team=1, now=101)
        joined = self.store.join(1, 20, battle["id"], 1, self.req(), now=101)
        self.assertEqual(joined["human_count"], 2)
        self.assertEqual(self.core.account(1, 20)["balance"], 900)

    def test_owner_or_admin_only_and_invalid_operations_are_atomic(self):
        battle = self.create("2v2")
        for kwargs in ({"team": 0}, {"team": 3}, {"team": True}, {"count": 0}, {"count": True}, {"count": 5}):
            with self.subTest(kwargs=kwargs), self.assertRaises(UserError):
                self.store.add_bots(1, 10, battle["id"], self.req(), now=101, **kwargs)
            self.assertEqual(self.store.get(1, battle["id"])["bot_count"], 0)
        with self.assertRaises(UserError):
            self.store.add_bots(1, 20, battle["id"], self.req(), now=101)
        filled = self.store.add_bots(1, 20, battle["id"], self.req(), administrator=True, now=101)
        self.assertEqual(filled["bot_count"], 3)
        with self.assertRaises(UserError):
            self.store.remove_bots(1, 20, battle["id"], self.req(), now=101)
        with self.assertRaises(UserError):
            self.store.remove_bots(2, 10, battle["id"], self.req(), now=101)
        with self.assertRaises(UserError):
            self.store.remove_bots(1, -1, battle["id"], self.req(), administrator=True, now=101)
        self.store.remove_bots(1, 20, battle["id"], self.req(), administrator=True, now=101)

    def test_all_formats_and_modes_can_start_with_one_real_player(self):
        self.core.adjust(1, 10, 100000, 90, self.req())
        for format in FORMATS:
            for mode in MODES:
                with self.subTest(format=format, mode=mode):
                    before = self.core.account(1, 10)["balance"]
                    battle = self.create(format, mode, bots=True, cases="starter*2")
                    self.assertEqual(battle["human_count"], 1)
                    self.assertEqual(battle["bot_count"], battle["capacity"] - 1)
                    finished = self.store.start(1, 10, battle["id"], self.req(), now=101)
                    data = finished["result"]
                    self.assertEqual(len(data["pool"]), battle["capacity"] * 2)
                    human_items = [entry for entry in data["pool"] if not entry["discarded"]]
                    discarded = [entry for entry in data["pool"] if entry["discarded"]]
                    discarded_bonus = [entry for entry in data["equalization"] if entry["discarded"]]
                    self.assertEqual(data["discarded_count"], len(discarded) + len(discarded_bonus))
                    self.assertEqual(data["discarded_value"], sum(entry["item"]["value"] for entry in [*discarded, *discarded_bonus]))
                    self.assertTrue(all(entry["inventory_id"] is None and entry["winner_id"] < 0 for entry in discarded))
                    self.assertTrue(all(entry["inventory_id"] is not None and entry["winner_id"] == 10 for entry in human_items))
                    self.assertEqual(len({entry["inventory_id"] for entry in human_items}), len(human_items))
                    self.assertEqual(sum(a["count"] for a in data["allocations"]), len(data["pool"]) + len(data["equalization"]))
                    self.assertEqual(sum(a["value"] for a in data["allocations"]), data["pool_value"] + data["bonus_value"])
                    self.assertEqual(len({a["value"] for a in data["allocations"]}), 1)
                    self.assertEqual(self.core.account(1, 10)["balance"], before - 200)
                    self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_accounts WHERE user_id<0").fetchone()[0], 0)
                    self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_ledger WHERE user_id<0").fetchone()[0], 0)

    def test_bot_winning_team_discards_pool_and_grants_no_accounts_or_items(self):
        battle = self.create(bots=True)
        with patch("commands.battle_store.roll_drop", side_effect=[drop(1), drop(100)]):
            finished = self.store.start(1, 10, battle["id"], self.req(), now=101)
        self.assertEqual(finished["result"]["winning_team"], 2)
        self.assertEqual(finished["result"]["discarded_count"], 2)
        self.assertEqual(finished["result"]["discarded_value"], 101)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_accounts").fetchone()[0], 1)
        self.assertEqual(self.core.account(1, 10)["balance"], 900)

    def test_bot_teammate_receives_its_own_share_instead_of_gifting_human(self):
        battle = self.create("2v2", bots=True)
        with patch("commands.battle_store.roll_drop", side_effect=[drop(100), drop(90), drop(1), drop(1)]):
            finished = self.store.start(1, 10, battle["id"], self.req(), now=101)
        self.assertEqual(finished["result"]["winning_team"], 1)
        allocations = finished["result"]["allocations"]
        human = next(row for row in allocations if not row["is_bot"])
        bot = next(row for row in allocations if row["is_bot"])
        self.assertEqual([human["value"], bot["value"]], [100, 100])
        self.assertEqual(human["count"] + bot["count"], 5)
        self.assertEqual(bot["item_ids"], [])
        self.assertEqual(self.core.inventory(1, 10)["total"], human["count"])

    def test_equal_allocation_ties_give_expensive_skin_to_either_human_or_bot_by_seed(self):
        self.core.adjust(1, 10, 100000, 90, self.req())
        recipients = set()
        for number in range(32):
            seed = f"{number:064x}"
            with patch("commands.battle_store.secrets.token_hex", return_value=seed):
                battle = self.create("2v2", bots=True)
            with patch("commands.battle_store.roll_drop", side_effect=[drop(100), drop(90), drop(1), drop(1)]):
                finished = self.store.start(1, 10, battle["id"], self.req(), now=101)
            expensive = finished["result"]["pool"][0]
            expected = seeded_rng(seed, f"battle:{battle['id']}:allocation:0").choice([10, -2])
            self.assertEqual(expensive["winner_id"], expected)
            self.assertEqual(expensive["discarded"], expected < 0)
            recipients.add(expected)
            self.assertEqual(sum(a["value"] for a in finished["result"]["allocations"]), 200)
            self.assertEqual(sum(a["count"] for a in finished["result"]["allocations"]), 5)
            if recipients == {10, -2}:
                break
        self.assertEqual(recipients, {10, -2})

    def test_human_victory_and_restarts_grant_every_reward_once(self):
        battle = self.create(bots=True)
        request = self.req()
        with patch("commands.battle_store.roll_drop", side_effect=[drop(100), drop(1)]):
            finished = self.store.start(1, 10, battle["id"], request, now=101)
        self.assertEqual(finished["result"]["discarded_count"], 0)
        self.assertEqual(self.core.inventory(1, 10)["total"], 2)
        reopened = BattleStore(GameStore(self.db))
        self.assertEqual(reopened.start(1, 10, battle["id"], request, now=102), finished)
        self.assertEqual(reopened.start(1, 10, battle["id"], self.req(), now=102), finished)
        self.assertEqual(self.core.inventory(1, 10)["total"], 2)
        for method in (reopened.add_bots, reopened.remove_bots):
            with self.assertRaises(UserError):
                method(1, 10, battle["id"], self.req(), now=102)

    def test_cancel_and_expiry_refund_only_real_reserved_fees_exactly_once(self):
        battle = self.create("2v2v2", bots=True, cases="starter*2")
        self.assertEqual(self.core.held_balance(1, 10), 200)
        self.assertEqual(self.core.account(1, 10)["balance"], 800)
        request = self.req()
        cancelled = self.store.cancel(1, 10, battle["id"], request, now=101)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.core.account(1, 10)["balance"], 1000)
        self.assertEqual(self.core.held_balance(1, 10), 0)
        self.assertEqual(self.store.cancel(1, 10, battle["id"], request, now=102), cancelled)
        expired = self.create("3v3", bots=True)
        with self.assertRaises(UserError):
            self.store.add_bots(1, 10, expired["id"], self.req(), now=1000)
        self.store.expire(now=1000)
        self.store.expire(now=1001)
        self.assertEqual(self.core.account(1, 10)["balance"], 1000)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_ledger WHERE kind='battle_refund'").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_accounts WHERE user_id<0").fetchone()[0], 0)

    def test_failed_reward_rolls_back_entire_battle_including_bot_discard(self):
        battle = self.create(bots=True)
        original = self.core.grant_item
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("test award failure")
            return original(*args, **kwargs)

        with patch("commands.battle_store.roll_drop", side_effect=[drop(100), drop(1)]), \
                patch.object(self.core, "grant_item", side_effect=fail_second), self.assertRaises(RuntimeError):
            self.store.start(1, 10, battle["id"], self.req(), now=101)
        self.assertEqual(self.store.get(1, battle["id"])["status"], "waiting")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], 0)
        self.assertEqual(self.core.account(1, 10)["balance"], 900)


class BattleBotMigrationTests(unittest.TestCase):
    def test_v1_waiting_and_finished_rows_keep_balances_results_and_seeds(self):
        db = open_database(":memory:")
        self.addCleanup(db.close)
        core = GameStore(db)
        migrate(db, "case_battles", 1, SCHEMA)
        seed = "ab" * 32
        historical = {"winning_team": 1, "allocations": [{"user_id": 20, "count": 1, "value": 50, "item_ids": []}], "pool_value": 50}
        with core.transaction():
            core.change_balance(1, 10, -100, "battle_entry", "legacy-1")
            db.execute("""INSERT INTO case_battles
                (id,guild_id,owner_id,format,mode,cases_json,cost,status,seed,seed_commit,created_at,expires_at)
                VALUES (1,1,10,'1v1','standard','["starter"]',100,'waiting',?,?,100,1000)""",
                (seed, hashlib.sha256(bytes.fromhex(seed)).hexdigest()))
            db.execute("INSERT INTO case_battle_players(battle_id,user_id,seat,team) VALUES (1,10,0,1)")
            db.execute("""INSERT INTO case_battles
                (id,guild_id,owner_id,format,mode,cases_json,cost,status,seed,seed_commit,created_at,expires_at,result_json)
                VALUES (2,1,20,'1v1','standard','["starter"]',100,'finished',?,?,100,1000,?)""",
                (seed, hashlib.sha256(bytes.fromhex(seed)).hexdigest(), json.dumps(historical)))
            db.execute("INSERT INTO case_battle_players(battle_id,user_id,seat,team) VALUES (2,20,0,1)")
        store = BattleStore(core)
        waiting = store.get(1, 1)
        self.assertEqual(waiting["players"][0]["is_bot"], False)
        self.assertEqual((waiting["human_count"], waiting["bot_count"]), (1, 0))
        self.assertEqual(core.account(1, 10)["balance"], 900)
        self.assertIsNone(waiting["seed_reveal"])
        self.assertEqual(store.get(1, 2)["result"], historical)
        self.assertEqual(store.get(1, 2)["seed_reveal"], seed)
        store.add_bots(1, 10, 1, "upgrade-add", now=101)
        self.assertEqual(store.get(1, 1)["bot_count"], 1)
        BattleStore(core)
        self.assertEqual(core.account(1, 10)["balance"], 900)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], 0)
