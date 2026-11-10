import asyncio
import random
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import discord

from commands.case_catalog import roll_drop
from commands.cases import Cases, CatalogueView, InventoryView, OpeningView, SellConfirmation
from commands.game_store import GameStore
from commands.game_ui import coins
from utils.common import UserError


class Response:
    def __init__(self):
        self.done = False
        self.type = None
        self.edit_message = AsyncMock()
        self.send_message = AsyncMock()

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done = True
        self.type = (discord.InteractionResponseType.deferred_channel_message if kwargs.get("thinking")
                     else discord.InteractionResponseType.deferred_message_update)


class BackpackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.db.close)
        self.store = GameStore(self.db)
        self.flags = {"cases_enabled": True}
        self.bot = SimpleNamespace(game_store=self.store, settings=lambda _: self.flags)
        self.cog = Cases(self.bot)
        self.sequence = 100

    def interaction(self, user_id=20, guild_id=10):
        self.sequence += 1
        interaction = SimpleNamespace(
            id=self.sequence, guild_id=guild_id, client=self.bot, user=SimpleNamespace(id=user_id, bot=False),
            permissions=SimpleNamespace(administrator=False), response=Response(),
            edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()),
        )
        self.addCleanup(self.stop_views, interaction)
        return interaction

    @staticmethod
    def stop_views(interaction):
        for method in (interaction.edit_original_response, interaction.response.edit_message,
                       interaction.response.send_message, interaction.followup.send):
            for call in method.call_args_list:
                if (view := call.kwargs.get("view")) is not None:
                    view.stop()

    def grant(self, count=1, *, user_id=20, guild_id=10):
        items = []
        with self.store.transaction():
            for index in range(count):
                items.append(self.store.grant_item(guild_id, user_id, roll_drop("starter", random.Random(index)),
                                                   "fixture", f"fixture:{index}"))
        return items

    def view(self, **kwargs):
        view = InventoryView(self.cog, 10, 20, **kwargs)
        self.addCleanup(view.stop)
        return view

    async def test_top_level_backpack_replaces_inventory_leaf_commands(self):
        commands = {command.name: command for command in self.cog.get_app_commands()}
        self.assertEqual(set(commands), {"skrzynki", "plecak"})
        self.assertEqual({command.name for command in commands["skrzynki"].commands}, {"lista", "otworz"})
        interaction = self.interaction()
        await Cases.inventory.callback(self.cog, interaction)
        data = interaction.edit_original_response.call_args.kwargs
        self.assertEqual(data["embed"].title, "🎒 Twój plecak")
        self.assertIsInstance(data["view"], InventoryView)

    async def test_sell_all_covers_entire_backpack_across_pages_and_current_filter(self):
        items = self.grant(19)
        locked_ids = [item["id"] for item in items[:3]]
        for item_id in locked_ids:
            self.store.set_locked(10, 20, item_id, True, f"lock-{item_id}")
        view = self.view(locked=True)
        self.assertEqual(view.data["total"], 3)
        self.assertFalse(view.sell_all.disabled)
        self.assertEqual(view.sell_all.label, "Sprzedaj wszystko")
        self.assertEqual(view.sale["count"], 16)
        interaction = self.interaction()
        await view.sell_all.callback(interaction)
        confirmation = interaction.edit_original_response.call_args.kwargs["view"]
        self.assertIsInstance(confirmation, SellConfirmation)
        self.assertEqual(set(confirmation.ids), {item["id"] for item in items[3:]})
        self.assertIn("wszystkie strony", interaction.edit_original_response.call_args.kwargs["embed"].description)
        self.assertEqual(self.store.inventory(10, 20)["total"], 19)

    async def test_bulk_snapshot_keeps_locked_and_new_items_after_confirmation(self):
        items = self.grant(17)
        self.store.set_locked(10, 20, items[0]["id"], True, "lock")
        view = self.view(page=2)
        interaction = self.interaction()
        await view.sell_all.callback(interaction)
        confirmation = interaction.edit_original_response.call_args.kwargs["view"]
        new_item = self.grant()[0]
        amount = sum(item["value"] for item in items[1:])
        await confirmation.confirm.callback(self.interaction())
        remaining = self.store.inventory(10, 20, page_size=25)["items"]
        self.assertEqual({item["id"] for item in remaining}, {items[0]["id"], new_item["id"]})
        self.assertTrue(self.store.item(10, 20, items[0]["id"])["locked"])
        self.assertEqual(self.store.account(10, 20)["balance"], 1000 + amount)

    async def test_changed_lock_rejects_confirmation_without_selling_any_skin(self):
        items = self.grant(10)
        view = self.view()
        interaction = self.interaction()
        await view.sell_all.callback(interaction)
        confirmation = interaction.edit_original_response.call_args.kwargs["view"]
        self.store.set_locked(10, 20, items[-1]["id"], True, "changed-lock")
        with self.assertRaisesRegex(UserError, "zmienił"):
            await confirmation.confirm.callback(self.interaction())
        self.assertEqual(self.store.inventory(10, 20)["total"], 10)
        self.assertEqual(self.store.account(10, 20)["balance"], 1000)

    async def test_empty_or_fully_locked_backpack_disables_bulk_sale(self):
        view = self.view()
        self.assertTrue(view.sell_all.disabled)
        with self.assertRaisesRegex(UserError, "Nie ma"):
            await view.sell_all.callback(self.interaction())
        items = self.grant(2)
        for item in items:
            self.store.set_locked(10, 20, item["id"], True, f"lock-{item['id']}")
        view.refresh()
        self.assertTrue(view.sell_all.disabled)
        self.assertTrue(view.sell_item.disabled)
        self.assertEqual(self.store.inventory(10, 20)["total"], 2)

    async def test_backpack_filters_restart_page_and_keep_full_sale_scope(self):
        items = self.grant(10)
        self.store.set_locked(10, 20, items[0]["id"], True, "lock")
        view = self.view(page=2)
        self.assertEqual(view.page, 2)
        await view.filter_items.callback(self.interaction())
        self.assertFalse(view.locked)
        self.assertEqual((view.page, view.data["total"], view.sale["count"]), (1, 9, 9))
        await view.filter_items.callback(self.interaction())
        self.assertTrue(view.locked)
        self.assertEqual((view.page, view.data["total"], view.sale["count"]), (1, 1, 9))
        await view.filter_items.callback(self.interaction())
        self.assertIsNone(view.locked)
        self.assertEqual(view.data["total"], 10)

    async def test_backpack_details_capture_skin_before_waiting_for_response(self):
        self.grant(2)
        view = self.view()
        chosen = view.selected
        other = next(item["id"] for item in view.data["items"] if item["id"] != chosen)
        started, release = asyncio.Event(), asyncio.Event()
        interaction = self.interaction()
        original_defer = interaction.response.defer

        async def paused_defer(**kwargs):
            started.set()
            await release.wait()
            await original_defer(**kwargs)

        interaction.response.defer = paused_defer
        task = asyncio.create_task(view.details.callback(interaction))
        try:
            await started.wait()
            view.selected = other
        finally:
            release.set()
            await task
        embed = interaction.edit_original_response.call_args.kwargs["embed"]
        self.assertIn(f"`#{chosen}`", [field.value for field in embed.fields])

    async def test_statistics_button_preserves_feature_after_removing_slash_command(self):
        items = self.grant(3)
        view = self.view()
        interaction = self.interaction()
        await view.statistics.callback(interaction)
        embed = interaction.edit_original_response.call_args.kwargs["embed"]
        values = "\n".join(field.value for field in embed.fields)
        self.assertIn(f"3 skinów · {coins(sum(item['value'] for item in items))}", values)
        self.assertIn(coins(1000), values)

    async def test_backpack_and_confirmation_reject_foreign_actors_and_guilds(self):
        self.grant()
        view = self.view()
        for interaction in (self.interaction(user_id=21), self.interaction(guild_id=11)):
            with self.assertRaises(UserError):
                await view.interaction_check(interaction)
        interaction = self.interaction()
        await view.sell_all.callback(interaction)
        confirmation = interaction.edit_original_response.call_args.kwargs["view"]
        for interaction in (self.interaction(user_id=21), self.interaction(guild_id=11)):
            with self.assertRaises(UserError):
                await confirmation.interaction_check(interaction)

    async def test_backpack_components_and_embeds_fit_discord_limits(self):
        self.grant(12)
        view = self.view()
        self.assertLessEqual(len(view.to_components()), 5)
        self.assertLessEqual(len(view.children), 25)
        self.assertEqual(len(view.to_components()[0]["components"]), 1)
        for row in view.to_components():
            self.assertLessEqual(len(row["components"]), 5)
        embed = view.embed()
        self.assertLessEqual(len(embed), 6000)
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
        self.assertLessEqual(len(embed.description), 4096)


class LargeBackpackSaleTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "backpack.sqlite3"
        self.open_store()

    def open_store(self):
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.store = GameStore(self.db)
        # Deliberately lower than any meaningful inventory snapshot, so a
        # giant SQL IN-list would fail even on generous SQLite builds.
        self.db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)

    def seed(self, count, *, guild_id=10, user_id=20):
        with self.store.transaction():
            self.store.ensure_account(guild_id, user_id)
            previous = self.db.execute("SELECT COALESCE(MAX(id),0) FROM game_inventory").fetchone()[0]
            self.db.executemany("""INSERT INTO game_inventory
                (guild_id,user_id,name,rarity,wear,value,stattrak,float_value,pattern,source,reference,created_at)
                VALUES (?,?,'Skin testowy','restricted','FT',?,0,0.25,1,'fixture','large',0)""",
                ((guild_id, user_id, index % 7 + 1) for index in range(count)))
        return [dict(row) for row in self.db.execute("SELECT id,value FROM game_inventory WHERE id>? ORDER BY id", (previous,))]

    def test_over_ten_thousand_snapshot_sells_atomically_and_replays_after_restart(self):
        items = self.seed(10007)
        locked = items[:3]
        for item in locked:
            self.store.set_locked(10, 20, item["id"], True, f"lock-{item['id']}")
        preview = self.store.sale_preview(10, 20)
        self.assertEqual(preview["count"], 10004)
        self.assertEqual(self.store.sale_preview(10, 20, preview["ids"]), preview)
        new_items = self.seed(2)
        foreign_items = self.seed(1, user_id=21) + self.seed(1, guild_id=11)

        result = self.store.sell(10, 20, None, "large-sale", expected_ids=preview["ids"])
        self.assertEqual((result["count"], result["amount"]), (10004, sum(item["value"] for item in items[3:])))
        self.assertEqual(result["balance"], 1000 + preview["value"])
        unsold = {row[0] for row in self.db.execute("SELECT id FROM game_inventory WHERE sold_at IS NULL")}
        self.assertEqual(unsold, {item["id"] for item in locked + new_items + foreign_items})

        self.db.close()
        self.open_store()
        self.assertEqual(self.store.sell(10, 20, None, "large-sale", expected_ids=preview["ids"]), result)
        self.assertEqual(self.store.account(10, 20)["balance"], result["balance"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_ledger WHERE kind='sale'").fetchone()[0], 1)

    def test_over_ten_thousand_stale_confirmation_sells_nothing(self):
        items = self.seed(10005)
        preview = self.store.sale_preview(10, 20)
        self.store.set_locked(10, 20, items[-1]["id"], True, "late-lock")
        with self.assertRaisesRegex(UserError, "zmienił"):
            self.store.sell(10, 20, None, "stale-large-sale", expected_ids=preview["ids"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory WHERE sold_at IS NOT NULL").fetchone()[0], 0)
        self.assertEqual(self.store.account(10, 20)["balance"], 1000)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_operations WHERE request_id='stale-large-sale'").fetchone()[0], 0)

    def test_large_update_failure_rolls_back_earlier_items_and_wallet_before_retry(self):
        items = self.seed(10005)
        preview = self.store.sale_preview(10, 20)
        fail_id = items[5000]["id"]
        self.db.execute(f"""CREATE TRIGGER fail_mid_sale BEFORE UPDATE OF sold_at ON game_inventory
            WHEN OLD.id={fail_id} BEGIN SELECT RAISE(ABORT,'fixture failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture failure"):
            self.store.sell(10, 20, None, "retry-large-sale", expected_ids=preview["ids"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_inventory WHERE sold_at IS NOT NULL").fetchone()[0], 0)
        self.assertEqual(self.store.account(10, 20)["balance"], 1000)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_ledger WHERE kind='sale'").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_operations WHERE request_id='retry-large-sale'").fetchone()[0], 0)
        self.db.execute("DROP TRIGGER fail_mid_sale")
        result = self.store.sell(10, 20, None, "retry-large-sale", expected_ids=preview["ids"])
        self.assertEqual((result["count"], result["amount"]), (10005, preview["value"]))

    def test_snapshot_rejects_non_integer_ids_before_deduplication(self):
        for ids in ([True], [1, "2"], [[1]], [2**63], 10):
            with self.subTest(ids=ids):
                with self.assertRaises(UserError):
                    self.store.sale_preview(10, 20, ids)
                with self.assertRaises(UserError):
                    self.store.sell(10, 20, None, "invalid", expected_ids=ids)

