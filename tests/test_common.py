import sqlite3
import unittest
from types import SimpleNamespace

from discord import app_commands

from bot import DiscordBot
from commands.ticket import TicketControls
from utils.common import RateLimiter, UserError, migrate, require_module
from utils.config import load_config


class DatabaseTest(unittest.TestCase):
    def test_migration_rolls_back_partial_schema_and_replays(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with self.assertRaises(sqlite3.Error):
            migrate(db, "test", 1, "CREATE TABLE x(id INTEGER); SELECT * FROM absent;")
        self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='x'").fetchone())
        migrate(db, "test", 1, "CREATE TABLE x(id INTEGER);")
        migrate(db, "test", 1, "CREATE TABLE x(id INTEGER);")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0], 1)

    def test_rate_limit_separates_users_and_refills(self):
        limiter = RateLimiter(capacity=2, refill_seconds=1)
        self.assertTrue(limiter.allow((1, 1), 0))
        self.assertTrue(limiter.allow((1, 1), 0))
        self.assertFalse(limiter.allow((1, 1), 0))
        self.assertTrue(limiter.allow((1, 2), 0))
        self.assertTrue(limiter.allow((1, 1), 1))


class BotTest(unittest.IsolatedAsyncioTestCase):
    async def test_settings_are_isolated_and_disabling_blocks_previous_controls(self):
        async with DiscordBot(load_config(check=True)) as bot:
            bot.save_settings(1, {"tickets_enabled": False, "giveaway_role_id": 5})
            bot.save_settings(1, {"cases_enabled": False})
            self.assertEqual(bot.settings(1)["giveaway_role_id"], 5)
            self.assertTrue(bot.settings(2)["cases_enabled"])
            old_interaction = SimpleNamespace(client=bot, guild_id=1)
            with self.assertRaisesRegex(UserError, "wyłączony"):
                require_module(old_interaction, "ticket")

    async def test_only_expected_slash_groups_are_loaded(self):
        async with DiscordBot(load_config(check=True)) as bot:
            await bot.prepare_extensions()
            self.assertEqual(
                {command.name for command in bot.tree.get_commands()},
                {"giveaway", "ekonomia", "plecak", "skrzynki", "ticket", "config", "help", "kasyno", "ocena",
                 "warsztat", "sklep", "odczyt", "music"},
            )
            self.assertEqual(list(bot.commands), [])
            names = {
                command.qualified_name for command in bot.tree.walk_commands()
                if isinstance(command, app_commands.Command)
            }
            self.assertTrue({
                "giveaway end", "config setup", "config show", "config voice", "ekonomia", "plecak", "skrzynki otworz",
                "skrzynki bitwy stworz", "skrzynki bitwy lista", "skrzynki bitwy historia", "ticket panel", "kasyno", "ocena", "config oceny",
            } <= names)
            self.assertTrue({"setup", "voice", "bitwy stworz", "ticket claim", "ticket manage claim", "skrzynki eq",
                             "skrzynki sprzedaj", "ekonomia daily", "skrzynki bitwy start"}.isdisjoint(names))
            self.assertEqual(len(names), 43)
            bot.save_settings(1, {"tickets_enabled": False})
            controls = TicketControls(bot.get_cog("Tickets"), "all")
            self.addCleanup(controls.stop)
            claim = next(button for button in controls.children if button.custom_id == "ticket:claim")
            with self.assertRaisesRegex(UserError, "wyłączony"):
                await claim.callback(SimpleNamespace(client=bot, guild_id=1))
            bot.save_settings(1, {"cases_enabled": False})
            with self.assertRaisesRegex(UserError, "wyłączony"):
                require_module(SimpleNamespace(client=bot, guild_id=1), "cases")
