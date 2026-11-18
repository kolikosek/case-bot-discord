from types import SimpleNamespace
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

from commands.tournament_bracket import SCHEMA, TournamentBracket
from commands.tournament_match import TournamentMatches, match_card, match_view
from commands.tournament_store import TournamentStore
from commands.tournament_teams import TournamentTeams
from utils.common import UserError, migrate
from utils.config import open_database


class TournamentMatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.store = TournamentStore(self.db)
        self.bot = SimpleNamespace(db=self.db)
        self.teams = TournamentTeams(self.bot)
        self.bracket = TournamentBracket(self.db)
        self.cog = SimpleNamespace(bot=self.bot, store=self.store, bracket=self.bracket,
                                   lobby=SimpleNamespace(channel_id=lambda tournament, _: tournament["channel_id"]),
                                   after_result=AsyncMock())
        self.runtime = TournamentMatches(self.cog)
        self.store.set_maps(1, ["Ancient", "Dust II", "Inferno", "Mirage", "Nuke"])
        now = int(time.time())
        event = self.store.create(1, 10, 99, "Puchar", 1, 3, now + 300, now + 120, 4, 1800, True)
        self.tournament_id = event["id"]
        for player in (101, 102, 103, 104):
            self.teams.create_team(self.tournament_id, 1, player, f"Gracz {player}", solo=True)
        entries = [team["id"] for team in self.teams.complete_teams(event)]
        with self.db:
            self.first, self.other, self.final = self.bracket.generate(event, entries)
            self.store.update_state(self.tournament_id, "scheduled")
        self.match_id = self.first["id"]

    def row(self):
        return self.bracket.get(self.tournament_id, self.match_id)

    def interaction(self, user, *, is_admin=False):
        return SimpleNamespace(guild_id=1, channel_id=10, message=SimpleNamespace(id=20),
                               user=SimpleNamespace(id=user, bot=False),
                               permissions=SimpleNamespace(administrator=is_admin))

    def move(self, user, action, value=None, *, is_admin=False, revision=None):
        rev = self.row()["revision"] if revision is None else revision
        return self.runtime.action(self.interaction(user, is_admin=is_admin), self.tournament_id,
                                   self.match_id, rev, action, value)

    async def test_bo3_veto_permissions_undo_and_winner_advancement(self):
        self.runtime.begin(1, self.tournament_id, self.match_id)
        self.assertEqual(self.store.by_id(self.tournament_id)["status"], "running")
        self.runtime.begin(1, self.tournament_id, self.other["id"])
        self.assertEqual(len(self.bracket.active(self.tournament_id)), 2)
        with self.db:
            self.db.execute("UPDATE tournament_matches SET message_id=20 WHERE id=?", (self.match_id,))
        first, second = (team["captain_id"] for team in self.runtime.teams(self.row()))
        revision = self.row()["revision"]
        with self.assertRaisesRegex(UserError, "strony A"):
            self.move(second, "map", "Ancient")
        with self.assertRaisesRegex(UserError, "strony A"):
            self.move(second, "map", "Ancient", is_admin=True)
        with self.assertRaisesRegex(UserError, "nie może grać"):
            self.move(second, "map-admin", "Ancient", is_admin=True)
        with self.assertRaisesRegex(UserError, "administratora"):
            self.move(99, "map-admin", "Ancient")
        self.assertEqual(self.row()["revision"], revision)
        self.move(first, "map", "Ancient", is_admin=True)
        with self.assertRaisesRegex(UserError, "zaktualizowana"):
            self.move(99, "map", "Nuke", is_admin=True, revision=revision)
        with self.assertRaisesRegex(UserError, "strony B"):
            self.move(99, "map", "Nuke", is_admin=True)
        self.move(99, "map-admin", "Nuke", is_admin=True)
        self.assertTrue(json.loads(self.row()["veto_json"])[-1]["replacement"])
        self.move(first, "map", "Dust II")
        self.move(second, "map", "Inferno", is_admin=True)
        self.assertEqual(json.loads(self.row()["maps_json"]), ["Dust II", "Inferno", "Mirage"])
        self.runtime = TournamentMatches(self.cog)
        with self.assertRaisesRegex(UserError, "administrator"):
            self.move(first, "a")
        self.move(99, "a", is_admin=True)
        self.move(99, "b", is_admin=True)
        self.move(99, "undo", is_admin=True)
        self.move(99, "a", is_admin=True)
        event, current = self.store.by_id(self.tournament_id), self.row()
        panel = match_view(event, current)
        self.assertTrue(panel.children[0].disabled)
        self.assertFalse(panel.children[-1].disabled)
        self.assertIn("2 : 0", match_card(event, current, self.runtime.teams(current)).fields[2].value)
        with patch("commands.tournament_match.defer", new_callable=AsyncMock), \
             patch("commands.tournament_match.reply", new_callable=AsyncMock), \
             patch.object(self.runtime, "publish", return_value=True):
            await self.runtime.handle(self.interaction(99, is_admin=True), self.tournament_id, self.match_id,
                                      current["revision"], "finish", None)
        self.cog.after_result.assert_awaited_once_with(self.tournament_id, self.match_id)
        self.assertEqual(self.row()["status"], "finished")
        other = self.bracket.get(self.tournament_id, self.other["id"])
        self.assertEqual((other["status"], other["score_a"], other["score_b"]), ("veto", 0, 0))
        self.assertEqual(self.bracket.get(self.tournament_id, self.final["id"])["team_a_id"], current["team_a_id"])

    async def test_missing_panel_is_republished_from_saved_match(self):
        self.runtime.begin(1, self.tournament_id, self.match_id)
        with self.db:
            self.db.execute("UPDATE tournament_matches SET message_id=21 WHERE id=?", (self.match_id,))
        self.runtime.mark_deleted(1, 21)
        self.assertIsNone(self.row()["message_id"])
        self.assertEqual(self.row()["dirty"], 1)
        channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=22)))
        self.bot.get_partial_messageable = lambda *_args, **_kwargs: channel
        with patch.object(self.runtime, "find_card", return_value=None):
            self.assertTrue(await self.runtime.refresh(self.tournament_id, self.match_id))
        self.assertEqual(self.row()["message_id"], 22)
        self.assertEqual(self.row()["dirty"], 0)
        self.assertEqual(len(channel.send.await_args.kwargs["view"].children[0].options), 5)

    async def test_round_score_updates_current_map_and_survives_reload_and_undo(self):
        self.runtime.begin(1, self.tournament_id, self.match_id)
        with self.db:
            self.db.execute("""UPDATE tournament_matches SET message_id=20, status='live',
                maps_json='["Ancient","Mirage","Nuke"]' WHERE id=?""", (self.match_id,))
        event = self.store.by_id(self.tournament_id)
        with self.assertRaisesRegex(UserError, "administrator"):
            self.move(101, "round_a")
        self.move(99, "round_a", is_admin=True)
        self.move(99, "round_b", is_admin=True)
        revision = self.row()["revision"]
        admin_interaction = self.interaction(99, is_admin=True)
        admin_interaction.response = SimpleNamespace(send_modal=AsyncMock())
        await self.runtime.open_round_score(admin_interaction, self.tournament_id, self.match_id, revision)
        modal = admin_interaction.response.send_modal.await_args.args[0]
        self.assertEqual([field.default for field in modal.scores], ["1", "1"])
        with self.assertRaisesRegex(UserError, "popraw wynik"):
            self.move(99, "a", is_admin=True)
        modal.scores[0]._value, modal.scores[1]._value = "13", "8"
        with patch("commands.tournament_match.defer", new_callable=AsyncMock), \
             patch("commands.tournament_match.reply", new_callable=AsyncMock), \
             patch.object(self.runtime, "publish", return_value=True):
            await modal.on_submit(admin_interaction)
        self.runtime = TournamentMatches(self.cog)
        match = self.row()
        self.assertIn("13 : 8", match_card(event, match, self.runtime.teams(match)).fields[3].value)
        self.assertEqual((match["score_a"], match["score_b"]), (0, 0))
        with self.assertRaisesRegex(UserError, "zaktualizowana"):
            self.move(99, "round_set", (13, 9), is_admin=True, revision=revision)

        self.move(99, "a", is_admin=True)
        match = self.row()
        self.assertEqual((match["score_a"], match["score_b"]), (1, 0))
        fields = match_card(event, match, self.runtime.teams(match)).fields
        self.assertIn("0 : 0", fields[3].value)
        self.assertIn("13 : 8", fields[4].value)
        self.move(99, "undo", is_admin=True)
        self.assertEqual(json.loads(self.row()["round_scores_json"]), {"0": [13, 8]})

    async def test_migration_marks_active_card_for_refresh_and_keeps_old_series(self):
        db = open_database(":memory:")
        self.addCleanup(db.close)
        store = TournamentStore(db)
        TournamentTeams(SimpleNamespace(db=db))
        migrate(db, "tournament_bracket", 1, SCHEMA)
        now = store.now()
        tournament = store.create(1, 10, 99, "Stary puchar", 1, 3, now + 300, now + 120, 4, 300, True)
        with db:
            match_id = db.execute("""INSERT INTO tournament_matches
                (tournament_id,round_no,slot,status,results_json,score_a,revision)
                VALUES (?,1,1,'live','[0]',1,4)""", (tournament["id"],)).lastrowid
        match = TournamentBracket(db).get(tournament["id"], match_id)
        self.assertEqual((match["dirty"], match["revision"], match["score_a"]), (1, 5, 1))
        self.assertEqual((json.loads(match["results_json"]), json.loads(match["round_scores_json"])), ([0], {}))
