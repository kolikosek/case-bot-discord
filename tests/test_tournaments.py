import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from commands.tournament_ui import TournamentAdminView
from commands.tournaments import Tournaments
from utils.common import UserError
from utils.config import open_database


class TournamentFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.cog = Tournaments(SimpleNamespace(db=self.db))
        self.now = int(time.time())
        self.cog.store.clock = lambda: self.now
        self.cog.match.publish = AsyncMock(return_value=True)
        self.cog.sync_public = AsyncMock(return_value=True)
        self.cog.lobby.ensure = AsyncMock(return_value=None)
        self.cog.lobby.close = AsyncMock()
        self.cog.readiness.prepare = AsyncMock(side_effect=lambda tournament, match, manual=False:
                                               self.cog.readiness.ensure_checkin(match, manual=manual))
        self.cog.readiness.close = AsyncMock()

    def create(self, teams):
        self.cog.store.set_maps(1, ["Mirage"])
        event = self.cog.store.create(1, 10, 99, "Puchar", 1, 1, self.now + 120, self.now + 90,
                                      teams, 300, True)
        for user_id in range(100, 100 + teams):
            self.cog.teams.create_team(event["id"], 1, user_id, f"Zawodnik {user_id}", solo=True)
        return event

    def finalize(self, tournament_id, match_id):
        with self.db:
            self.db.execute("UPDATE tournament_matches SET message_id=? WHERE id=?", (20 + match_id, match_id))
        interaction = SimpleNamespace(guild_id=1, channel_id=10, message=SimpleNamespace(id=20 + match_id),
                                      user=SimpleNamespace(id=99, bot=False),
                                      permissions=SimpleNamespace(administrator=True))
        for action in ("a", "finish"):
            match = self.cog.bracket.get(tournament_id, match_id)
            self.cog.match.action(interaction, tournament_id, match_id, match["revision"], action, None)

    def confirm_both(self, match_id):
        with self.db:
            self.db.execute("UPDATE tournament_checkin SET confirmed_a=1,confirmed_b=1 WHERE match_id=?", (match_id,))

    async def test_both_captains_are_required_and_next_match_waits_for_previous(self):
        event = self.create(4)
        event_id = event["id"]
        await self.cog.close_signup(1, event_id)
        first, second, final = self.cog.bracket.matches(event_id)
        self.now = first["scheduled_at"]
        self.assertFalse(await self.cog.start_due(self.cog.store.by_id(event_id)))
        self.assertIsNone(await self.cog.start_match(1, event_id, first["id"]))
        self.confirm_both(first["id"])
        await self.cog.try_ready(event_id, first["id"])
        with self.assertRaises(UserError):
            await self.cog.start_match(1, event_id, second["id"])
        self.finalize(event_id, first["id"])
        await self.cog.after_result(event_id)
        self.assertEqual(self.cog.bracket.get(event_id, second["id"])["status"], "ready")
        self.now = final["scheduled_at"]
        self.assertFalse(await self.cog.start_due(self.cog.store.by_id(event_id)))
        self.confirm_both(second["id"])
        self.assertTrue(await self.cog.start_due(self.cog.store.by_id(event_id)))
        self.assertEqual(self.cog.bracket.get(event_id, second["id"])["status"], "live")
        self.finalize(event_id, second["id"])
        await self.cog.after_result(event_id)
        self.assertEqual(self.cog.bracket.get(event_id, final["id"])["status"], "ready")
        self.confirm_both(final["id"])
        await self.cog.try_ready(event_id, final["id"])
        self.assertEqual(self.cog.bracket.get(event_id, final["id"])["status"], "live")
        self.finalize(event_id, final["id"])
        await self.cog.after_result(event_id)
        finished = self.cog.store.by_id(event_id)
        self.assertEqual(finished["status"], "finished")
        self.assertEqual(finished["champion_team_id"], first["team_a_id"])

    async def test_maximum_bracket_and_administration_menu_fit_discord(self):
        event = self.create(32)
        event_id = event["id"]
        event = self.cog.finish_signup(event, automatic=False)
        bracket = self.cog.render_bracket(event)
        self.assertEqual(len(self.cog.bracket.matches(event_id)), 31)
        self.assertLessEqual(len(bracket), 6000)
        self.assertTrue(all(len(field.value) <= 1024 for field in bracket.fields))
        view = TournamentAdminView(self.cog, SimpleNamespace(guild_id=1, user=SimpleNamespace(id=99)), event_id)
        self.addCleanup(view.stop)
        view.render()
        self.assertFalse(view.start_match.disabled)
        self.assertEqual(sum(len(item.options) for item in view.children if hasattr(item, "options")), 31)
