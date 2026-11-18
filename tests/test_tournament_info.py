import json
import unittest

from commands.tournament_info import tournament_info_embed


class TournamentInfoTests(unittest.TestCase):
    def test_full_tournament_information_respects_embed_limits(self):
        tournament = {
            "id": 12,
            "name": "_" * 80,
            "description": "*" * 400,
            "status": "running",
            "draw_status": "",
            "team_size": 2,
            "best_of": 3,
            "team_limit": 32,
            "starts_at": 600,
            "signup_until": 500,
            "auto_next": True,
            "third_place": True,
            "cancel_reason": None,
            "round_formats_json": json.dumps({"r1": 1, "polfinal": 3, "final": 5}),
            "maps_json": json.dumps(["*" * 38 + f"{index:02d}" for index in range(15)]),
        }
        teams = [
            {"id": index, "name": "*" * 28 + f" {index:02d}", "member_count": 2 if index < 32 else 1}
            for index in range(1, 33)
        ]
        active_matches = [
            {"id": 40, "team_a_id": 1, "team_b_id": 2, "status": "live", "thread_id": 987654321},
            {"id": 41, "team_a_id": 3, "team_b_id": 4, "status": "veto", "thread_id": 876543210},
        ]
        embed = tournament_info_embed(tournament, teams, now=600, placements=(5, 6, 7), active_matches=active_matches)
        self.assertLessEqual(len(embed), 6000)
        self.assertTrue(all(len(field.value.encode("utf-16-le")) // 2 <= 1024 for field in embed.fields))
        by_name = {field.name: field.value for field in embed.fields}
        self.assertIn("**32/32** · pełne **31**", by_name["Drużyny"])
        self.assertIn("Finał **BO5**", by_name["Formaty rund"])
        self.assertIn("🎮 W trakcie", embed.description)
        self.assertIn("#40", by_name["Aktywne mecze"])
        self.assertIn("🥉", by_name["Podium"])
        self.assertNotIn("987654321", str(embed.to_dict()))
