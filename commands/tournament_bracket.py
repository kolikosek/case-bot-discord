"""Trwała drabinka pojedynczej eliminacji i terminarz meczów."""
import time

from utils.common import UserError, migrate


SCHEMA = """
CREATE TABLE tournament_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    round_no INTEGER NOT NULL CHECK (round_no BETWEEN 1 AND 5),
    slot INTEGER NOT NULL CHECK (slot BETWEEN 1 AND 16),
    team_a_id INTEGER REFERENCES tournament_teams(id),
    team_b_id INTEGER REFERENCES tournament_teams(id),
    source_a_id INTEGER REFERENCES tournament_matches(id),
    source_b_id INTEGER REFERENCES tournament_matches(id),
    winner_id INTEGER REFERENCES tournament_teams(id),
    status TEXT NOT NULL CHECK (status IN ('waiting','ready','veto','live','finished','bye')),
    scheduled_at INTEGER,
    started_at INTEGER,
    finished_at INTEGER,
    score_a INTEGER NOT NULL DEFAULT 0,
    score_b INTEGER NOT NULL DEFAULT 0,
    maps_json TEXT NOT NULL DEFAULT '[]',
    remaining_maps_json TEXT NOT NULL DEFAULT '[]',
    veto_json TEXT NOT NULL DEFAULT '[]',
    results_json TEXT NOT NULL DEFAULT '[]',
    next_side INTEGER NOT NULL DEFAULT 0 CHECK (next_side IN (0, 1)),
    message_id INTEGER UNIQUE,
    revision INTEGER NOT NULL DEFAULT 0,
    dirty INTEGER NOT NULL DEFAULT 0 CHECK (dirty IN (0, 1)),
    UNIQUE (tournament_id, round_no, slot),
    CHECK (team_a_id IS NULL OR team_b_id IS NULL OR team_a_id <> team_b_id)
);
CREATE UNIQUE INDEX tournament_one_active ON tournament_matches(tournament_id)
    WHERE status IN ('veto','live');
CREATE INDEX tournament_match_schedule ON tournament_matches(tournament_id, status, scheduled_at);
"""


def seeded_order(size):
    """Układa rozstawienie tak, aby najwyższe numery miały najniższe jako rywali."""
    order = [1, 2]
    while len(order) < size:
        opposite = 2 * len(order) + 1
        order = [entry for seed in order for entry in (seed, opposite - seed)]
    return order


class TournamentBracket:
    """Zapisy są częścią transakcji wywołującego."""

    def __init__(self, db):
        self.db = db
        migrate(db, "tournament_bracket", 1, SCHEMA)
        migrate(db, "tournament_bracket", 2, """
            ALTER TABLE tournament_matches ADD COLUMN round_scores_json TEXT NOT NULL DEFAULT '{}';
            UPDATE tournament_matches SET dirty=1, revision=revision+1 WHERE status IN ('veto','live');
        """)

    def get(self, tournament_id, match_id):
        match = self.db.execute(
            "SELECT * FROM tournament_matches WHERE tournament_id=? AND id=?", (tournament_id, match_id)
        ).fetchone()
        if match is None:
            raise UserError("W tym turnieju nie ma meczu o podanym numerze.")
        return match

    def matches(self, tournament_id):
        return self.db.execute(
            "SELECT * FROM tournament_matches WHERE tournament_id=? ORDER BY round_no, slot", (tournament_id,)
        ).fetchall()

    def next_ready(self, tournament_id, now=None):
        return self.db.execute(
            """SELECT * FROM tournament_matches WHERE tournament_id=? AND status='ready'
               AND (? IS NULL OR scheduled_at<=?) ORDER BY scheduled_at, round_no, slot LIMIT 1""",
            (tournament_id, now, now),
        ).fetchone()

    def generate(self, tournament, ordered_team_ids):
        team_ids = list(ordered_team_ids)
        count = len(team_ids)
        if not 2 <= count <= 32 or len(set(team_ids)) != count:
            raise UserError("Drabinka potrzebuje od 2 do 32 różnych, pełnych drużyn.")
        tournament_id = tournament["id"]
        if self.matches(tournament_id):
            raise UserError("Turniej ma już zapisaną drabinkę.")
        registered = {row[0] for row in self.db.execute(
            "SELECT id FROM tournament_teams WHERE tournament_id=?", (tournament_id,)
        )}
        if not registered.issuperset(team_ids):
            raise UserError("Wszystkie drużyny muszą należeć do tego turnieju.")

        size = 1 << (count - 1).bit_length()
        ordered = [team_ids[seed - 1] if seed <= count else None for seed in seeded_order(size)]
        round_no, scheduled = 1, tournament["starts_at"]
        previous = []
        matches_in_round = size // 2
        while matches_in_round:
            current = []
            for index in range(matches_in_round):
                source_a = source_b = None
                winner = None
                if round_no == 1:
                    team_a, team_b = ordered[index * 2:index * 2 + 2]
                    if team_a is None or team_b is None:
                        winner = team_a if team_b is None else team_b
                else:
                    source_a, team_a = previous[index * 2]
                    source_b, team_b = previous[index * 2 + 1]
                status = "bye" if winner is not None else "ready" if team_a is not None and team_b is not None else "waiting"
                cursor = self.db.execute(
                    """INSERT INTO tournament_matches
                       (tournament_id,round_no,slot,team_a_id,team_b_id,source_a_id,source_b_id,winner_id,status,scheduled_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (tournament_id, round_no, index + 1, team_a, team_b, source_a, source_b,
                     winner, status, None if winner is not None else scheduled),
                )
                current.append((cursor.lastrowid, winner))
                if winner is None:
                    scheduled += tournament["match_interval"]
            previous = current
            round_no += 1
            matches_in_round //= 2
        return self.matches(tournament_id)

    def reschedule(self, tournament_id, match_id, starts_at):
        match = self.get(tournament_id, match_id)
        if match["status"] not in ("waiting", "ready"):
            raise UserError("Możesz przesunąć tylko mecz, który jeszcze się nie rozpoczął.")
        too_early = self.db.execute(
            """SELECT 1 FROM tournament_matches WHERE id IN (?,?) AND scheduled_at>=?
               AND status NOT IN ('finished','bye')""", (match["source_a_id"], match["source_b_id"], starts_at)
        ).fetchone()
        if too_early:
            raise UserError("Zaplanuj ten mecz po meczach, które wyłonią jego uczestników.")
        too_late = self.db.execute(
            """SELECT 1 FROM tournament_matches WHERE tournament_id=? AND (source_a_id=? OR source_b_id=?)
               AND scheduled_at<=?""", (tournament_id, match_id, match_id, starts_at)
        ).fetchone()
        if too_late:
            raise UserError("Ten mecz musi odbyć się przed kolejną rundą. Jeśli trzeba, najpierw przesuń jej mecz.")
        self.db.execute(
            """UPDATE tournament_matches SET scheduled_at=?, revision=revision+1 WHERE id=?""",
            (starts_at, match_id),
        )
        return self.get(tournament_id, match_id)

    def swap(self, tournament_id, match_a_id, side_a, match_b_id, side_b):
        if side_a not in ("a", "b") or side_b not in ("a", "b") or (match_a_id, side_a) == (match_b_id, side_b):
            raise UserError("Wskaż dwa różne miejsca w drabince.")
        match_a = self.get(tournament_id, match_a_id)
        match_b = self.get(tournament_id, match_b_id)
        if match_a["round_no"] != 1 or match_b["round_no"] != 1:
            raise UserError("Rozstawienie edytujesz w pierwszej rundzie. Kolejne rundy wynikają ze zwycięstw.")
        if self.db.execute(
            "SELECT 1 FROM tournament_matches WHERE tournament_id=? AND status IN ('veto','live','finished')",
            (tournament_id,),
        ).fetchone():
            raise UserError("Rozstawienie można zmieniać przed rozpoczęciem pierwszego meczu.")
        id_a, id_b = match_a[f"team_{side_a}_id"], match_b[f"team_{side_b}_id"]
        if id_a is None or id_b is None:
            raise UserError("Wybierz dwa miejsca zajęte przez drużyny.")
        positions = {match_a_id: dict(match_a), match_b_id: dict(match_b)}
        positions[match_a_id][f"team_{side_a}_id"] = id_b
        positions[match_b_id][f"team_{side_b}_id"] = id_a
        # Clear propagated byes before swapping. Two changed sources can meet in round two.
        self.db.execute(
            """UPDATE tournament_matches SET team_a_id=NULL,team_b_id=NULL,status='waiting'
               WHERE tournament_id=? AND round_no=2""",
            (tournament_id,),
        )
        for match in positions.values():
            team_a, team_b = match["team_a_id"], match["team_b_id"]
            winner = (team_a or team_b) if match["status"] == "bye" else None
            self.db.execute(
                """UPDATE tournament_matches SET team_a_id=?,team_b_id=?,winner_id=?,revision=revision+1
                   WHERE id=?""", (team_a, team_b, winner, match["id"]),
            )
        self.db.execute(
            """UPDATE tournament_matches AS next SET
               team_a_id=(SELECT winner_id FROM tournament_matches WHERE id=next.source_a_id),
               team_b_id=(SELECT winner_id FROM tournament_matches WHERE id=next.source_b_id),
               revision=revision+1
               WHERE tournament_id=? AND round_no=2""",
            (tournament_id,),
        )
        self.db.execute(
            """UPDATE tournament_matches SET status='ready' WHERE tournament_id=? AND round_no=2
               AND team_a_id IS NOT NULL AND team_b_id IS NOT NULL""",
            (tournament_id,),
        )

    def advance(self, match, winner_team_id):
        tournament_id, match_id = match["tournament_id"], match["id"]
        updated = self.db.execute(
            """UPDATE tournament_matches SET status='finished',winner_id=?,finished_at=?,dirty=1
               WHERE tournament_id=? AND id=? AND status='live' AND ? IN (team_a_id,team_b_id)""",
            (winner_team_id, int(time.time()), tournament_id, match_id, winner_team_id),
        )
        if not updated.rowcount:
            raise UserError("Ten mecz nie jest rozgrywany albo zwycięzca nie bierze w nim udziału.")
        successor = self.db.execute(
            """SELECT * FROM tournament_matches WHERE tournament_id=? AND (source_a_id=? OR source_b_id=?)""",
            (tournament_id, match_id, match_id),
        ).fetchone()
        if successor is None:
            return winner_team_id
        team_a = winner_team_id if match_id == successor["source_a_id"] else successor["team_a_id"]
        team_b = winner_team_id if match_id == successor["source_b_id"] else successor["team_b_id"]
        status = "ready" if team_a is not None and team_b is not None else "waiting"
        self.db.execute(
            """UPDATE tournament_matches SET team_a_id=?,team_b_id=?,status=?,revision=revision+1 WHERE id=?""",
            (team_a, team_b, status, successor["id"]),
        )
        return None
