from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import discord

from commands.game_store import GameStore, MAX_BALANCE
from commands.shop_store import ShopStore
from commands.shop import BuyConfirmation, Shop, validate_role
from utils.common import UserError
from utils.config import open_database


class ShopStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.store = ShopStore(self.core)

    def offer(self, kind="reward", **changes):
        return self.store.save(1, 99, "config", kind=kind, name="Nagroda", description="Opis", price=100,
                               reward="Odbierz u administracji" if kind == "reward" else "", role_id=20 if kind == "role" else None, **changes)

    def test_manual_purchase_snapshot_retry_claim_and_changed_offer(self):
        offer = self.offer()
        edited = self.store.save(1, 99, "edit", kind="reward", name="Nowa", description="", price=200, reward="Nowa nagroda",
                                 offer_id=offer["id"], revision=offer["revision"])
        with self.assertRaisesRegex(UserError, "zmieniona"):
            self.store.reserve(1, 10, offer["id"], offer["revision"], "stale")
        purchase = self.store.reserve(1, 10, edited["id"], edited["revision"], "buy")
        self.assertEqual(purchase["status"], "claim")
        self.assertEqual(self.core.account(1, 10)["balance"], 800)
        self.assertEqual(self.store.reserve(1, 10, edited["id"], edited["revision"], "buy"), purchase)
        self.assertEqual(len(self.store.claims(1)), 1)
        with self.assertRaises(UserError):
            self.store.finish(1, purchase["id"])
        done = self.store.finish(1, purchase["id"], actor=99)
        self.assertEqual((done["status"], done["fulfilled_by"]), ("delivered", 99))
        self.assertEqual(self.store.finish(1, purchase["id"], actor=99), done)
        self.assertEqual(self.core.account(1, 10)["balance"], 800)

    def test_pending_role_prevents_duplicate_owned_and_insufficient_purchases(self):
        offer = self.offer("role")
        with self.assertRaisesRegex(UserError, "już tę rangę"):
            self.store.reserve(1, 10, offer["id"], 1, "owned", owned=True)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_accounts").fetchone()[0], 0)
        purchase = self.store.reserve(1, 10, offer["id"], 1, "first")
        with self.assertRaisesRegex(UserError, "oczekuje"):
            self.store.reserve(1, 10, offer["id"], 1, "second")
        self.assertEqual(self.core.account(1, 10)["balance"], 900)
        self.assertEqual(self.store.get(1, purchase["id"])["status"], "pending")
        self.core.adjust(1, 11, -1000, 99, "empty")
        with self.assertRaisesRegex(UserError, "Brakuje"):
            self.store.reserve(1, 11, offer["id"], 1, "no-money")
        self.assertEqual(len(self.store.history(1, 11)), 0)

    def test_pending_refund_holds_capacity_and_releases_before_exactly_once_credit(self):
        offer = self.offer("role")
        purchase = self.store.reserve(1, 10, offer["id"], 1, "buy")
        self.assertEqual(self.core.held_balance(1, 10), 100)
        with self.assertRaises(UserError):
            self.core.adjust(1, 10, MAX_BALANCE - 900, 99, "overflow")
        self.core.adjust(1, 10, MAX_BALANCE - 1000, 99, "headroom")
        done = self.store.finish(1, purchase["id"], refund=True)
        self.assertEqual(done["status"], "refunded")
        self.assertEqual(self.core.account(1, 10)["balance"], MAX_BALANCE)
        self.assertEqual(self.core.held_balance(1, 10), 0)
        self.store.finish(1, purchase["id"], refund=True)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_ledger WHERE kind='shop_refund'").fetchone()[0], 1)

    def test_restart_retains_original_purchase_despite_offer_edits(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "shop.sqlite3")
            db = open_database(path)
            store = ShopStore(GameStore(db))
            offer = store.save(1, 99, "offer", kind="role", name="VIP", description="Pierwsza", price=100, role_id=20)
            purchase = store.reserve(1, 10, offer["id"], 1, "buy")
            store.save(1, 99, "edit", kind="role", name="Inna", description="Druga", price=500, role_id=30, offer_id=offer["id"], revision=1)
            db.close()
            db = open_database(path)
            try:
                store = ShopStore(GameStore(db))
                self.assertEqual(store.get(1, purchase["id"]), purchase)
                self.assertEqual(store.reserve(1, 10, offer["id"], 1, "buy"), purchase)
                self.assertEqual(len(store.pending()), 1)
                self.assertEqual(GameStore(db).account(1, 10)["balance"], 900)
            finally:
                db.close()


class Role:
    def __init__(self, guild, *, position=2, administrator=False, managed=False, default=False):
        self.id, self.guild, self.position = 20, guild, position
        self.permissions = SimpleNamespace(administrator=administrator)
        self.managed, self.default = managed, default

    def is_default(self):
        return self.default

    def __ge__(self, other):
        return self.position >= other.position


class ShopDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.guild = SimpleNamespace(id=1, owner_id=99, me=SimpleNamespace(top_role=SimpleNamespace(position=10), guild_permissions=SimpleNamespace(manage_roles=True)))
        self.role = Role(self.guild)
        self.member = SimpleNamespace(id=10, roles=[], add_roles=AsyncMock())
        self.guild.fetch_member = AsyncMock(return_value=self.member)
        self.guild.get_role = lambda _: self.role
        self.guild.fetch_roles = AsyncMock(return_value=[self.role])
        self.bot = SimpleNamespace(game_store=self.core, settings=lambda _: {"economy_enabled": True}, get_guild=lambda _: self.guild)
        self.cog = Shop(self.bot)
        self.offer = self.cog.store.save(1, 99, "offer", kind="role", name="VIP", description="", price=100, role_id=20)
        self.interaction = SimpleNamespace(id=100, guild_id=1, user=SimpleNamespace(id=10), guild=self.guild, client=self.bot)

    async def asyncTearDown(self):
        await self.cog.cog_unload()

    async def test_uncertain_delivery_reconciles_role_after_restart_without_second_charge(self):
        async def uncertain(*args, **kwargs):
            self.member.roles.append(self.role)
            raise TimeoutError()
        self.member.add_roles.side_effect = uncertain
        result = await self.cog.purchase(self.interaction, self.offer["id"], 1)
        self.assertEqual(result["status"], "pending")
        self.assertEqual(self.core.account(1, 10)["balance"], 900)
        restarted = Shop(self.bot)
        try:
            done = await restarted.deliver(result)
            self.assertEqual(done["status"], "delivered")
            again = await restarted.purchase(self.interaction, self.offer["id"], 1)
            self.assertEqual(again, done)
        finally:
            await restarted.cog_unload()
        self.assertEqual(self.member.add_roles.await_count, 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_ledger WHERE kind='shop_purchase'").fetchone()[0], 1)

    async def test_definite_discord_failure_refunds_once_and_preowned_role_never_charges(self):
        self.member.roles = [self.role]
        with self.assertRaisesRegex(UserError, "już tę rangę"):
            await self.cog.purchase(self.interaction, self.offer["id"], 1)
        self.assertEqual(len(self.cog.store.history(1, 10)), 0)
        self.member.roles = []
        self.member.add_roles.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), {"message": "Denied", "code": 50013})
        result = await self.cog.purchase(self.interaction, self.offer["id"], 1)
        self.assertEqual(result["status"], "refunded")
        self.assertEqual(self.core.account(1, 10)["balance"], 1000)
        self.assertEqual(await self.cog.purchase(self.interaction, self.offer["id"], 1), result)
        self.assertEqual(self.member.add_roles.await_count, 1)

    async def test_role_permission_and_hierarchy_guards(self):
        self.assertIs(validate_role(self.guild, self.role), self.role)
        with self.assertRaisesRegex(UserError, "poniżej swojej"):
            validate_role(self.guild, self.role, actor=SimpleNamespace(id=98, top_role=SimpleNamespace(position=2)))
        for kwargs in ({"administrator": True}, {"managed": True}, {"default": True}, {"position": 10}):
            with self.subTest(kwargs=kwargs), self.assertRaises(UserError):
                validate_role(self.guild, Role(self.guild, **kwargs))
        self.guild.me.guild_permissions.manage_roles = False
        with self.assertRaisesRegex(UserError, "Zarządzanie rolami"):
            validate_role(self.guild, self.role)
        view = BuyConfirmation(self.cog, 1, 10, self.offer)
        self.addCleanup(view.stop)
        view.used = True
        with self.assertRaisesRegex(UserError, "rozliczane"):
            await view.cancel.callback(self.interaction)
