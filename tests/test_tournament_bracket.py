import json
import sqlite3
import unittest

from commands.tournament_bracket import TournamentBracket, match_best_of, parse_round_formats
from utils.common import UserError
from utils.config import open_database


class TournamentBracketTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE tournaments (
                id INTEGER PRIMARY KEY, starts_at INTEGER, match_interval INTEGER,
                best_of INTEGER DEFAULT 1, round_formats_json TEXT DEFAULT '{}', third_place INTEGER DEFAULT 0
            );
            CREATE TABLE tournament_teams (id INTEGER PRIMARY KEY, tournament_id INTEGER REFERENCES tournaments(id));
            INSERT INTO tournaments (id,starts_at,match_interval) VALUES (1,1000,300),(2,1000,300);
            INSERT INTO tournament_teams VALUES (1,1),(2,1),(3,1),(4,1),(5,1),(6,2);
        """)
        self.bracket = TournamentBracket(self.db)
        self.tournament = self.db.execute("SELECT * FROM tournaments WHERE id=1").fetchone()

    def generate(self, teams=range(1, 6)):
        with self.db:
            return self.bracket.generate(self.tournament, teams)

    def start(self, match):
        self.db.execute("UPDATE tournament_matches SET status='live' WHERE id=?", (match["id"],))

    def test_five_teams_with_byes_reach_one_final_and_a_champion(self):
        rows = self.generate()
        self.assertEqual([row["winner_id"] for row in rows if row["status"] == "bye"], [1, 2, 3])
        self.assertTrue(all(row["team_a_id"] or row["team_b_id"] for row in rows[:4]))
        self.assertEqual([row["scheduled_at"] for row in rows if row["status"] != "bye"], [1000, 1300, 1300, 1600])
        self.assertIsNone(self.bracket.next_ready(1, now=999))
        for expected_at in (1000, 1300, 1300, 1600):
            match = self.bracket.next_ready(1, now=expected_at)
            self.assertEqual(match["scheduled_at"], expected_at)
            with self.db:
                self.start(match)
                champion = self.bracket.advance(match, match["team_a_id"])
            self.assertEqual(champion, 1 if expected_at == 1600 else None)
        self.assertIsNone(self.bracket.next_ready(1))
        self.assertEqual(self.bracket.matches(1)[-1]["winner_id"], 1)

    def test_swapping_a_bye_moves_its_advancement_before_play(self):
        rows = self.generate()
        bye, game = rows[:2]
        with self.db:
            self.bracket.swap(1, bye["id"], "a", game["id"], "b")
        self.assertEqual(self.bracket.get(1, bye["id"])["winner_id"], 5)
        self.assertEqual(self.bracket.get(1, game["id"])["team_b_id"], 1)
        self.assertEqual(self.bracket.get(1, rows[4]["id"])["team_a_id"], 5)
        self.assertEqual(self.bracket.get(1, rows[4]["id"])["scheduled_at"], 1300)
        with self.db:
            self.start(game)
            with self.assertRaisesRegex(UserError, "przed rozpoczęciem"):
                self.bracket.swap(1, bye["id"], "a", game["id"], "b")

    def test_schedule_respects_dependencies_and_allows_only_two_disjoint_active_matches(self):
        with self.assertRaisesRegex(UserError, "należeć"):
            self.generate([1, 6])
        self.assertEqual(self.bracket.matches(1), [])
        rows = self.generate()
        game, semifinal, other_semifinal, final = rows[1], rows[4], rows[5], rows[6]
        with self.db:
            with self.assertRaisesRegex(UserError, "przed kolejną rundą"):
                self.bracket.reschedule(1, game["id"], 1300)
            with self.assertRaisesRegex(UserError, "po meczach"):
                self.bracket.reschedule(1, semifinal["id"], 1000)
            self.assertEqual(self.bracket.reschedule(1, game["id"], 1100)["scheduled_at"], 1100)
            self.start(game)
            clash = dict(other_semifinal, team_a_id=game["team_a_id"])
            with self.assertRaisesRegex(UserError, "gra już"):
                self.bracket.check_start_capacity(clash)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "team already"):
                self.db.execute("UPDATE tournament_matches SET status='veto',team_a_id=? WHERE id=?",
                                (game["team_a_id"], other_semifinal["id"]))
            self.start(other_semifinal)
            self.assertEqual([row["id"] for row in self.bracket.active(1)], [game["id"], other_semifinal["id"]])
            with self.assertRaisesRegex(UserError, "dwa mecze"):
                self.bracket.check_start_capacity(final)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "match limit"):
                self.start(final)

    def test_format_can_change_after_drawing_and_bronze_requires_four_entries(self):
        maps = ["Ancient", "Dust II", "Inferno", "Mirage", "Nuke"]
        formats = parse_round_formats("r1=BO1, półfinał=BO3,finał=BO5,brąz=BO3", maps)
        self.assertEqual(formats, {"r1": 1, "polfinal": 3, "final": 5, "braz": 3})
        with self.assertRaisesRegex(UserError, "5 map"):
            parse_round_formats("finał=BO5", maps[:3])
        with self.assertRaisesRegex(UserError, "tylko raz"):
            parse_round_formats("r1=BO1,runda 1=BO3", maps)

        initial = self.generate(range(1, 4))
        with self.db:
            self.db.execute("UPDATE tournaments SET round_formats_json=?,third_place=1 WHERE id=1", (json.dumps(formats),))
            tournament = self.db.execute("SELECT * FROM tournaments WHERE id=1").fetchone()
            updated = self.bracket.reconfigure(tournament)
        self.assertEqual([row["id"] for row in initial], [row["id"] for row in updated])
        self.assertEqual([match_best_of(tournament, row) for row in updated], [3, 3, 5])

    def test_shifting_tournament_keeps_the_individual_match_offsets_and_byes(self):
        initial = self.generate()
        with self.db:
            self.bracket.reschedule(1, initial[1]["id"], 1100)
            scheduled = {row["id"]: row["scheduled_at"] for row in self.bracket.matches(1)}
            with self.assertRaisesRegex(UserError, "przeszłości"):
                self.bracket.shift_schedule(1, -101, now=1000)
            self.assertEqual({row["id"]: row["scheduled_at"] for row in self.bracket.matches(1)}, scheduled)
            moved = self.bracket.shift_schedule(1, 600, now=1000)
        pending = {match_id for match_id, starts in scheduled.items() if starts is not None}
        self.assertEqual(set(moved), pending)
        self.assertEqual({row["id"]: row["scheduled_at"] for row in self.bracket.matches(1)},
                         {match_id: starts + 600 if match_id in pending else None
                          for match_id, starts in scheduled.items()})

    def test_bronze_gets_semifinal_losers_and_can_finish_after_final(self):
        self.tournament = dict(self.tournament, third_place=1)
        first, second, final, bronze = self.generate(range(1, 5))
        self.assertEqual(bronze["kind"], "bronze")
        self.assertEqual(bronze["scheduled_at"], final["scheduled_at"])
        with self.db:
            self.start(second)
            self.assertIsNone(self.bracket.forfeit(first, first["team_a_id"], "Nieobecność drugiej drużyny"))
            self.assertIsNone(self.bracket.advance(second, second["team_b_id"]))
            bronze = self.bracket.get(1, bronze["id"])
            self.assertEqual((bronze["team_a_id"], bronze["team_b_id"]), (first["team_b_id"], second["team_a_id"]))
            self.assertEqual(self.bracket.get(1, first["id"])["forfeit_reason"], "Nieobecność drugiej drużyny")
            self.start(final)
            self.start(bronze)
            self.assertIsNone(self.bracket.advance(final, first["team_a_id"]))
            self.assertEqual(self.bracket.placements(1), (first["team_a_id"], second["team_b_id"], None))
            self.assertEqual(self.bracket.forfeit(bronze, bronze["team_a_id"], "Wycofanie"), first["team_a_id"])
            self.assertEqual(self.bracket.placements(1), (first["team_a_id"], second["team_b_id"], bronze["team_a_id"]))
