from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from commands.tournament_teams import InvitationAction, TournamentTeams
from utils.common import UserError
from utils.config import open_database


class TournamentTeamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE tournaments (
                id INTEGER PRIMARY KEY, guild_id INTEGER, channel_id INTEGER, message_id INTEGER,
                name TEXT, team_size INTEGER, signup_until INTEGER, team_limit INTEGER, status TEXT
            );
        """)
        with self.db:
            self.db.execute("INSERT INTO tournaments VALUES (1,2,3,4,'Puchar CS2',2,?,2,'signup')",
                            (int(time.time()) + 3600,))
        self.bot = SimpleNamespace(
            db=self.db, user=SimpleNamespace(id=60), add_dynamic_items=Mock(), remove_dynamic_items=Mock(),
            get_cog=Mock(return_value=SimpleNamespace(refresh_signup=AsyncMock())),
        )
        permissions = SimpleNamespace(view_channel=True, read_message_history=True)
        channel = SimpleNamespace(permissions_for=lambda member: permissions)
        self.guild = SimpleNamespace(name="CS2", get_channel_or_thread=lambda channel_id: channel)
        self.teams = TournamentTeams(self.bot)

    async def test_invitation_after_reload_joins_once_and_revokes_competing_invite(self):
        self.teams.create_team(1, 2, 10, "Challengers")
        self.teams.create_team(1, 2, 20, "Contenders")
        with self.assertRaisesRegex(UserError, "Limit"):
            self.teams.create_team(1, 2, 30, "Third")
        invite, _, _ = self.teams.create_invitation(1, 2, 10, 30)
        other, _, _ = self.teams.create_invitation(1, 2, 20, 30)
        self.teams = TournamentTeams(self.bot)
        self.teams.load()
        self.bot.add_dynamic_items.assert_called_once_with(InvitationAction)
        self.guild.fetch_member = AsyncMock(return_value=SimpleNamespace(id=30, bot=False))
        self.bot.get_guild = Mock(return_value=self.guild)
        message = SimpleNamespace(id=40, author=self.bot.user, edit=AsyncMock())
        interaction = SimpleNamespace(guild_id=None, user=SimpleNamespace(id=30), message=message)
        with (
            patch("commands.tournament_teams.defer", new_callable=AsyncMock),
            patch("commands.tournament_teams.reply", new_callable=AsyncMock) as send_reply,
        ):
            await self.teams.handle_invitation(interaction, invite["id"], "accept")
            self.assertIn("Challengers", send_reply.await_args.args[1])
            with self.assertRaisesRegex(UserError, "wygasło"):
                await self.teams.handle_invitation(interaction, invite["id"], "accept")
        self.assertEqual(self.teams.invitation(other["id"])["status"], "revoked")
        self.assertEqual(self.teams.counts(self.teams.tournament(1, 2)), (2, 1))
        self.assertEqual(self.teams.members(self.teams.team_for(1, 30)["id"]), [10, 30])
        message.edit.assert_awaited_once_with(view=None)

    async def test_departure_transfers_captain_and_closed_signup_blocks_invite(self):
        with self.db:
            self.db.execute("UPDATE tournaments SET team_size=3")
        self.teams.create_team(1, 2, 10, "Challengers")
        invite, _, _ = self.teams.create_invitation(1, 2, 10, 30)
        self.teams.decide(invite["id"], 30, "accept")
        prior, _, _ = self.teams.create_invitation(1, 2, 10, 31)
        await self.teams.member_departed(2, 10)
        self.assertIsNone(self.teams.team_for(1, 10))
        self.assertEqual(self.teams.team_for(1, 30)["captain_id"], 30)
        self.assertEqual(self.teams.invitation(prior["id"])["status"], "revoked")
        pending, _, _ = self.teams.create_invitation(1, 2, 30, 31)
        with self.db:
            self.db.execute("UPDATE tournaments SET status='scheduled'")
        with self.assertRaisesRegex(UserError, "zamknięte"):
            self.teams.decide(pending["id"], 31, "accept")

    async def test_blocked_dm_releases_invitation_slot(self):
        self.teams.create_team(1, 2, 10, "Challengers")
        result = SimpleNamespace(status=403, reason="Forbidden")
        target = SimpleNamespace(id=30, send=AsyncMock(side_effect=discord.Forbidden(result, "closed")))
        interaction = SimpleNamespace(user=SimpleNamespace(id=10), guild_id=2, guild=self.guild)
        with self.assertRaisesRegex(UserError, "włączenie PV"):
            await self.teams.send_invitation(interaction, 1, target)
        replacement, _, _ = self.teams.create_invitation(1, 2, 10, 31)
        self.assertEqual(replacement["status"], "pending")
