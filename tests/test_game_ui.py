import asyncio
import random
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import discord

from commands.case_catalog import CASES, RARITIES, WEAR_NAMES, roll_drop
from commands.cases import Cases, CatalogueView, InventoryView, SellConfirmation, case_embed
from commands.economy import Economy
from commands.game_store import GameStore
from commands.game_ui import OwnedView, coins, item_embed, item_line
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


class GameUiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.db.close)
        self.store = GameStore(self.db)
        self.flags = {"cases_enabled": True, "economy_enabled": True}
        self.bot = SimpleNamespace(game_store=self.store, settings=lambda _: self.flags)
        self.cog = Cases(self.bot)
        self.economy = Economy(self.bot)
        self.sequence = 100

    def interaction(self, user_id=20):
        self.sequence += 1
        return SimpleNamespace(
            id=self.sequence, guild_id=10, client=self.bot,
            user=SimpleNamespace(id=user_id, bot=False),
            permissions=SimpleNamespace(administrator=True), response=Response(),
            edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()),
        )

    def grant(self, count=1, user_id=20):
        items = []
        with self.store.transaction():
            for index in range(count):
                items.append(self.store.grant_item(10, user_id, roll_drop("starter", random.Random(index)),
                                                  "fixture", f"fixture:{index}"))
        return items

    def assert_embed_limits(self, embed):
        self.assertLessEqual(len(embed), 6000)
        self.assertLessEqual(len(embed.title or ""), 256)
        self.assertLessEqual(len(embed.description or ""), 4096)
        self.assertLessEqual(len(embed.fields), 25)
        self.assertLessEqual(len(embed.footer.text or ""), 2048)
        for field in embed.fields:
            self.assertLessEqual(len(field.name), 256)
            self.assertLessEqual(len(field.value), 1024)

    async def test_private_views_reject_foreign_owner_and_disabled_module(self):
        view = OwnedView(20)
        self.addCleanup(view.stop)
        with self.assertRaisesRegex(UserError, "innej osoby"):
            await view.interaction_check(self.interaction(21))
        self.assertTrue(await view.interaction_check(self.interaction()))
        self.flags["cases_enabled"] = False
        with self.assertRaisesRegex(UserError, "wyłączony"):
            await view.interaction_check(self.interaction())

    async def test_catalogue_odds_and_components_fit_discord_limits(self):
        self.assertEqual(len(CASES), 40)
        for key, case in CASES.items():
            with self.subTest(case=key):
                embed = case_embed(case)
                self.assert_embed_limits(embed)
                text = "\n".join(field.value for field in embed.fields)
                for drop in case["drops"]:
                    self.assertIn(f"{drop['weight'] / 100:g}%", text)
                    self.assertIn(RARITIES[drop["rarity"]]["emoji"], text)
                view = CatalogueView(self.cog, 20, key)
                self.addCleanup(view.stop)
                selects = sorted((child for child in view.children if isinstance(child, discord.ui.Select)), key=lambda child: child.row)
                self.assertEqual(len(selects), 2)
                self.assertTrue(all(len(select.options) == 20 for select in selects))
                options = [option for select in selects for option in select.options]
                self.assertEqual(len(options), len(CASES))
                self.assertEqual({option.value for option in options}, set(CASES))
                self.assertEqual(sum(option.default for option in options), 1)
                self.assertTrue(next(option for option in options if option.value == key).default)
                prices = [CASES[option.value]["price"] for option in options]
                self.assertEqual(prices, sorted(prices))
                self.assertLessEqual(len(view.to_components()), 5)
        cog = SimpleNamespace(open_for=AsyncMock())
        view = CatalogueView(cog, 20, next(iter(CASES)))
        self.addCleanup(view.stop)
        for row, selected in ((1, "singularity"), (0, "eco")):
            select = next(child for child in view.children if isinstance(child, discord.ui.Select) and child.row == row)
            if selected == "singularity":
                option = next(option for option in select.options if option.value == selected)
                self.assertIn(coins(3000000), option.description)
            select._values = [selected]
            interaction = self.interaction()
            await select.callback(interaction)
            self.assertEqual(view.case_id, selected)
            self.assertIn(CASES[selected]["name"], interaction.response.edit_message.call_args.kwargs["embed"].title)
            options = [option for child in view.children if isinstance(child, discord.ui.Select) for option in child.options]
            self.assertEqual([option.value for option in options if option.default], [selected])
            await view.open_one.callback(interaction)
            cog.open_for.assert_awaited_with(interaction, selected, 1)

        funded_view = CatalogueView(self.cog, 20, "gold", guild_id=10)
        self.addCleanup(funded_view.stop)
        self.assertFalse(funded_view.open_one.disabled)
        self.assertTrue(funded_view.open_three.disabled)
        self.assertIn(coins(CASES["gold"]["price"] * 3), funded_view.open_three.label)

    async def test_skin_details_show_real_wear_rarity_price_and_lock(self):
        item = self.grant()[0]
        self.store.set_locked(10, 20, item["id"], True, "lock-fixture")
        item = self.store.item(10, 20, item["id"])
        embed = item_embed(item)
        self.assert_embed_limits(embed)
        text = "\n".join(field.value for field in embed.fields)
        self.assertIn(WEAR_NAMES[item["wear"]], text)
        self.assertIn(coins(item["value"]), text)
        self.assertEqual(embed.colour.value, RARITIES[item["rarity"]]["color"])
        self.assertIn("🔒", item_line(item))

    async def test_opening_summary_balance_and_items_match_committed_store(self):
        interaction = self.interaction()
        await self.cog.open_for(interaction, "starter", 10)
        response = interaction.edit_original_response.call_args.kwargs
        embed = response["embed"]
        view = response["view"]
        self.addCleanup(view.stop)
        self.assert_embed_limits(embed)
        self.assertEqual(self.store.inventory(10, 20)["total"], 10)
        self.assertEqual(self.store.account(10, 20)["balance"], 0)
        self.assertIn(coins(0), next(field.value for field in embed.fields if "Podsumowanie" in field.name))
        before = [item["id"] for item in self.store.inventory(10, 20, page_size=25)["items"]]
        await self.cog.open_for(interaction, "starter", 10)
        self.assertEqual(before, [item["id"] for item in self.store.inventory(10, 20, page_size=25)["items"]])
        self.assertEqual(self.store.account(10, 20)["balance"], 0)

    async def test_economy_balance_matches_store_after_opening_and_sale(self):
        opened = self.store.open_cases(10, 20, "starter", 2, "opening")
        self.store.sell(10, 20, opened["items"][0]["id"], "sale")
        interaction = self.interaction()
        await Economy.balance.callback(self.economy, interaction)
        embed = interaction.edit_original_response.call_args.kwargs["embed"]
        self.assert_embed_limits(embed)
        self.assertIn(coins(self.store.account(10, 20)["balance"]), embed.description)
        self.assertIn("1 skinów", next(field.value for field in embed.fields if field.name == "🎒 Ekwipunek"))

    async def test_bulk_confirmation_sells_only_snapshot_and_keeps_new_skin(self):
        original = self.grant(2)
        view = SellConfirmation(self.cog, 20, [item["id"] for item in original])
        self.addCleanup(view.stop)
        new = self.grant()[0]
        interaction = self.interaction()
        await view.confirm.callback(interaction)
        self.assertEqual([item["id"] for item in self.store.inventory(10, 20)["items"]], [new["id"]])
        self.assertTrue(view.is_finished())
        embed = interaction.edit_original_response.call_args.kwargs["embed"]
        self.assertIn(coins(self.store.account(10, 20)["balance"]), embed.description)
        with self.assertRaisesRegex(UserError, "wykorzystane"):
            await view.confirm.callback(self.interaction())

    async def test_changed_snapshot_is_rejected_without_selling_other_items(self):
        items = self.grant(3)
        view = SellConfirmation(self.cog, 20, [item["id"] for item in items[:2]])
        self.addCleanup(view.stop)
        self.store.set_locked(10, 20, items[0]["id"], True, "lock-after-preview")
        with self.assertRaisesRegex(UserError, "zmienił"):
            await view.confirm.callback(self.interaction())
        self.assertFalse(view.used)
        self.assertEqual(self.store.inventory(10, 20)["total"], 3)
        self.assertEqual(self.store.account(10, 20)["balance"], 1000)

    async def test_cancel_during_pending_confirmation_cannot_claim_sale_was_cancelled(self):
        item = self.grant()[0]
        view = SellConfirmation(self.cog, 20, [item["id"]])
        self.addCleanup(view.stop)
        interaction = self.interaction()
        started, release = asyncio.Event(), asyncio.Event()

        async def paused_defer(**kwargs):
            started.set()
            await release.wait()

        interaction.response.defer = AsyncMock(side_effect=paused_defer)
        task = asyncio.create_task(view.confirm.callback(interaction))
        try:
            await started.wait()
            cancel = self.interaction()
            with self.assertRaisesRegex(UserError, "wykorzystane"):
                await view.cancel.callback(cancel)
            cancel.response.edit_message.assert_not_awaited()
        finally:
            release.set()
            await task
        self.assertEqual(self.store.inventory(10, 20)["total"], 0)

    async def test_inventory_stale_previous_and_next_keep_page_bounds(self):
        self.grant(9)
        view = InventoryView(self.cog, 10, 20, page=999)
        self.addCleanup(view.stop)
        self.assertEqual(view.page, 2)
        self.assertTrue(view.next_page.disabled)
        await view.next_page.callback(self.interaction())
        self.assertEqual(view.page, 2)
        await view.previous.callback(self.interaction())
        await view.previous.callback(self.interaction())
        self.assertEqual(view.page, 1)
        self.assertTrue(view.previous.disabled)
        self.assert_embed_limits(view.embed())
        await view.sort_items.callback(self.interaction())
        values = [item["value"] for item in view.data["items"]]
        self.assertEqual(values, sorted(values, reverse=True))
        self.assertEqual(view.sort_items.label, "Najdroższe")
        await view.sort_items.callback(self.interaction())
        values = [item["value"] for item in view.data["items"]]
        self.assertEqual(values, sorted(values))

    async def test_sell_captures_selected_skin_before_waiting_for_discord(self):
        self.grant(2)
        view = InventoryView(self.cog, 10, 20)
        self.addCleanup(view.stop)
        selected = view.selected
        other = next(item["id"] for item in view.data["items"] if item["id"] != selected)
        interaction = self.interaction()
        started, release = asyncio.Event(), asyncio.Event()

        async def paused_defer(**kwargs):
            started.set()
            await release.wait()

        interaction.response.defer = AsyncMock(side_effect=paused_defer)
        task = asyncio.create_task(view.sell_item.callback(interaction))
        try:
            await started.wait()
            view.selected = other
        finally:
            release.set()
            await task
        self.assertEqual(self.store.inventory(10, 20)["total"], 1)
        self.assertEqual(self.store.item(10, 20, other)["id"], other)
        with self.assertRaises(UserError):
            self.store.item(10, 20, selected)

    async def test_stale_empty_sell_never_turns_into_unconfirmed_bulk_sale(self):
        items = self.grant(2)
        view = InventoryView(self.cog, 10, 20, locked=True)
        self.addCleanup(view.stop)
        self.assertIsNone(view.selected)
        with self.assertRaises(UserError):
            await view.sell_item.callback(self.interaction())
        self.assertEqual(self.store.inventory(10, 20)["total"], len(items))
        self.assertEqual(self.store.account(10, 20)["balance"], 1000)

    async def test_lock_uses_rendered_intent_when_current_lock_changes_during_defer(self):
        item = self.grant()[0]
        view = InventoryView(self.cog, 10, 20)
        self.addCleanup(view.stop)
        interaction = self.interaction()
        started, release = asyncio.Event(), asyncio.Event()

        async def paused_defer(**kwargs):
            started.set()
            await release.wait()

        interaction.response.defer = AsyncMock(side_effect=paused_defer)
        task = asyncio.create_task(view.lock_item.callback(interaction))
        try:
            await started.wait()
            self.store.set_locked(10, 20, item["id"], True, "other-lock")
        finally:
            release.set()
            await task
        self.assertEqual(self.store.item(10, 20, item["id"])["locked"], 1)

