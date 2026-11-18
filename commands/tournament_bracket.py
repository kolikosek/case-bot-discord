"""Trwała drabinka pojedynczej eliminacji i terminarz meczów."""
import json
import re
import time
import unicodedata

from utils.common import UserError, migrate
from .tournament_store import ROUND_SELECTORS, validate_round_formats


MAX_ACTIVE_MATCHES = 2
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

ACTIVE_MATCH_CONSTRAINT = f"""
    SELECT CASE WHEN (
        SELECT COUNT(*) FROM tournament_matches
        WHERE tournament_id=NEW.tournament_id AND id IS NOT NEW.id AND status IN ('veto','live')
    ) >= {MAX_ACTIVE_MATCHES} THEN RAISE(ABORT, 'tournament active match limit') END;
    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM tournament_matches
        WHERE tournament_id=NEW.tournament_id AND id IS NOT NEW.id AND status IN ('veto','live')
            AND (team_a_id IN (NEW.team_a_id, NEW.team_b_id) OR team_b_id IN (NEW.team_a_id, NEW.team_b_id))
    ) THEN RAISE(ABORT, 'tournament team already in active match') END;
"""

ROUND_ALIASES = {
    "sf": "polfinal", "semifinal": "polfinal", "polfinaly": "polfinal",
    "f": "final", "trzeciemiejsce": "braz", "3miejsce": "braz",
}


def selector(value):
    normalized = unicodedata.normalize("NFKD", value.casefold().replace("ł", "l"))
    token = "".join(char for char in normalized if not (char.isspace() or unicodedata.combining(char)))
    if re.fullmatch(r"(?:runda|r)?[1-5]", token):
        return f"r{token[-1]}"
    return ROUND_ALIASES.get(token, token)


def parse_round_formats(text, maps, default=None):
    """Read distinct stage overrides and validate against the tournament's map pool."""
    formats = {}
    if text is not None and selector(text) not in ("", "-", "domyslne"):
        for entry in text.split(","):
            raw_round, _, raw_bo = entry.partition("=")
            round_key = selector(raw_round)
            series = re.fullmatch(r"(?:bo\s*)?([135])", raw_bo.strip().casefold())
            if round_key not in ROUND_SELECTORS or series is None:
                raise UserError("Ustaw formaty w postaci `r1=BO1,polfinal=BO3,final=BO5,braz=BO3`.")
            if round_key in formats:
                raise UserError("Każdą rundę lub etap podaj tylko raz.")
            formats[round_key] = int(series[1])
    validate_round_formats(maps, default, formats)
    return formats


def match_best_of(tournament, match):
    """Older match rows inherit the format stored on their tournament."""
    return match["best_of"] or tournament["best_of"]


def scheduled_best_of(default, formats, match, final_round):
    if match["kind"] == "bronze":
        return formats.get("braz", default)
    round_no = match["round_no"]
    stage = "final" if round_no == final_round else "polfinal" if round_no == final_round - 1 else None
    return formats.get(stage, formats.get(f"r{round_no}", default))


def other_team(match, winner_id):
    return match["team_b_id"] if winner_id == match["team_a_id"] else match["team_a_id"]


def share_team(first, second):
    teams = (second["team_a_id"], second["team_b_id"])
    return any(first[side] is not None and first[side] in teams for side in ("team_a_id", "team_b_id"))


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
        migrate(db, "tournament_bracket", 3, """
            ALTER TABLE tournament_matches ADD COLUMN best_of INTEGER CHECK(best_of IN (1,3,5));
            ALTER TABLE tournament_matches ADD COLUMN kind TEXT NOT NULL DEFAULT 'main' CHECK(kind IN ('main','bronze'));
            ALTER TABLE tournament_matches ADD COLUMN forfeit_reason TEXT;
            CREATE UNIQUE INDEX tournament_one_bronze ON tournament_matches(tournament_id) WHERE kind='bronze';
        """)
        migrate(db, "tournament_bracket", 4, f"""
            DROP INDEX tournament_one_active;
            CREATE TRIGGER tournament_active_match_insert BEFORE INSERT ON tournament_matches
            WHEN NEW.status IN ('veto','live')
            BEGIN
                {ACTIVE_MATCH_CONSTRAINT}
            END;
            CREATE TRIGGER tournament_active_match_update
            BEFORE UPDATE OF tournament_id, status, team_a_id, team_b_id ON tournament_matches
            WHEN NEW.status IN ('veto','live')
            BEGIN
                {ACTIVE_MATCH_CONSTRAINT}
            END;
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

    def active(self, tournament_id):
        return self.db.execute(
            """SELECT * FROM tournament_matches WHERE tournament_id=? AND status IN ('veto','live')
               ORDER BY started_at,id""", (tournament_id,),
        ).fetchall()

    def check_start_capacity(self, match):
        active = self.active(match["tournament_id"])
        if len(active) >= MAX_ACTIVE_MATCHES:
            raise UserError("W turnieju trwają już dwa mecze. Zakończ jeden, aby otworzyć kolejny.")
        if any(share_team(match, current) for current in active):
            raise UserError("Jedna z drużyn tego meczu gra już w innym spotkaniu.")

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
            games_in_slot = 0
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
                    games_in_slot += 1
                    if games_in_slot == MAX_ACTIVE_MATCHES:
                        scheduled += tournament["match_interval"]
                        games_in_slot = 0
            if games_in_slot:
                scheduled += tournament["match_interval"]
            previous = current
            round_no += 1
            matches_in_round //= 2
        return self.reconfigure(tournament)

    def reconfigure(self, tournament):
        tournament_id = tournament["id"]
        rows = self.matches(tournament_id)
        if not rows:
            return rows
        if any(row["status"] in ("veto", "live", "finished") for row in rows):
            raise UserError("Format zmienisz przed rozpoczęciem pierwszego meczu.")
        main = [row for row in rows if row["kind"] == "main"]
        final = main[-1]
        entrants = sum(bool(row["team_a_id"]) + bool(row["team_b_id"]) for row in main if row["round_no"] == 1)
        bronze = next((row for row in rows if row["kind"] == "bronze"), None)
        self.update_bronze(tournament, final, bronze, enabled=bool(tournament["third_place"] and entrants >= 4))
        formats = json.loads(tournament["round_formats_json"])
        for match in self.matches(tournament_id):
            best_of = scheduled_best_of(tournament["best_of"], formats, match, final["round_no"])
            self.db.execute("UPDATE tournament_matches SET best_of=?, revision=revision+1 WHERE id=? AND best_of IS NOT ?",
                            (best_of, match["id"], best_of))
        return self.matches(tournament_id)

    def update_bronze(self, tournament, final, bronze, *, enabled):
        if enabled and bronze is None:
            self.db.execute(
                """INSERT INTO tournament_matches
                   (tournament_id,round_no,slot,source_a_id,source_b_id,status,scheduled_at,kind)
                   VALUES (?,?,2,?,?,'waiting',?,'bronze')""",
                (tournament["id"], final["round_no"], final["source_a_id"], final["source_b_id"],
                 final["scheduled_at"]),
            )
        elif not enabled and bronze is not None:
            if final["scheduled_at"] - bronze["scheduled_at"] == tournament["match_interval"]:
                self.db.execute("UPDATE tournament_matches SET scheduled_at=?,revision=revision+1 WHERE id=?",
                                (bronze["scheduled_at"], final["id"]))
            self.db.execute("DELETE FROM tournament_matches WHERE id=?", (bronze["id"],))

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

    def shift_schedule(self, tournament_id, delta, *, now):
        if not delta:
            return []
        matches = self.db.execute("""SELECT id,scheduled_at FROM tournament_matches
            WHERE tournament_id=? AND status IN ('waiting','ready') AND scheduled_at IS NOT NULL
            ORDER BY scheduled_at,id""", (tournament_id,)).fetchall()
        if matches and matches[0]["scheduled_at"] + delta < now:
            raise UserError("Po przesunięciu turnieju jeden z meczów wypadłby w przeszłości. Wybierz późniejszy start.")
        self.db.executemany("""UPDATE tournament_matches SET scheduled_at=scheduled_at+?,revision=revision+1
            WHERE id=?""", ((delta, match["id"]) for match in matches))
        return [match["id"] for match in matches]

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
               WHERE tournament_id=? AND round_no=2 AND kind='main'""",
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
               WHERE tournament_id=? AND round_no=2 AND kind='main'""",
            (tournament_id,),
        )
        self.db.execute(
            """UPDATE tournament_matches SET status='ready' WHERE tournament_id=? AND round_no=2 AND kind='main'
               AND team_a_id IS NOT NULL AND team_b_id IS NOT NULL""",
            (tournament_id,),
        )

    def advance(self, match, winner_team_id):
        return self.finish(match, winner_team_id)

    def forfeit(self, match, winner_team_id, reason):
        reason = reason.strip()
        if not 1 <= len(reason) <= 300:
            raise UserError("Podaj powód walkowera o długości od 1 do 300 znaków.")
        current = self.get(match["tournament_id"], match["id"])
        if any(active["id"] != current["id"] and share_team(current, active)
               for active in self.active(current["tournament_id"])):
            raise UserError("Jedna z drużyn tego meczu gra już w innym spotkaniu.")
        return self.finish(match, winner_team_id, reason=reason)

    def finish(self, match, winner_team_id, *, reason=None):
        tournament_id, match_id = match["tournament_id"], match["id"]
        match = self.get(tournament_id, match_id)
        updated = self.db.execute(
            """UPDATE tournament_matches SET status='finished',winner_id=?,finished_at=?,forfeit_reason=?,
                 revision=revision+1,dirty=(started_at IS NOT NULL)
               WHERE tournament_id=? AND id=? AND team_a_id IS NOT NULL AND team_b_id IS NOT NULL
                 AND (status='live' OR (? IS NOT NULL AND status IN ('ready','veto')))
                 AND ? IN (team_a_id,team_b_id)""",
            (winner_team_id, int(time.time()), reason, tournament_id, match_id, reason, winner_team_id),
        )
        if not updated.rowcount:
            raise UserError("Mecz nie jest gotowy do rozstrzygnięcia lub zwycięzca w nim nie gra.")
        successors = self.db.execute(
            """SELECT * FROM tournament_matches WHERE tournament_id=? AND (source_a_id=? OR source_b_id=?)""",
            (tournament_id, match_id, match_id),
        ).fetchall()
        for successor in successors:
            entrant = other_team(match, winner_team_id) if successor["kind"] == "bronze" else winner_team_id
            team_a = entrant if match_id == successor["source_a_id"] else successor["team_a_id"]
            team_b = entrant if match_id == successor["source_b_id"] else successor["team_b_id"]
            self.db.execute(
                """UPDATE tournament_matches SET team_a_id=?,team_b_id=?,status=?,revision=revision+1 WHERE id=?""",
                (team_a, team_b, "ready" if team_a is not None and team_b is not None else "waiting", successor["id"]),
            )
        if successors:
            return None
        pending_bronze = self.db.execute(
            "SELECT 1 FROM tournament_matches WHERE tournament_id=? AND kind='bronze' AND status<>'finished'",
            (tournament_id,),
        ).fetchone()
        return None if pending_bronze else self.placements(tournament_id)[0]

    def placements(self, tournament_id):
        final = self.db.execute(
            """SELECT * FROM tournament_matches WHERE tournament_id=? AND kind='main'
               ORDER BY round_no DESC LIMIT 1""", (tournament_id,),
        ).fetchone()
        bronze = self.db.execute(
            "SELECT winner_id FROM tournament_matches WHERE tournament_id=? AND kind='bronze' AND status='finished'",
            (tournament_id,),
        ).fetchone()
        champion = final["winner_id"] if final is not None and final["status"] == "finished" else None
        return (champion, other_team(final, champion) if champion is not None else None,
                bronze["winner_id"] if bronze else None)
