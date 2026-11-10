from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bot import DiscordBot
from utils.config import load_config


class TempVoiceIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_configuration_reuses_existing_root_and_preserves_voice_event_logs(self):
        async with DiscordBot(load_config(check=True)) as bot:
            await bot.prepare_extensions()
            self.assertEqual({command.name for command in bot.tree.get_commands()},
                             {"config", "pomoc", "giveaway", "ticket", "ekonomia", "plecak", "skrzynki", "kasyno", "ocena"})
            command = bot.tree.get_command("config").get_command("voice")
            self.assertIsNotNone(command)
            self.assertTrue(command.default_permissions.administrator)
            self.assertEqual(command.qualified_name, "config voice")
            self.assertTrue(bot.intents.voice_states)
            self.assertEqual(bot.voice_clients, [])
            self.assertGreaterEqual(len(bot.extra_events["on_voice_state_update"]), 2)
            cog = bot.get_cog("TempVoice")
            self.assertTrue(cog.persistent.is_persistent())
            await bot.unload_extension("commands.temp_voice")
            self.assertTrue(cog.persistent.is_finished())
            self.assertTrue(cog.service.closing)
            self.assertIsNotNone(bot.get_cog("ServerLogs"))

    async def test_real_database_restart_keeps_voice_configuration_coins_and_locked_skins(self):
        with TemporaryDirectory() as directory:
            config = replace(load_config(check=True), db_path=str(Path(directory) / "bot.sqlite3"))
            async with DiscordBot(config) as bot:
                await bot.prepare_extensions()
                result = bot.game_store.open_cases(1, 10, "starter", 3, "previous-opening")
                item_id = result["items"][0]["id"]
                bot.game_store.set_locked(1, 10, item_id, True, "previous-lock")
                bot.save_settings(1, {"tickets_enabled": False})
                bot.get_cog("TempVoice").service.store.configure(1, 111, 222, True, 4, True)
            async with DiscordBot(config) as bot:
                await bot.prepare_extensions()
                settings = bot.get_cog("TempVoice").service.store.settings(1)
                self.assertTrue(settings["enabled"])
                self.assertEqual((settings["hub_id"], settings["category_id"], settings["user_limit"], settings["private"]),
                                 (111, 222, 4, True))
                self.assertEqual(bot.game_store.account(1, 10)["balance"], 700)
                self.assertEqual(bot.game_store.inventory(1, 10)["total"], 3)
                self.assertTrue(bot.game_store.item(1, 10, item_id)["locked"])
                self.assertFalse(bot.settings(1)["tickets_enabled"])
