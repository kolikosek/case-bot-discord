"""Tournament settings, metadata, and durable publication state."""
import json
import time

from utils.common import UserError, migrate


PUBLIC_PANELS = {"signup": "message_id", "bracket": "bracket_message_id", "draw": "draw_message_id"}


DEFAULT_MAPS = ("Ancient", "Anubis", "Dust II", "Inferno", "Mirage", "Nuke", "Train")
MAX_ACTIVE = 8
ROUND_SELECTORS = frozenset(("r1", "r2", "r3", "r4", "r5", "polfinal", "final", "braz"))
MAX_TOURNAMENT_LEAD = 120 * 86400
SCHEMA = """
CREATE TABLE tournament_settings (
    guild_id INTEGER PRIMARY KEY,
    maps_json TEXT NOT NULL
);
CREATE TABLE tournaments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER UNIQUE,
    bracket_message_id INTEGER UNIQUE,
    owner_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    team_size INTEGER NOT NULL CHECK(team_size BETWEEN 1 AND 5),
    best_of INTEGER NOT NULL CHECK(best_of IN (1,3,5)),
    starts_at INTEGER NOT NULL,
    signup_until INTEGER NOT NULL,
    team_limit INTEGER NOT NULL CHECK(team_limit BETWEEN 2 AND 32),
    match_interval INTEGER NOT NULL CHECK(match_interval BETWEEN 300 AND 10800),
    status TEXT NOT NULL DEFAULT 'signup' CHECK(status IN ('signup','scheduled','running','finished','cancelled')),
    maps_json TEXT NOT NULL,
    auto_next INTEGER NOT NULL DEFAULT 1 CHECK(auto_next IN (0,1)),
    champion_team_id INTEGER,
    cancel_reason TEXT,
    dirty INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 0,
    retry_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX tournament_guild_status ON tournaments(guild_id,status,id);
CREATE INDEX tournament_wakeup ON tournaments(status,signup_until,retry_at);
"""


def parse_maps(value):
    maps = [" ".join(part.split()) for part in value.replace("\n", ",").split(",")]
    if not 1 <= len(maps) <= 15 or any(not name or len(name) > 40 for name in maps):
        raise UserError("Podaj od 1 do 15 nazw map po przecinku. Każda nazwa może mieć do 40 znaków.")
    if len({name.casefold() for name in maps}) != len(maps):
        raise UserError("Każda mapa może wystąpić na liście tylko raz.")
    return maps


def validate_round_formats(maps, default, overrides):
    if set(overrides) - ROUND_SELECTORS:
        raise UserError("Wybierz rundę od r1 do r5, półfinał, finał lub brąz.")
    formats = (*overrides.values(), default) if default is not None else tuple(overrides.values())
    if any(best_of not in (1, 3, 5) for best_of in formats):
        raise UserError("Dostępne formaty to BO1, BO3 i BO5.")
    required = max(formats, default=0)
    if len(maps) < required:
        raise UserError(f"BO{required} wymaga co najmniej {required} map. Sprawdź pulę map turnieju.")


def tournament_name(name):
    name = name.strip()
    if not name or len(name) > 80:
        raise UserError("Podaj nazwę turnieju do 80 znaków.")
    return name


def tournament_description(description):
    description = description.strip()
    if len(description) > 400:
        raise UserError("Opis turnieju może mieć do 400 znaków.")
    return description


class TournamentStore:
    def __init__(self, db, clock=time.time):
        self.db = db
        self.clock = clock
        migrate(db, "tournaments", 1, SCHEMA)
        migrate(db, "tournaments", 2, """
            ALTER TABLE tournaments ADD COLUMN round_formats_json TEXT NOT NULL DEFAULT '{}';
            ALTER TABLE tournaments ADD COLUMN third_place INTEGER NOT NULL DEFAULT 0 CHECK(third_place IN (0,1));
        """)
        migrate(db, "tournaments", 3, """
            ALTER TABLE tournaments ADD COLUMN description TEXT NOT NULL DEFAULT '' CHECK(length(description)<=400);
            UPDATE tournaments SET dirty=1,retry_at=0,revision=revision+1
                WHERE status IN ('signup','scheduled','running');
        """)
        migrate(db, "tournaments", 4, """
            ALTER TABLE tournaments ADD COLUMN draw_status TEXT NOT NULL DEFAULT ''
                CHECK (draw_status IN ('','pending','done'));
            ALTER TABLE tournaments ADD COLUMN draw_message_id INTEGER;
            ALTER TABLE tournaments ADD COLUMN draw_actor_id INTEGER;
            ALTER TABLE tournaments ADD COLUMN draw_byes_json TEXT NOT NULL DEFAULT '[]';
            ALTER TABLE tournaments ADD COLUMN draw_needs_sync INTEGER NOT NULL DEFAULT 0;
            CREATE UNIQUE INDEX tournament_draw_message ON tournaments(draw_message_id) WHERE draw_message_id IS NOT NULL;
        """)

    def now(self):
        return int(self.clock())

    def get(self, guild_id, tournament_id):
        row = self.db.execute("SELECT * FROM tournaments WHERE guild_id=? AND id=?",
                              (guild_id, tournament_id)).fetchone()
        if row is None:
            raise UserError("Nie znaleziono turnieju o tym numerze na tym serwerze.")
        return row

    def by_id(self, tournament_id):
        return self.db.execute("SELECT * FROM tournaments WHERE id=?", (tournament_id,)).fetchone()

    def from_message(self, guild_id, message_id):
        row = self.db.execute(
            "SELECT * FROM tournaments WHERE guild_id=? AND (message_id=? OR bracket_message_id=?)",
            (guild_id, message_id, message_id),
        ).fetchone()
        if row is None:
            raise UserError("Ta karta turnieju jest niedostępna.")
        return row

    def from_draw_message(self, guild_id, message_id):
        row = self.db.execute("SELECT * FROM tournaments WHERE guild_id=? AND draw_message_id=?",
                              (guild_id, message_id)).fetchone()
        if row is None:
            raise UserError("Otwórz aktualną wiadomość z losowaniem.")
        return row

    def maps(self, guild_id):
        row = self.db.execute("SELECT maps_json FROM tournament_settings WHERE guild_id=?", (guild_id,)).fetchone()
        return json.loads(row["maps_json"]) if row else list(DEFAULT_MAPS)

    def set_maps(self, guild_id, maps):
        with self.db:
            self.db.execute("""INSERT INTO tournament_settings VALUES (?,?)
                ON CONFLICT(guild_id) DO UPDATE SET maps_json=excluded.maps_json""",
                            (guild_id, json.dumps(maps, ensure_ascii=False)))

    def create(self, guild_id, channel_id, owner_id, name, team_size, best_of, starts_at,
               signup_until, team_limit, match_interval, auto_next, *, round_formats=None, third_place=False,
               description=""):
        name = tournament_name(name)
        description = tournament_description(description)
        now = self.now()
        if not now + 60 <= signup_until <= starts_at <= now + MAX_TOURNAMENT_LEAD:
            raise UserError("Wybierz przyszły start do 120 dni. Zapisy muszą kończyć się od minuty od teraz do startu turnieju.")
        maps = self.maps(guild_id)
        round_formats = {} if round_formats is None else round_formats
        validate_round_formats(maps, best_of, round_formats)
        with self.db:
            count = self.db.execute("""SELECT count(*) FROM tournaments
                WHERE guild_id=? AND status IN ('signup','scheduled','running')""", (guild_id,)).fetchone()[0]
            if count >= MAX_ACTIVE:
                raise UserError(f"Na tym serwerze może być do {MAX_ACTIVE} aktywnych turniejów.")
            cursor = self.db.execute("""INSERT INTO tournaments
                (guild_id,channel_id,owner_id,name,team_size,best_of,starts_at,signup_until,
                 team_limit,match_interval,maps_json,auto_next,created_at,round_formats_json,third_place,description)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (guild_id, channel_id, owner_id, name, team_size, best_of, starts_at, signup_until,
                 team_limit, match_interval, json.dumps(maps, ensure_ascii=False), auto_next, now,
                 json.dumps(round_formats), third_place, description))
        return self.by_id(cursor.lastrowid)

    def edit(self, tournament, *, name=None, description=None, starts_at=None, signup_until=None, team_limit=None):
        status = tournament["status"]
        if status not in ("signup", "scheduled", "running"):
            raise UserError("Edytować można aktywne turnieje.")
        values = {
            "name": tournament["name"] if name is None else tournament_name(name),
            "description": tournament["description"] if description is None else tournament_description(description),
            "starts_at": tournament["starts_at"] if starts_at is None else starts_at,
            "signup_until": tournament["signup_until"] if signup_until is None else signup_until,
            "team_limit": tournament["team_limit"] if team_limit is None else team_limit,
        }
        changed = {key for key, value in values.items() if value != tournament[key]}
        if not changed:
            return tournament
        now = self.now()
        if "starts_at" in changed:
            if status not in ("signup", "scheduled"):
                raise UserError("Czas rozpoczęcia turnieju można przesunąć przed pierwszym meczem.")
            if not now + 60 <= values["starts_at"] <= now + MAX_TOURNAMENT_LEAD:
                raise UserError("Ustaw rozpoczęcie od minuty do 120 dni od teraz.")
        if changed & {"signup_until", "team_limit"} and status != "signup":
            raise UserError("Termin i limit zapisów zmienisz, gdy zapisy są otwarte.")
        if "signup_until" in changed and values["signup_until"] < now + 60:
            raise UserError("Termin zapisów ustaw co najmniej minutę od teraz.")
        if changed & {"starts_at", "signup_until"} and values["signup_until"] > values["starts_at"]:
            raise UserError("Zapisy muszą kończyć się najpóźniej w godzinie startu turnieju.")
        if "team_limit" in changed:
            if not 2 <= values["team_limit"] <= 32:
                raise UserError("Limit wynosi od 2 do 32 drużyn.")
            registered = self.db.execute("SELECT count(*) FROM tournament_teams WHERE tournament_id=?",
                                         (tournament["id"],)).fetchone()[0]
            if values["team_limit"] < registered:
                raise UserError(f"W turnieju zapisano już {registered} drużyn. Ustaw co najmniej taki limit.")
        self.db.execute("""UPDATE tournaments SET name=:name,description=:description,starts_at=:starts_at,
            signup_until=:signup_until,team_limit=:team_limit,dirty=1,retry_at=0,revision=revision+1,
            draw_needs_sync=CASE WHEN draw_status!='' AND name!=:name THEN 1 ELSE draw_needs_sync END
            WHERE id=:id""", {**values, "id": tournament["id"]})
        return self.by_id(tournament["id"])

    def set_format(self, tournament_id, best_of, round_formats, third_place, *, maps=None):
        tournament = self.by_id(tournament_id)
        if tournament is None or tournament["status"] not in ("signup", "scheduled"):
            raise UserError("Format zmienisz przed rozpoczęciem pierwszego meczu.")
        maps = json.loads(tournament["maps_json"]) if maps is None else parse_maps(",".join(maps))
        validate_round_formats(maps, best_of, round_formats)
        self.db.execute("""UPDATE tournaments SET best_of=?,round_formats_json=?,third_place=?,maps_json=?,
            dirty=1,retry_at=0,revision=revision+1 WHERE id=?""",
            (best_of, json.dumps(round_formats), third_place, json.dumps(maps, ensure_ascii=False), tournament_id))
        return self.by_id(tournament_id)

    def recent(self, guild_id):
        return self.db.execute("""SELECT * FROM tournaments WHERE guild_id=?
            ORDER BY (status IN ('signup','scheduled','running')) DESC,id DESC LIMIT 15""", (guild_id,)).fetchall()

    def active(self):
        return self.db.execute("""SELECT * FROM tournaments WHERE status IN ('signup','scheduled','running')
            OR (dirty=1 AND retry_at<=?) ORDER BY id""", (self.now(),)).fetchall()

    def update_state(self, tournament_id, status, *, reason=None):
        self.db.execute("""UPDATE tournaments SET status=?,cancel_reason=?,dirty=1,retry_at=0,revision=revision+1,
            draw_needs_sync=CASE WHEN ?='cancelled' AND draw_message_id IS NOT NULL THEN 1 ELSE draw_needs_sync END
            WHERE id=?""", (status, reason, status, tournament_id))

    def request_draw(self, tournament_id):
        self.db.execute("UPDATE tournaments SET draw_status='pending',draw_needs_sync=1 WHERE id=?", (tournament_id,))

    def complete_draw(self, tournament_id, actor_id, byes):
        self.db.execute("""UPDATE tournaments SET draw_status='done',draw_actor_id=?,draw_byes_json=?,draw_needs_sync=1,
            dirty=1,retry_at=0,revision=revision+1 WHERE id=?""", (actor_id, json.dumps(byes), tournament_id))

    def touch(self, tournament_id):
        with self.db:
            self.db.execute("UPDATE tournaments SET dirty=1,retry_at=0,revision=revision+1 WHERE id=?", (tournament_id,))

    def panel(self, tournament_id, *, kind, message_id):
        column = PUBLIC_PANELS[kind]
        with self.db:
            self.db.execute(f"UPDATE tournaments SET {column}=? WHERE id=?", (message_id, tournament_id))
            if kind == "bracket":
                self.db.execute("UPDATE tournaments SET draw_needs_sync=1 WHERE id=? AND draw_status='done'", (tournament_id,))

    def draw_synced(self, tournament_id, revision):
        with self.db:
            self.db.execute("UPDATE tournaments SET draw_needs_sync=0 WHERE id=? AND revision=?", (tournament_id, revision))

    def sync_result(self, tournament_id, revision, *, retry=False):
        with self.db:
            self.db.execute("UPDATE tournaments SET dirty=?, retry_at=? WHERE id=? AND revision=?",
                            (int(retry), self.now() + 90 if retry else 0, tournament_id, revision))

    def auto_next(self, tournament_id, enabled):
        with self.db:
            self.db.execute("UPDATE tournaments SET auto_next=? WHERE id=?", (enabled, tournament_id))
