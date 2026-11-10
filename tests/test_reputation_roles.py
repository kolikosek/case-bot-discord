import unittest
from types import SimpleNamespace
from unittest.mock import patch

from commands.discipline_store import DisciplineStore
from commands.reputation import Reputation, role_note
from commands.reputation_store import ReputationStore, SCHEMA
from utils.common import migrate
from utils.config import open_database


class ReputationRoleBridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.discipline = DisciplineStore(self.db)
        self.discipline.configure(1, warn_roles=[11, 12], minus_roles=[13, 14], plus_roles=[15, 16], rank_roles=[21, 20])
        self.guild = SimpleNamespace(id=1)

        async def record(guild, user_id, key, kind, reason, actor_id):
            return self.discipline.record(guild.id, user_id, key, kind, reason, actor_id)

        engine = SimpleNamespace(store=self.discipline, record=record)
        bot = SimpleNamespace(db=self.db, get_guild=lambda _: self.guild, get_cog=lambda name: engine if name == "Discipline" else None)
        self.cog = Reputation(bot)
        self.cog.store.configure(1, 30, True)

    async def asyncTearDown(self):
        await self.cog.cog_unload()

    async def test_retry_after_role_event_before_bridge_commit_does_not_count_twice(self):
        post = self.cog.store.reserve(1, "interaction", 10, 99, -1, "Powód", "Gracz", "Admin")
        with patch.object(self.cog.store, "roles_recorded", side_effect=RuntimeError("interrupted bridge")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                await self.cog.sync_roles(post)
        self.assertEqual(self.discipline.state(1, 10)["minuses"], 1)
        resumed = await self.cog.sync_roles(self.cog.store.get(1, post["id"]))
        self.assertEqual(self.discipline.state(1, 10)["minuses"], 1)
        self.assertEqual(resumed["role_sync_state"], "applied")
        plus = self.cog.store.reserve(1, "positive", 10, 99, 1, "Poprawa", "Gracz", "Admin")
        plus = await self.cog.sync_roles(plus)
        self.assertEqual((self.discipline.state(1, 10)["minuses"], self.discipline.state(1, 10)["pluses"]), (0, 0))
        self.assertIn("usunął jeden minus", role_note(plus))
        self.assertEqual(self.cog.store.stats(1, 10), {"plus": 1, "minus": 1, "balance": 0})

    async def test_legacy_posts_are_history_only_after_migration(self):
        db = open_database(":memory:")
        self.addCleanup(db.close)
        migrate(db, "reputation", 1, SCHEMA)
        with db:
            db.execute("""INSERT INTO reputation_posts
                (guild_id,request_id,user_id,actor_id,target_name,actor_name,delta,reason,plus_total,minus_total,channel_id,created_at)
                VALUES(1,'old',10,99,'Gracz','Admin',-1,'Stary powód',0,1,30,1)""")
        store = ReputationStore(db)
        self.assertEqual(store.get(1, 1)["role_sync_state"], "legacy")
        self.assertEqual(store.role_pending(1), [])
        self.assertEqual(store.stats(1, 10)["minus"], 1)
