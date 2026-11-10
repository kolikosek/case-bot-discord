import unittest

from commands.battle_store import BattleStore
from commands.game_store import GameStore, SCHEMA
from commands.shop_store import ShopStore
from utils.common import UserError, migrate
from utils.config import open_database


class ShopFundsTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)

    def offer(self, store, price):
        return store.save(1, 99, "offer", kind="reward", name="Nagroda", description="", price=price, reward="Odbior")

    def test_transfers_admin_spending_purchase_and_refund(self):
        core = GameStore(self.db)
        store = ShopStore(core)
        offer = self.offer(store, 1200)
        core.adjust(1, 10, 5000, 99, "admin")
        core.transfer(1, 11, 10, 500, "transfer")
        self.assertEqual(core.account(1, 10)["shop_eligible"], 1000)
        with core.transaction():
            core.change_balance(1, 10, -100, "case_open", "case")
        self.assertEqual(core.account(1, 10)["shop_eligible"], 1000)
        with self.assertRaises(UserError):
            store.reserve(1, 10, offer["id"], 1, "denied")
        self.assertEqual(core.account(1, 10)["balance"], 6400)
        self.assertEqual(store.history(1, 10), [])
        core.daily(1, 10, "daily", now=100)
        purchase = store.reserve(1, 10, offer["id"], 1, "buy")
        self.assertEqual(core.account(1, 10)["shop_eligible"], 300)
        store.finish(1, purchase["id"], refund=True, actor=99)
        store.finish(1, purchase["id"], refund=True, actor=99)
        account = core.account(1, 10)
        self.assertEqual((account["balance"], account["shop_eligible"]), (6900, 1500))

    def test_migration_preserves_balance_and_original_qualified_refund(self):
        migrate(self.db, "game", 1, SCHEMA)
        with self.db:
            self.db.execute("INSERT INTO game_accounts(guild_id,user_id,balance,created_at) VALUES(1,10,100,0)")
            events = [("start", 1000, 1000, "welcome"), ("admin", 5000, 6000, "admin"),
                      ("transfer_in", 1000, 7000, "transfer"), ("case_open", -6500, 500, "case"),
                      ("shop_purchase", -400, 100, "old-buy")]
            self.db.executemany("""INSERT INTO game_ledger
                (guild_id,user_id,kind,amount,balance_after,reference,created_at) VALUES(1,10,?,?,?,?,0)""", events)
        core = GameStore(self.db)
        self.assertEqual((core.account(1, 10)["balance"], core.account(1, 10)["shop_eligible"]), (100, 100))
        store = ShopStore(core)
        offer = self.offer(store, 400)
        with self.db:
            cursor = self.db.execute("""INSERT INTO shop_purchases
                (guild_id,user_id,offer_id,request_id,revision,kind,name,description,reward,price,status,created_at,updated_at)
                VALUES(1,10,?,'old-buy',1,'reward','Nagroda','','Odbior',400,'claim',0,0)""", (offer["id"],))
        store.finish(1, cursor.lastrowid, refund=True, actor=99)
        account = GameStore(self.db).account(1, 10)
        self.assertEqual((account["balance"], account["shop_eligible"]), (500, 500))

    def test_battle_cancel_restores_the_original_kind_of_coins(self):
        core = GameStore(self.db)
        battles = BattleStore(core)
        core.adjust(1, 10, 5000, 99, "fund")
        for user in (10, 20):
            battle = battles.create(1, user, "starter", "1v1", "standard", f"create-{user}", now=100)
            battles.cancel(1, user, battle["id"], f"cancel-{user}", now=101)
            battles.cancel(1, user, battle["id"], f"cancel-{user}", now=102)
            account = core.account(1, user)
            self.assertEqual(account["shop_eligible"], 1000)
            self.assertEqual(account["balance"], 6000 if user == 10 else 1000)
