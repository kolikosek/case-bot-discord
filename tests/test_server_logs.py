import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from bot import DiscordBot
from commands.server_logs import validate_channel
from utils.common import UserError
from utils.config import load_config


def private_channel():
    bot_member = SimpleNamespace(id=8, guild_permissions=discord.Permissions(view_audit_log=True))
    guild = SimpleNamespace(id=1, me=bot_member, default_role=object())
    channel = Mock(spec=discord.TextChannel)
    channel.id = 2
    channel.guild = guild
    channel.type = discord.ChannelType.text
    channel.overwrites = {}
    channel.permissions_for.side_effect = lambda member: (
        discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
        if member is bot_member else discord.Permissions.none()
    )
    channel.send = AsyncMock()
    guild.get_channel = lambda channel_id: channel if channel_id == channel.id else None
    return guild, channel


class LogConfigurationTest(unittest.IsolatedAsyncioTestCase):
    def test_public_channel_and_member_overwrite_are_rejected(self):
        guild, channel = private_channel()
        self.assertIs(validate_channel(guild, channel), channel)
        channel.overwrites[discord.Object(id=42)] = discord.PermissionOverwrite(view_channel=True)
        with self.assertRaises(UserError):
            validate_channel(guild, channel)
        channel.overwrites.clear()
        channel.permissions_for.side_effect = None
        channel.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
        with self.assertRaisesRegex(UserError, "@everyone"):
            validate_channel(guild, channel)

    async def test_settings_and_delivery_avoid_audit_channel_feedback(self):
        async with DiscordBot(load_config(check=True)) as bot:
            await bot.prepare_extensions()
            logs = bot.get_cog("ServerLogs")
            listeners = {name for name, _ in logs.get_listeners()}
            self.assertTrue({"on_voice_state_update", "on_raw_message_delete", "on_audit_log_entry_create"} <= listeners)
            guild, channel = private_channel()
            bot.get_guild = lambda guild_id: guild if guild_id == guild.id else None
            self.assertEqual(logs.settings(guild.id), (None, False))
            logs.configure(guild, channel, None)
            self.assertEqual(logs.settings(guild.id), (channel.id, True))
            self.assertEqual(logs.settings(99), (None, False))
            await logs.emit(guild, discord.Embed(title="Zmieniono log"), source_id=channel.id)
            await logs.emit(guild, discord.Embed(title="Właściwe zdarzenie"), source_id=3)
            await logs.queue.join()
            channel.send.assert_awaited_once()
            self.assertEqual(channel.send.call_args.kwargs["embed"].title, "Właściwe zdarzenie")
            self.assertFalse(channel.send.call_args.kwargs["allowed_mentions"].everyone)
            logs.configure(guild, None, False)
            self.assertEqual(logs.settings(guild.id), (channel.id, False))

    async def test_moderation_permission_is_required(self):
        async with DiscordBot(load_config(check=True)) as bot:
            await bot.prepare_extensions()
            logs = bot.get_cog("ServerLogs")
            guild, channel = private_channel()
            guild.me.guild_permissions = discord.Permissions.none()
            with self.assertRaisesRegex(UserError, "dziennika audytu"):
                logs.configure(guild, channel, True)
            self.assertFalse(logs.enabled(guild.id))
