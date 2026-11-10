import asyncio
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from commands.temp_voice_service import TempVoiceService
from utils.common import UserError
from utils.config import open_database


def http_error(cls, status):
    return cls(SimpleNamespace(status=status, reason="test"), {"message": "test", "code": 0})


class TempVoiceServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.channels = {}
        self.members = {}
        self.guild = SimpleNamespace(id=1, owner_id=999, afk_channel=None, voice_channels=[],
                                     get_channel=self.channels.get, get_member=self.members.get,
                                     get_role=lambda target_id: self.everyone if target_id == 1 else None)
        self.everyone = MagicMock(spec=discord.Role)
        self.everyone.id, self.everyone.permissions = 1, discord.Permissions.none()
        self.guild.default_role = self.everyone
        self.me = self.member(900, bot=True)
        self.me.guild_permissions = discord.Permissions.all()
        self.guild.me = self.me
        self.guild.fetch_channel = AsyncMock(side_effect=http_error(discord.NotFound, 404))
        self.guild.fetch_member = AsyncMock(side_effect=http_error(discord.NotFound, 404))
        self.category = MagicMock(spec=discord.CategoryChannel)
        self.category.id, self.category.guild = 20, self.guild
        self.category.overwrites = {}
        self.category.permissions_for.return_value = discord.Permissions.all()
        self.channels[20] = self.category
        self.hub = self.voice(10, "Stwórz pokój")
        self.owner = self.member(50)
        self.place(self.owner, self.hub)
        self.bot = SimpleNamespace(db=self.db, get_guild=lambda target_id: self.guild if target_id == 1 else None)
        self.service = TempVoiceService(self.bot)
        self.service.store.configure(1, 10, 20)
        self.service.publish_panel = AsyncMock(return_value=SimpleNamespace(id=800))
        self.guild.create_voice_channel = AsyncMock(side_effect=self.create_voice)

    def member(self, user_id, bot=False):
        member = MagicMock(spec=discord.Member)
        member.id, member.guild, member.bot = user_id, self.guild, bot
        member.display_name = f"User{user_id}"
        member.voice = SimpleNamespace(channel=None)
        member.guild_permissions = discord.Permissions.none()
        member.send = AsyncMock()

        async def move(channel, **kwargs):
            self.place(member, channel)

        member.move_to = AsyncMock(side_effect=move)
        self.members[user_id] = member
        return member

    def voice(self, channel_id, name):
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id, channel.guild, channel.name = channel_id, self.guild, name
        channel.type, channel.category, channel.category_id = discord.ChannelType.voice, self.category, 20
        channel.members, channel.overwrites, channel.user_limit = [], {}, 0
        channel.permissions_for.return_value = discord.Permissions.all()

        async def edit(**kwargs):
            for key, value in kwargs.items():
                if key != "reason":
                    setattr(channel, key, value)
            return channel

        async def delete(**kwargs):
            self.channels.pop(channel_id, None)
            if channel in self.guild.voice_channels:
                self.guild.voice_channels.remove(channel)

        channel.edit, channel.delete = AsyncMock(side_effect=edit), AsyncMock(side_effect=delete)
        self.channels[channel_id] = channel
        self.guild.voice_channels.append(channel)
        return channel

    async def create_voice(self, name, **kwargs):
        channel = self.voice(100 + self.guild.create_voice_channel.await_count, name)
        channel.overwrites = kwargs["overwrites"]
        channel.user_limit = kwargs["user_limit"]
        return channel

    @staticmethod
    def place(member, channel):
        old = member.voice.channel
        if old and member in old.members:
            old.members.remove(member)
        member.voice.channel = channel
        if channel and member not in channel.members:
            channel.members.append(member)

    def interaction(self, member=None, channel=None, panel_id=800, administrator=False):
        member = member or self.owner
        channel = channel or member.voice.channel
        return SimpleNamespace(guild_id=1, guild=self.guild, user=member, channel=channel,
                               channel_id=channel.id, message=SimpleNamespace(id=panel_id),
                               permissions=SimpleNamespace(administrator=administrator))

    async def create_room(self):
        await self.service.handle_voice(self.owner, SimpleNamespace(channel=None), SimpleNamespace(channel=self.hub))
        room = self.service.store.by_owner(1, self.owner.id)
        return room, self.channels[room["channel_id"]]

    async def test_join_creates_voice_room_moves_owner_and_posts_voice_chat_panel(self):
        room, channel = await self.create_room()
        self.assertEqual(room["status"], "active")
        self.assertEqual(room["panel_id"], 800)
        self.assertEqual(self.owner.voice.channel, channel)
        self.service.publish_panel.assert_awaited_once()
        self.assertIn(self.owner, channel.overwrites)
        self.assertFalse(channel.overwrites[self.owner].manage_channels)
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)

    async def test_concurrent_duplicate_events_create_one_room_and_reentry_reuses_it(self):
        before, after = SimpleNamespace(channel=None), SimpleNamespace(channel=self.hub)
        await asyncio.gather(self.service.handle_voice(self.owner, before, after),
                             self.service.handle_voice(self.owner, before, after))
        room = self.service.store.by_owner(1, self.owner.id)
        channel = self.channels[room["channel_id"]]
        friend = self.member(60)
        self.place(friend, channel)
        self.place(self.owner, self.hub)
        # A missed old-channel event must still return the owner to a saved room.
        await self.service.handle_voice(self.owner, SimpleNamespace(channel=None), after)
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)
        self.assertEqual(self.owner.voice.channel, channel)

    async def test_empty_room_is_deleted_but_occupied_room_transfers_ownership(self):
        room, channel = await self.create_room()
        friend = self.member(60)
        self.place(friend, channel)
        self.place(self.owner, None)
        await self.service.handle_voice(self.owner, SimpleNamespace(channel=channel), SimpleNamespace(channel=None))
        self.assertEqual(self.service.store.room(channel.id)["owner_id"], friend.id)
        channel.delete.assert_not_awaited()
        self.place(friend, None)
        await self.service.handle_voice(friend, SimpleNamespace(channel=channel), SimpleNamespace(channel=None))
        channel.delete.assert_awaited_once()
        self.assertIsNone(self.service.store.room(channel.id))

    async def test_owner_leaving_does_not_transfer_to_someone_with_another_owned_room(self):
        room, channel = await self.create_room()
        friend = self.member(60)
        self.service.store.reserve(1, friend.id, 20, "Other", [])
        self.place(friend, channel)
        self.place(self.owner, None)
        await self.service.handle_voice(self.owner, SimpleNamespace(channel=channel), SimpleNamespace(channel=None))
        self.assertEqual(self.service.store.room(channel.id)["owner_id"], self.owner.id)

    async def test_failed_create_or_move_does_not_leave_a_known_empty_channel(self):
        self.guild.create_voice_channel.side_effect = http_error(discord.Forbidden, 403)
        await self.service.handle_voice(self.owner, SimpleNamespace(channel=None), SimpleNamespace(channel=self.hub))
        self.assertIsNone(self.service.store.by_owner(1, self.owner.id))
        self.owner.send.assert_awaited_once()
        self.guild.create_voice_channel.side_effect = self.create_voice
        self.owner.move_to.side_effect = OSError("failed")
        await self.service.handle_voice(self.owner, SimpleNamespace(channel=None), SimpleNamespace(channel=self.hub))
        self.assertEqual(self.service.store.rooms(), [])
        self.assertEqual(self.guild.voice_channels, [self.hub])

    async def test_leaving_hub_during_channel_creation_cleans_empty_room(self):
        async def create_and_leave(name, **kwargs):
            channel = await self.create_voice(name, **kwargs)
            self.place(self.owner, None)
            return channel
        self.guild.create_voice_channel.side_effect = create_and_leave
        await self.service.handle_voice(self.owner, SimpleNamespace(channel=None), SimpleNamespace(channel=self.hub))
        self.assertEqual(self.service.store.rooms(), [])
        self.owner.move_to.assert_not_awaited()

    async def test_panel_failure_preserves_occupied_room_and_notifies_owner(self):
        self.service.publish_panel.side_effect = OSError("network")
        room, channel = await self.create_room()
        self.assertEqual(room["channel_id"], channel.id)
        self.assertEqual(self.owner.voice.channel, channel)
        self.owner.send.assert_awaited_once()

    async def test_context_rechecks_owner_guild_and_original_panel_for_modals(self):
        room, channel = await self.create_room()
        other = self.member(60)
        with self.assertRaisesRegex(UserError, "właściciel"):
            self.service.context(self.interaction(other, channel))
        with self.assertRaisesRegex(UserError, "nieaktualny"):
            self.service.context(self.interaction(panel_id=799))
        modal = self.interaction(panel_id=999)
        self.assertEqual(self.service.context(modal, channel_id=channel.id, panel_id=800)[0]["id"], room["id"])
        modal.guild_id = 2
        with self.assertRaises(UserError):
            self.service.context(modal, channel_id=channel.id, panel_id=800)
        self.assertEqual(self.service.context(self.interaction(other, channel, administrator=True))[0]["id"], room["id"])

    async def test_owner_controls_limits_name_access_and_targets_without_native_admin(self):
        room, channel = await self.create_room()
        interaction = self.interaction()
        await self.service.action(interaction, "rename", "Nowy pokój")
        await self.service.action(interaction, "limit", 5)
        await self.service.action(interaction, "lock", True)
        self.assertEqual(self.service.store.room(channel.id)["name"], "Nowy pokój")
        self.assertEqual(self.service.store.room(channel.id)["user_limit"], 5)
        self.assertTrue(self.service.store.room(channel.id)["locked"])
        friend = self.member(60)
        await self.service.action(interaction, "allow", friend)
        self.assertTrue(channel.overwrites[friend].connect)
        self.place(friend, channel)
        await self.service.action(interaction, "block", friend)
        self.assertIsNone(friend.voice.channel)
        self.assertEqual(self.service.store.room(channel.id)["access"], {"60": "block"})

    async def test_explicit_owner_delete_can_remove_occupied_room_only_if_managed(self):
        room, channel = await self.create_room()
        await self.service.action(self.interaction(), "delete")
        channel.delete.assert_awaited_once()
        self.assertIsNone(self.service.store.room(channel.id))
        with self.assertRaises(UserError):
            await self.service.action(self.interaction(channel=self.hub), "delete")
        self.hub.delete.assert_not_awaited()

    async def test_recovery_republishes_occupied_rooms_and_cleans_empty_tracked_only(self):
        room, channel = await self.create_room()
        self.service = TempVoiceService(self.bot)
        self.service.publish_panel = AsyncMock(return_value=SimpleNamespace(id=801))
        await self.service.recover()
        self.assertEqual(self.service.store.room(channel.id)["panel_id"], 801)
        self.place(self.owner, None)
        await self.service.recover()
        self.assertIsNone(self.service.store.room(channel.id))
        self.hub.delete.assert_not_awaited()

    async def test_recovery_adopts_only_exact_reserved_orphan_then_deletes_empty(self):
        room = self.service.store.reserve(1, 50, 20, "Reserved", [])
        unrelated = self.voice(100, "Reserved")
        orphan = self.voice(101, room["expected_name"])
        orphan.overwrites = {self.owner: discord.PermissionOverwrite(connect=True), self.me: discord.PermissionOverwrite(connect=True)}
        await self.service.recover()
        orphan.delete.assert_awaited_once()
        unrelated.delete.assert_not_awaited()
        self.assertEqual(self.service.store.rooms(), [])

    async def test_missing_cache_is_not_treated_as_deleted_without_confirmed_not_found(self):
        room, channel = await self.create_room()
        self.channels.pop(channel.id)
        self.guild.fetch_channel.side_effect = http_error(discord.Forbidden, 403)
        await self.service.recover()
        self.assertIsNotNone(self.service.store.room(channel.id))
        self.guild.fetch_channel.side_effect = http_error(discord.NotFound, 404)
        await self.service.recover()
        self.assertIsNone(self.service.store.room(channel.id))

    async def test_disabled_configuration_blocks_new_rooms_but_keeps_existing_controls(self):
        room, channel = await self.create_room()
        await self.service.configure(self.guild, None, enabled=False)
        await self.service.action(self.interaction(), "limit", 2)
        self.assertEqual(self.service.store.room(channel.id)["user_limit"], 2)
        other = self.member(60)
        self.place(other, self.hub)
        await self.service.handle_voice(other, SimpleNamespace(channel=None), SimpleNamespace(channel=self.hub))
        self.assertIsNone(self.service.store.by_owner(1, other.id))

    async def test_applied_block_remains_saved_when_disconnect_fails(self):
        room, channel = await self.create_room()
        friend = self.member(60)
        self.place(friend, channel)
        friend.move_to.side_effect = OSError("disconnect unavailable")
        with self.assertRaises(OSError):
            await self.service.action(self.interaction(), "block", friend)
        self.assertEqual(self.service.store.room(channel.id)["access"], {"60": "block"})
        self.assertFalse(channel.overwrites[friend].connect)

    async def test_recovery_reconciles_unknown_remote_edit_to_last_confirmed_state(self):
        room, channel = await self.create_room()
        original_edit = channel.edit.side_effect
        for action, value in (("limit", 8), ("lock", True), ("rename", "Niepotwierdzona nazwa")):
            async def edit_then_cancel(**kwargs):
                await original_edit(**kwargs)
                raise asyncio.CancelledError()
            channel.edit.side_effect = edit_then_cancel
            with self.subTest(action=action), self.assertRaises(asyncio.CancelledError):
                await self.service.action(self.interaction(), action, value)
            channel.edit.side_effect = original_edit
            await self.service.recover()
            confirmed = self.service.store.room(channel.id)
            self.assertEqual(channel.user_limit, confirmed["user_limit"])
            self.assertEqual(channel.name, confirmed["name"])
            self.assertEqual(bool(channel.overwrites[self.everyone].connect is False), confirmed["locked"])

    async def test_failed_empty_delete_does_not_remove_room_if_someone_returns_before_recovery(self):
        room, channel = await self.create_room()
        self.place(self.owner, None)
        channel.delete.side_effect = OSError("delete unavailable")
        with self.assertRaises(OSError):
            await self.service.handle_voice(self.owner, SimpleNamespace(channel=channel), SimpleNamespace(channel=None))
        self.assertEqual(self.service.store.room(channel.id)["status"], "deleting")
        friend = self.member(60)
        self.place(friend, channel)
        await self.service.recover()
        self.assertEqual(channel.delete.await_count, 1)
        self.assertEqual(self.service.store.room(channel.id)["status"], "active")
        self.assertEqual(self.service.store.room(channel.id)["owner_id"], friend.id)

    async def test_shutdown_cancels_queued_delete_event_and_rejects_new_configuration(self):
        room, channel = await self.create_room()
        lock = self.service.lock(1)
        async with lock:
            task = asyncio.create_task(self.service.handle_channel_delete(channel))
            await asyncio.sleep(0)
            await self.service.close()
        self.assertTrue(task.cancelled())
        self.assertIsNotNone(self.service.store.room(channel.id))
        with self.assertRaises(UserError):
            await self.service.configure(self.guild, self.hub)

    async def test_successful_edit_uses_returned_channel_for_panel(self):
        room, channel = await self.create_room()
        changed = MagicMock(spec=discord.VoiceChannel)
        changed.id, changed.guild, changed.name = channel.id, self.guild, "Nowa nazwa"
        channel.edit = AsyncMock(return_value=changed)
        await self.service.action(self.interaction(), "rename", "Nowa nazwa")
        self.assertIs(self.service.publish_panel.await_args.args[0], changed)

    async def test_deleting_hub_disables_creation_without_losing_live_rooms(self):
        room, channel = await self.create_room()
        await self.service.handle_channel_delete(self.hub)
        self.assertFalse(self.service.store.settings(1)["enabled"])
        self.assertIsNotNone(self.service.store.room(channel.id))
