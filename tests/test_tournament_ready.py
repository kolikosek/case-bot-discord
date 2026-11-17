import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from commands.tournament_bracket import TournamentBracket
from commands.tournament_match import TournamentMatches
from commands.tournament_ready import TournamentReadiness
from commands.tournament_store import TournamentStore
from commands.tournament_teams import TournamentTeams
from utils.common import UserError
from utils.config import open_database


class TournamentReadinessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.now = int(time.time())
        self.store = TournamentStore(self.db, clock=lambda: self.now)
        self.edit = AsyncMock()
        self.send = AsyncMock(return_value=SimpleNamespace(id=456))
        channel = SimpleNamespace(get_partial_message=lambda _: SimpleNamespace(edit=self.edit), send=self.send)
        self.users = {user_id: SimpleNamespace(send=AsyncMock()) for user_id in (101, 102)}
        access = SimpleNamespace(view_channel=True, read_message_history=True)
        guild = SimpleNamespace(fetch_member=AsyncMock(return_value=SimpleNamespace(bot=False)),
                                get_channel_or_thread=lambda _: SimpleNamespace(permissions_for=lambda _: access))
        self.bot = SimpleNamespace(db=self.db, user=SimpleNamespace(id=91), get_user=self.users.get,
                                   get_guild=lambda _: guild, get_partial_messageable=lambda *_a, **_k: channel)
        self.teams = TournamentTeams(self.bot)
        self.bracket = TournamentBracket(self.db)
        self.cog = SimpleNamespace(bot=self.bot, store=self.store, bracket=self.bracket, teams=self.teams,
                                   try_ready=AsyncMock())
        self.cog.match = TournamentMatches(self.cog)
        self.readiness = TournamentReadiness(self.cog)
        tournament = self.store.create(1, 10, 99, "Puchar", 1, 1, self.now + 1200, self.now + 60, 4, 1800, True)
        self.tournament_id = tournament["id"]
        for user_id in self.users:
            self.teams.create_team(self.tournament_id, 1, user_id, str(user_id), solo=True)
        entries = [team["id"] for team in self.teams.complete_teams(tournament)]
        with self.db:
            self.match_id = self.bracket.generate(tournament, entries)[0]["id"]
            self.store.update_state(self.tournament_id, "scheduled")

    @property
    def tournament(self):
        return self.store.by_id(self.tournament_id)

    @property
    def match(self):
        return self.bracket.get(self.tournament_id, self.match_id)

    def interaction(self, user_id, *, guild_id=None):
        return SimpleNamespace(user=SimpleNamespace(id=user_id, bot=False), guild_id=guild_id,
                               channel_id=10, message=SimpleNamespace(id=456, author=self.bot.user))

    async def press(self, user_id, epoch, *, guild_id=None):
        with patch("commands.tournament_ready.defer", new_callable=AsyncMock), \
             patch("commands.tournament_ready.reply", new_callable=AsyncMock):
            await self.readiness.captain_press(self.interaction(user_id, guild_id=guild_id), self.tournament_id,
                                              self.match_id, epoch)

    async def test_same_reminders_and_captain_confirmations_survive_restart(self):
        self.assertFalse(await self.readiness.prepare(self.tournament, self.match))
        self.now += 600
        self.assertTrue(await self.readiness.prepare(self.tournament, self.match))
        self.readiness = TournamentReadiness(self.cog)
        self.assertTrue(await self.readiness.prepare(self.tournament, self.match))
        self.send.assert_awaited_once()
        for user in self.users.values():
            user.send.assert_awaited_once()
        epoch = self.readiness.get(self.match_id)["epoch"]
        with self.assertRaisesRegex(UserError, "potwierdza jej kapitan"):
            await self.press(200, epoch)
        await self.press(101, epoch)
        self.cog.try_ready.assert_not_awaited()
        await self.press(102, epoch, guild_id=1)
        self.cog.try_ready.assert_awaited_once_with(self.tournament_id, self.match_id)
        self.assertEqual(self.readiness.confirmed(self.match_id), (True, True))
        self.assertFalse(self.readiness.can_start(self.tournament, self.match))
        self.now += 600
        self.assertTrue(self.readiness.can_start(self.tournament, self.match))

    async def test_manual_arming_allows_early_start_but_new_term_resets_readiness(self):
        self.assertTrue(await self.readiness.prepare(self.tournament, self.match, manual=True))
        self.assertTrue(self.readiness.opened(self.match_id))
        epoch = self.readiness.get(self.match_id)["epoch"]
        for user_id in self.users:
            await self.press(user_id, epoch)
        self.assertTrue(self.readiness.can_start(self.tournament, self.match))
        with self.db:
            self.bracket.reschedule(self.tournament_id, self.match_id, self.now + 2400)
            self.readiness.reset(self.match_id)
        self.assertFalse(self.readiness.opened(self.match_id))
        self.assertFalse(self.readiness.can_start(self.tournament, self.match))
        with self.assertRaisesRegex(UserError, "wygasło"):
            await self.press(102, epoch)
