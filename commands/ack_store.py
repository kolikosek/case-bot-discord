"""Durable announcement audiences, grace windows and report delivery outbox."""
import json
import time

from utils.common import UserError, migrate


READ_SECONDS = 24 * 3600
GRACE_SECONDS = 2 * 3600


class AckStore:
    def __init__(self, db):
        self.db = db
        migrate(db, "acknowledgements", 1, """
            CREATE TABLE ack_campaigns (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
                actor_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                report_channel_id INTEGER NOT NULL, emoji TEXT NOT NULL, emoji_key TEXT NOT NULL,
                role_id INTEGER, created_at INTEGER NOT NULL, read_deadline INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'active', phase TEXT NOT NULL DEFAULT 'read',
                last_error TEXT NOT NULL DEFAULT '', next_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX ack_one_active_message ON ack_campaigns(guild_id,message_id) WHERE status='active';
            CREATE TABLE ack_members (
                campaign_id INTEGER NOT NULL REFERENCES ack_campaigns(id), user_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', ack_at INTEGER, late_at INTEGER,
                reminder_at INTEGER, grace_deadline INTEGER, dm_status TEXT NOT NULL DEFAULT 'none',
                result_json TEXT, PRIMARY KEY(campaign_id,user_id)
            );
            CREATE INDEX ack_member_status ON ack_members(campaign_id,status,grace_deadline);
            CREATE TABLE ack_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id INTEGER NOT NULL REFERENCES ack_campaigns(id),
                report_key TEXT NOT NULL UNIQUE, title TEXT NOT NULL, body TEXT NOT NULL,
                mentions_json TEXT NOT NULL, created_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, message_id INTEGER,
                next_at INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT ''
            );
        """)

    def create(self, guild_id, actor_id, channel_id, message_id, report_channel_id, emoji, emoji_key, role_id, users, *, now=None):
        now = int(time.time() if now is None else now)
        with self.db:
            if self.db.execute("SELECT 1 FROM ack_campaigns WHERE guild_id=? AND message_id=? AND status='active'", (guild_id, message_id)).fetchone():
                raise UserError("Ta wiadomość ma już aktywne sprawdzanie reakcji.")
            cursor = self.db.execute("""INSERT INTO ack_campaigns
                (guild_id,actor_id,channel_id,message_id,report_channel_id,emoji,emoji_key,role_id,created_at,read_deadline)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (guild_id, actor_id, channel_id, message_id, report_channel_id,
                                                  emoji, emoji_key, role_id, now, now + READ_SECONDS))
            campaign_id = cursor.lastrowid
            self.db.executemany("INSERT INTO ack_members(campaign_id,user_id) VALUES (?,?)",
                                ((campaign_id, user_id) for user_id in sorted(set(users))))
        return self.get(guild_id, campaign_id)

    def get(self, guild_id, campaign_id):
        row = self.db.execute("SELECT * FROM ack_campaigns WHERE guild_id=? AND id=?", (guild_id, campaign_id)).fetchone()
        if row is None:
            raise UserError("Nie znaleziono takiego sprawdzania na tym serwerze.")
        return dict(row)

    def active(self, *, now=None):
        return [dict(row) for row in self.db.execute("SELECT * FROM ack_campaigns WHERE status='active' AND next_at<=? ORDER BY id",
                                                    (int(time.time() if now is None else now),))]

    def work(self, *, now=None):
        return [dict(row) for row in self.db.execute("""SELECT c.* FROM ack_campaigns c
            WHERE c.next_at<=? AND (c.status='active' OR EXISTS
                (SELECT 1 FROM ack_reports r WHERE r.campaign_id=c.id AND r.message_id IS NULL
                    AND r.last_error!='UncertainDelivery'
                    AND (c.status!='cancelled' OR r.report_key LIKE '%:penalty:%'))) ORDER BY c.id""", (int(time.time() if now is None else now),))]

    def recent(self, guild_id, page=1):
        total = self.db.execute("SELECT COUNT(*) FROM ack_campaigns WHERE guild_id=?", (guild_id,)).fetchone()[0]
        pages = max(1, (total + 4) // 5)
        page = min(pages, max(1, int(page)))
        rows = [dict(row) for row in self.db.execute("SELECT * FROM ack_campaigns WHERE guild_id=? ORDER BY (status='active') DESC,id DESC LIMIT 5 OFFSET ?", (guild_id, (page - 1) * 5))]
        return rows, page, pages

    def by_message(self, guild_id, message_id):
        row = self.db.execute("SELECT * FROM ack_campaigns WHERE guild_id=? AND message_id=? AND status='active'", (guild_id, message_id)).fetchone()
        return dict(row) if row else None

    def close_read_window(self, guild_id, campaign_id, *, now):
        with self.db:
            changed = self.db.execute("""UPDATE ack_campaigns SET read_deadline=MIN(read_deadline,?),next_at=0
                WHERE guild_id=? AND id=? AND status='active' AND phase='read'""", (now, guild_id, campaign_id)).rowcount
        if not changed:
            raise UserError("Pierwsze sprawdzenie zostało już wykonane albo odczyt jest zamknięty.")
        return self.get(guild_id, campaign_id)

    def members(self, campaign_id, status=None):
        where = "campaign_id=?" + (" AND status=?" if status is not None else "")
        args = (campaign_id, status) if status is not None else (campaign_id,)
        return [dict(row) for row in self.db.execute(f"SELECT * FROM ack_members WHERE {where} ORDER BY user_id", args)]

    def counts(self, campaign_id):
        return {row["status"]: row["n"] for row in self.db.execute("SELECT status,COUNT(*) n FROM ack_members WHERE campaign_id=? GROUP BY status", (campaign_id,))}

    def acknowledge(self, campaign_id, users, *, now=None, from_scan=False):
        now = int(time.time() if now is None else now)
        with self.db:
            for user_id in set(users):
                row = self.db.execute("SELECT * FROM ack_members WHERE campaign_id=? AND user_id=?", (campaign_id, user_id)).fetchone()
                if row is None or row["status"] not in {"pending", "reminded"}:
                    continue
                if row["grace_deadline"] is not None and now >= row["grace_deadline"]:
                    if not from_scan:
                        self.db.execute("UPDATE ack_members SET late_at=COALESCE(late_at,?) WHERE campaign_id=? AND user_id=?", (now, campaign_id, user_id))
                        continue
                    if row["late_at"] is not None:
                        continue
                    # REST does not provide reaction timestamps. After downtime,
                    # accept an existing reaction rather than guess and punish.
                self.db.execute("UPDATE ack_members SET status='ack',ack_at=? WHERE campaign_id=? AND user_id=?", (now, campaign_id, user_id))

    def skip(self, campaign_id, user_id):
        with self.db:
            self.db.execute("UPDATE ack_members SET status='skipped' WHERE campaign_id=? AND user_id=? AND status IN ('pending','reminded')", (campaign_id, user_id))

    def open_grace(self, campaign, *, now=None):
        now = int(time.time() if now is None else now)
        with self.db:
            current = self.get(campaign["guild_id"], campaign["id"])
            if current["phase"] != "read" or current["status"] != "active" or now < current["read_deadline"]:
                return
            missing = [row["user_id"] for row in self.members(campaign["id"], "pending")]
            link = self.link(campaign)
            for index in range(0, len(missing), 50):
                users = missing[index:index + 50]
                body = (f"Nie potwierdzono odczytania [ogłoszenia]({link}) reakcją {campaign['emoji']}.\n\n"
                        + " ".join(f"<@{user_id}>" for user_id in users)
                        + "\n\nBot wysyła przypomnienia na PV. Od próby wysłania przypomnienia masz jeszcze **2 godziny** na reakcję. "
                        "Przy zablokowanym PV obowiązuje to samo dodatkowe okno.")
                self._queue(campaign["id"], f"ack:{campaign['id']}:missing:{index // 50}", "📣 Brakuje potwierdzenia odczytania", body, users, now)
            self.db.execute("UPDATE ack_campaigns SET phase='grace',last_error='',next_at=0 WHERE id=?", (campaign["id"],))

    def begin_reminder(self, campaign_id, user_id, *, now=None):
        now = int(time.time() if now is None else now)
        with self.db:
            changed = self.db.execute("""UPDATE ack_members SET status='reminded',reminder_at=?,grace_deadline=?,dm_status='sending'
                WHERE campaign_id=? AND user_id=? AND status='pending' AND EXISTS
                    (SELECT 1 FROM ack_campaigns WHERE id=? AND status='active')""", (now, now + GRACE_SECONDS, campaign_id, user_id, campaign_id)).rowcount
        return bool(changed)

    def dm_result(self, campaign_id, user_id, status):
        with self.db:
            self.db.execute("UPDATE ack_members SET dm_status=? WHERE campaign_id=? AND user_id=?", (status, campaign_id, user_id))

    def due_members(self, campaign_id, *, now=None):
        return [dict(row) for row in self.db.execute("SELECT * FROM ack_members WHERE campaign_id=? AND status='reminded' AND grace_deadline<=? ORDER BY user_id", (campaign_id, int(time.time() if now is None else now)))]

    def still_due(self, campaign_id, user_id, *, now=None):
        return self.db.execute("""SELECT 1 FROM ack_members m JOIN ack_campaigns c ON c.id=m.campaign_id
            WHERE m.campaign_id=? AND m.user_id=? AND m.status='reminded'
                AND m.grace_deadline<=? AND c.status='active'""", (campaign_id, user_id, int(time.time() if now is None else now))).fetchone() is not None

    def punished(self, campaign, user_id, result, *, now=None):
        now = int(time.time() if now is None else now)
        kind = result.get("outcome", result.get("kind", "warn"))
        names = {"warn": "ostrzeżenie", "minus": "minus", "degrade": "degradacja"}
        label = names.get(kind, str(kind))
        state = result.get("state", {})
        applied = result.get("role_applied", result.get("role_status") == "applied")
        body = f"<@{user_id}> · **{label}** za brak reakcji {campaign['emoji']} na [ogłoszenie]({self.link(campaign)})."
        body += f"\nWarny · **{state.get('warns', '?')}/3** · minusy · **{state.get('minuses', '?')}/3**."
        if result.get("boundary") or result.get("role_status") == "boundary":
            body += "\nℹ️ Osiągnięto granicę skonfigurowanej drabinki — nie ma niższej rangi. Nie wykonano degradacji."
        elif not applied:
            body += "\n⏳ Próg został naliczony. Zmiana rang oczekuje na wykonanie; administracja powinna sprawdzić panel rang i uprawnienia bota."
        with self.db:
            row = self.db.execute("SELECT status FROM ack_members WHERE campaign_id=? AND user_id=?", (campaign["id"], user_id)).fetchone()
            if row is None or row["status"] == "punished":
                return
            self.db.execute("UPDATE ack_members SET status='punished',result_json=? WHERE campaign_id=? AND user_id=?",
                            (json.dumps(result, ensure_ascii=False), campaign["id"], user_id))
            self._queue(campaign["id"], f"ack:{campaign['id']}:penalty:{user_id}", "⚠️ Brak reakcji — naliczono konsekwencję", body, [user_id], now)

    @staticmethod
    def link(campaign):
        return f"https://discord.com/channels/{campaign['guild_id']}/{campaign['channel_id']}/{campaign['message_id']}"

    def _queue(self, campaign_id, key, title, body, mentions, now):
        self.db.execute("INSERT OR IGNORE INTO ack_reports(campaign_id,report_key,title,body,mentions_json,created_at) VALUES (?,?,?,?,?,?)",
                        (campaign_id, key, title, body, json.dumps(mentions), now))

    def reports(self, campaign_id, *, now=None):
        return [dict(row) for row in self.db.execute("SELECT * FROM ack_reports WHERE campaign_id=? AND message_id IS NULL AND next_at<=? AND last_error!='UncertainDelivery' ORDER BY id",
                                                    (campaign_id, int(time.time() if now is None else now)))]

    def reminders_announced(self, campaign_id):
        return self.db.execute("SELECT 1 FROM ack_reports WHERE campaign_id=? AND report_key LIKE ? AND message_id IS NULL", (campaign_id, f"ack:{campaign_id}:missing:%")).fetchone() is None

    def report_attempt(self, report_id):
        with self.db:
            self.db.execute("UPDATE ack_reports SET attempts=attempts+1,last_error='' WHERE id=?", (report_id,))

    def report_sent(self, report_id, message_id):
        with self.db:
            self.db.execute("UPDATE ack_reports SET message_id=?,last_error='' WHERE id=?", (message_id, report_id))
            self.db.execute("""UPDATE ack_campaigns SET last_error='',next_at=0
                WHERE id=(SELECT campaign_id FROM ack_reports WHERE id=?) AND NOT EXISTS
                    (SELECT 1 FROM ack_reports r WHERE r.campaign_id=ack_campaigns.id AND r.message_id IS NULL)""", (report_id,))

    def report_failed(self, report_id, error, *, now=None):
        with self.db:
            self.db.execute("UPDATE ack_reports SET last_error=?,next_at=? WHERE id=?", (error, int(time.time() if now is None else now) + 60, report_id))

    def error(self, campaign_id, error, *, now=None):
        with self.db:
            self.db.execute("UPDATE ack_campaigns SET last_error=?,next_at=? WHERE id=? AND status='active'", (str(error)[:200], int(time.time() if now is None else now) + 60, campaign_id))

    def clear_error(self, campaign_id):
        with self.db:
            self.db.execute("UPDATE ack_campaigns SET last_error='',next_at=0 WHERE id=?", (campaign_id,))

    def finish_if_done(self, campaign_id):
        with self.db:
            if self.db.execute("SELECT 1 FROM ack_members WHERE campaign_id=? AND status IN ('pending','reminded')", (campaign_id,)).fetchone() is None:
                self.db.execute("UPDATE ack_campaigns SET status='finished' WHERE id=? AND status='active'", (campaign_id,))

    def cancel(self, guild_id, campaign_id, reason="Anulowano przez administratora"):
        self.get(guild_id, campaign_id)
        with self.db:
            self.db.execute("UPDATE ack_campaigns SET status='cancelled',last_error=? WHERE guild_id=? AND id=? AND status='active'", (reason, guild_id, campaign_id))
            self.db.execute("UPDATE ack_members SET status='skipped' WHERE campaign_id=? AND status IN ('pending','reminded')", (campaign_id,))
