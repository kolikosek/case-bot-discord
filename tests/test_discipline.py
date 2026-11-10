from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from commands.discipline import Discipline
from commands.discipline_store import DisciplineStore
from utils.common import UserError
from utils.config import open_database


CONFIG = dict(warn_roles=[1, 2], minus_roles=[3, 4], plus_roles=[5, 6], rank_roles=[9, 8, 7])


class DisciplineStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.store = DisciplineStore(self.db)
        self.store.configure(100, **CONFIG)

    def record(self, key, kind="warn", user=10):
        return self.store.record(100, user, key, kind, "Powód", 99)

    def test_nine_warnings_create_one_degradation_and_retries_do_not_add_counts(self):
        outcomes = [self.record(f"warn:{index}")["outcome"] for index in range(9)]
        self.assertEqual(outcomes, ["warn", "warn", "minus", "warn", "warn", "minus", "warn", "warn", "degrade"])
        state = self.store.state(100, 10)
        self.assertEqual((state["warns"], state["minuses"], state["pluses"]), (0, 0, 0))
        self.assertEqual(len(self.store.moves(100, 10)), 1)
        self.assertEqual(self.record("warn:8"), self.store.event(100, "warn:8"))
        self.assertEqual(self.store.state(100, 10), state)
        with self.assertRaisesRegex(UserError, "innej"):
            self.record("warn:8", "plus")
        self.assertEqual(self.store.state(100, 11)["version"], 0)

    def test_plus_removes_minus_before_progressing_to_promotion_and_keeps_warnings(self):
        self.record("warning")
        self.record("minus1", "minus")
        self.record("minus2", "minus")
        self.assertEqual(self.record("plus1", "plus")["outcome"], "minus_removed")
        self.assertEqual(self.record("plus2", "plus")["outcome"], "minus_removed")
        self.assertEqual([self.record(f"earn:{index}", "plus")["outcome"] for index in range(3)], ["plus", "plus", "promote"])
        state = self.store.state(100, 10)
        self.assertEqual((state["warns"], state["minuses"], state["pluses"]), (1, 0, 0))
        self.assertEqual(self.store.moves(100, 10)[0]["direction"], -1)

    def test_failure_creating_move_rolls_back_counter_event_and_can_retry(self):
        for index in range(8):
            self.record(f"warn:{index}")
        before = self.store.state(100, 10)
        self.db.execute("CREATE TRIGGER fail_move BEFORE INSERT ON discipline_moves BEGIN SELECT RAISE(ABORT,'failure'); END")
        self.db.commit()
        with self.assertRaises(Exception):
            self.record("final")
        self.assertEqual(self.store.state(100, 10), before)
        self.assertIsNone(self.store.event(100, "final"))
        self.db.execute("DROP TRIGGER fail_move")
        self.db.commit()
        self.assertEqual(self.record("final")["outcome"], "degrade")


class Role:
    def __init__(self, guild, role_id, position=None, administrator=False):
        self.guild, self.id, self.position = guild, role_id, role_id if position is None else position
        self.managed = False
        self.permissions = SimpleNamespace(administrator=administrator)

    def is_default(self):
        return False

    def __lt__(self, other):
        return self.position < other.position

    def __gt__(self, other):
        return self.position > other.position

    def __ge__(self, other):
        return self.position >= other.position


class Member:
    def __init__(self, roles):
        self.id, self.bot, self.roles = 10, False, list(roles)
        self.added, self.removed, self.fail_after_add = [], [], None

    @property
    def top_role(self):
        return max(self.roles)

    async def add_roles(self, *roles, **kwargs):
        for role in roles:
            self.added.append(role.id)
            if role not in self.roles:
                self.roles.append(role)
            if self.fail_after_add == role.id:
                self.fail_after_add = None
                raise TimeoutError()

    async def remove_roles(self, *roles, **kwargs):
        for role in roles:
            self.removed.append(role.id)
            self.roles = [current for current in self.roles if current.id != role.id]


class DisciplineRoleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "discipline.sqlite3")
        self.db = open_database(self.path)
        self.addCleanup(self.db.close)
        self.guild = SimpleNamespace(id=100, owner_id=99)
        self.roles = {index: Role(self.guild, index) for index in range(1, 10)}
        self.roles[50] = Role(self.guild, 50, position=5)
        self.guild.me = SimpleNamespace(top_role=Role(self.guild, 1000), guild_permissions=SimpleNamespace(manage_roles=True))
        self.guild.get_role = self.roles.get
        self.guild.fetch_roles = AsyncMock(return_value=list(self.roles.values()))
        self.member = Member([self.roles[8], self.roles[50]])
        self.guild.fetch_member = AsyncMock(return_value=self.member)
        self.actor = SimpleNamespace(id=99, guild_permissions=SimpleNamespace(administrator=True))
        self.bot = SimpleNamespace(db=self.db, get_guild=lambda _: self.guild)
        self.cog = Discipline(self.bot)
        self.cog.store.configure(100, **CONFIG)

    async def asyncTearDown(self):
        await self.cog.cog_unload()

    async def record(self, key, kind):
        return await self.cog.record(self.guild, 10, key, kind, "Powód", 99)

    async def test_tier_roles_follow_counters_and_preserve_unrelated_roles(self):
        result = await self.record("warning", "warn")
        self.assertTrue(result["role_applied"])
        self.assertIn(1, {role.id for role in self.member.roles})
        await self.record("minus", "minus")
        self.assertIn(3, {role.id for role in self.member.roles})
        result = await self.record("plus-removes", "plus")
        self.assertEqual(result["outcome"], "minus_removed")
        self.assertNotIn(3, {role.id for role in self.member.roles})
        await self.record("plus-earned", "plus")
        self.assertTrue({1, 5, 8, 50} <= {role.id for role in self.member.roles})
        # A missing rank can be repaired by assigning one; no configuration
        # change or restart is needed to finish the already earned promotion.
        self.member.roles = [self.roles[50]]
        await self.record("rankless-plus2", "plus")
        blocked = await self.record("rankless-plus3", "plus")
        self.assertFalse(blocked["role_applied"])
        self.assertIn("nie ma rangi", blocked["error"])
        self.member.roles.append(self.roles[8])
        self.assertTrue(await self.cog.sync_member(self.guild, 10))
        self.assertIn(9, {role.id for role in self.member.roles})
        self.assertEqual(self.cog.store.moves(100, 10), [])

    async def test_timeout_after_target_grant_reopens_file_and_finishes_same_move_once(self):
        await self.record("plus1", "plus")
        await self.record("plus2", "plus")
        self.member.fail_after_add = 9
        result = await self.record("plus3", "plus")
        self.assertEqual(result["outcome"], "promote")
        self.assertFalse(result["role_applied"])
        self.assertTrue({8, 9} <= {role.id for role in self.member.roles})
        self.db.close()
        self.db = open_database(self.path)
        self.addCleanup(self.db.close)
        self.bot.db = self.db
        self.cog = Discipline(self.bot)
        result = await self.record("plus3", "plus")
        self.assertTrue(result["role_applied"])
        self.assertIn(9, {role.id for role in self.member.roles})
        self.assertNotIn(8, {role.id for role in self.member.roles})
        self.assertEqual(self.member.added.count(9), 1)
        self.assertEqual(self.cog.store.moves(100, 10), [])

    async def test_top_boundary_and_administrator_roles_cannot_grant_privileges(self):
        self.member.roles = [self.roles[9], self.roles[50]]
        for index in range(3):
            result = await self.record(f"top-plus{index}", "plus")
        self.assertFalse(result["role_applied"])
        self.assertTrue(result["boundary"])
        self.assertIn("górną granicę", result["error"])
        self.assertEqual(self.cog.store.moves(100, 10), [])
        await self.cog.sync_member(self.guild, 10)
        self.assertEqual(self.member.added.count(9), 0)
        for index in range(3):
            result = await self.record(f"later-minus{index}", "minus")
        self.assertEqual(result["outcome"], "degrade")
        self.assertTrue(result["role_applied"])
        self.assertIn(8, {role.id for role in self.member.roles})
        self.assertNotIn(9, {role.id for role in self.member.roles})
        self.roles[9].permissions.administrator = True
        with self.assertRaisesRegex(UserError, "Administrator"):
            await self.cog.configure(self.guild, self.actor, **CONFIG)
        self.roles[9].permissions.administrator = False
        # Discord returned fresh Administrator metadata not yet in guild cache.
        fresh_admin = Role(self.guild, 8, administrator=True)
        self.guild.fetch_roles.return_value = [fresh_admin if role.id == 8 else role for role in self.roles.values()]
        fresh_result = await self.record("fresh-admin-role", "plus")
        self.assertFalse(fresh_result["role_applied"])
        self.assertIn("Administrator", fresh_result["error"])
        self.assertNotIn(5, {role.id for role in self.member.roles})
        self.guild.me.guild_permissions.manage_roles = False
        with self.assertRaisesRegex(UserError, "Zarządzanie"):
            await self.cog.configure(self.guild, self.actor, **CONFIG)

    async def test_disabled_initial_configuration_accepts_empty_arrays_without_events(self):
        self.assertIsNone(await self.cog.record(self.guild, 10, "cancelled", "warn", "Powód", 99, guard=lambda: False))
        self.assertIsNone(self.cog.store.event(100, "cancelled"))
        await self.cog.configure(self.guild, self.actor, warn_roles=[], minus_roles=[], plus_roles=[], rank_roles=[], enabled=False)
        self.assertFalse(self.cog.store.settings(100)["enabled"])
        with self.assertRaises(UserError):
            await self.record("disabled", "warn")
        self.assertIsNone(self.cog.store.event(100, "disabled"))


if __name__ == "__main__":
    unittest.main()
