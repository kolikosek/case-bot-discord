from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from commands.game_store import GameStore, MAX_BALANCE, SCHEMA
from utils.common import UserError, migrate
from utils.config import open_database


class LargeBalanceTests(unittest.TestCase):
    def legacy(self, path=":memory:"):
        db = open_database(path)
        migrate(db, "game", 1, SCHEMA)
        # Seed valid operation snapshots, then copy only columns supported by v1.
        with closing(open_database(":memory:")) as source, db:
            core = GameStore(source)
            items = core.open_cases(1, 10, "starter", 2, "before")["items"]
            core.set_locked(1, 10, items[0]["id"], True, "lock-before")
            for table in ("game_accounts", "game_ledger", "game_inventory", "game_operations", "game_openings"):
                columns = ",".join(row["name"] for row in db.execute(f"PRAGMA table_info({table})"))
                placeholders = ",".join("?" for _ in columns.split(","))
                db.executemany(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
                               source.execute(f"SELECT {columns} FROM {table}"))
            db.execute("UPDATE game_accounts SET balance=9000000000000,daily_at=123,daily_streak=4,work_at=456")
        return db, items

    def test_legacy_migration_preserves_accounts_ledger_items_and_references_after_restart(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "legacy.sqlite3")
            db, items = self.legacy(path)
            count = db.execute("SELECT COUNT(*) FROM game_ledger").fetchone()[0]
            db.close()
            db = open_database(path)
            try:
                core = GameStore(db)
                account = core.account(1, 10)
                self.assertEqual((account["balance"], account["daily_at"], account["daily_streak"], account["work_at"]),
                                 (9000000000000, 123, 4, 456))
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(db.execute("SELECT COUNT(*) FROM game_ledger").fetchone()[0], count)
                self.assertEqual(core.item(1, 10, items[0]["id"])["locked"], 1)
                self.assertEqual(core.open_cases(1, 10, "starter", 2, "before")["items"], items)
                core.adjust(1, 10, MAX_BALANCE - account["balance"], 99, "large-credit")
                self.assertEqual(core.account(1, 10)["balance"], MAX_BALANCE)
            finally:
                db.close()
            db = open_database(path)
            try:
                core = GameStore(db)
                self.assertEqual(core.account(1, 10)["balance"], MAX_BALANCE)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM schema_migrations WHERE module='game' AND version=2").fetchone()[0], 1)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                db.close()

    def test_migration_failure_rolls_back_schema_and_restores_foreign_keys(self):
        db, items = self.legacy()
        self.addCleanup(db.close)
        original = db.execute("SELECT sql FROM sqlite_master WHERE name='game_accounts'").fetchone()[0]
        db.set_authorizer(lambda action, *args: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_DROP_TABLE else sqlite3.SQLITE_OK)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                GameStore(db)
        finally:
            db.set_authorizer(None)
        self.assertFalse(db.in_transaction)
        self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(db.execute("SELECT sql FROM sqlite_master WHERE name='game_accounts'").fetchone()[0], original)
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='game_accounts_expanded'").fetchone())
        self.assertIsNone(db.execute("SELECT 1 FROM schema_migrations WHERE module='game' AND version=2").fetchone())
        self.assertEqual(GameStore(db).item(1, 10, items[0]["id"])["locked"], 1)

    def test_invalid_existing_foreign_key_aborts_migration_without_data_loss(self):
        db, _ = self.legacy()
        self.addCleanup(db.close)
        db.execute("PRAGMA foreign_keys=OFF")
        with db:
            db.execute("INSERT INTO game_ledger(guild_id,user_id,kind,amount,balance_after,reference,created_at) VALUES(2,99,'legacy',1,1,'orphan',1)")
        db.execute("PRAGMA foreign_keys=ON")
        with self.assertRaisesRegex(RuntimeError, "powiązania"):
            GameStore(db)
        self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(db.execute("SELECT balance FROM game_accounts").fetchone()[0], 9000000000000)
        self.assertIsNone(db.execute("SELECT 1 FROM schema_migrations WHERE module='game' AND version=2").fetchone())

    def test_maximum_exact_balance_overflow_rejected_before_sqlite_binding(self):
        db = open_database(":memory:")
        self.addCleanup(db.close)
        core = GameStore(db)
        core.adjust(1, 10, MAX_BALANCE - 1000, 99, "cap")
        self.assertIs(type(core.account(1, 10)["balance"]), int)
        for amount in (1, MAX_BALANCE + 1, 1.5, True):
            with self.subTest(amount=amount), self.assertRaises(UserError):
                core.adjust(1, 10, amount, 99, f"overflow-{amount}")
        self.assertEqual(core.account(1, 10)["balance"], MAX_BALANCE)
        with self.assertRaises(sqlite3.IntegrityError), db:
            db.execute("UPDATE game_accounts SET balance=1.5")

    def test_inventory_and_lifetime_totals_are_exact_beyond_one_wallet_range(self):
        db = open_database(":memory:")
        self.addCleanup(db.close)
        core = GameStore(db)
        drop = {"name": "Large", "rarity": "milspec", "wear": "FT", "value": MAX_BALANCE,
                "stattrak": False, "float_value": 0.2, "pattern": 1}
        with core.transaction():
            for _ in range(2):
                core.grant_item(1, 10, drop, "test", "large")
        stats = core.stats(1, 10)
        self.assertEqual(stats["inventory_value"], MAX_BALANCE * 2)
        with self.assertRaises(UserError):
            core.sell(1, 10, None, "too-large")
        self.assertEqual(core.inventory(1, 10)["total"], 2)
        with db:
            db.execute("UPDATE game_inventory SET sold_at=1")
        self.assertEqual(core.stats(1, 10)["sales_income"], MAX_BALANCE * 2)

    def test_active_return_reservation_uses_integer_arithmetic(self):
        db = open_database(":memory:")
        self.addCleanup(db.close)
        core = GameStore(db)
        with db:
            db.execute("CREATE TABLE casino_games(guild_id INTEGER,user_id INTEGER,stake INTEGER,status TEXT)")
            db.execute("INSERT INTO casino_games VALUES(1,10,?,'active')", (MAX_BALANCE,))
        self.assertEqual(core.held_balance(1, 10), MAX_BALANCE * 2)
        self.assertIs(type(core.held_balance(1, 10)), int)


if __name__ == "__main__":
    unittest.main()
