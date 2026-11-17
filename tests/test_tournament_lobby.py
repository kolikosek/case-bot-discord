from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import discord

from commands.tournament_bracket import TournamentBracket
from commands.tournament_lobby import TournamentLobby
from commands.tournament_store import TournamentStore
from commands.tournament_teams import TournamentTeams
from utils.common import UserError
from utils.config import open_database


class TournamentLobbyTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_lobby_is_reused_and_cleaned_after_the_final_card(self):
        db = open_database(":memory:")
        self.addCleanup(db.close)
        store = TournamentStore(db)
        members = {user_id: discord.Object(user_id, type=discord.Member) for user_id in (100, 101)}
        bot_member = Mock(id=90, guild_permissions=discord.Permissions.all())
        parent = SimpleNamespace(id=10, type=discord.ChannelType.text, category=None,
                                 permissions_for=lambda _: discord.Permissions.all(), create_thread=AsyncMock())
        guild = SimpleNamespace(id=1, me=bot_member, default_role=discord.Object(1, type=discord.Role),
                                get_member=members.get, get_channel=lambda _: parent,
                                active_threads=AsyncMock(return_value=[]), voice_channels=[], create_voice_channel=AsyncMock())
        bot = SimpleNamespace(db=db, user=bot_member, get_guild=lambda _: guild, get_cog=lambda _: None)
        teams = TournamentTeams(bot)
        bracket = TournamentBracket(db)
        lobby = TournamentLobby(SimpleNamespace(bot=bot, store=store, bracket=bracket))
        tournament = store.create(1, parent.id, 99, "Puchar", 1, 1, store.now() + 300, store.now() + 120, 4, 300, True)
        for user_id in members:
            teams.create_team(tournament["id"], 1, user_id, f"Gracz {user_id}", solo=True)
        with db:
            (match,) = bracket.generate(tournament, [team["id"] for team in teams.complete_teams(tournament)])
            store.update_state(tournament["id"], "scheduled")
        tournament = store.by_id(tournament["id"])

        saved_connection = SimpleNamespace(delete=AsyncMock())
        thread = SimpleNamespace(id=20, guild=guild, parent_id=parent.id, owner_id=90, invitable=False,
                                 archived=False, locked=False, type=discord.ChannelType.private_thread,
                                 add_user=AsyncMock(), edit=AsyncMock(), get_partial_message=Mock(return_value=saved_connection),
                                 send=AsyncMock(side_effect=[SimpleNamespace(id=21), SimpleNamespace(id=22)]))
        voice_a = SimpleNamespace(id=30, type=discord.ChannelType.voice, delete=AsyncMock())
        voice_b = SimpleNamespace(id=31, type=discord.ChannelType.voice, delete=AsyncMock())
        channels = {channel.id: channel for channel in (parent, thread, voice_a, voice_b)}
        guild.get_channel_or_thread = channels.get
        guild.fetch_channel = AsyncMock(side_effect=channels.get)
        parent.create_thread.return_value = thread
        guild.create_voice_channel.side_effect = [voice_a, voice_b]

        self.assertEqual(await lobby.ensure(tournament, match), thread.id)
        self.assertEqual(lobby.channel_id(tournament, match), thread.id)
        create = parent.create_thread.await_args.kwargs
        self.assertEqual(create["type"], discord.ChannelType.private_thread)
        self.assertFalse(create["invitable"])
        self.assertEqual({call.args[0].id for call in thread.add_user.await_args_list}, set(members))
        for index, call in enumerate(guild.create_voice_channel.await_args_list):
            overwrites = call.kwargs["overwrites"]
            self.assertIs(overwrites[guild.default_role].view_channel, False)
            self.assertEqual({member.id for member in overwrites if member.id in members}, {100 + index})

        interaction = SimpleNamespace(guild_id=1, guild=guild, permissions=SimpleNamespace(administrator=True))
        self.assertEqual(await lobby.connection(interaction, tournament, match, "connect test"), thread.id)
        self.assertIn("connect test", thread.send.await_args.kwargs["embed"].description)
        self.assertNotIn("content", thread.send.await_args.kwargs)
        parent.create_thread.assert_awaited_once()
        guild.create_voice_channel.assert_awaited()
        self.assertEqual(guild.create_voice_channel.await_count, 2)
        thread.type = discord.ChannelType.public_thread
        with self.assertRaisesRegex(UserError, "Prywatne lobby"):
            await lobby.connection(interaction, tournament, match, "tajne")
        self.assertEqual(thread.send.await_count, 2)
        thread.type = discord.ChannelType.private_thread

        with db:
            store.update_state(tournament["id"], "running")
            db.execute("UPDATE tournament_matches SET status='live', started_at=100, message_id=25 WHERE id=?", (match["id"],))
        # Recovery keeps the card routed privately while Discord is temporarily unavailable.
        old_thread_id = thread.id
        channels.pop(old_thread_id)
        parent.create_thread.side_effect = OSError("temporary failure")
        lobby.update(match["id"], retry_at=0)
        with self.assertLogs("discordbot.tournaments.lobby", level="WARNING"):
            await lobby.maintain()
        self.assertEqual(lobby.channel_id(tournament, match), old_thread_id)
        self.assertIsNone(bracket.get(tournament["id"], match["id"])["message_id"])
        parent.create_thread.side_effect = None
        thread.id = 40
        channels[thread.id] = thread
        thread.send.side_effect = [SimpleNamespace(id=41), SimpleNamespace(id=42)]
        lobby.update(match["id"], retry_at=0)
        await lobby.maintain()
        self.assertEqual(lobby.channel_id(tournament, match), thread.id)
        self.assertEqual(await lobby.connection(interaction, tournament, match, "connect test"), thread.id)

        with db:
            db.execute("UPDATE tournament_matches SET status='finished', started_at=100, dirty=1 WHERE id=?", (match["id"],))
        await lobby.close(tournament, match)
        voice_a.delete.assert_not_awaited()
        with db:
            db.execute("UPDATE tournament_matches SET dirty=0 WHERE id=?", (match["id"],))
        await lobby.close(tournament, match)
        thread.get_partial_message.assert_called_once_with(42)
        saved_connection.delete.assert_awaited_once()
        voice_a.delete.assert_awaited_once()
        voice_b.delete.assert_awaited_once()
        self.assertTrue(thread.edit.await_args.kwargs["archived"])
        self.assertTrue(lobby.get(match["id"])["closed"])
