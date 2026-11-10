"""Durable warning/minus/plus counters and exactly-once rank moves."""
import json
import time

from utils.common import UserError, migrate


def positive_id(value):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise UserError("Nieprawidłowy identyfikator członka lub rangi.")
    return value


class DisciplineStore:
    def __init__(self, db):
        self.db = db
        migrate(db, "discipline", 1, """
            CREATE TABLE discipline_settings (
                guild_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0,
                config_json TEXT NOT NULL
            );
            CREATE TABLE discipline_members (
                guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                warns INTEGER NOT NULL DEFAULT 0,minuses INTEGER NOT NULL DEFAULT 0,
                pluses INTEGER NOT NULL DEFAULT 0,version INTEGER NOT NULL DEFAULT 0,
                dirty INTEGER NOT NULL DEFAULT 1,last_error TEXT NOT NULL DEFAULT '',
                next_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(guild_id,user_id)
            );
            CREATE TABLE discipline_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                event_key TEXT NOT NULL,kind TEXT NOT NULL,reason TEXT NOT NULL,actor_id INTEGER NOT NULL,
                outcome TEXT NOT NULL,state_json TEXT NOT NULL,version INTEGER NOT NULL,
                role_status TEXT NOT NULL DEFAULT 'pending',error TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL,
                UNIQUE(guild_id,event_key)
            );
            CREATE TABLE discipline_moves (
                id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                event_id INTEGER NOT NULL UNIQUE,direction INTEGER NOT NULL,
                old_role_id INTEGER,target_role_id INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',error TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX discipline_jobs ON discipline_members(dirty,next_at);
            CREATE INDEX discipline_move_owner ON discipline_moves(guild_id,user_id,id);
        """)

    def settings(self, guild_id):
        row = self.db.execute("SELECT * FROM discipline_settings WHERE guild_id=?", (guild_id,)).fetchone()
        config = {"warn_roles": [], "minus_roles": [], "plus_roles": [], "rank_roles": [], "retired_roles": []}
        if row:
            config.update(json.loads(row["config_json"]))
        return {"guild_id": guild_id, "enabled": bool(row and row["enabled"]), **config}

    def configure(self, guild_id, *, warn_roles, minus_roles, plus_roles, rank_roles, enabled=True):
        positive_id(guild_id)
        arrays = dict(warn_roles=list(warn_roles), minus_roles=list(minus_roles), plus_roles=list(plus_roles), rank_roles=list(rank_roles))
        for key, ids in arrays.items():
            valid_length = len(ids) == 2 if key != "rank_roles" else 2 <= len(ids) <= 25
            if enabled and not valid_length:
                raise UserError("Wybierz po dwie rangi warnów, minusów i plusów oraz od 2 do 25 rang drabinki.")
            for value in ids:
                positive_id(value)
        combined = sum(arrays.values(), [])
        if len(combined) != len(set(combined)):
            raise UserError("Rangi ostrzeżeń, ocen i drabinki muszą być różne.")
        old = self.settings(guild_id)
        retired = set(old["retired_roles"])
        retired.update(sum((old[key] for key in ("warn_roles", "minus_roles", "plus_roles")), []))
        retired.difference_update(combined)
        arrays["retired_roles"] = sorted(retired)
        with self.db:
            self.db.execute("""INSERT INTO discipline_settings VALUES (?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET enabled=excluded.enabled,config_json=excluded.config_json""",
                (guild_id, int(bool(enabled)), json.dumps(arrays)))
            self.db.execute("UPDATE discipline_members SET dirty=1,next_at=0 WHERE guild_id=?", (guild_id,))
            # Saving even the same configuration resumes unplanned moves after
            # an administrator assigned the member a missing ladder role.
            # Already planned targets are never silently changed.
            self.db.execute("UPDATE discipline_moves SET status='pending',error='' WHERE guild_id=? AND status='blocked' AND target_role_id IS NULL", (guild_id,))
        return self.settings(guild_id)

    def state(self, guild_id, user_id):
        row = self.db.execute("SELECT * FROM discipline_members WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchone()
        return dict(row) if row else {"guild_id": guild_id, "user_id": user_id, "warns": 0, "minuses": 0, "pluses": 0,
                                      "version": 0, "dirty": 0, "last_error": "", "next_at": 0}

    def event(self, guild_id, event_key):
        row = self.db.execute("SELECT * FROM discipline_events WHERE guild_id=? AND event_key=?", (guild_id, str(event_key))).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["state"] = json.loads(data.pop("state_json"))
        data["role_applied"] = data["role_status"] == "applied"
        data["boundary"] = data["role_status"] == "boundary"
        return data

    def record(self, guild_id, user_id, event_key, kind, reason, actor_id, *, now=None):
        for value in (guild_id, user_id, actor_id):
            positive_id(value)
        if kind not in {"warn", "minus", "plus"} or not isinstance(event_key, str) or not 1 <= len(event_key) <= 160:
            raise UserError("Nieprawidłowa operacja ostrzeżenia lub oceny.")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
            raise UserError("Podaj powód od 1 do 500 znaków.")
        reason = reason.strip()
        if self.db.in_transaction:
            raise RuntimeError("Transakcja kar nie może być zagnieżdżona.")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            previous = self.event(guild_id, event_key)
            if previous:
                if (previous["user_id"], previous["kind"], previous["reason"], previous["actor_id"]) != (user_id, kind, reason, actor_id):
                    raise UserError("Ten identyfikator został już użyty do innej kary lub oceny.")
                self.db.commit()
                return previous
            if not self.settings(guild_id)["enabled"]:
                raise UserError("Najpierw skonfiguruj rangi warnów, ocen i drabinkę przez `/config odczyt`.")
            state = self.state(guild_id, user_id)
            outcome, direction = kind, 0
            if kind == "warn":
                state["warns"] += 1
                if state["warns"] == 3:
                    state["warns"] = 0
                    state["minuses"] += 1
                    outcome = "minus"
            elif kind == "minus":
                state["minuses"] += 1
            elif state["minuses"]:
                state["minuses"] -= 1
                outcome = "minus_removed"
            else:
                state["pluses"] += 1
            if state["minuses"] == 3:
                state["minuses"], outcome, direction = 0, "degrade", 1
            elif state["pluses"] == 3:
                state["pluses"], outcome, direction = 0, "promote", -1
            state["version"] += 1
            state = {key: state[key] for key in ("warns", "minuses", "pluses", "version")}
            self.db.execute("""INSERT INTO discipline_members(guild_id,user_id,warns,minuses,pluses,version)
                VALUES(?,?,?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET
                warns=excluded.warns,minuses=excluded.minuses,pluses=excluded.pluses,version=excluded.version,dirty=1,next_at=0,last_error=''""",
                (guild_id, user_id, state["warns"], state["minuses"], state["pluses"], state["version"]))
            cursor = self.db.execute("""INSERT INTO discipline_events
                (guild_id,user_id,event_key,kind,reason,actor_id,outcome,state_json,version,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (guild_id, user_id, event_key, kind, reason, actor_id, outcome,
                json.dumps(state), state["version"], int(time.time() if now is None else now)))
            if direction:
                self.db.execute("INSERT INTO discipline_moves(guild_id,user_id,event_id,direction) VALUES(?,?,?,?)",
                                (guild_id, user_id, cursor.lastrowid, direction))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        return self.event(guild_id, event_key)

    def moves(self, guild_id, user_id):
        return [dict(row) for row in self.db.execute("SELECT * FROM discipline_moves WHERE guild_id=? AND user_id=? AND status!='done' ORDER BY id", (guild_id, user_id))]

    def plan(self, move_id, old_role_id, target_role_id):
        with self.db:
            self.db.execute("UPDATE discipline_moves SET old_role_id=?,target_role_id=?,status='planned',error='' WHERE id=? AND target_role_id IS NULL",
                            (old_role_id, target_role_id, move_id))

    def move_done(self, move_id):
        with self.db:
            self.db.execute("UPDATE discipline_moves SET status='done',error='' WHERE id=?", (move_id,))

    def move_boundary(self, move_id, error):
        with self.db:
            self.db.execute("UPDATE discipline_moves SET status='done',error=? WHERE id=?", (str(error)[:500], move_id))
            self.db.execute("UPDATE discipline_events SET role_status='boundary',error=? WHERE id=(SELECT event_id FROM discipline_moves WHERE id=?)",
                            (str(error)[:500], move_id))

    def block_move(self, move_id, error):
        with self.db:
            self.db.execute("UPDATE discipline_moves SET status='blocked',error=? WHERE id=?", (str(error)[:500], move_id))

    def failed(self, guild_id, user_id, error, *, delay=60):
        message = str(error)[:500]
        with self.db:
            self.db.execute("UPDATE discipline_members SET dirty=1,last_error=?,next_at=? WHERE guild_id=? AND user_id=?",
                            (message, int(time.time()) + delay, guild_id, user_id))
            self.db.execute("UPDATE discipline_events SET error=? WHERE guild_id=? AND user_id=? AND role_status='pending'", (message, guild_id, user_id))

    def applied(self, guild_id, user_id, version):
        with self.db:
            self.db.execute("UPDATE discipline_members SET dirty=0,last_error='',next_at=0 WHERE guild_id=? AND user_id=? AND version=?",
                            (guild_id, user_id, version))
            self.db.execute("UPDATE discipline_events SET role_status='applied',error='' WHERE guild_id=? AND user_id=? AND version<=? AND role_status='pending'",
                            (guild_id, user_id, version))

    def skipped(self, guild_id, user_id, reason):
        with self.db:
            self.db.execute("UPDATE discipline_members SET dirty=0,last_error=?,next_at=0 WHERE guild_id=? AND user_id=?", (reason, guild_id, user_id))
            self.db.execute("UPDATE discipline_events SET role_status='skipped',error=? WHERE guild_id=? AND user_id=? AND role_status='pending'", (reason, guild_id, user_id))

    def pending(self):
        return [dict(row) for row in self.db.execute("""SELECT m.* FROM discipline_members m
            JOIN discipline_settings s ON s.guild_id=m.guild_id
            WHERE m.dirty=1 AND m.next_at<=? AND s.enabled=1 ORDER BY m.next_at,m.guild_id,m.user_id LIMIT 25""", (int(time.time()),))]
