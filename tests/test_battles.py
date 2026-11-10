import hashlib
import json
import random
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from discord import app_commands

from commands.battle_store import BattleStore, FORMATS, MODES, parse_cases, seeded_rng
from commands.battles import BattlePanel, Battles, battle_embed
from commands.case_catalog import CASES
from commands.game_store import GameStore, MAX_BALANCE
from utils.common import UserError
from utils.config import open_database


def drop(value):
    return {"name": f"Testowy skin {value}", "rarity": "milspec", "wear": "FT", "value": value,
            "stattrak": False, "float_value": 0.25, "pattern": 12}


class BattleStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.store = BattleStore(self.core)
        self.requests = 0

    def req(self):
        self.requests += 1
        return f"test-{self.requests}"

    def fund(self, user_id, amount=1_000_000, guild=1):
        self.core.adjust(guild, user_id, amount, 900, self.req())

    def create_full(self, format="1v1", mode="standard", cases="starter*2", now=100):
        team_count, team_size = FORMATS[format]
        users = range(10, 10 + team_count * team_size)
        for user_id in users:
            self.fund(user_id)
        battle = self.store.create(1, 10, cases, format, mode, self.req(), now=now)
        for index, user_id in enumerate(list(users)[1:], 1):
            battle = self.store.join(1, user_id, battle["id"], index // team_size + 1, self.req(), now=now)
        return battle

    def test_case_parser_preserves_round_order_and_limits(self):
        self.assertEqual(parse_cases("starter*2, bronze,starter"), ("starter", "starter", "bronze", "starter"))
        for value in ("", "starter*0", "starter*11", "starter*10,bronze", "missing", "starter,,bronze", "starter*999"):
            with self.subTest(value=value), self.assertRaises(UserError):
                parse_cases(value)

    def test_all_formats_and_modes_assign_every_whole_item_once(self):
        for format in FORMATS:
            for mode in MODES:
                with self.subTest(format=format, mode=mode):
                    battle = self.create_full(format, mode)
                    self.assertIsNone(battle["seed_reveal"])
                    self.assertNotIn("seed", battle)
                    result = self.store.start(1, 10, battle["id"], self.req(), now=101)
                    data = result["result"]
                    self.assertEqual(result["status"], "finished")
                    self.assertEqual(len(data["pool"]), result["capacity"] * 2)
                    ids = [entry["inventory_id"] for entry in data["pool"]]
                    self.assertEqual(len(ids), len(set(ids)))
                    self.assertEqual(sum(award["count"] for award in data["allocations"]), len(data["pool"]) + len(data["equalization"]))
                    self.assertEqual(sum(award["value"] for award in data["allocations"]), data["pool_value"] + data["bonus_value"])
                    self.assertEqual(len({award["value"] for award in data["allocations"]}), 1)
                    self.assertEqual({entry["winner_id"] for entry in data["pool"]},
                                     {player["user_id"] for player in result["players"] if player["team"] == data["winning_team"]})
                    self.assertEqual(hashlib.sha256(bytes.fromhex(result["seed_reveal"])).hexdigest(), result["seed_commit"])
                    for page in range(3):
                        embed = battle_embed(result, page)
                        self.assertLessEqual(len(embed), 6000)
                        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))

    def test_scoring_modes_use_totals_or_only_final_round(self):
        expected = {"standard": 1, "underdog": 2, "terminal": 2, "under_terminal": 1}
        for mode, winner in expected.items():
            with self.subTest(mode=mode):
                battle = self.create_full(mode=mode)
                with patch("commands.battle_store.roll_drop", side_effect=[drop(value) for value in (1000, 100, 1, 500)]):
                    result = self.store.start(1, 10, battle["id"], self.req(), now=101)
                self.assertEqual(result["result"]["winning_team"], winner)
                self.assertEqual([team["total"] for team in result["result"]["teams"]], [1001, 600])
                self.assertEqual([team["final"] for team in result["result"]["teams"]], [1, 500])
                self.assertEqual(result["result"]["pool_value"], 1601)

    def test_tie_is_seeded_and_repeated_start_or_restart_cannot_duplicate(self):
        battle = self.create_full(format="2v2", cases="starter")
        request = self.req()
        with patch("commands.battle_store.roll_drop", return_value=drop(100)):
            finished = self.store.start(1, 10, battle["id"], request, now=101)
        self.assertEqual(finished["result"]["tied_teams"], [1, 2])
        expected = seeded_rng(finished["seed_reveal"], f"battle:{battle['id']}:tie").choice([1, 2])
        self.assertEqual(finished["result"]["winning_team"], expected)
        count = self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0]
        self.assertEqual(self.store.start(1, 10, battle["id"], request, now=102), finished)
        reopened = BattleStore(GameStore(self.db))
        self.assertEqual(reopened.start(1, 10, battle["id"], self.req(), now=103), finished)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], count)
        self.assertEqual([award["value"] for award in finished["result"]["allocations"]], [200, 200])

    def test_duplicate_join_request_does_not_debit_twice(self):
        battle = self.store.create(1, 10, "starter", "1v1", "standard", self.req(), now=100)
        request = self.req()
        joined = self.store.join(1, 11, battle["id"], 2, request, now=100)
        self.assertEqual(self.store.join(1, 11, battle["id"], 2, request, now=100), joined)
        self.assertEqual(self.core.account(1, 11)["balance"], 900)
        with self.assertRaises(UserError):
            self.store.join(1, 11, battle["id"], 1, request, now=100)
        with self.assertRaises(UserError):
            self.store.join(1, 11, battle["id"], 2, self.req(), now=100)

    def test_leave_rejoin_and_cancel_refund_exactly_once(self):
        battle = self.store.create(1, 10, "starter", "1v1", "standard", self.req(), now=100)
        self.store.join(1, 11, battle["id"], 2, self.req(), now=100)
        request = self.req()
        self.store.leave(1, 11, battle["id"], request, now=101)
        self.store.leave(1, 11, battle["id"], request, now=101)
        self.assertEqual(self.core.account(1, 11)["balance"], 1000)
        self.store.join(1, 11, battle["id"], 2, self.req(), now=102)
        cancelled = self.store.cancel(1, 10, battle["id"], self.req())
        self.store.cancel(1, 10, battle["id"], self.req())
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.core.account(1, 10)["balance"], 1000)
        self.assertEqual(self.core.account(1, 11)["balance"], 1000)

    def test_partial_lobby_restart_expiry_refunds_and_does_not_create_rewards(self):
        battle = self.store.create(1, 10, "starter*2", "2v2", "terminal", self.req(), now=100)
        with self.assertRaises(UserError):
            self.store.start(1, 10, battle["id"], self.req(), now=101)
        restarted = BattleStore(GameStore(self.db))
        self.assertEqual(len(restarted.list_open(1)), 1)
        self.assertEqual(restarted.expire(now=1000), [(1, battle["id"])])
        self.assertEqual(restarted.expire(now=1001), [])
        self.assertEqual(self.core.account(1, 10)["balance"], 1000)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], 0)

    def test_reserved_capacity_guarantees_refund_even_at_balance_cap(self):
        battle = self.store.create(1, 10, "starter", "1v1", "standard", self.req(), now=100)
        self.core.adjust(1, 10, MAX_BALANCE - 1000, 900, self.req())
        self.assertEqual(self.core.account(1, 10)["balance"], MAX_BALANCE - 100)
        with self.assertRaises(UserError):
            self.core.adjust(1, 10, 1, 900, self.req())
        self.store.expire(now=1000)
        self.assertEqual(self.core.account(1, 10)["balance"], MAX_BALANCE)

    def test_insufficient_entry_and_failed_award_roll_back_all_changes(self):
        self.fund(10)
        battle = self.store.create(1, 10, "neon", "1v1", "standard", self.req(), now=100)
        with self.assertRaises(UserError):
            self.store.join(1, 11, battle["id"], 2, self.req(), now=100)
        self.assertEqual(len(self.store.get(1, battle["id"])["players"]), 1)
        self.fund(11)
        self.store.join(1, 11, battle["id"], 2, self.req(), now=100)
        original = self.core.grant_item
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("simulated storage failure")
            return original(*args, **kwargs)

        with patch.object(self.core, "grant_item", side_effect=fail_second), self.assertRaises(RuntimeError):
            self.store.start(1, 10, battle["id"], self.req(), now=101)
        self.assertEqual(self.store.get(1, battle["id"])["status"], "waiting")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory").fetchone()[0], 0)
        finished = self.store.start(1, 10, battle["id"], self.req(), now=102)
        self.assertEqual(finished["status"], "finished")

    def test_owner_teams_and_cross_guild_boundaries(self):
        battle = self.store.create(1, 10, "starter", "1v1", "standard", self.req(), now=100)
        for action in ("start", "cancel"):
            with self.assertRaises(UserError):
                getattr(self.store, action)(1, 11, battle["id"], self.req(), now=100)
        with self.assertRaises(UserError):
            self.store.leave(1, 10, battle["id"], self.req(), now=100)
        with self.assertRaises(UserError):
            self.store.join(1, 11, battle["id"], 1, self.req(), now=100)
        with self.assertRaises(UserError):
            self.store.get(2, battle["id"])
        with self.assertRaises(UserError):
            self.store.join(1, 11, battle["id"], 3, self.req(), now=100)

    def test_panel_mapping_and_catalog_remain_within_discord_limits(self):
        battle = self.create_full(format="2v2v2", cases="starter*10")
        self.store.bind_message(1, battle["id"], 200, 300)
        self.assertEqual(self.store.from_message(1, 300)["id"], battle["id"])
        with self.assertRaises(UserError):
            self.store.from_message(2, 300)
        embed = battle_embed(self.store.get(1, battle["id"]))
        self.assertLessEqual(len(embed), 6000)
        self.assertEqual(len(CASES), 40)

    def test_stale_publication_cannot_acknowledge_newer_battle_result(self):
        battle = self.create_full()
        old_revision = battle["revision"]
        finished = self.store.start(1, 10, battle["id"], self.req(), now=101)
        self.store.bind_message(1, battle["id"], 200, 300, revision=old_revision)
        current = self.store.get(1, battle["id"])
        self.assertEqual(current["status"], "finished")
        self.assertEqual(current["dirty"], 1)
        self.assertIn(battle["id"], [entry["id"] for entry in self.store.panels_to_refresh()])
        self.store.bind_message(1, battle["id"], 200, 300, revision=finished["revision"])
        self.assertEqual(self.store.get(1, battle["id"])["dirty"], 0)

    def test_recovery_batches_can_progress_past_old_unreachable_panels(self):
        for _ in range(102):
            battle = self.store.create(1, 10, "starter", "1v1", "standard", self.req(), now=100)
            self.store.cancel(1, 10, battle["id"], self.req())
        first = self.store.panels_to_refresh()
        second = self.store.panels_to_refresh(after_id=first[-1]["id"])
        self.assertEqual(len(first), 100)
        self.assertEqual(len(second), 2)
        self.assertGreater(second[0]["id"], first[-1]["id"])


class BattleViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_lobby_and_finished_buttons_are_persistent(self):
        panel = BattlePanel(None, teams=3)
        self.addCleanup(panel.stop)
        self.assertTrue(panel.is_persistent())
        self.assertEqual(len(panel.choose_team.options), 3)
        self.assertEqual(len(panel.children), 8)
        finished = BattlePanel(None, teams=3, finished=True)
        self.addCleanup(finished.stop)
        self.assertTrue(finished.is_persistent())
        self.assertEqual([item.custom_id for item in finished.children], ["cases:battle:result"])

    async def test_failed_publication_refunds_creator_immediately(self):
        db = open_database(":memory:")
        self.addCleanup(db.close)
        core = GameStore(db)

        async def history(**kwargs):
            if False:
                yield None

        channel = SimpleNamespace(id=20, guild=SimpleNamespace(id=1), history=history,
                                  send=AsyncMock(side_effect=OSError("connection reset")))
        bot = SimpleNamespace(game_store=core, user=SimpleNamespace(id=999), get_channel=lambda _: channel,
                              settings=lambda _: {"cases_enabled": True})
        cog = Battles(bot)
        self.addCleanup(cog.persistent.stop)
        interaction = SimpleNamespace(id=300, guild_id=1, user=SimpleNamespace(id=10), channel=channel,
                                      channel_id=20, client=bot,
                                      response=SimpleNamespace(is_done=lambda: False, defer=AsyncMock()))
        with self.assertRaisesRegex(UserError, "wpisowe zwrócone"):
            await cog.create.callback(cog, interaction, "starter", app_commands.Choice(name="1v1", value="1v1"),
                                      app_commands.Choice(name="Standard", value="standard"))
        self.assertEqual(core.account(1, 10)["balance"], 1000)
        self.assertEqual(cog.store.list_open(1), [])
        self.assertEqual(cog.store.history(1, 10)[0]["status"], "cancelled")

    async def test_disabling_module_immediately_refunds_all_open_lobbies(self):
        db = open_database(":memory:")
        self.addCleanup(db.close)
        core = GameStore(db)
        cog = Battles(SimpleNamespace(game_store=core))
        self.addCleanup(cog.persistent.stop)
        cog.publish = AsyncMock(return_value=True)
        for index in range(2):
            cog.store.create(1, 10, "starter", "1v1", "standard", f"create-{index}")
        self.assertEqual(core.account(1, 10)["balance"], 800)
        cancelled = await cog.cancel_guild(1, 900, "disable-1")
        self.assertEqual(len(cancelled), 2)
        self.assertEqual(core.account(1, 10)["balance"], 1000)
        self.assertEqual(cog.store.list_open(1), [])
        self.assertEqual(await cog.cancel_guild(1, 900, "disable-1"), [])

