import unittest
from unittest.mock import patch

from commands.temp_voice_store import TempVoiceStore
from utils.common import UserError
from utils.config import open_database


class TempVoiceStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.store = TempVoiceStore(self.db)

    def test_configuration_is_disabled_until_set_and_isolated_per_guild(self):
        self.assertFalse(self.store.settings(1)["enabled"])
        saved = self.store.configure(1, 10, 20, limit=4, private=True)
        self.assertEqual((saved["hub_id"], saved["category_id"], saved["user_limit"]), (10, 20, 4))
        self.assertTrue(saved["enabled"] and saved["private"])
        self.assertIsNone(self.store.settings(2)["hub_id"])
        self.assertFalse(self.store.configure(1, None, enabled=False)["enabled"])

    def test_reservation_precedes_channel_id_and_reuses_one_owner_slot(self):
        room = self.store.reserve(1, 10, 20, "Jan", [])
        self.assertEqual(room["status"], "creating")
        self.assertIsNone(room["channel_id"])
        self.assertTrue(room["expected_name"].endswith(room["nonce"]))
        self.assertEqual(self.store.reserve(1, 10, 20, "Changed", [])["id"], room["id"])
        self.assertEqual(len(self.store.rooms()), 1)
        self.assertIsNotNone(self.store.reserve(2, 10, 20, "Jan", []))

    def test_restart_keeps_panel_access_and_configuration_without_remigration(self):
        self.store.configure(1, 10, 20)
        room = self.store.reserve(1, 10, 20, "Jan", [{"type": "role", "id": 1, "allow": 0, "deny": 1024}])
        self.store.activate(room["id"], 90)
        self.store.set_panel(90, 100)
        self.store.update(room["id"], locked=True, hidden=True, access={"12": "block"})
        restarted = TempVoiceStore(self.db)
        saved = restarted.room(90)
        self.assertEqual(saved["panel_id"], 100)
        self.assertEqual(saved["access"], {"12": "block"})
        self.assertTrue(saved["locked"] and saved["hidden"])
        self.assertEqual(saved["baseline"][0]["deny"], 1024)
        self.assertEqual(restarted.settings(1)["hub_id"], 10)

    def test_successful_creation_cooldown_survives_room_deletion(self):
        with patch("commands.temp_voice_store.time.time", return_value=100):
            room = self.store.reserve(1, 10, None, "Jan", [])
            self.store.activate(room["id"], 90)
            self.store.remove(room["id"])
            with self.assertRaisesRegex(UserError, "Kolejny"):
                self.store.reserve(1, 10, None, "Jan", [], now=110)
            self.assertIsNotNone(self.store.reserve(1, 10, None, "Jan", [], now=131))

    def test_room_limit_and_transfer_uniqueness_protect_other_owners(self):
        for index in range(25):
            self.store.reserve(1, index + 10, None, f"User{index}", [])
        with self.assertRaisesRegex(UserError, "25"):
            self.store.reserve(1, 99, None, "User99", [])
        self.assertEqual(len(self.store.rooms(1)), 25)
        self.assertIsNone(self.store.room(999))

    def test_invalid_limits_do_not_save_configuration(self):
        for limit in (-1, 100, True, "5"):
            with self.subTest(limit=limit), self.assertRaises(UserError):
                self.store.configure(1, 10, limit=limit)
        self.assertFalse(self.store.settings(1)["enabled"])
