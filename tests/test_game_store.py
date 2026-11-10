from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import random
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from commands.case_catalog import CASES, RARITIES, WEARS, roll_drop
from commands.game_store import GameStore, MAX_BALANCE
from utils.common import UserError
from utils.config import open_database


class GameStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.store = GameStore(self.db)

    def test_catalog_odds_and_random_drop_properties(self):
        self.assertEqual(len(CASES), 40)
        original, premium = list(CASES.values())[:30], list(CASES.values())[30:]
        self.assertEqual(len(premium), 10)
        self.assertGreater(min(case["price"] for case in premium), max(case["price"] for case in original))
        rng = random.Random(741)
        wears = {wear[0] for wear in WEARS}
        for case in CASES.values():
            self.assertEqual(sum(drop["weight"] for drop in case["drops"]), 10000)
            self.assertGreater(case["price"], 0)
            for _ in range(50):
                drop = roll_drop(case, rng)
                self.assertIn(drop["rarity"], RARITIES)
                self.assertIn(drop["wear"], wears)
                self.assertGreater(drop["value"], 0)
                self.assertTrue(0 <= drop["pattern"] < 1000)
                self.assertTrue(0 <= drop["float_value"] <= 1)
                if case["id"] in {"gloves", "blades"}:
                    self.assertFalse(drop["stattrak"])

    def test_welcome_once_and_guild_isolation(self):
        self.assertEqual(self.store.account(1, 2)["balance"], 1000)
        self.assertEqual(self.store.account(1, 2)["balance"], 1000)
        self.store.adjust(1, 2, 20, 9, "a")
        self.assertEqual(self.store.account(2, 2)["balance"], 1000)
        self.assertEqual(len(self.store.history(1, 2)), 2)

    def test_daily_cooldown_streak_and_idempotency(self):
        first = self.store.daily(1, 2, "daily1", now=100000)
        self.assertEqual(first["amount"], 500)
        self.assertEqual(self.store.daily(1, 2, "daily1", now=100001), first)
        with self.assertRaisesRegex(UserError, "Dzienna"):
            self.store.daily(1, 2, "daily2", now=100001)
        second = self.store.daily(1, 2, "daily2", now=186400)
        self.assertEqual((second["amount"], second["streak"]), (550, 2))
        reset = self.store.daily(1, 2, "daily3", now=400000)
        self.assertEqual((reset["amount"], reset["streak"]), (500, 1))
        self.assertEqual(self.store.account(1, 2)["balance"], 2550)

    def test_work_can_only_pay_once_per_hour(self):
        first = self.store.work(1, 2, "work1", now=100000)
        self.assertTrue(75 <= first["amount"] <= 175)
        self.assertEqual(self.store.work(1, 2, "work1", now=100000), first)
        with self.assertRaisesRegex(UserError, "praca"):
            self.store.work(1, 2, "work2", now=100010)
        self.store.work(1, 2, "work2", now=103600)

    def test_transfer_rollback_and_request_binding(self):
        with self.assertRaises(UserError):
            self.store.transfer(1, 2, 3, 1001, "transfer")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_ledger").fetchone()[0], 0)
        result = self.store.transfer(1, 2, 3, 300, "transfer")
        self.assertEqual((result["balance"], result["recipient_balance"]), (700, 1300))
        self.assertEqual(self.store.transfer(1, 2, 3, 300, "transfer"), result)
        with self.assertRaises(UserError):
            self.store.transfer(1, 2, 3, 301, "transfer")
        with self.assertRaises(UserError):
            self.store.transfer(1, 4, 3, 300, "transfer")
        with self.assertRaises(UserError):
            self.store.transfer(1, 2, 2, 1, "self")

    def test_recipient_balance_cap_rolls_back_sender_debit(self):
        self.store.adjust(1, 3, MAX_BALANCE - 1000, 9, "full")
        self.store.account(1, 2)
        with self.assertRaises(UserError):
            self.store.transfer(1, 2, 3, 1, "overcap")
        self.assertEqual(self.store.account(1, 2)["balance"], 1000)
        self.assertEqual(self.store.account(1, 3)["balance"], MAX_BALANCE)

    def test_opening_is_atomic_and_reproducible_after_restart(self):
        result = self.store.open_cases(1, 2, "starter", 3, "open")
        self.assertEqual((result["cost"], result["balance"]), (300, 700))
        self.assertEqual(len(result["items"]), 3)
        self.assertEqual(hashlib.sha256(result["seed"].encode()).hexdigest(), result["seed_hash"])
        rng = random.Random(int(result["seed"], 16))
        for item in result["items"]:
            expected = roll_drop("starter", rng)
            self.assertTrue(all(item[key] == value for key, value in expected.items()))
        restarted = GameStore(self.db)
        self.assertEqual(restarted.open_cases(1, 2, "starter", 3, "open"), result)
        self.assertEqual(restarted.inventory(1, 2)["total"], 3)
        self.assertEqual(restarted.stats(1, 2)["opened"], 3)

    def test_insufficient_open_does_not_create_items_or_charge(self):
        self.store.account(1, 2)
        with self.assertRaises(UserError):
            self.store.open_cases(1, 2, "diamond", 1, "open")
        self.assertEqual(self.store.account(1, 2)["balance"], 1000)
        self.assertEqual(self.store.inventory(1, 2)["total"], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_openings").fetchone()[0], 0)

    def test_failure_during_second_item_grant_rolls_back_entire_opening(self):
        self.store.account(1, 2)
        grant = self.store.grant_item
        calls = 0

        def failing_grant(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("simulated storage failure")
            return grant(*args)

        with patch.object(self.store, "grant_item", side_effect=failing_grant):
            with self.assertRaisesRegex(RuntimeError, "storage"):
                self.store.open_cases(1, 2, "starter", 3, "atomic")
        self.assertEqual(self.store.account(1, 2)["balance"], 1000)
        self.assertEqual(self.store.inventory(1, 2)["total"], 0)
        self.assertEqual(len(self.store.history(1, 2)), 1)
        self.assertEqual(self.store.open_cases(1, 2, "starter", 3, "atomic")["balance"], 700)

    def test_lock_sale_and_exact_confirmed_bulk_snapshot(self):
        items = self.store.open_cases(1, 2, "starter", 3, "open")["items"]
        locked, sold, remaining = items
        self.store.set_locked(1, 2, locked["id"], True, "lock")
        with self.assertRaisesRegex(UserError, "zablokowany"):
            self.store.sell(1, 2, locked["id"], "sell-locked")
        preview = self.store.sale_preview(1, 2)
        self.assertEqual(set(preview["ids"]), {sold["id"], remaining["id"]})
        fresh = self.store.open_cases(1, 2, "starter", 1, "fresh")["items"][0]
        result = self.store.sell(1, 2, None, "bulk", expected_ids=preview["ids"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(self.store.sell(1, 2, None, "bulk", expected_ids=preview["ids"]), result)
        self.assertEqual({item["id"] for item in self.store.inventory(1, 2)["items"]}, {fresh["id"], locked["id"]})
        self.assertEqual(self.store.stats(1, 2)["sold_items"], 2)
        with self.assertRaises(UserError):
            self.store.sell(1, 2, sold["id"], "again")
        with self.assertRaises(UserError):
            self.store.item(2, 2, locked["id"])
        with self.assertRaises(UserError):
            self.store.set_locked(1, 3, locked["id"], False, "steal")

    def test_bulk_confirmation_rejects_changed_lock_state_atomically(self):
        item = self.store.open_cases(1, 2, "starter", 1, "open")["items"][0]
        preview = self.store.sale_preview(1, 2)
        self.store.set_locked(1, 2, item["id"], True, "lock")
        balance = self.store.account(1, 2)["balance"]
        with self.assertRaisesRegex(UserError, "zmienił"):
            self.store.sell(1, 2, None, "bulk", expected_ids=preview["ids"])
        self.assertEqual(self.store.account(1, 2)["balance"], balance)

    def test_inventory_page_and_filters(self):
        items = self.store.open_cases(1, 2, "starter", 10, "all")["items"]
        self.store.set_locked(1, 2, items[0]["id"], True, "lock")
        self.assertEqual(self.store.inventory(1, 2, page=9)["page"], 2)
        self.assertEqual(len(self.store.inventory(1, 2, page=2)["items"]), 2)
        self.assertEqual(self.store.inventory(1, 2, locked=True)["total"], 1)
        self.assertEqual(self.store.inventory(1, 2, locked=False)["total"], 9)

    def test_two_connections_cannot_spend_same_balance(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "economy.sqlite3")
            initial = open_database(path)
            GameStore(initial).account(1, 2)
            initial.close()

            def spend(request):
                db = open_database(path)
                try:
                    return GameStore(db).open_cases(1, 2, "starter", 10, request)
                except UserError:
                    return None
                finally:
                    db.close()

            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(spend, ("a", "b")))
            self.assertEqual(sum(result is not None for result in results), 1)
            db = open_database(path)
            try:
                store = GameStore(db)
                self.assertEqual(store.account(1, 2)["balance"], 0)
                self.assertEqual(store.inventory(1, 2)["total"], 10)
            finally:
                db.close()

