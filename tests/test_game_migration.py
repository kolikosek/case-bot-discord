import sqlite3
import unittest

from bot import DEFAULTS, initialize_settings
from utils.common import migrate


class GameSettingsMigrationTests(unittest.TestCase):
    def database(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        return db

    def test_legacy_settings_preserve_existing_flags_roles_and_other_modules(self):
        db = self.database()
        migrate(db, "common", 1, """
            CREATE TABLE guild_settings (
                guild_id INTEGER PRIMARY KEY,
                giveaways_enabled INTEGER NOT NULL,
                retired_enabled INTEGER NOT NULL,
                tickets_enabled INTEGER NOT NULL,
                giveaway_role_id INTEGER,
                retired_role_id INTEGER
            );
            INSERT INTO guild_settings VALUES (123, 0, 0, 1, 456, 999);
            CREATE TABLE retained_results (id INTEGER PRIMARY KEY, result TEXT);
            INSERT INTO retained_results VALUES (1, 'zapisany wynik');
        """)
        initialize_settings(db)
        row = dict(db.execute("SELECT * FROM guild_settings WHERE guild_id=123").fetchone())
        self.assertEqual(row, {
            "guild_id": 123, "giveaways_enabled": 0, "tickets_enabled": 1,
            "giveaway_role_id": 456, "economy_enabled": 1, "cases_enabled": 1,
        })
        self.assertEqual(db.execute("SELECT result FROM retained_results").fetchone()[0], "zapisany wynik")
        self.assertEqual({entry[1] for entry in db.execute("PRAGMA table_info(guild_settings)")}, {"guild_id", *DEFAULTS})

    def test_current_settings_reopen_without_resetting_new_flags(self):
        db = self.database()
        initialize_settings(db)
        with db:
            db.execute("INSERT INTO guild_settings VALUES (7, 1, 0, NULL, 0, 0)")
        initialize_settings(db)
        self.assertEqual(dict(db.execute("SELECT * FROM guild_settings").fetchone()), {
            "guild_id": 7, "giveaways_enabled": 1, "tickets_enabled": 0,
            "giveaway_role_id": None, "economy_enabled": 0, "cases_enabled": 0,
        })
        self.assertEqual(db.execute("SELECT COUNT(*) FROM schema_migrations WHERE module='common'").fetchone()[0], 2)
