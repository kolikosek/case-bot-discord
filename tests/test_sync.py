import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from bot import DiscordBot


APP_ID = 100
CHAT = discord.AppCommandType.chat_input
USER = discord.AppCommandType.user


def registration(name, *, app=APP_ID, command_type=CHAT):
    return SimpleNamespace(name=name, application_id=app, type=command_type, delete=AsyncMock())


class SyncFixture:
    clear_slash_registrations = DiscordBot.clear_slash_registrations

    def __init__(self, guild_id=None):
        self.application_id = APP_ID
        self.config = SimpleNamespace(guild_id=guild_id)
        self.events = []
        self.scopes = {}
        self.guilds = ()
        self.tree = SimpleNamespace(
            copy_global_to=Mock(),
            sync=AsyncMock(side_effect=self.sync),
            fetch_commands=AsyncMock(side_effect=self.fetch_commands),
            get_commands=Mock(return_value=[registration("config"), registration("skrzynki")]),
        )

    async def sync(self, guild=None):
        self.events.append(("sync", guild.id if guild else None))
        return self.tree.get_commands()

    async def fetch_commands(self, guild=None):
        scope = guild.id if guild else None
        self.events.append(("fetch", scope))
        return self.scopes.get(scope, ())

    async def fetch_guilds(self, **kwargs):
        for guild_id in self.guilds:
            yield discord.Object(guild_id)


class StartupSyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_setup_loads_extensions_before_sync_and_respects_opt_out(self):
        bot = SimpleNamespace(config=SimpleNamespace(sync_commands=True))
        events = []
        bot.prepare_extensions = AsyncMock(side_effect=lambda: events.append("load"))
        bot.sync_application_commands = AsyncMock(side_effect=lambda: events.append("sync"))
        await DiscordBot.setup_hook(bot)
        self.assertEqual(events, ["load", "sync"])

        bot.config.sync_commands = False
        await DiscordBot.setup_hook(bot)
        self.assertEqual(events, ["load", "sync", "load"])

    async def test_test_guild_does_not_publish_new_global_commands(self):
        bot = SyncFixture(123)
        stale = registration("setup")
        active = registration("skrzynki")
        context = registration("old context", command_type=USER)
        foreign = registration("foreign", app=999)
        bot.scopes[None] = [stale, active, context, foreign]
        await DiscordBot.sync_application_commands(bot)

        self.assertEqual(bot.events, [("sync", 123), ("fetch", None)])
        self.assertEqual(bot.tree.copy_global_to.call_args.kwargs["guild"].id, 123)
        stale.delete.assert_awaited_once()
        for other in active, context, foreign:
            other.delete.assert_not_awaited()

    async def test_global_sync_removes_guild_slash_overrides_after_publishing(self):
        bot = SyncFixture()
        bot.guilds = (123, 456)
        obsolete = registration("setup")
        overriding = registration("skrzynki")
        context = registration("context", command_type=USER)
        foreign = registration("other", app=999)
        bot.scopes[123] = [obsolete, context]
        bot.scopes[456] = [overriding, foreign]
        await DiscordBot.sync_application_commands(bot)

        self.assertEqual(bot.events, [("sync", None), ("fetch", 123), ("fetch", 456)])
        bot.tree.copy_global_to.assert_not_called()
        obsolete.delete.assert_awaited_once()
        overriding.delete.assert_awaited_once()
        context.delete.assert_not_awaited()
        foreign.delete.assert_not_awaited()

    async def test_failed_sync_does_not_remove_old_registrations(self):
        bot = SyncFixture()
        bot.guilds = (123,)
        old = registration("setup")
        bot.scopes[123] = [old]
        bot.tree.sync = AsyncMock(side_effect=RuntimeError("publishing failed"))
        with self.assertRaisesRegex(RuntimeError, "publishing failed"):
            await DiscordBot.sync_application_commands(bot)
        old.delete.assert_not_awaited()
