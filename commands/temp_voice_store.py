"""Persistent settings and owned temporary voice rooms."""
import json
import secrets
import sqlite3
import time

from utils.common import UserError, migrate


SCHEMA = """
CREATE TABLE temp_voice_settings (
 guild_id INTEGER PRIMARY KEY, hub_id INTEGER, category_id INTEGER,
 enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
 user_limit INTEGER NOT NULL DEFAULT 0 CHECK(user_limit BETWEEN 0 AND 99),
 private INTEGER NOT NULL DEFAULT 0 CHECK(private IN (0,1))
);
CREATE TABLE temp_voice_rooms (
 id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
 owner_id INTEGER NOT NULL, channel_id INTEGER UNIQUE, panel_id INTEGER,
 category_id INTEGER, status TEXT NOT NULL CHECK(status IN ('creating','active','deleting')),
 expected_name TEXT NOT NULL, name TEXT NOT NULL, nonce TEXT NOT NULL,
 user_limit INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 0,
 hidden INTEGER NOT NULL DEFAULT 0, baseline_json TEXT NOT NULL, access_json TEXT NOT NULL DEFAULT '{}',
 created_at REAL NOT NULL, changed_at REAL NOT NULL,
 UNIQUE(guild_id,owner_id)
);
CREATE TABLE temp_voice_cooldowns (
 guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,next_at REAL NOT NULL,
 PRIMARY KEY(guild_id,user_id)
);
"""


class TempVoiceStore:
    def __init__(self, db):
        self.db = db
        migrate(db, "temp_voice", 1, SCHEMA)

    @staticmethod
    def unpack(row):
        if row is None:
            return None
        value = dict(row)
        value["baseline"] = json.loads(value.pop("baseline_json"))
        value["access"] = json.loads(value.pop("access_json"))
        value["locked"], value["hidden"] = bool(value["locked"]), bool(value["hidden"])
        return value

    def settings(self, guild_id):
        row = self.db.execute("SELECT * FROM temp_voice_settings WHERE guild_id=?", (guild_id,)).fetchone()
        value = dict(row) if row else {"guild_id": guild_id, "hub_id": None, "category_id": None,
                                      "enabled": False, "user_limit": 0, "private": False}
        value["enabled"], value["private"] = bool(value["enabled"]), bool(value["private"])
        return value

    def configure(self, guild_id, hub_id=None, category_id=None, enabled=True, limit=0, private=False):
        if type(limit) is not int or not 0 <= limit <= 99:
            raise UserError("Limit osób musi mieć wartość od 0 do 99. Zero oznacza brak limitu.")
        if enabled and not hub_id:
            raise UserError("Najpierw wybierz kanał głosowy do tworzenia pokoi.")
        with self.db:
            self.db.execute("""INSERT INTO temp_voice_settings VALUES (?,?,?,?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET hub_id=excluded.hub_id,category_id=excluded.category_id,
                enabled=excluded.enabled,user_limit=excluded.user_limit,private=excluded.private""",
                (guild_id, hub_id, category_id, int(bool(enabled)), limit, int(bool(private))))
        return self.settings(guild_id)

    def get(self, room_id):
        return self.unpack(self.db.execute("SELECT * FROM temp_voice_rooms WHERE id=?", (room_id,)).fetchone())

    def room(self, channel_id):
        return self.unpack(self.db.execute("SELECT * FROM temp_voice_rooms WHERE channel_id=?", (channel_id,)).fetchone())

    by_channel = room

    def by_owner(self, guild_id, owner_id):
        return self.unpack(self.db.execute("SELECT * FROM temp_voice_rooms WHERE guild_id=? AND owner_id=?",
                                           (guild_id, owner_id)).fetchone())

    def rooms(self, guild_id=None):
        sql = "SELECT * FROM temp_voice_rooms"
        args = ()
        if guild_id is not None:
            sql += " WHERE guild_id=?"
            args = (guild_id,)
        return [self.unpack(row) for row in self.db.execute(sql + " ORDER BY id", args)]

    def reserve(self, guild_id, owner_id, category_id, name, baseline, *, limit=0, private=False, now=None):
        now = time.time() if now is None else now
        nonce = secrets.token_hex(3)
        expected_name = f"🔊 {name[:72]} · {nonce}"
        with self.db:
            current = self.by_owner(guild_id, owner_id)
            if current:
                return current
            cooldown = self.db.execute("SELECT next_at FROM temp_voice_cooldowns WHERE guild_id=? AND user_id=?",
                                       (guild_id, owner_id)).fetchone()
            if cooldown and cooldown[0] > now:
                raise UserError(f"Kolejny pokój możesz utworzyć <t:{int(cooldown[0])}:R>.")
            if self.db.execute("SELECT COUNT(*) FROM temp_voice_rooms WHERE guild_id=?", (guild_id,)).fetchone()[0] >= 25:
                raise UserError("Na tym serwerze działa już 25 tymczasowych pokoi. Spróbuj za chwilę.")
            try:
                cursor = self.db.execute("""INSERT INTO temp_voice_rooms
                    (guild_id,owner_id,category_id,status,expected_name,name,nonce,user_limit,locked,baseline_json,created_at,changed_at)
                    VALUES (?,?,?,'creating',?,?,?,?,?,?,?,?)""",
                    (guild_id, owner_id, category_id, expected_name, expected_name, nonce, limit,
                     int(bool(private)), json.dumps(baseline), now, now))
            except sqlite3.IntegrityError:
                current = self.by_owner(guild_id, owner_id)
                if current:
                    return current
                raise
        return self.get(cursor.lastrowid)

    def update(self, room_id, **changes):
        allowed = {"owner_id", "channel_id", "panel_id", "category_id", "status", "name", "user_limit", "locked", "hidden", "access"}
        if not changes or set(changes) - allowed:
            raise ValueError("Nieprawidłowa zmiana pokoju.")
        if "access" in changes:
            changes["access_json"] = json.dumps(changes.pop("access"), sort_keys=True)
        values = dict(changes, changed_at=time.time())
        with self.db:
            self.db.execute("UPDATE temp_voice_rooms SET " + ",".join(f"{key}=?" for key in values) + " WHERE id=?",
                            (*values.values(), room_id))
        return self.get(room_id)

    def activate(self, room_id, channel_id):
        room = self.update(room_id, channel_id=channel_id, status="active")
        with self.db:
            self.db.execute("""INSERT INTO temp_voice_cooldowns VALUES (?,?,?)
                ON CONFLICT(guild_id,user_id) DO UPDATE SET next_at=excluded.next_at""",
                (room["guild_id"], room["owner_id"], time.time() + 30))
        return room

    def set_panel(self, channel_id, panel_id):
        room = self.room(channel_id)
        return self.update(room["id"], panel_id=panel_id) if room else None

    record_panel = set_panel

    def remove(self, room_id):
        with self.db:
            self.db.execute("DELETE FROM temp_voice_rooms WHERE id=?", (room_id,))
