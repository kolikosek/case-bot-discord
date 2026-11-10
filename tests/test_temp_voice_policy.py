import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import discord

from commands.temp_voice_policy import (
    BOT_PERMISSIONS, OWNER_PERMISSIONS, PERMISSION_LABELS, build_overwrites,
    deserialize_overwrites, preflight, serialize_overwrites, validate_target,
)
from utils.common import UserError


class Member(discord.Object):
    def __init__(self, member_id, guild, *, administrator=False, bot=False):
        super().__init__(member_id, type=discord.Member)
        self.guild, self.bot = guild, bot
        self.guild_permissions = discord.Permissions(administrator=administrator)
        self.voice = None


def role(guild, role_id, *, administrator=False):
    permissions = discord.Permissions(administrator=administrator)
    return discord.Role(guild=guild, state=None, data={"id": str(role_id), "name": f"Rola {role_id}",
                        "permissions": str(permissions.value), "position": 1, "color": 0,
                        "hoist": False, "managed": False, "mentionable": False})


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.guild = SimpleNamespace(id=1, owner_id=99, afk_channel=None)
        self.everyone = role(self.guild, 1)
        self.ordinary = role(self.guild, 2)
        self.admin_role = role(self.guild, 3, administrator=True)
        self.roles = {value.id: value for value in (self.everyone, self.ordinary, self.admin_role)}
        self.guild.default_role = self.everyone
        self.guild.get_role = self.roles.get
        self.owner = Member(10, self.guild)
        self.me = Member(20, self.guild, bot=True)
        self.visitor = Member(30, self.guild)
        self.members = {member.id: member for member in (self.owner, self.me, self.visitor)}
        self.guild.get_member = self.members.get
        self.guild.me = self.me

    def test_roundtrip_preserves_uncached_member_rule_and_ignores_deleted_role(self):
        unknown_member = discord.Object(id=44, type=discord.User)
        missing_role = discord.Object(id=55, type=discord.Role)
        baseline = {self.everyone: discord.PermissionOverwrite(view_channel=False),
                    self.ordinary: discord.PermissionOverwrite(connect=True, send_messages=False),
                    unknown_member: discord.PermissionOverwrite(view_channel=False, connect=False),
                    missing_role: discord.PermissionOverwrite(view_channel=True)}
        rows = serialize_overwrites(baseline)
        restored = deserialize_overwrites(self.guild, rows)
        self.assertEqual(len(restored), 3)
        for target, overwrite in restored.items():
            if target.id == unknown_member.id:
                self.assertIs(target.type, discord.Member)
                self.assertIs(overwrite.view_channel, False)
        self.assertEqual(serialize_overwrites(restored), [row for row in rows if row["id"] != 55])

    def test_public_room_preserves_category_privacy_and_unrelated_flags(self):
        baseline = {self.everyone: discord.PermissionOverwrite(view_channel=False, attach_files=False),
                    self.ordinary: discord.PermissionOverwrite(view_channel=True, connect=True, send_messages=False)}
        output = build_overwrites(baseline, self.owner, self.me)
        self.assertIs(output[self.everyone].view_channel, False)
        self.assertIs(output[self.everyone].attach_files, False)
        self.assertIs(output[self.ordinary].view_channel, True)
        self.assertIs(output[self.ordinary].send_messages, False)
        self.assertIs(baseline[self.ordinary].connect, True)
        for key, expected in BOT_PERMISSIONS.items():
            self.assertEqual(getattr(output[self.me], key), expected)

    def test_lock_and_hide_close_role_and_member_allow_bypasses(self):
        baseline = {self.everyone: discord.PermissionOverwrite(connect=True, view_channel=True),
                    self.ordinary: discord.PermissionOverwrite(connect=True, view_channel=True),
                    self.visitor: discord.PermissionOverwrite(connect=True, view_channel=True),
                    self.admin_role: discord.PermissionOverwrite(connect=True, view_channel=True)}
        output = build_overwrites(baseline, self.owner, self.me, locked=True, hidden=True)
        for target in (self.everyone, self.ordinary, self.visitor):
            self.assertIs(output[target].connect, False)
            self.assertIs(output[target].view_channel, False)
        self.assertIs(output[self.admin_role].connect, True)
        self.assertIs(output[self.owner].view_channel, True)
        self.assertIs(output[self.me].connect, True)
        self.assertIs(baseline[self.visitor].connect, True)
        unlocked = build_overwrites(baseline, self.owner, self.me)
        self.assertIs(unlocked[self.ordinary].connect, True)
        self.assertIs(unlocked[self.visitor].view_channel, True)

    def test_invite_and_block_are_member_scoped_without_management_grants(self):
        invited = Member(31, self.guild)
        self.members[31] = invited
        baseline = {self.everyone: discord.PermissionOverwrite(view_channel=False),
                    self.ordinary: discord.PermissionOverwrite(connect=True, view_channel=True)}
        output = build_overwrites(baseline, self.owner, self.me, locked=True, hidden=True,
                                  access={"30": "block", "31": "allow"})
        self.assertIs(output[self.visitor].view_channel, False)
        self.assertIs(output[self.visitor].connect, False)
        self.assertIs(output[invited].view_channel, True)
        self.assertIs(output[invited].connect, True)
        self.assertIsNone(output[invited].manage_channels)
        self.assertIsNone(output[invited].manage_roles)
        for key, expected in OWNER_PERMISSIONS.items():
            self.assertEqual(getattr(output[self.owner], key), expected)

    def test_owner_or_bot_cannot_be_blocked_and_uncached_owner_not_duplicated(self):
        baseline = {discord.Object(id=self.owner.id, type=discord.User): discord.PermissionOverwrite(attach_files=False)}
        output = build_overwrites(baseline, self.owner, self.me, locked=True,
                                  access={str(self.owner.id): "block", str(self.me.id): "block"})
        ids = [target.id for target in output]
        self.assertEqual(ids.count(self.owner.id), 1)
        self.assertEqual(ids.count(self.me.id), 1)
        self.assertIs(output[self.owner].connect, True)
        self.assertIs(output[self.owner].attach_files, False)

    def test_ownership_transfer_restores_old_owner_baseline(self):
        baseline = {self.everyone: discord.PermissionOverwrite(view_channel=False)}
        old_room = build_overwrites(baseline, self.owner, self.me, locked=True)
        transferred = build_overwrites(baseline, self.visitor, self.me, locked=True)
        self.assertIn(self.owner, old_room)
        self.assertNotIn(self.owner, transferred)
        self.assertIs(transferred[self.visitor].connect, True)
        self.assertIs(transferred[self.everyone].view_channel, False)

    def test_target_validation_preserves_guild_and_moderator_boundaries(self):
        channel = SimpleNamespace(id=42, guild=self.guild)
        admin = Member(77, self.guild, administrator=True)
        guild_owner = Member(99, self.guild)
        for target in (self.me, self.owner, admin, guild_owner):
            with self.subTest(target=target.id), self.assertRaises(UserError):
                validate_target(channel, self.owner, target, "kick")
        outsider = Member(98, SimpleNamespace(id=2))
        with self.assertRaisesRegex(UserError, "samego serwera"):
            validate_target(channel, self.owner, outsider, "allow")
        with self.assertRaisesRegex(UserError, "znajdować"):
            validate_target(channel, self.owner, self.visitor, "transfer")
        self.visitor.voice = SimpleNamespace(channel=channel)
        validate_target(channel, self.owner, self.visitor, "transfer")
        validate_target(channel, self.owner, self.visitor, "kick")
        validate_target(channel, self.owner, self.visitor, "block")

    def configuration(self):
        permissions = discord.Permissions(**{key: True for key in PERMISSION_LABELS})
        self.me.guild_permissions = permissions
        hub = Mock(spec=discord.VoiceChannel, id=41, guild=self.guild, type=discord.ChannelType.voice)
        hub.permissions_for.return_value = permissions
        category = Mock(spec=discord.CategoryChannel, id=40, guild=self.guild)
        category.permissions_for.return_value = permissions
        return hub, category, permissions

    def test_preflight_checks_every_required_permission(self):
        hub, category, permissions = self.configuration()
        preflight(hub, category, self.me)
        for key in PERMISSION_LABELS:
            missing = discord.Permissions(permissions.value)
            setattr(missing, key, False)
            category.permissions_for.return_value = missing
            with self.subTest(permission=key), self.assertRaises(UserError):
                preflight(hub, category, self.me)

    def test_preflight_rejects_afk_stage_and_foreign_category(self):
        hub, category, _ = self.configuration()
        self.guild.afk_channel = hub
        with self.assertRaisesRegex(UserError, "AFK"):
            preflight(hub, category, self.me)
        self.guild.afk_channel = None
        with self.assertRaisesRegex(UserError, "zwykły"):
            preflight(Mock(spec=discord.StageChannel), category, self.me)
        category.guild = SimpleNamespace(id=100)
        with self.assertRaisesRegex(UserError, "samego serwera"):
            preflight(hub, category, self.me)

    def test_invalid_access_or_permission_capacity_is_rejected(self):
        for access in ({"33": "admin"}, {"-1": "allow"}):
            with self.subTest(access=access), self.assertRaises(UserError):
                build_overwrites({}, self.owner, self.me, access=access)
        with self.assertRaisesRegex(UserError, "zbyt wiele"):
            build_overwrites({}, self.owner, self.me, access={str(index): "allow" for index in range(100, 201)})
