import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import app_commands

from commands.reputation import Reputation, WRITE_FLAGS, ensure_readonly, post_embed, readonly_overwrites
from commands.reputation_store import MAX_ATTEMPTS, ReputationStore
from utils.common import UserError
from utils.config import open_database


class ReputationStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.store = ReputationStore(self.db)
        self.store.configure(1, 30, True)

    def reserve(self, request="one", guild=1, user=10, actor=20, delta=1, reason="Pomoc na serwerze"):
        return self.store.reserve(guild, request, user, actor, delta, reason, "Gracz", "Administrator", now=100)

    def test_idempotent_entries_keep_actor_reason_snapshot_and_isolate_guilds(self):
        first = self.reserve()
        self.assertEqual(self.reserve(), first)
        self.reserve("two", delta=-1, reason="Łamanie zasad")
        self.assertEqual(self.store.stats(1, 10), {"plus": 1, "minus": 1, "balance": 0})
        self.assertEqual(self.store.stats(2, 10)["balance"], 0)
        self.assertEqual(first["actor_id"], 20)
        self.assertEqual((first["plus_total"], first["minus_total"]), (1, 0))
        self.assertEqual(first["reason"], "Pomoc na serwerze")
        for changes in ({"delta": -1}, {"actor": 21}, {"reason": "Inny powód"}):
            with self.assertRaisesRegex(UserError, "innej oceny"):
                self.reserve(**changes)
        self.assertEqual(self.store.stats(1, 10)["plus"], 1)

    def test_disabled_or_invalid_entries_do_not_change_scores(self):
        for changes in ({"delta": 0}, {"delta": True}, {"reason": " "}, {"reason": "x" * 501}, {"user": -1}):
            with self.assertRaises(UserError):
                self.reserve(**changes)
        self.store.configure(1, 30, False)
        with self.assertRaisesRegex(UserError, "wyłączony"):
            self.reserve()
        self.assertEqual(self.store.stats(1, 10)["balance"], 0)

    def test_retry_backoff_is_bounded_and_reconfiguration_retargets_only_unpublished(self):
        first, second = self.reserve(), self.reserve("two")
        self.store.published(1, first["id"], 300)
        for _ in range(MAX_ATTEMPTS):
            self.store.attempted(1, second["id"])
            self.store.failed(1, second["id"], "OSError", now=100)
        self.assertEqual(self.store.pending(now=100000), [])
        self.assertEqual(self.store.queue_counts(1), {"pending": 1, "paused": 1})
        self.store.configure(1, 40, True)
        self.assertEqual(self.store.get(1, first["id"])["channel_id"], 30)
        self.assertEqual(self.store.get(1, second["id"])["channel_id"], 40)
        self.assertEqual(len(self.store.pending(now=100000)), 1)

    def test_real_database_reopen_preserves_pending_and_published_without_duplicate_scores(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "bot.sqlite3")
            db = open_database(path)
            store = ReputationStore(db)
            store.configure(1, 30, True)
            entry = store.reserve(1, "same", 10, 20, 1, "Pomoc", "Gracz", "Admin")
            db.close()
            db = open_database(path)
            try:
                store = ReputationStore(db)
                self.assertEqual(store.reserve(1, "same", 10, 20, 1, "Pomoc", "Gracz", "Admin"), entry)
                store.published(1, entry["id"], 300)
                self.assertEqual(store.stats(1, 10)["plus"], 1)
                self.assertEqual(store.pending(), [])
            finally:
                db.close()


class ReputationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.guild = SimpleNamespace(id=1, owner_id=50)
        self.everyone = self.role(1)
        self.role_allow = self.role(2)
        self.admin_role = self.role(3, administrator=True)
        self.bot_member = MagicMock(spec=discord.Member)
        self.bot_member.id = 900
        self.bot_member.guild_permissions = discord.Permissions.all()
        self.member_allow = MagicMock(spec=discord.Member)
        self.member_allow.id = 40
        self.member_allow.guild_permissions = discord.Permissions.none()
        self.guild.me, self.guild.default_role = self.bot_member, self.everyone
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.guild, self.channel.type = 30, self.guild, discord.ChannelType.text
        self.channel.overwrites = {
            self.everyone: discord.PermissionOverwrite(view_channel=True),
            self.role_allow: discord.PermissionOverwrite(view_channel=False, send_messages=True, attach_files=False),
            self.member_allow: discord.PermissionOverwrite(send_messages=True, read_message_history=False),
            self.admin_role: discord.PermissionOverwrite(send_messages=True),
        }
        self.permissions = discord.Permissions.all()
        self.channel.permissions_for.side_effect = lambda _: self.permissions
        self.messages = []

        async def edit(**kwargs):
            self.channel.overwrites = kwargs["overwrites"]
            return self.channel

        async def history(**kwargs):
            for message in reversed(self.messages[-kwargs.get("limit", 50):]):
                yield message

        async def send(**kwargs):
            message = SimpleNamespace(id=300 + len(self.messages), author=SimpleNamespace(id=900),
                                      embeds=[kwargs["embed"]], created_at=datetime.now(timezone.utc))
            self.messages.append(message)
            return message

        self.channel.edit = AsyncMock(side_effect=edit)
        self.channel.history.side_effect = history
        self.channel.send = AsyncMock(side_effect=send)
        self.guild.get_channel = lambda target: self.channel if target == 30 else None
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)
        self.bot = SimpleNamespace(db=self.db, user=SimpleNamespace(id=900), get_guild=lambda target: self.guild if target == 1 else None)
        self.cog = Reputation(self.bot)
        self.cog.store.configure(1, 30, True)
        self.sequence = 100

    async def asyncTearDown(self):
        await self.cog.cog_unload()

    @staticmethod
    def role(identity, administrator=False):
        role = MagicMock(spec=discord.Role)
        role.id = identity
        role.permissions = discord.Permissions.none()
        role.permissions.administrator = administrator
        return role

    def interaction(self, administrator=True):
        self.sequence += 1
        response = SimpleNamespace(done=False, type=None)
        response.is_done = lambda: response.done

        async def defer(**kwargs):
            response.done = True
            response.type = discord.InteractionResponseType.deferred_channel_message

        response.defer = AsyncMock(side_effect=defer)
        return SimpleNamespace(id=self.sequence, guild_id=1, guild=self.guild, client=self.bot,
                               user=SimpleNamespace(id=20, display_name="Admin"),
                               permissions=SimpleNamespace(administrator=administrator), response=response,
                               edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()))

    def entry(self, request="one"):
        return self.cog.store.reserve(1, request, 10, 20, 1, "Pomoc @everyone", "Gracz", "Admin")

    async def test_readonly_normalizes_role_member_and_threads_without_changing_privacy(self):
        original = self.channel.overwrites[self.role_allow].pair()
        desired = readonly_overwrites(self.channel)
        self.assertEqual(self.channel.overwrites[self.role_allow].pair(), original)
        for target in (self.everyone, self.role_allow, self.member_allow):
            self.assertTrue(all(getattr(desired[target], key) is False for key in WRITE_FLAGS))
        self.assertFalse(desired[self.role_allow].view_channel)
        self.assertFalse(desired[self.role_allow].attach_files)
        self.assertFalse(desired[self.member_allow].read_message_history)
        self.assertTrue(desired[self.admin_role].send_messages)
        self.assertTrue(desired[self.bot_member].send_messages)
        self.assertTrue(desired[self.bot_member].view_channel)
        await ensure_readonly(self.guild, self.channel)
        self.channel.edit.assert_awaited_once()
        await ensure_readonly(self.guild, self.channel)
        self.assertEqual(self.channel.edit.await_count, 1)

    async def test_missing_manage_permissions_and_cross_guild_channel_are_rejected(self):
        self.permissions.manage_roles = False
        with self.assertRaisesRegex(UserError, "Zarządzanie uprawnieniami"):
            await ensure_readonly(self.guild, self.channel)
        self.channel.edit.assert_not_awaited()
        self.permissions.manage_roles = True
        self.permissions.manage_channels = False
        with self.assertRaisesRegex(UserError, "Zarządzanie kanałami"):
            await ensure_readonly(self.guild, self.channel)
        self.channel.edit.assert_not_awaited()
        self.permissions.manage_channels = True
        self.channel.guild = SimpleNamespace(id=2)
        with self.assertRaisesRegex(UserError, "tym serwerze"):
            await ensure_readonly(self.guild, self.channel)

    async def test_admin_only_commands_and_reason_post_with_single_score(self):
        target = SimpleNamespace(id=10, guild=self.guild, display_name="Gracz")
        choice = app_commands.Choice(name="Plus", value="plus")
        unauthorized = self.interaction(False)
        with self.assertRaisesRegex(UserError, "administrator"):
            await Reputation.add.callback(self.cog, unauthorized, target, choice, "Pomoc")
        with self.assertRaisesRegex(UserError, "administrator"):
            await Reputation.configure.callback(self.cog, unauthorized, self.channel, True)
        interaction = self.interaction()
        await Reputation.add.callback(self.cog, interaction, target, choice, "Pomoc @everyone")
        await Reputation.add.callback(self.cog, interaction, target, choice, "Pomoc @everyone")
        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self.cog.store.stats(1, 10)["plus"], 1)
        call = self.channel.send.call_args.kwargs
        self.assertFalse(call["allowed_mentions"].everyone)
        self.assertFalse(call["allowed_mentions"].users)
        self.assertEqual(len(call["nonce"]), 24)
        embed = call["embed"]
        self.assertIn("<@20>", embed.fields[1].value)
        self.assertNotIn("@everyone", embed.fields[0].value)

    async def test_message_crash_window_recovery_reuses_marker_without_resend(self):
        post = self.entry()
        self.messages.append(SimpleNamespace(id=400, author=SimpleNamespace(id=900), embeds=[post_embed(post)],
                                             created_at=datetime.now(timezone.utc)))
        self.assertTrue(await self.cog.publish(post))
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.cog.store.get(1, post["id"])["message_id"], 400)

    async def test_concurrent_publications_send_once_and_score_once(self):
        post = self.entry()
        self.assertEqual(await asyncio.gather(self.cog.publish(post), self.cog.publish(post)), [True, True])
        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self.cog.store.stats(1, 10)["plus"], 1)

    async def test_failed_send_preserves_entry_backs_off_and_does_not_post_later_entry_first(self):
        post, later = self.entry(), self.entry("two")
        self.channel.send.side_effect = OSError("connection failed")
        self.assertFalse(await self.cog.publish(post))
        saved = self.cog.store.get(1, post["id"])
        self.assertIsNone(saved["message_id"])
        self.assertGreater(saved["next_attempt_at"], saved["created_at"])
        self.assertEqual(saved["attempts"], 1)
        self.assertFalse(await self.cog.publish(later))
        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self.cog.store.stats(1, 10)["plus"], 2)

    async def test_send_succeeded_but_response_failed_recovery_finds_actual_message(self):
        post = self.entry()
        original = self.channel.send.side_effect

        async def lost_reply(**kwargs):
            await original(**kwargs)
            raise OSError("reply lost")

        self.channel.send.side_effect = lost_reply
        self.assertFalse(await self.cog.publish(post))
        self.channel.send.side_effect = original
        self.assertTrue(await self.cog.publish(post))
        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self.cog.store.stats(1, 10)["plus"], 1)

    async def test_deleted_channel_disables_posting_but_keeps_queued_score(self):
        post = self.entry()
        self.guild.get_channel = lambda _: None
        self.guild.fetch_channel.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"message": "gone", "code": 0})
        self.assertFalse(await self.cog.publish(post))
        self.assertFalse(self.cog.store.settings(1)["enabled"])
        self.assertEqual(self.cog.store.stats(1, 10)["plus"], 1)
        self.channel.send.assert_not_awaited()

    async def test_readonly_failure_never_publishes_and_config_does_not_lie_about_success(self):
        self.channel.edit.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), {"message": "no", "code": 0})
        self.cog.store.configure(1, None, False)
        with self.assertRaises(discord.Forbidden):
            await Reputation.configure.callback(self.cog, self.interaction(), self.channel, True)
        self.assertFalse(self.cog.store.settings(1)["enabled"])
        self.channel.send.assert_not_awaited()

    async def test_worst_case_reason_embed_fits_limits_and_does_not_ping(self):
        post = self.cog.store.reserve(1, "worst", 10, 20, -1, "*" * 500, "*" * 100, "@everyone" * 10)
        embed = post_embed(post)
        self.assertLessEqual(len(embed), 6000)
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
        self.assertIn("minus", embed.title)

    async def test_cancelled_publish_keeps_score_and_clears_active_tasks(self):
        post = self.entry()
        started = asyncio.Event()

        async def stall(**kwargs):
            started.set()
            await asyncio.Event().wait()

        self.channel.send.side_effect = stall
        task = asyncio.create_task(self.cog.publish(post))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.cog.active)
        self.assertEqual(self.cog.store.stats(1, 10)["plus"], 1)
        self.assertIsNone(self.cog.store.get(1, post["id"])["message_id"])

    async def test_closed_cog_rejects_late_configuration_and_publication(self):
        post = self.entry()
        await self.cog.cog_unload()
        with self.assertRaisesRegex(UserError, "wyłączany"):
            await self.cog.publish(post)
        with self.assertRaisesRegex(UserError, "wyłączany"):
            await Reputation.configure.callback(self.cog, self.interaction(), self.channel, True)
