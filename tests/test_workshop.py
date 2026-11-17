from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from commands.game_store import GameStore, MAX_BALANCE
from commands.game_ui import coins
from commands.workshop import result_embed, workshop_frames
from commands.workshop_store import WorkshopStore
from utils.common import UserError
from utils.config import open_database


def draw(value=0):
    return patch("commands.workshop_store.random.Random", return_value=SimpleNamespace(randrange=lambda _: value))


class WorkshopTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.store = WorkshopStore(self.core)
        self.items = self.core.open_cases(1, 10, "starter", 10, "initial")["items"]

    def contract(self):
        return self.store.preview(1, 10, "contract", [item["id"] for item in self.items[:5]])

    def test_contract_pool_atomic_exchange_and_archive_do_not_count_as_sales(self):
        preview = self.contract()
        self.assertEqual(sum(row["chance"] for row in preview["pool"]), 100)
        self.assertEqual([row["value"] for row in preview["pool"]], [preview["value"] * percent // 100 for percent in (60, 80, 100, 130, 180)])
        balance = self.core.account(1, 10)["balance"]
        with draw(0):
            result = self.store.execute(1, 10, preview, "contract")
        self.assertEqual(result["item"]["value"], preview["pool"][0]["value"])
        deposit, pool, sealed = workshop_frames(result)
        self.assertIn(coins(preview["value"]), deposit.description)
        self.assertIn(coins(preview["pool"][-1]["value"]), pool.description)
        self.assertNotIn(result["item"]["name"], sealed.description)
        self.assertIn("Warsztat", result_embed(result).author.name)
        self.assertGreater(result["item"]["id"], self.items[-1]["id"])
        self.assertEqual(self.core.inventory(1, 10)["total"], 6)
        self.assertEqual(self.core.stats(1, 10)["sold_items"], 0)
        self.assertEqual(self.core.account(1, 10)["balance"], balance)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM workshop_consumed").fetchone()[0], 5)
        for item in self.items[:5]:
            with self.assertRaises(UserError):
                self.core.item(1, 10, item["id"])

    def test_upgrade_success_and_failure_use_exact_chance_and_consume_once(self):
        for item, roll, success in ((self.items[0], 0, True), (self.items[1], 9999, False)):
            preview = self.store.preview(1, 10, "upgrade", [item["id"]], 200)
            self.assertEqual(preview["chance_bps"], 4500)
            with draw(roll):
                result = self.store.execute(1, 10, preview, f"upgrade-{item['id']}")
            self.assertEqual(result["success"], success)
            self.assertEqual(result["item"]["value"] if success else result["item"], item["value"] * 2 if success else None)
            frames = workshop_frames(result)
            self.assertEqual(frames, workshop_frames(dict(result, success=not success, item=None)))
            self.assertIn(coins(preview["target_value"]), frames[1].description)
            self.assertIn("45,00%", frames[1].description)
            total = next(field for field in result_embed(result).fields if "Zmiana wartości" in field.name)
            self.assertEqual(total.value, f"**{'+' if success else '−'}{coins(item['value'])}**")
            with self.assertRaises(UserError):
                self.core.sell(1, 10, item["id"], f"sell-{item['id']}")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM workshop_consumed").fetchone()[0], 2)

    def test_locked_foreign_duplicate_sold_and_stale_inputs_are_rejected(self):
        ids = [item["id"] for item in self.items[:5]]
        for invalid in (ids[:4], [ids[0]] * 5, [True, *ids[1:]]):
            with self.assertRaises(UserError):
                self.store.preview(1, 10, "contract", invalid)
        with self.assertRaises(UserError):
            self.store.preview(2, 10, "contract", ids)
        preview = self.contract()
        self.core.set_locked(1, 10, ids[0], True, "lock")
        with self.assertRaisesRegex(UserError, "Zablokowane"):
            self.store.execute(1, 10, preview, "locked")
        self.core.set_locked(1, 10, ids[0], False, "unlock")
        with self.db:
            self.db.execute("UPDATE game_inventory SET value=value+1 WHERE id=?", (ids[0],))
        with self.assertRaisesRegex(UserError, "zmieniły"):
            self.store.execute(1, 10, preview, "stale")
        self.core.sell(1, 10, ids[1], "sale")
        with self.assertRaises(UserError):
            self.store.execute(1, 10, preview, "sold")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM workshop_consumed").fetchone()[0], 0)

    def test_failed_grant_rolls_back_consumption_archive_and_saved_operation(self):
        preview = self.contract()
        with draw(0), patch.object(self.core, "grant_item", side_effect=OSError("grant failure")), self.assertRaises(OSError):
            self.store.execute(1, 10, preview, "retry")
        self.assertEqual(self.core.inventory(1, 10)["total"], 10)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM workshop_consumed").fetchone()[0], 0)
        self.assertIsNone(self.db.execute("SELECT 1 FROM game_operations WHERE request_id='retry'").fetchone())
        with draw(99):
            result = self.store.execute(1, 10, preview, "retry")
        self.assertEqual(result["item"]["value"], preview["pool"][-1]["value"])

    def test_large_targets_are_integer_exact_and_overflow_rejected_before_consumption(self):
        item = self.items[0]
        value = 2**53 + 3
        with self.db:
            self.db.execute("UPDATE game_inventory SET value=? WHERE id=?", (value, item["id"]))
        preview = self.store.preview(1, 10, "upgrade", [item["id"]], 150)
        self.assertEqual(preview["target_value"], (value * 150 + 99) // 100)
        self.assertEqual(preview["chance_bps"], value * 9000 // preview["target_value"])
        with self.db:
            self.db.execute("UPDATE game_inventory SET value=? WHERE id=?", (MAX_BALANCE, item["id"]))
        with self.assertRaises(UserError):
            self.store.preview(1, 10, "upgrade", [item["id"]], 150)
        with self.assertRaises(UserError):
            self.contract()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM workshop_consumed").fetchone()[0], 0)

    def test_real_restart_replays_result_without_consuming_or_granting_twice(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "workshop.sqlite3")
            db = open_database(path)
            core = GameStore(db)
            store = WorkshopStore(core)
            ids = [item["id"] for item in core.open_cases(1, 10, "starter", 5, "start")["items"]]
            preview = store.preview(1, 10, "contract", ids)
            with draw(0):
                result = store.execute(1, 10, preview, "finish")
            db.close()
            db = open_database(path)
            try:
                store = WorkshopStore(GameStore(db))
                with patch("commands.workshop_store.random.Random", side_effect=AssertionError("reroll")):
                    self.assertEqual(store.execute(1, 10, preview, "finish"), result)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM workshop_consumed").fetchone()[0], 5)
            finally:
                db.close()
