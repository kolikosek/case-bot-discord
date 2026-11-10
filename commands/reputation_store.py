"""Durable administrative reputation entries and their publication outbox."""
import json
import time

from utils.common import UserError, migrate


MAX_ATTEMPTS = 8
SCHEMA = """
CREATE TABLE reputation_settings (
 guild_id INTEGER PRIMARY KEY, channel_id INTEGER,
 enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1))
);
CREATE TABLE reputation_posts (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 guild_id INTEGER NOT NULL, request_id TEXT NOT NULL,
 user_id INTEGER NOT NULL, actor_id INTEGER NOT NULL,
 target_name TEXT NOT NULL, actor_name TEXT NOT NULL,
 delta INTEGER NOT NULL CHECK(delta IN (-1,1)), reason TEXT NOT NULL,
 plus_total INTEGER NOT NULL, minus_total INTEGER NOT NULL,
 channel_id INTEGER NOT NULL, message_id INTEGER, created_at INTEGER NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at INTEGER NOT NULL DEFAULT 0,
 last_error TEXT,
 UNIQUE(guild_id,request_id)
);
CREATE INDEX reputation_owner ON reputation_posts(guild_id,user_id,id);
CREATE INDEX reputation_pending ON reputation_posts(message_id,next_attempt_at,id);
"""


def positive_id(value):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise UserError("Nieprawidłowy identyfikator serwera lub członka.")
    return value


class ReputationStore:
    def __init__(self, db):
        self.db = db
        migrate(db, "reputation", 1, SCHEMA)
        migrate(db, "reputation", 2, """
            ALTER TABLE reputation_posts ADD COLUMN role_sync_state TEXT NOT NULL DEFAULT 'legacy';
            ALTER TABLE reputation_posts ADD COLUMN role_result TEXT;
            ALTER TABLE reputation_posts ADD COLUMN role_error TEXT;
            CREATE INDEX reputation_role_pending ON reputation_posts(role_sync_state,id);
        """)

    def settings(self, guild_id):
        row = self.db.execute("SELECT * FROM reputation_settings WHERE guild_id=?", (guild_id,)).fetchone()
        result = dict(row) if row else {"guild_id": guild_id, "channel_id": None, "enabled": False}
        result["enabled"] = bool(result["enabled"])
        return result

    def configure(self, guild_id, channel_id, enabled):
        positive_id(guild_id)
        if channel_id is not None:
            positive_id(channel_id)
        if enabled and channel_id is None:
            raise UserError("Najpierw wybierz kanał ocen przez `/config oceny`.")
        with self.db:
            self.db.execute("""INSERT INTO reputation_settings VALUES (?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id,enabled=excluded.enabled""",
                (guild_id, channel_id, int(bool(enabled))))
            if enabled:
                # New unpublished entries follow the administrator's configured channel.
                self.db.execute("""UPDATE reputation_posts SET channel_id=?,attempts=0,next_attempt_at=0,last_error=NULL
                    WHERE guild_id=? AND message_id IS NULL""", (channel_id, guild_id))
        return self.settings(guild_id)

    def disable_channel(self, guild_id, channel_id):
        with self.db:
            self.db.execute("UPDATE reputation_settings SET enabled=0 WHERE guild_id=? AND channel_id=?", (guild_id, channel_id))

    def get(self, guild_id, post_id):
        row = self.db.execute("SELECT * FROM reputation_posts WHERE guild_id=? AND id=?", (guild_id, post_id)).fetchone()
        if row is None:
            raise UserError("Nie znaleziono oceny na tym serwerze.")
        return dict(row)

    def stats(self, guild_id, user_id):
        row = self.db.execute("""SELECT COALESCE(SUM(delta=1),0) plus,COALESCE(SUM(delta=-1),0) minus
            FROM reputation_posts WHERE guild_id=? AND user_id=?""", (guild_id, user_id)).fetchone()
        return {"plus": row["plus"], "minus": row["minus"], "balance": row["plus"] - row["minus"]}

    def reserve(self, guild_id, request_id, user_id, actor_id, delta, reason, target_name, actor_name, *, now=None):
        for value in (guild_id, user_id, actor_id):
            positive_id(value)
        request_id = str(request_id)
        if not 1 <= len(request_id) <= 160 or type(delta) is not int or delta not in {-1, 1}:
            raise UserError("Nieprawidłowy typ oceny lub identyfikator interakcji.")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
            raise UserError("Powód musi zawierać od 1 do 500 znaków.")
        reason = reason.strip()
        if self.db.in_transaction:
            raise RuntimeError("Transakcja ocen nie może być zagnieżdżona.")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            previous = self.db.execute("SELECT * FROM reputation_posts WHERE guild_id=? AND request_id=?", (guild_id, request_id)).fetchone()
            if previous:
                if (previous["user_id"], previous["actor_id"], previous["delta"], previous["reason"]) != (user_id, actor_id, delta, reason):
                    raise UserError("Ta interakcja została już wykorzystana do innej oceny.")
                result = dict(previous)
            else:
                settings = self.settings(guild_id)
                if not settings["enabled"] or not settings["channel_id"]:
                    raise UserError("System ocen jest wyłączony. Ustaw kanał przez `/config oceny`.")
                current = self.stats(guild_id, user_id)
                cursor = self.db.execute("""INSERT INTO reputation_posts
                    (guild_id,request_id,user_id,actor_id,target_name,actor_name,delta,reason,plus_total,minus_total,channel_id,created_at,role_sync_state)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending')""",
                    (guild_id, request_id, user_id, actor_id, str(target_name)[:100], str(actor_name)[:100], delta, reason,
                     current["plus"] + int(delta > 0), current["minus"] + int(delta < 0), settings["channel_id"],
                     int(time.time() if now is None else now)))
                result = self.get(guild_id, cursor.lastrowid)
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise

    def pending(self, *, now=None, limit=25):
        return [dict(row) for row in self.db.execute("""SELECT p.* FROM reputation_posts p
            JOIN reputation_settings s ON s.guild_id=p.guild_id
            WHERE p.message_id IS NULL AND p.attempts<? AND p.next_attempt_at<=? AND s.enabled=1
            ORDER BY p.id LIMIT ?""", (MAX_ATTEMPTS, int(time.time() if now is None else now), min(100, max(1, limit))))]

    def oldest_pending(self, guild_id):
        row = self.db.execute("SELECT MIN(id) id FROM reputation_posts WHERE guild_id=? AND message_id IS NULL", (guild_id,)).fetchone()
        return row["id"]

    def published(self, guild_id, post_id, message_id):
        positive_id(message_id)
        with self.db:
            self.db.execute("""UPDATE reputation_posts SET message_id=?,next_attempt_at=0,last_error=NULL
                WHERE guild_id=? AND id=? AND message_id IS NULL""", (message_id, guild_id, post_id))
        return self.get(guild_id, post_id)

    def attempted(self, guild_id, post_id):
        # Saved before send: a crash afterwards must search the channel first.
        with self.db:
            self.db.execute("UPDATE reputation_posts SET attempts=attempts+1 WHERE guild_id=? AND id=? AND message_id IS NULL", (guild_id, post_id))
        return self.get(guild_id, post_id)

    def failed(self, guild_id, post_id, kind, *, now=None):
        row = self.get(guild_id, post_id)
        delay = min(3600, 30 * 2**min(row["attempts"], 7))
        with self.db:
            self.db.execute("UPDATE reputation_posts SET next_attempt_at=?,last_error=? WHERE guild_id=? AND id=? AND message_id IS NULL",
                            (int(time.time() if now is None else now) + delay, str(kind)[:40], guild_id, post_id))

    def queue_counts(self, guild_id):
        row = self.db.execute("""SELECT COUNT(*) pending,COALESCE(SUM(attempts>=?),0) paused
            FROM reputation_posts WHERE guild_id=? AND message_id IS NULL""", (MAX_ATTEMPTS, guild_id)).fetchone()
        return dict(row)

    def role_pending(self, guild_id, limit=25):
        return [dict(row) for row in self.db.execute("SELECT * FROM reputation_posts WHERE guild_id=? AND role_sync_state='pending' ORDER BY id LIMIT ?",
                                                   (guild_id, max(1, min(100, limit))))]

    def roles_recorded(self, guild_id, post_id, result):
        with self.db:
            self.db.execute("UPDATE reputation_posts SET role_sync_state='applied',role_result=?,role_error=NULL WHERE guild_id=? AND id=?",
                            (json.dumps(result, ensure_ascii=False), guild_id, post_id))

    def role_failed(self, guild_id, post_id, error):
        with self.db:
            self.db.execute("UPDATE reputation_posts SET role_error=? WHERE guild_id=? AND id=? AND role_sync_state='pending'",
                            (type(error).__name__, guild_id, post_id))
