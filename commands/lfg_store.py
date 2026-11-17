"""Persistent recruitment cards, organizers and roster reservations."""
from utils.common import UserError, migrate


class LfgStore:
    def __init__(self, db):
        self.db = db
        migrate(db, "lfg", 1, """
            CREATE TABLE lfg_settings (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER,
                role_id INTEGER
            );
            CREATE TABLE lfg_groups (
                message_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                owner_id INTEGER NOT NULL,
                mode TEXT NOT NULL,
                places INTEGER NOT NULL CHECK (places BETWEEN 1 AND 9),
                created_at INTEGER NOT NULL,
                starts_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed', 'expired', 'missing')),
                dirty INTEGER NOT NULL DEFAULT 0 CHECK (dirty IN (0, 1))
            );
            CREATE INDEX lfg_owner_groups ON lfg_groups (guild_id, owner_id, created_at);
            CREATE INDEX lfg_pending_groups ON lfg_groups (status, expires_at);
            CREATE TABLE lfg_roster (
                message_id INTEGER NOT NULL REFERENCES lfg_groups(message_id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL,
                joined_at INTEGER NOT NULL,
                PRIMARY KEY (message_id, user_id)
            );
            CREATE INDEX lfg_roster_members ON lfg_roster (user_id, message_id);
        """)

    def settings(self, guild_id):
        return self.db.execute("SELECT * FROM lfg_settings WHERE guild_id=?", (guild_id,)).fetchone()

    def configure(self, guild_id, channel_id, role_id):
        with self.db:
            self.db.execute("""INSERT INTO lfg_settings VALUES (?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, role_id=excluded.role_id""",
                            (guild_id, channel_id, role_id))

    def check_creation(self, guild_id, owner_id, now):
        if self.db.execute("""SELECT 1 FROM lfg_groups WHERE guild_id=? AND owner_id=?
            AND status='open' AND expires_at>?""", (guild_id, owner_id, now)).fetchone():
            raise UserError("Masz już otwartą ekipę. Zamknij jej kartę przed utworzeniem następnej.")
        if self.db.execute("""SELECT 1 FROM lfg_groups WHERE guild_id=? AND owner_id=?
            AND created_at>?""", (guild_id, owner_id, now - 60)).fetchone():
            raise UserError("Między publikacjami ekip musi minąć co najmniej minuta.")

    def create(self, message_id, group):
        with self.db:
            self.db.execute("""INSERT INTO lfg_groups
                (message_id, guild_id, channel_id, owner_id, mode, places, created_at, starts_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (message_id, *(group[key] for key in ("guild_id", "channel_id", "owner_id", "mode", "places",
                                                                "created_at", "starts_at", "expires_at"))))

    def group(self, message_id):
        return self.db.execute("SELECT * FROM lfg_groups WHERE message_id=?", (message_id,)).fetchone()

    def roster(self, message_id):
        return [row["user_id"] for row in self.db.execute("""SELECT user_id FROM lfg_roster
            WHERE message_id=? ORDER BY joined_at, user_id""", (message_id,))]

    def update_roster(self, group, user_id, joining, now):
        message_id = group["message_id"]
        if user_id == group["owner_id"]:
            raise UserError("Organizator jest już w składzie. Możesz zamknąć swoją ekipę przyciskiem na karcie.")
        try:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.group(message_id)
            if current["status"] != "open" or current["expires_at"] <= now:
                raise UserError("Rekrutacja tej ekipy się zakończyła.")
            roster = self.roster(message_id)
            if joining:
                if user_id in roster:
                    raise UserError("Jesteś już w tej ekipie.")
                if len(roster) >= current["places"]:
                    raise UserError("W tej ekipie jest już komplet.")
                self.db.execute("INSERT INTO lfg_roster VALUES (?, ?, ?)", (message_id, user_id, now))
            else:
                if user_id not in roster:
                    raise UserError("Nie ma Cię na liście tej ekipy.")
                self.db.execute("DELETE FROM lfg_roster WHERE message_id=? AND user_id=?", (message_id, user_id))
            self.db.execute("UPDATE lfg_groups SET dirty=1 WHERE message_id=?", (message_id,))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def finish(self, message_id, status):
        with self.db:
            self.db.execute("UPDATE lfg_groups SET status=?, dirty=? WHERE message_id=?",
                            (status, status != "missing", message_id))

    def tidy(self, message_id):
        with self.db:
            self.db.execute("UPDATE lfg_groups SET dirty=0 WHERE message_id=?", (message_id,))

    def pending(self, now):
        return self.db.execute("""SELECT message_id, guild_id FROM lfg_groups
            WHERE dirty=1 OR (status='open' AND expires_at<=?) ORDER BY expires_at LIMIT 50""", (now,)).fetchall()

    def forget(self, guild_id, message_ids):
        with self.db:
            self.db.executemany("""UPDATE lfg_groups SET status='missing', dirty=0
                WHERE guild_id=? AND message_id=?""", ((guild_id, message_id) for message_id in message_ids))

    def member_left(self, guild_id, user_id):
        with self.db:
            self.db.execute("""UPDATE lfg_groups SET status='closed', dirty=1
                WHERE guild_id=? AND owner_id=? AND status='open'""", (guild_id, user_id))
            self.db.execute("""UPDATE lfg_groups SET dirty=1 WHERE guild_id=? AND status='open'
                AND message_id IN (SELECT message_id FROM lfg_roster WHERE user_id=?)""", (guild_id, user_id))
            self.db.execute("""DELETE FROM lfg_roster WHERE user_id=? AND message_id IN (
                SELECT message_id FROM lfg_groups WHERE guild_id=? AND status='open')""", (user_id, guild_id))
