import json
import sqlite3
import time
import uuid
from contextlib import contextmanager

from utils.common import UserError, migrate


SCHEMA = """
CREATE TABLE ticket_categories (
    guild_id INTEGER NOT NULL,
    cat_key TEXT NOT NULL,
    label TEXT NOT NULL,
    role_id INTEGER NOT NULL,
    parent_id INTEGER NOT NULL,
    logs_id INTEGER NOT NULL,
    open_limit INTEGER NOT NULL CHECK (open_limit BETWEEN 1 AND 5),
    questions TEXT NOT NULL,
    PRIMARY KEY (guild_id, cat_key)
);

CREATE TABLE ticket_preferences (
    guild_id INTEGER PRIMARY KEY,
    warn_hours INTEGER NOT NULL DEFAULT 48,
    auto_close_hours INTEGER NOT NULL DEFAULT 0,
    archive_days INTEGER NOT NULL DEFAULT 7,
    retention_days INTEGER NOT NULL DEFAULT 30
);

CREATE TABLE ticket_panels (
    message_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL
);

CREATE TABLE ticket_forms (
    id TEXT PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    cat_key TEXT NOT NULL,
    questions TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER,
    UNIQUE (guild_id, author_id, cat_key)
);

CREATE TABLE tickets (
    id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    number INTEGER NOT NULL,
    form_id TEXT NOT NULL UNIQUE,
    author_id INTEGER NOT NULL,
    cat_key TEXT NOT NULL,
    channel_id INTEGER UNIQUE,
    controls_id INTEGER,
    assigned_id INTEGER,
    priority TEXT NOT NULL DEFAULT 'normalny',
    status TEXT NOT NULL CHECK (status IN ('creating', 'open', 'closing', 'closed', 'deleting', 'deleted', 'failed')),
    created_at INTEGER NOT NULL,
    last_activity INTEGER NOT NULL,
    first_reply_at INTEGER,
    warned_at INTEGER,
    closed_at INTEGER,
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    pending_action TEXT,
    pending_value TEXT,
    answers TEXT NOT NULL,
    archive_id INTEGER,
    UNIQUE (guild_id, number),
    FOREIGN KEY (guild_id, cat_key) REFERENCES ticket_categories (guild_id, cat_key)
);

CREATE TABLE ticket_participants (
    ticket_id INTEGER NOT NULL REFERENCES tickets (id),
    user_id INTEGER NOT NULL,
    PRIMARY KEY (ticket_id, user_id)
);

CREATE TABLE ticket_archives (
    id INTEGER PRIMARY KEY,
    ticket_id INTEGER NOT NULL REFERENCES tickets (id),
    actor_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    log_channel_id INTEGER,
    log_message_id INTEGER,
    expires_at INTEGER,
    purged_at INTEGER
);

CREATE INDEX ticket_quota ON tickets (guild_id, author_id, cat_key, status);
CREATE INDEX ticket_due ON tickets (status, next_attempt_at);
CREATE INDEX ticket_archive_due ON ticket_archives (expires_at, purged_at);
"""

DEFAULTS = dict(warn_hours=48, auto_close_hours=0, archive_days=7, retention_days=30)


def now_seconds():
    return int(time.time())


class TicketStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        migrate(db, "ticket", 1, SCHEMA)

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            yield

    def get(self, ticket_id):
        return self.db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()

    def by_channel(self, guild_id, channel_id):
        return self.db.execute(
            "SELECT * FROM tickets WHERE guild_id=? AND channel_id=?", (guild_id, channel_id)
        ).fetchone()

    def category(self, guild_id, key):
        return self.db.execute(
            "SELECT * FROM ticket_categories WHERE guild_id=? AND cat_key=?", (guild_id, key)
        ).fetchone()

    def categories(self, guild_id):
        return self.db.execute(
            "SELECT * FROM ticket_categories WHERE guild_id=? ORDER BY label, cat_key", (guild_id,)
        ).fetchall()

    def save_category(self, guild_id, key, label, role_id, parent_id, logs_id, limit, questions):
        with self.transaction():
            old = self.category(guild_id, key)
            if old is None and len(self.categories(guild_id)) >= 25:
                raise UserError("Na jednym serwerze można skonfigurować do 25 kategorii.")
            if old and (old["role_id"], old["parent_id"]) != (role_id, parent_id):
                used = self.db.execute(
                    """SELECT 1 FROM tickets WHERE guild_id=? AND
                       ((cat_key=? AND status NOT IN ('failed','deleted'))
                        OR (pending_action='category-change' AND pending_value=?)) LIMIT 1""",
                    (guild_id, key, key),
                ).fetchone()
                if used:
                    raise UserError("Kategoria ma aktywne kanały. Utwórz nową kategorię i przenieś otwarte zgłoszenia.")
            self.db.execute(
                """INSERT INTO ticket_categories VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(guild_id, cat_key) DO UPDATE SET label=excluded.label, role_id=excluded.role_id,
                   parent_id=excluded.parent_id, logs_id=excluded.logs_id, open_limit=excluded.open_limit,
                   questions=excluded.questions""",
                (guild_id, key, label, role_id, parent_id, logs_id, limit, json.dumps(questions, ensure_ascii=False)),
            )

    def preferences(self, guild_id):
        row = self.db.execute("SELECT * FROM ticket_preferences WHERE guild_id=?", (guild_id,)).fetchone()
        return dict(row) if row else DEFAULTS.copy()

    def save_preferences(self, guild_id, changes):
        values = self.preferences(guild_id) | changes
        if values["auto_close_hours"] and not values["warn_hours"]:
            raise UserError("Automatyczne zamknięcie wymaga włączonego przypomnienia.")
        with self.db:
            self.db.execute(
                """INSERT INTO ticket_preferences VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(guild_id) DO UPDATE SET warn_hours=excluded.warn_hours,
                   auto_close_hours=excluded.auto_close_hours, archive_days=excluded.archive_days,
                   retention_days=excluded.retention_days""",
                (guild_id, *(values[key] for key in DEFAULTS)),
            )
        return values

    def save_panel(self, guild_id, channel_id, message_id):
        with self.db:
            self.db.execute("INSERT INTO ticket_panels VALUES (?, ?, ?)", (message_id, guild_id, channel_id))

    def is_panel(self, guild_id, channel_id, message_id):
        return self.db.execute(
            "SELECT 1 FROM ticket_panels WHERE message_id=? AND guild_id=? AND channel_id=?",
            (message_id, guild_id, channel_id),
        ).fetchone() is not None

    def form_for(self, guild_id, author_id, category, now):
        key = category["cat_key"]
        with self.transaction():
            row = self.db.execute(
                "SELECT * FROM ticket_forms WHERE guild_id=? AND author_id=? AND cat_key=?",
                (guild_id, author_id, key),
            ).fetchone()
            if row and row["expires_at"] > now and row["used_at"] is None:
                return row
            form_id = uuid.uuid4().hex
            return self.db.execute(
                """INSERT INTO ticket_forms VALUES (?, ?, ?, ?, ?, ?, NULL)
                   ON CONFLICT(guild_id, author_id, cat_key) DO UPDATE SET
                   id=excluded.id, questions=excluded.questions, expires_at=excluded.expires_at, used_at=NULL
                   RETURNING *""",
                (form_id, guild_id, author_id, key, category["questions"], now + 600),
            ).fetchone()

    def occupancy(self, guild_id, author_id, key, except_id=0):
        return self.db.execute(
            """SELECT * FROM tickets WHERE guild_id=? AND author_id=? AND id<>? AND
               ((cat_key=? AND (status IN ('creating','open','closing') OR pending_action='reopen'))
                 OR (pending_action='category-change' AND pending_value=?)) ORDER BY number""",
            (guild_id, author_id, except_id, key, key),
        ).fetchall()

    def creating_for(self, guild_id, author_id, key):
        return self.db.execute(
            """SELECT * FROM tickets WHERE guild_id=? AND author_id=? AND cat_key=?
               AND status='creating' ORDER BY id""", (guild_id, author_id, key),
        ).fetchall()

    def reserve(self, form_id, guild_id, author_id, answers, now):
        with self.transaction():
            existing = self.db.execute(
                "SELECT * FROM tickets WHERE form_id=? AND guild_id=? AND author_id=?",
                (form_id, guild_id, author_id),
            ).fetchone()
            if existing is not None:
                return existing
            form = self.db.execute(
                """SELECT * FROM ticket_forms WHERE id=? AND guild_id=? AND author_id=?
                   AND expires_at>? AND used_at IS NULL""",
                (form_id, guild_id, author_id, now),
            ).fetchone()
            if form is None:
                raise UserError("Formularz wygasł. Otwórz nowy z panelu zgłoszeń.")
            key = form["cat_key"]
            category = self.category(guild_id, key)
            if category is None:
                raise UserError("Kategoria zgłoszeń jest niedostępna.")
            occupied = self.occupancy(guild_id, author_id, key)
            if len(occupied) >= category["open_limit"]:
                link = f" <#{occupied[0]['channel_id']}>" if occupied[0]["channel_id"] else ""
                raise UserError(f"Osiągnięto limit otwartych zgłoszeń w tej kategorii.{link}")
            questions = json.loads(form["questions"])
            if len(questions) != len(answers) or any(not answer.strip() or len(answer) > 500 for answer in answers):
                raise UserError("Uzupełnij wszystkie odpowiedzi, każda może mieć do 500 znaków.")
            number = self.db.execute(
                "SELECT COALESCE(MAX(number), 0)+1 FROM tickets WHERE guild_id=?", (guild_id,)
            ).fetchone()[0]
            self.db.execute("UPDATE ticket_forms SET used_at=? WHERE id=?", (now, form_id))
            return self.db.execute(
                """INSERT INTO tickets(guild_id, number, form_id, author_id, cat_key, status, created_at, last_activity, answers)
                   VALUES (?, ?, ?, ?, ?, 'creating', ?, ?, ?) RETURNING *""",
                (guild_id, number, form_id, author_id, key, now, now,
                 json.dumps(list(zip(questions, answers, strict=True)), ensure_ascii=False)),
            ).fetchone()

    def set_channel(self, ticket_id, channel_id):
        with self.db:
            self.db.execute("UPDATE tickets SET channel_id=? WHERE id=?", (channel_id, ticket_id))

    def set_controls(self, ticket_id, controls_id):
        with self.db:
            self.db.execute("UPDATE tickets SET controls_id=? WHERE id=?", (controls_id, ticket_id))

    def status(self, ticket_id, status):
        with self.db:
            self.db.execute("UPDATE tickets SET status=?, next_attempt_at=0 WHERE id=?", (status, ticket_id))

    def participants(self, ticket_id):
        return [row[0] for row in self.db.execute("SELECT user_id FROM ticket_participants WHERE ticket_id=?", (ticket_id,))]

    def assign(self, ticket_id, user_id):
        with self.db:
            self.db.execute("UPDATE tickets SET assigned_id=? WHERE id=?", (user_id, ticket_id))

    def priority(self, ticket_id, value):
        with self.db:
            self.db.execute("UPDATE tickets SET priority=? WHERE id=?", (value, ticket_id))

    def begin_mutation(self, ticket, action, value=None):
        with self.transaction():
            if action in {"reopen", "category-change"}:
                key = ticket["cat_key"] if action == "reopen" else value
                category = self.category(ticket["guild_id"], key)
                if category is None:
                    raise UserError("Kategoria zgłoszeń jest niedostępna.")
                if len(self.occupancy(ticket["guild_id"], ticket["author_id"], key, ticket["id"])) >= category["open_limit"]:
                    raise UserError("Autor osiągnął limit otwartych zgłoszeń w tej kategorii.")
            return self.db.execute(
                "UPDATE tickets SET pending_action=?, pending_value=?, next_attempt_at=0 WHERE id=? RETURNING *",
                (action, value, ticket["id"]),
            ).fetchone()

    def end_mutation(self, ticket, now):
        action, value, ticket_id = ticket["pending_action"], ticket["pending_value"], ticket["id"]
        with self.transaction():
            if action == "reopen":
                self.db.execute(
                    """UPDATE tickets SET status='open', last_activity=?, warned_at=NULL, closed_at=NULL WHERE id=?""",
                    (now, ticket_id),
                )
            elif action == "category-change":
                self.db.execute("UPDATE tickets SET cat_key=?, assigned_id=NULL WHERE id=?", (value, ticket_id))
            elif action == "add":
                self.db.execute("INSERT OR IGNORE INTO ticket_participants VALUES (?, ?)", (ticket_id, int(value)))
            elif action == "remove":
                self.db.execute("DELETE FROM ticket_participants WHERE ticket_id=? AND user_id=?", (ticket_id, int(value)))
            self.db.execute("UPDATE tickets SET pending_action=NULL, pending_value=NULL, next_attempt_at=0 WHERE id=?", (ticket_id,))

    def begin_close(self, ticket, actor_id, reason, now):
        if ticket["status"] == "closing":
            return ticket
        if ticket["status"] != "open":
            raise UserError("To zgłoszenie nie jest otwarte.")
        with self.transaction():
            cursor = self.db.execute(
                "INSERT INTO ticket_archives(ticket_id,actor_id,reason,requested_at) VALUES (?, ?, ?, ?)",
                (ticket["id"], actor_id, reason, now),
            )
            return self.db.execute(
                "UPDATE tickets SET status='closing', archive_id=?, next_attempt_at=0 WHERE id=? RETURNING *",
                (cursor.lastrowid, ticket["id"]),
            ).fetchone()

    def archive(self, archive_id):
        return self.db.execute("SELECT * FROM ticket_archives WHERE id=?", (archive_id,)).fetchone()

    def archive_destination(self, archive_id, channel_id):
        with self.db:
            self.db.execute(
                "UPDATE ticket_archives SET log_channel_id=COALESCE(log_channel_id, ?) WHERE id=?",
                (channel_id, archive_id),
            )

    def finish_close(self, ticket_id, archive_id, log_message_id, now, retention_days):
        with self.transaction():
            self.db.execute(
                "UPDATE ticket_archives SET log_message_id=?, expires_at=? WHERE id=?",
                (log_message_id, now + retention_days * 86_400, archive_id),
            )
            self.db.execute(
                "UPDATE tickets SET status='closed', closed_at=?, next_attempt_at=0 WHERE id=?",
                (now, ticket_id),
            )

    def expired_archives(self, now):
        return self.db.execute(
            """SELECT a.*, t.guild_id FROM ticket_archives a JOIN tickets t ON t.id=a.ticket_id
               WHERE expires_at<=? AND purged_at IS NULL ORDER BY expires_at LIMIT 100""",
            (now,),
        ).fetchall()

    def archive_purged(self, archive_id, now):
        with self.db:
            self.db.execute("UPDATE ticket_archives SET purged_at=? WHERE id=?", (now, archive_id))

    def retry_later(self, ticket_id, when):
        with self.db:
            self.db.execute("UPDATE tickets SET next_attempt_at=? WHERE id=?", (when, ticket_id))

    def activity(self, ticket_id, stamp, staff):
        with self.db:
            self.db.execute(
                """UPDATE tickets SET warned_at=CASE WHEN ?>last_activity THEN NULL ELSE warned_at END,
                   last_activity=MAX(last_activity, ?),
                   first_reply_at=CASE WHEN ? AND ?>=created_at THEN MIN(COALESCE(first_reply_at, ?), ?) ELSE first_reply_at END
                   WHERE id=? AND status='open'""",
                (stamp, stamp, staff, stamp, stamp, stamp, ticket_id),
            )

    def warn(self, ticket_id, expected_activity, now):
        with self.db:
            self.db.execute(
                "UPDATE tickets SET warned_at=? WHERE id=? AND last_activity=? AND status='open'",
                (now, ticket_id, expected_activity),
            )

    def due(self, now):
        return self.db.execute(
            """SELECT t.* FROM tickets t LEFT JOIN ticket_preferences p USING (guild_id)
               WHERE next_attempt_at<=? AND (pending_action IS NOT NULL OR status IN ('creating','closing','deleting')
                 OR (status='open' AND COALESCE(p.warn_hours,48)>0 AND
                    ((warned_at IS NULL AND last_activity+COALESCE(p.warn_hours,48)*3600<=?)
                     OR (warned_at IS NOT NULL AND p.auto_close_hours>0 AND warned_at+p.auto_close_hours*3600<=?))))
               ORDER BY next_attempt_at, id LIMIT 100""",
            (now, now, now),
        ).fetchall()

    def clear_expired_forms(self, now):
        with self.db:
            self.db.execute("DELETE FROM ticket_forms WHERE expires_at<=?", (now,))

    def stats(self, guild_id):
        return self.db.execute(
            """SELECT COUNT(*) FILTER (WHERE status IN ('creating','open','closing')) AS open,
               COUNT(*) FILTER (WHERE status IN ('closed','deleting','deleted')) AS closed,
               AVG(first_reply_at-created_at) AS average_seconds FROM tickets WHERE guild_id=?""",
            (guild_id,),
        ).fetchone()
