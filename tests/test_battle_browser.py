import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from commands.battle_store import FORMATS
from commands.battles import BattleBrowserView, BattlePanel, BattleResultView, Battles
from commands.game_store import GameStore
from utils.common import UserError
from utils.config import open_database


class BattleBrowserTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.flags = {"cases_enabled": True}
        self.bot = SimpleNamespace(game_store=self.core, settings=lambda _: self.flags)
        self.cog = Battles(self.bot)
        self.addCleanup(self.cog.persistent.stop)
        self.request = 100

    async def asyncTearDown(self):
        await self.cog.cog_unload()

    def interaction(self, user=10, guild=1):
        self.request += 1
        return SimpleNamespace(id=self.request, guild_id=guild, user=SimpleNamespace(id=user), client=self.bot,
                               permissions=SimpleNamespace(administrator=False))

    def create(self, *, guild=1, owner=10, finished=False):
        self.request += 1
        battle = self.cog.store.create(guild, owner, "starter", "1v1", "standard", f"create-{self.request}", channel_id=20, bots=finished)
        self.cog.store.bind_message(guild, battle["id"], 20, 30)
        if finished:
            battle = self.cog.store.start(guild, owner, battle["id"], f"start-{self.request}")
        return self.cog.store.get(guild, battle["id"])

    def browser(self, battles, *, guild=1, user=10):
        view = BattleBrowserView(self.cog, guild, user, battles)
        self.addCleanup(view.stop)
        return view

    async def test_only_three_slash_commands_remain_while_public_controls_survive(self):
        self.assertEqual({command.name for command in self.cog.battle_group.commands}, {"stworz", "lista", "historia"})
        panel = BattlePanel(self.cog)
        self.addCleanup(panel.stop)
        self.assertTrue(panel.is_persistent())
        self.assertEqual({item.custom_id for item in panel.children}, {
            "cases:battle:join", "cases:battle:leave", "cases:battle:start", "cases:battle:cancel",
            "cases:battle:result", "cases:battle:bot-team", "cases:battle:fill-bots", "cases:battle:remove-bots",
        })

    async def test_browser_rejects_other_people_other_guilds_and_disabled_module(self):
        view = self.browser([self.create()])
        self.assertTrue(await view.interaction_check(self.interaction()))
        for interaction in (self.interaction(user=11), self.interaction(guild=2)):
            with self.assertRaisesRegex(UserError, "własną listę"):
                await view.interaction_check(interaction)
        self.flags["cases_enabled"] = False
        with self.assertRaisesRegex(UserError, "wyłączony"):
            await view.interaction_check(self.interaction())

    async def test_selection_is_limited_to_current_snapshot_and_calls_show(self):
        first = self.create()
        second = self.create()
        view = self.browser([first])
        select = view.children[0]
        select._values = [str(second["id"])]
        with self.assertRaisesRegex(UserError, "aktualnej listy"):
            await select.callback(self.interaction())
        select._values = [str(first["id"])]
        with patch("commands.battles.defer", new_callable=AsyncMock), patch.object(self.cog, "show", new_callable=AsyncMock) as show:
            interaction = self.interaction()
            await select.callback(interaction)
        show.assert_awaited_once_with(interaction, first["id"])

    async def test_waiting_battle_has_recovered_public_jump_without_duplicate_controls(self):
        battle = self.create()
        panel = self.cog.view(battle)
        self.addCleanup(panel.stop)
        self.assertTrue(panel.start.disabled)
        self.assertEqual(panel.choose_team.options[0].description, "Komplet")
        battle = self.cog.store.join(1, 11, battle["id"], 2, "ready")
        full = self.cog.view(battle)
        self.addCleanup(full.stop)
        self.assertFalse(full.start.disabled)
        self.assertTrue(full.choose_team.disabled)
        self.cog.publish = AsyncMock(return_value=True)
        with patch("commands.battles.defer", new_callable=AsyncMock), patch("commands.battles.reply", new_callable=AsyncMock) as reply:
            await self.cog.show(self.interaction(), battle["id"])
        self.cog.publish.assert_awaited_once()
        view = reply.call_args.kwargs["view"]
        self.addCleanup(view.stop)
        self.assertEqual(len(view.children), 1)
        self.assertEqual(view.children[0].url, "https://discord.com/channels/1/20/30")
        self.assertIn("Sterowanie", str(reply.call_args.kwargs["embed"].to_dict()))

    async def test_unavailable_lobby_shows_retry_and_keeps_funds_and_reservation(self):
        battle = self.create()
        before = self.core.account(1, 10)["balance"]
        self.cog.publish = AsyncMock(return_value=False)
        with patch("commands.battles.defer", new_callable=AsyncMock), patch("commands.battles.reply", new_callable=AsyncMock) as reply:
            await self.cog.show(self.interaction(), battle["id"])
        self.assertIsNone(reply.call_args.kwargs["view"])
        self.assertIn("chwilowo niedostępny", str(reply.call_args.kwargs["embed"].to_dict()))
        self.assertEqual(self.cog.store.get(1, battle["id"])["status"], "waiting")
        self.assertEqual(self.core.account(1, 10)["balance"], before)

    async def test_finished_history_selection_retains_round_navigation(self):
        battle = self.create(finished=True)
        view = self.browser(self.cog.store.history(1, 10))
        select = view.children[0]
        select._values = [str(battle["id"])]
        with patch("commands.battles.defer", new_callable=AsyncMock), patch("commands.battles.reply", new_callable=AsyncMock) as reply:
            await select.callback(self.interaction())
        result_view = reply.call_args.kwargs["view"]
        self.addCleanup(result_view.stop)
        self.assertIsInstance(result_view, BattleResultView)
        self.assertFalse(result_view.next_page.disabled)

    async def test_store_lookup_stays_in_interaction_guild(self):
        battle = self.create(guild=2)
        with self.assertRaisesRegex(UserError, "na tym serwerze"):
            await self.cog.show(self.interaction(), battle["id"])

    async def test_active_animation_never_leaks_result_or_seed_through_browser(self):
        battle = self.create(finished=True)
        task = asyncio.create_task(asyncio.Event().wait())
        self.cog.animations[battle["id"]] = task
        with patch("commands.battles.reply", new_callable=AsyncMock) as reply:
            await self.cog.show(self.interaction(), battle["id"])
        self.assertIn("Trwa odkrywanie", reply.call_args.args[1])
        self.assertNotIn("embed", reply.call_args.kwargs)

    async def test_list_and_history_attach_selects_and_empty_lists_do_not(self):
        with patch("commands.battles.reply", new_callable=AsyncMock) as reply:
            await Battles.list_command.callback(self.cog, self.interaction())
            self.assertIsNone(reply.call_args.kwargs["view"])
            battle = self.create()
            await Battles.list_command.callback(self.cog, self.interaction())
            list_view = reply.call_args.kwargs["view"]
            self.addCleanup(list_view.stop)
            self.assertEqual(list_view.battle_ids, frozenset({battle["id"]}))
            self.cog.store.cancel(1, 10, battle["id"], "cancel")
            await Battles.history.callback(self.cog, self.interaction())
            history_view = reply.call_args.kwargs["view"]
            self.addCleanup(history_view.stop)
            self.assertEqual(history_view.battle_ids, frozenset({battle["id"]}))
            await self.cog.show(self.interaction(), battle["id"])
            result_view = reply.call_args.kwargs["view"]
            self.addCleanup(result_view.stop)
            self.assertIsInstance(result_view, BattleResultView)
            self.assertTrue(result_view.next_page.disabled)
