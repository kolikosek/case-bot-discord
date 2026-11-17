"""Giveawaye Discord z trwałymi zgłoszeniami i wynikami."""

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import logging
import random
import re
import time
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.common import (
    SafeModal, SafeView, UserError, admin, defer, has_role, log_error, migrate,
    rate_check, reply, report_error, require_module,
)
from utils.style import ACCENT, GIVEAWAY, MUTED, SUCCESS, WARNING, card


LOG = logging.getLogger(__name__)
DAY = 86_400
RETRY = 60
PARTICIPANTS_PER_PAGE = 12
OPEN_STATES = ("scheduled", "active")
STATES = {
    "scheduled": "🗓️ Zaplanowany", "active": "🟢 Zgłoszenia otwarte", "closing": "🟠 Trwa losowanie",
    "ended": "🏆 Zakończony", "cancelled": "⚪ Anulowany",
}
OPERATIONS = {
    "create": "Utworzenie", "edit": "Edycja", "start": "Start", "end": "Losowanie",
    "reroll": "Ponowne losowanie", "cancel": "Anulowanie",
}
SCHEMA = """
CREATE TABLE gw_contests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    organizer_id INTEGER NOT NULL,
    message_id INTEGER,
    prize TEXT NOT NULL,
    description TEXT NOT NULL,
    winners INTEGER NOT NULL CHECK(winners BETWEEN 1 AND 20),
    starts_at INTEGER NOT NULL,
    ends_at INTEGER NOT NULL CHECK(ends_at > starts_at),
    required TEXT NOT NULL,
    excluded TEXT NOT NULL,
    account_days INTEGER NOT NULL,
    member_days INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('scheduled','active','ended','cancelled')),
    created_at INTEGER NOT NULL,
    dirty INTEGER NOT NULL DEFAULT 1,
    retry_publish INTEGER NOT NULL DEFAULT 0,
    retry_draw INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX gw_contests_due ON gw_contests(status, ends_at, starts_at);
CREATE INDEX gw_contests_guild ON gw_contests(guild_id, id);
CREATE INDEX gw_panel_lookup ON gw_contests(guild_id, message_id);
CREATE TABLE gw_entries (
    contest_id INTEGER NOT NULL REFERENCES gw_contests(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    entered_at INTEGER NOT NULL,
    PRIMARY KEY(contest_id, user_id)
);
CREATE TABLE gw_draws (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contest_id INTEGER NOT NULL REFERENCES gw_contests(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('end','reroll')),
    requested INTEGER NOT NULL,
    entrants INTEGER NOT NULL,
    winners TEXT NOT NULL
);
CREATE UNIQUE INDEX gw_draw_once ON gw_draws(contest_id) WHERE kind = 'end';
CREATE TABLE gw_notifications (
    contest_id INTEGER NOT NULL REFERENCES gw_contests(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','attempted','sent','failed')),
    PRIMARY KEY(contest_id, user_id)
);
CREATE TABLE gw_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contest_id INTEGER NOT NULL REFERENCES gw_contests(id) ON DELETE CASCADE,
    actor_id INTEGER,
    kind TEXT NOT NULL,
    happened_at INTEGER NOT NULL,
    draw_id INTEGER REFERENCES gw_draws(id)
);
CREATE INDEX gw_actions_history ON gw_actions(contest_id, id);
"""


def parse_date(text, now):
    text = text.strip()
    relative = re.fullmatch(r"([0-9]{1,6})([mhd])", text, re.IGNORECASE)
    if relative:
        amount, unit = relative.groups()
        return now + int(amount) * {"m": 60, "h": 3600, "d": DAY}[unit.lower()]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:[0-5]\d)", text):
        try:
            return int(datetime.fromisoformat(text).timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    raise UserError("Podaj np. `15m`, `2h`, `3d` albo `2027-01-15T20:00:00+01:00`.")


def parse_roles(guild, text):
    if not text or text.strip() == "-":
        return ()
    result = set()
    for raw in text.split(","):
        token = raw.strip()
        match = re.fullmatch(r"(?:<@&([0-9]{17,20})>|([0-9]{17,20}))", token)
        if not match:
            raise UserError("Podaj ID lub wzmianki ról oddzielone przecinkami.")
        role = guild.get_role(int(match.group(1) or match.group(2)))
        if role is None or role.is_default():
            raise UserError("Wybierz role z tego serwera inne niż @everyone.")
        result.add(role.id)
    if len(result) > 10:
        raise UserError("Lista może zawierać maksymalnie 10 ról.")
    return tuple(sorted(result))


@dataclass(frozen=True)
class Terms:
    prize: str
    description: str
    winners: int
    starts_at: int
    ends_at: int
    required: tuple[int, ...]
    excluded: tuple[int, ...]
    account_days: int
    member_days: int

    def validated(self, now):
        if not self.prize.strip() or len(self.prize) > 120 or len(self.description) > 800:
            raise UserError("Podaj nazwę nagrody do 120 znaków i opis do 800 znaków.")
        if not 1 <= self.winners <= 20:
            raise UserError("Liczba zwycięzców musi wynosić od 1 do 20.")
        if self.ends_at <= max(self.starts_at, now) or self.ends_at > now + 180 * DAY:
            raise UserError("Koniec musi wypaść po starcie i w ciągu najbliższych 180 dni.")
        if set(self.required) & set(self.excluded):
            raise UserError("Ta sama rola nie może być jednocześnie wymagana i wykluczona.")
        if not 0 <= self.account_days <= 3650 or not 0 <= self.member_days <= 3650:
            raise UserError("Wiek konta i staż podaj w pełnych dniach od 0 do 3650.")
        return self

    def sql(self):
        data = asdict(self)
        data["required"] = json.dumps(self.required)
        data["excluded"] = json.dumps(self.excluded)
        return data


def eligibility(contest, member, now):
    if member is None or member.bot:
        return "W konkursie mogą brać udział osoby należące do tego serwera."
    member_roles = {role.id for role in member.roles}
    required = set(json.loads(contest["required"]))
    excluded = set(json.loads(contest["excluded"]))
    if missing := required - member_roles:
        return "Brakuje Ci wymaganych ról " + ", ".join(f"<@&{role}>" for role in sorted(missing)) + "."
    if forbidden := excluded & member_roles:
        return "Masz role wykluczające udział " + ", ".join(f"<@&{role}>" for role in sorted(forbidden)) + "."
    if now - member.created_at.timestamp() < contest["account_days"] * DAY:
        return f"Twoje konto musi mieć co najmniej {contest['account_days']} dni."
    if contest["member_days"] and (
        member.joined_at is None or now - member.joined_at.timestamp() < contest["member_days"] * DAY
    ):
        return f"Musisz należeć do tego serwera przez co najmniej {contest['member_days']} dni."
    return None


class GiveawayService:
    def __init__(self, db, *, resolve_member, publish, notify, clock=time.time, rng=None):
        self.db = db
        self.resolve_member = resolve_member
        self.publish = publish
        self.notify = notify
        self.clock = clock
        self.rng = rng or random.SystemRandom()
        self.locks = WeakValueDictionary()
        migrate(db, "giveaway", 1, SCHEMA)

    def now(self):
        return int(self.clock())

    def lock(self, contest_id):
        lock = self.locks.get(contest_id)
        if lock is None:
            lock = self.locks[contest_id] = asyncio.Lock()
        return lock

    def find(self, guild_id, contest_id):
        record = self.db.execute(
            "SELECT * FROM gw_contests WHERE guild_id = ? AND id = ?", (guild_id, contest_id)
        ).fetchone()
        if record is None:
            raise UserError("Nie znaleziono tego giveawayu na tym serwerze.")
        return record

    def audit(self, contest_id, actor_id, kind, draw_id=None):
        self.db.execute(
            "INSERT INTO gw_actions(contest_id,actor_id,kind,happened_at,draw_id) VALUES(?,?,?,?,?)",
            (contest_id, actor_id, kind, self.now(), draw_id),
        )

    def create(self, guild_id, channel_id, actor_id, terms):
        now = self.now()
        data = terms.validated(now).sql()
        data.update(guild_id=guild_id, channel_id=channel_id, organizer_id=actor_id, created_at=now)
        data["status"] = "scheduled" if terms.starts_at > now else "active"
        with self.db:
            cursor = self.db.execute(
                """INSERT INTO gw_contests(guild_id,channel_id,organizer_id,created_at,status,prize,description,
                    winners,starts_at,ends_at,required,excluded,account_days,member_days)
                   VALUES(:guild_id,:channel_id,:organizer_id,:created_at,:status,:prize,:description,
                    :winners,:starts_at,:ends_at,:required,:excluded,:account_days,:member_days)""", data,
            )
            self.audit(cursor.lastrowid, actor_id, "create")
        return self.find(guild_id, cursor.lastrowid)

    async def edit(self, guild_id, contest_id, actor_id, authorize, make_terms):
        async with self.lock(contest_id):
            row = self.find(guild_id, contest_id)
            authorize(row)
            now = self.now()
            if row["status"] not in OPEN_STATES or row["ends_at"] <= now:
                raise UserError("Możesz edytować giveaway przed jego zakończeniem.")
            terms = make_terms(row, now).validated(now)
            status = "scheduled" if terms.starts_at > now else "active"
            if row["starts_at"] <= now and terms.starts_at != row["starts_at"]:
                raise UserError("Po rozpoczęciu konkursu termin startu jest już ustalony.")
            with self.db:
                self.db.execute(
                    """UPDATE gw_contests SET prize=:prize,description=:description,winners=:winners,
                       starts_at=:starts_at,ends_at=:ends_at,required=:required,excluded=:excluded,
                       account_days=:account_days,member_days=:member_days,status=:status,
                       dirty=1,retry_publish=0,retry_draw=0 WHERE id=:id""",
                    {**terms.sql(), "status": status, "id": contest_id},
                )
                self.audit(contest_id, actor_id, "edit")

    async def cancel(self, guild_id, contest_id, actor_id, authorize):
        async with self.lock(contest_id):
            row = self.find(guild_id, contest_id)
            authorize(row)
            if row["status"] not in OPEN_STATES:
                raise UserError("Anulować można tylko trwający lub zaplanowany giveaway.")
            with self.db:
                self.db.execute("UPDATE gw_contests SET status='cancelled',dirty=1,retry_publish=0 WHERE id=?", (contest_id,))
                self.audit(contest_id, actor_id, "cancel")

    async def entry(self, guild_id, contest_id, user_id, message_id, join):
        async with self.lock(contest_id):
            row = self.find(guild_id, contest_id)
            now = self.now()
            if row["message_id"] != message_id:
                raise UserError("Otwórz aktualną wiadomość giveawayu.")
            if row["status"] not in OPEN_STATES or not row["starts_at"] <= now < row["ends_at"]:
                raise UserError("Giveaway jest poza okresem przyjmowania zgłoszeń.")
            previous = self.db.execute(
                "SELECT 1 FROM gw_entries WHERE contest_id=? AND user_id=?", (contest_id, user_id)
            ).fetchone()
            if join:
                if previous:
                    raise UserError("Masz już zgłoszenie w tym giveawayu.")
                member = await self.resolve_member(guild_id, user_id)
                if reason := eligibility(row, member, self.now()):
                    raise UserError(reason)
                now = self.now()
                if now >= row["ends_at"]:
                    raise UserError("Giveaway właśnie zakończył przyjmowanie zgłoszeń.")
                statement = "INSERT INTO gw_entries VALUES(?,?,?)"
                values = (contest_id, user_id, now)
            else:
                if not previous:
                    raise UserError("Nie masz zgłoszenia w tym giveawayu.")
                statement = "DELETE FROM gw_entries WHERE contest_id=? AND user_id=?"
                values = (contest_id, user_id)
            with self.db:
                self.db.execute(statement, values)
                self.db.execute("UPDATE gw_contests SET dirty=1 WHERE id=?", (contest_id,))

    async def draw(self, guild_id, contest_id, *, actor_id=None, authorize=None, reroll=False, count=None):
        async with self.lock(contest_id):
            contest = self.find(guild_id, contest_id)
            if authorize:
                authorize(contest)
            if reroll and contest["status"] != "ended":
                raise UserError("Ponowne losowanie jest możliwe po rozliczeniu giveawayu.")
            if not reroll and contest["status"] not in OPEN_STATES:
                if actor_id is not None:
                    raise UserError("Giveaway jest już zakończony lub anulowany.")
                return None
            if actor_id is None and contest["ends_at"] > self.now():
                return None
            requested = count if count is not None else contest["winners"]
            if not 1 <= requested <= 20:
                raise UserError("Liczba zwycięzców musi wynosić od 1 do 20.")
            entries = [row["user_id"] for row in self.db.execute(
                "SELECT user_id FROM gw_entries WHERE contest_id=?", (contest_id,)
            )]
            former = {row["user_id"] for row in self.db.execute(
                "SELECT user_id FROM gw_notifications WHERE contest_id=?", (contest_id,)
            )}
            candidates = [user_id for user_id in entries if user_id not in former]
            self.rng.shuffle(candidates)
            winners = []
            for user_id in candidates:
                member = await self.resolve_member(guild_id, user_id)
                if eligibility(contest, member, self.now()) is None:
                    winners.append(user_id)
                    if len(winners) == requested:
                        break
            kind = "reroll" if reroll else "end"
            with self.db:
                draw_id = self.db.execute(
                    "INSERT INTO gw_draws(contest_id,kind,requested,entrants,winners) VALUES(?,?,?,?,?)",
                    (contest_id, kind, requested, len(entries), json.dumps(winners)),
                ).lastrowid
                self.db.executemany(
                    "INSERT INTO gw_notifications(contest_id,user_id) VALUES(?,?)",
                    [(contest_id, user_id) for user_id in winners],
                )
                self.db.execute(
                    "UPDATE gw_contests SET status='ended',dirty=1,retry_draw=0,retry_publish=0 WHERE id=?", (contest_id,)
                )
                self.audit(contest_id, actor_id, kind, draw_id)
            return self.db.execute("SELECT * FROM gw_draws WHERE id=?", (draw_id,)).fetchone()

    async def refresh(self, guild_id, contest_id):
        async with self.lock(contest_id):
            contest = self.find(guild_id, contest_id)
            if not contest["dirty"]:
                return True
            entries = self.db.execute("SELECT COUNT(*) FROM gw_entries WHERE contest_id=?", (contest_id,)).fetchone()[0]
            original = self.db.execute("SELECT * FROM gw_draws WHERE contest_id=? AND kind='end'", (contest_id,)).fetchone()
            reroll = self.db.execute(
                "SELECT * FROM gw_draws WHERE contest_id=? AND kind='reroll' ORDER BY id DESC LIMIT 1", (contest_id,)
            ).fetchone()
            try:
                message_id = await self.publish(contest, entries, original, reroll)
            except (discord.HTTPException, OSError, TimeoutError, UserError) as error:
                log_error(LOG, "giveaway.publish", error)
                with self.db:
                    self.db.execute("UPDATE gw_contests SET retry_publish=? WHERE id=?", (self.now() + RETRY, contest_id))
                return False
            with self.db:
                self.db.execute(
                    "UPDATE gw_contests SET message_id=?,dirty=0,retry_publish=0 WHERE id=?", (message_id, contest_id)
                )
            return True

    def refresh_open_panels(self):
        with self.db:
            self.db.execute(
                "UPDATE gw_contests SET dirty=1,retry_publish=0 WHERE status IN ('scheduled','active')"
            )

    async def missing_panels(self, guild_id, message_ids):
        panel_ids = json.dumps(list(message_ids))
        rows = self.db.execute(
            """SELECT id,message_id FROM gw_contests WHERE guild_id=?
               AND message_id IN (SELECT value FROM json_each(?)) AND status IN ('scheduled','active')""",
            (guild_id, panel_ids),
        ).fetchall()
        for row in rows:
            async with self.lock(row["id"]):
                with self.db:
                    self.db.execute(
                        """UPDATE gw_contests SET dirty=1,retry_publish=0
                           WHERE id=? AND message_id=? AND status IN ('scheduled','active')""",
                        (row["id"], row["message_id"]),
                    )

    async def tick(self):
        now = self.now()
        scheduled = self.db.execute(
            "SELECT id,guild_id FROM gw_contests WHERE status='scheduled' AND starts_at<=? AND ends_at>? LIMIT 50",
            (now, now),
        ).fetchall()
        for key in scheduled:
            async with self.lock(key["id"]):
                contest = self.find(key["guild_id"], key["id"])
                if contest["status"] != "scheduled" or not contest["starts_at"] <= self.now() < contest["ends_at"]:
                    continue
                with self.db:
                    self.db.execute("UPDATE gw_contests SET status='active',dirty=1,retry_publish=0 WHERE id=?", (key["id"],))
                    self.audit(key["id"], None, "start")
        due = self.db.execute(
            """SELECT id,guild_id FROM gw_contests WHERE status IN ('scheduled','active')
               AND ends_at<=? AND retry_draw<=? ORDER BY ends_at LIMIT 10""", (now, now)
        ).fetchall()
        for key in due:
            try:
                await self.draw(key["guild_id"], key["id"])
            except (discord.HTTPException, OSError, TimeoutError, UserError) as error:
                log_error(LOG, "giveaway.draw", error)
                with self.db:
                    self.db.execute("UPDATE gw_contests SET retry_draw=? WHERE id=?", (self.now() + RETRY, key["id"]))
        dirty = self.db.execute(
            "SELECT id,guild_id FROM gw_contests WHERE dirty=1 AND retry_publish<=? ORDER BY retry_publish,id LIMIT 30",
            (self.now(),),
        ).fetchall()
        for key in dirty:
            await self.refresh(key["guild_id"], key["id"])
        notifications = self.db.execute(
            """SELECT c.*, n.user_id AS recipient FROM gw_notifications n JOIN gw_contests c ON c.id=n.contest_id
               WHERE n.state='pending' AND c.dirty=0 LIMIT 20"""
        ).fetchall()
        for row in notifications:
            self.set_notification(row["id"], row["recipient"], "attempted")
            try:
                await self.notify(row, row["recipient"])
            except (discord.HTTPException, OSError, TimeoutError) as error:
                LOG.info("giveaway.notify %s", type(error).__name__)
                self.set_notification(row["id"], row["recipient"], "failed")
            else:
                self.set_notification(row["id"], row["recipient"], "sent")

    def set_notification(self, contest_id, user_id, state):
        with self.db:
            self.db.execute(
                "UPDATE gw_notifications SET state=? WHERE contest_id=? AND user_id=?", (state, contest_id, user_id)
            )


def result_text(draw):
    winners = json.loads(draw["winners"])
    if not draw["entrants"]:
        return "Nikt się nie zgłosił."
    if not winners:
        return "Nikt nie spełnił warunków udziału w losowaniu."
    text = ", ".join(f"<@{user_id}>" for user_id in winners)
    if len(winners) < draw["requested"]:
        text += f"\nPrzyznano **{len(winners)} z {draw['requested']}** nagród."
    return text


def stamp(seconds):
    return f"<t:{seconds}:f> · <t:{seconds}:R>"


def current_status(record, now):
    status = record["status"]
    if status in OPEN_STATES and now >= record["ends_at"]:
        return "closing"
    return "active" if status == "scheduled" and now >= record["starts_at"] else status


def panel_embed(record, count, original, reroll, now):
    status = current_status(record, now)
    notes = {
        "scheduled": "Po starcie użyj przycisku **Dołącz**, aby wziąć udział.",
        "active": "Użyj **Dołącz**, aby wziąć udział, albo **Uczestnicy**, aby sprawdzić listę zgłoszeń.",
        "closing": "Zgłoszenia są zamknięte. Wyniki pojawią się tutaj.",
        "ended": "Wyniki znajdziesz poniżej.",
        "cancelled": "Organizator zakończył konkurs przed losowaniem.",
    }
    description = discord.utils.escape_markdown(record["description"])
    overview = f"**{STATES[status]}**\n{notes[status]}"
    if description:
        overview = f"{overview}\n\n{description}"
    embed = card("Giveawaye",
        title=f"🎁 {discord.utils.escape_markdown(record['prize'])}",
        description=overview,
        colour={
            "scheduled": ACCENT, "active": SUCCESS, "closing": WARNING,
            "ended": GIVEAWAY, "cancelled": MUTED,
        }[status],
    )
    embed.add_field(name="👥 Zgłoszenia", value=str(count))
    embed.add_field(name="🏅 Miejsca", value=str(record["winners"]))
    embed.add_field(name="👤 Organizator", value=f"<@{record['organizer_id']}>")
    if status == "scheduled":
        embed.add_field(name="🗓️ Początek", value=stamp(record["starts_at"]), inline=False)
    embed.add_field(name="⏳ Koniec zgłoszeń", value=stamp(record["ends_at"]), inline=False)
    rules = []
    for key, caption in (("required", "Wymagane role"), ("excluded", "Wykluczone role")):
        if roles := json.loads(record[key]):
            rules.append(f"{caption} · " + ", ".join(f"<@&{role}>" for role in roles))
    if record["account_days"]:
        rules.append(f"Wiek konta · co najmniej {record['account_days']} dni")
    if record["member_days"]:
        rules.append(f"Staż na serwerze · co najmniej {record['member_days']} dni")
    if rules:
        embed.add_field(name="📋 Warunki udziału", value="\n".join(rules), inline=False)
    if original is not None:
        embed.add_field(name="🏆 Wyniki losowania", value=result_text(original), inline=False)
    if reroll is not None:
        embed.add_field(name="🎲 Ostatnie ponowne losowanie", value=result_text(reroll), inline=False)
    # Publikacja używa tej stopki do odnalezienia istniejącej wiadomości po restarcie.
    embed.set_footer(text=f"Giveaway #{record['id']}")
    return embed


class GiveawayButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gw:(join|leave|participants):([0-9]{1,19})"):
    def __init__(self, action, contest_id, disabled=False):
        label, emoji, style = {
            "join": ("Dołącz", "🎟️", discord.ButtonStyle.success),
            "leave": ("Opuść", "↩️", discord.ButtonStyle.secondary),
            "participants": ("Uczestnicy", "👥", discord.ButtonStyle.secondary),
        }[action]
        super().__init__(discord.ui.Button(
            label=label, emoji=emoji, style=style,
            custom_id=f"gw:{action}:{contest_id}",
            disabled=disabled,
        ))
        self.action = action
        self.contest_id = contest_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match[1], int(match[2]))

    async def callback(self, interaction):
        if not await rate_check(interaction):
            return
        try:
            require_module(interaction, "giveaway")
            cog = interaction.client.get_cog("Giveaways")
            if cog is None or interaction.message is None:
                raise UserError("Otwórz aktualną wiadomość giveawayu.")
            if self.action == "participants":
                view = ParticipantsView(cog.service, self.contest_id, interaction.message.id, interaction.user.id)
                await reply(interaction, embed=view.render(interaction, 1), view=view)
                return
            await defer(interaction)
            join = self.action == "join"
            await cog.service.entry(
                interaction.guild_id, self.contest_id, interaction.user.id, interaction.message.id, join,
            )
            await reply(interaction, "🎟️ Zgłoszenie zapisane. Powodzenia!" if join else "↩️ Twoje zgłoszenie zostało wycofane.")
        except Exception as error:
            await report_error(interaction, error)


def panel_view(record, now):
    if record["status"] not in OPEN_STATES:
        return None
    disabled = not record["starts_at"] <= now < record["ends_at"]
    view = discord.ui.View(timeout=None)
    view.add_item(GiveawayButton("join", record["id"], disabled))
    view.add_item(GiveawayButton("leave", record["id"], disabled))
    view.add_item(GiveawayButton("participants", record["id"], disabled))
    return view


class ParticipantsView(SafeView):
    def __init__(self, service, contest_id, message_id, viewer_id):
        super().__init__(timeout=180)
        self.service = service
        self.contest_id = contest_id
        self.message_id = message_id
        self.viewer_id = viewer_id
        self.page = 1

    def render(self, interaction, requested_page):
        require_module(interaction, "giveaway")
        contest = self.service.find(interaction.guild_id, self.contest_id)
        if contest["message_id"] != self.message_id or contest["channel_id"] != interaction.channel_id:
            raise UserError("Otwórz aktualną wiadomość giveawayu.")
        if not interaction.permissions.view_channel or interaction.user.id != self.viewer_id:
            raise UserError("Otwórz własną listę przyciskiem Uczestnicy na panelu giveawayu.")
        if current_status(contest, self.service.now()) != "active":
            raise UserError("Lista jest dostępna, gdy giveaway przyjmuje zgłoszenia.")

        count = self.service.db.execute(
            "SELECT COUNT(*) FROM gw_entries WHERE contest_id=?", (self.contest_id,),
        ).fetchone()[0]
        pages = max(1, (count + PARTICIPANTS_PER_PAGE - 1) // PARTICIPANTS_PER_PAGE)
        self.page = max(1, min(requested_page, pages))
        offset = (self.page - 1) * PARTICIPANTS_PER_PAGE
        rows = self.service.db.execute(
            """SELECT user_id FROM gw_entries WHERE contest_id=?
               ORDER BY entered_at, user_id LIMIT ? OFFSET ?""",
            (self.contest_id, PARTICIPANTS_PER_PAGE, offset),
        )
        lines = []
        for number, row in enumerate(rows, start=offset + 1):
            user_id = row["user_id"]
            member = interaction.guild.get_member(user_id)
            mention = f"<@{user_id}>"
            if member is not None:
                name = discord.utils.escape_mentions(discord.utils.escape_markdown(" ".join(member.display_name.split())[:64]))
                mention = f"{name} · {mention}"
            lines.append(f"**{number}.** {mention} · `{user_id}`")

        self.previous.disabled = self.page == 1
        self.next.disabled = self.page == pages
        prize = discord.utils.escape_markdown(contest["prize"])
        entered = self.service.db.execute(
            "SELECT 1 FROM gw_entries WHERE contest_id=? AND user_id=?", (self.contest_id, self.viewer_id),
        ).fetchone() is not None
        own_status = "✅ Bierzesz udział" if entered else "🎟️ Możesz dołączyć z panelu konkursu"
        embed = card("Giveawaye",
            title=f"👥 Uczestnicy giveawayu #{self.contest_id}",
            description=f"**{prize}**\n{own_status} · koniec {stamp(contest['ends_at'])}\n\n"
                        + ("\n".join(lines) or "Jeszcze nikt się nie zgłosił."),
            colour=GIVEAWAY,
        )
        embed.set_footer(text=f"Zgłoszenia {count} · Strona {self.page}/{pages}")
        return embed

    async def update(self, interaction, page):
        await interaction.response.edit_message(
            embed=self.render(interaction, page), view=self, allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(label="Poprzednia", emoji="⬅️", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        await self.update(interaction, self.page - 1)

    @discord.ui.button(label="Odśwież", emoji="🔄", style=discord.ButtonStyle.secondary)
    async def refresh_page(self, interaction, button):
        await self.update(interaction, self.page)

    @discord.ui.button(label="Następna", emoji="➡️", style=discord.ButtonStyle.secondary)
    async def next(self, interaction, button):
        await self.update(interaction, self.page + 1)


def require_organizer(interaction, contest=None):
    settings = require_module(interaction, "giveaway")
    if admin(interaction):
        return
    if not has_role(interaction, settings["giveaway_role_id"]):
        raise UserError("Potrzebujesz skonfigurowanej roli organizatora giveawayów.")
    if contest is not None and contest["organizer_id"] != interaction.user.id:
        raise UserError("Możesz zarządzać własnymi giveawayami.")


def announcement_channel(interaction, channel):
    channel = channel or interaction.channel
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != interaction.guild_id:
        raise UserError("Wskaż kanał tekstowy na tym serwerze.")
    user_permissions = channel.permissions_for(interaction.user)
    if not user_permissions.view_channel or not user_permissions.send_messages:
        raise UserError("Wskaż kanał, do którego masz dostęp i na którym możesz pisać.")
    bot_permissions = channel.permissions_for(interaction.guild.me)
    if not all((
        bot_permissions.view_channel, bot_permissions.send_messages,
        bot_permissions.embed_links, bot_permissions.read_message_history,
    )):
        raise UserError("Bot potrzebuje na tym kanale dostępu, wysyłania, osadzania linków i czytania historii.")
    return channel


def new_terms(now, nagroda, zwyciezcy, koniec, opis, start, required, excluded, wiek_konta, staz):
    return Terms(
        nagroda.strip(), opis.strip(), zwyciezcy, parse_date(start, now) if start else now,
        parse_date(koniec, now), required, excluded, wiek_konta, staz,
    )


class GiveawayForm(SafeModal, title="🎁 Utwórz giveaway"):
    prize = discord.ui.Label(
        text="Nagroda", component=discord.ui.TextInput(placeholder="Co można wygrać?", max_length=120),
    )
    winners = discord.ui.Label(
        text="Liczba zwycięzców", component=discord.ui.TextInput(min_length=1, max_length=2, default="1"),
    )
    end = discord.ui.Label(
        text="Termin zakończenia",
        component=discord.ui.TextInput(placeholder="Np. 2h albo 2027-01-15T20:00+01:00", max_length=40),
    )
    start = discord.ui.Label(
        text="Termin rozpoczęcia (opcjonalnie)",
        component=discord.ui.TextInput(placeholder="Np. 15m. Puste pole uruchomi konkurs od razu.", required=False, max_length=40),
    )
    description = discord.ui.Label(
        text="Opis (opcjonalnie)",
        component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph, placeholder="Dodatkowe informacje dla uczestników…",
            required=False, max_length=800,
        ),
    )

    def __init__(self, cog, channel_id, required, excluded, age_days, member_days):
        super().__init__(timeout=600)
        self.cog = cog
        self.channel_id = channel_id
        self.required = required
        self.excluded = excluded
        self.age_days = age_days
        self.member_days = member_days

    async def on_submit(self, interaction):
        require_organizer(interaction)
        count = self.winners.component.value
        if not re.fullmatch(r"[0-9]{1,2}", count):
            raise UserError("Podaj liczbę zwycięzców od 1 do 20.")
        channel = interaction.guild.get_channel(self.channel_id)
        if channel is None:
            raise UserError("Kanał konkursu nie jest już dostępny.")
        for role_id in (*self.required, *self.excluded):
            if interaction.guild.get_role(role_id) is None:
                raise UserError("Zmieniono role na serwerze. Otwórz formularz ponownie.")
        terms = new_terms(
            self.cog.service.now(), self.prize.component.value, int(count), self.end.component.value,
            self.description.component.value, self.start.component.value,
            self.required, self.excluded, self.age_days, self.member_days,
        )
        await self.cog.create_contest(interaction, channel, terms)


class Giveaways(commands.Cog):
    giveaway = app_commands.Group(name="giveaway", description="Losowania nagród na serwerze", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.service = GiveawayService(bot.db, resolve_member=self.member, publish=self.publish, notify=self.notify)

    async def cog_load(self):
        self.bot.add_dynamic_items(GiveawayButton)
        self.maintenance.start()

    async def cog_unload(self):
        self.bot.remove_dynamic_items(GiveawayButton)
        task = self.maintenance.get_task()
        self.maintenance.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)

    @tasks.loop(seconds=15)
    async def maintenance(self):
        try:
            await self.service.tick()
        except Exception as error:
            log_error(LOG, "giveaway.maintenance", error)

    @maintenance.before_loop
    async def wait_for_discord(self):
        await self.bot.wait_until_ready()
        self.service.refresh_open_panels()

    @commands.Cog.listener()
    async def on_raw_message_delete(self, event: discord.RawMessageDeleteEvent):
        if event.guild_id is not None:
            await self.service.missing_panels(event.guild_id, (event.message_id,))

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, event: discord.RawBulkMessageDeleteEvent):
        if event.guild_id is not None:
            await self.service.missing_panels(event.guild_id, event.message_ids)

    async def member(self, guild_id, user_id):
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.unavailable:
            raise UserError("Serwer jest chwilowo niedostępny. Spróbuj ponownie później.")
        try:
            return await guild.fetch_member(user_id)
        except discord.NotFound:
            return None

    async def publish(self, record, count, original, reroll):
        channel = self.bot.get_channel(record["channel_id"])
        if channel is None:
            channel = await self.bot.fetch_channel(record["channel_id"])
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != record["guild_id"]:
            raise UserError("Kanał konkursu jest niedostępny.")
        now = self.service.now()
        payload = {
            "embed": panel_embed(record, count, original, reroll, now),
            "view": panel_view(record, now),
            "allowed_mentions": discord.AllowedMentions.none(),
        }
        if record["message_id"]:
            try:
                message = await channel.fetch_message(record["message_id"])
                if message.author.id == self.bot.user.id:
                    await message.edit(**payload)
                    return message.id
            except discord.NotFound as error:
                if error.code != 10008:
                    raise
        marker = payload["embed"].footer.text
        async for previous in channel.history(limit=75):
            if previous.author.id == self.bot.user.id and any(embed.footer.text == marker for embed in previous.embeds):
                try:
                    await previous.edit(**payload)
                    return previous.id
                except discord.NotFound as error:
                    if error.code != 10008:
                        raise
        sent = await channel.send(**payload)
        return sent.id

    async def notify(self, row, user_id):
        user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
        link = f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{row['message_id']}"
        embed = card("Giveawaye",
            title="🏆 Wygrywasz!",
            description=f"Twoja nagroda w giveawayu **#{row['id']}**\n"
                        f"**{discord.utils.escape_markdown(row['prize'])}**",
            colour=GIVEAWAY,
        )
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Zobacz wyniki", url=link, emoji="🎁"))
        await user.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())

    async def create_contest(self, interaction, channel, terms):
        require_organizer(interaction)
        channel = announcement_channel(interaction, channel)
        await defer(interaction)
        row = self.service.create(interaction.guild_id, channel.id, interaction.user.id, terms)
        published = await self.service.refresh(row["guild_id"], row["id"])
        text = f"✅ Giveaway **#{row['id']}** zapisany. Kanał konkursu · <#{channel.id}>."
        if not published:
            text += " Bot ponowi publikację panelu. Sprawdź jego dostęp do kanału."
        await reply(interaction, text)

    @giveaway.command(name="create", description="Utwórz giveaway z parametrami komendy")
    @app_commands.describe(
        nagroda="Nazwa nagrody", zwyciezcy="Liczba zwycięzców", koniec="Termin np. 2h lub ISO ze strefą",
        opis="Dodatkowy opis", start="Opcjonalny termin startu", kanal="Kanał ogłoszenia",
        role_wymagane="Wymagane ID lub wzmianki ról, po przecinku",
        role_wykluczone="Wykluczone ID lub wzmianki ról, po przecinku",
        wiek_konta="Minimalny wiek konta w dniach", staz="Minimalny staż na serwerze w dniach",
    )
    async def create(
        self, interaction: discord.Interaction, nagroda: app_commands.Range[str, 1, 120],
        zwyciezcy: app_commands.Range[int, 1, 20], koniec: app_commands.Range[str, 1, 40],
        opis: app_commands.Range[str, 1, 800] = "", start: app_commands.Range[str, 1, 40] = "",
        kanal: discord.TextChannel | None = None, role_wymagane: app_commands.Range[str, 1, 300] = "",
        role_wykluczone: app_commands.Range[str, 1, 300] = "",
        wiek_konta: app_commands.Range[int, 0, 3650] = 0, staz: app_commands.Range[int, 0, 3650] = 0,
    ):
        require_organizer(interaction)
        terms = new_terms(
            self.service.now(), nagroda, zwyciezcy, koniec, opis, start,
            parse_roles(interaction.guild, role_wymagane), parse_roles(interaction.guild, role_wykluczone), wiek_konta, staz,
        )
        await self.create_contest(interaction, kanal, terms)

    @giveaway.command(name="form", description="Otwórz formularz tworzenia giveawayu")
    @app_commands.describe(
        kanal="Kanał ogłoszenia", role_wymagane="Wymagane ID lub wzmianki ról, po przecinku",
        role_wykluczone="Wykluczone ID lub wzmianki ról, po przecinku",
        wiek_konta="Minimalny wiek konta w dniach", staz="Minimalny staż na serwerze w dniach",
    )
    async def form(
        self, interaction: discord.Interaction, kanal: discord.TextChannel | None = None,
        role_wymagane: app_commands.Range[str, 1, 300] = "", role_wykluczone: app_commands.Range[str, 1, 300] = "",
        wiek_konta: app_commands.Range[int, 0, 3650] = 0, staz: app_commands.Range[int, 0, 3650] = 0,
    ):
        require_organizer(interaction)
        channel = announcement_channel(interaction, kanal)
        required = parse_roles(interaction.guild, role_wymagane)
        excluded = parse_roles(interaction.guild, role_wykluczone)
        if set(required) & set(excluded):
            raise UserError("Ta sama rola nie może być jednocześnie wymagana i wykluczona.")
        await interaction.response.send_modal(GiveawayForm(self, channel.id, required, excluded, wiek_konta, staz))

    @giveaway.command(name="edit", description="Zmień parametry giveawayu przed zakończeniem")
    @app_commands.rename(contest_id="id")
    @app_commands.describe(
        contest_id="Numer konkursu z panelu lub listy", nagroda="Nowa nazwa nagrody",
        zwyciezcy="Nowa liczba zwycięzców", koniec="Nowy koniec np. 2h lub ISO ze strefą",
        opis="Nowy opis. Wpisz - aby wyczyścić", start="Nowy termin dla zaplanowanego giveawayu",
        role_wymagane="Wymagane role po przecinku. Wpisz - aby wyczyścić",
        role_wykluczone="Wykluczone role po przecinku. Wpisz - aby wyczyścić",
        wiek_konta="Minimalny wiek konta w dniach", staz="Minimalny staż na serwerze w dniach",
    )
    async def edit(
        self, interaction: discord.Interaction, contest_id: app_commands.Range[int, 1],
        nagroda: app_commands.Range[str, 1, 120] | None = None, zwyciezcy: app_commands.Range[int, 1, 20] | None = None,
        koniec: app_commands.Range[str, 1, 40] | None = None, opis: app_commands.Range[str, 1, 800] | None = None,
        start: app_commands.Range[str, 1, 40] | None = None, role_wymagane: app_commands.Range[str, 1, 300] | None = None,
        role_wykluczone: app_commands.Range[str, 1, 300] | None = None, wiek_konta: app_commands.Range[int, 0, 3650] | None = None,
        staz: app_commands.Range[int, 0, 3650] | None = None,
    ):
        require_organizer(interaction)
        if all(item is None for item in (
            nagroda, zwyciezcy, koniec, opis, start, role_wymagane, role_wykluczone, wiek_konta, staz,
        )):
            raise UserError("Podaj co najmniej jedno ustawienie do zmiany.")

        def make_terms(row, now):
            return Terms(
                row["prize"] if nagroda is None else nagroda.strip(),
                row["description"] if opis is None else "" if opis.strip() == "-" else opis.strip(),
                row["winners"] if zwyciezcy is None else zwyciezcy,
                row["starts_at"] if start is None else parse_date(start, now),
                row["ends_at"] if koniec is None else parse_date(koniec, now),
                tuple(json.loads(row["required"])) if role_wymagane is None else parse_roles(interaction.guild, role_wymagane),
                tuple(json.loads(row["excluded"])) if role_wykluczone is None else parse_roles(interaction.guild, role_wykluczone),
                row["account_days"] if wiek_konta is None else wiek_konta,
                row["member_days"] if staz is None else staz,
            )

        await defer(interaction)
        await self.service.edit(
            interaction.guild_id, contest_id, interaction.user.id, lambda row: require_organizer(interaction, row), make_terms,
        )
        published = await self.service.refresh(interaction.guild_id, contest_id)
        await reply(interaction, f"✅ Zapisano zmiany w giveawayu **#{contest_id}**." + ("" if published else " Bot ponowi publikację."))

    async def finish(self, interaction, contest_id, reroll=False, count=None):
        require_organizer(interaction)
        await defer(interaction)
        draw = await self.service.draw(
            interaction.guild_id, contest_id, actor_id=interaction.user.id,
            authorize=lambda row: require_organizer(interaction, row), reroll=reroll, count=count,
        )
        published = await self.service.refresh(interaction.guild_id, contest_id)
        text = f"🏆 **Wyniki giveawayu #{contest_id}**\n{result_text(draw)}"
        if not published:
            text += "\nBot ponowi publikację zapisanego wyniku."
        await reply(interaction, text)

    @giveaway.command(name="end", description="Zakończ giveaway i wylosuj zwycięzców")
    @app_commands.rename(contest_id="id")
    @app_commands.describe(contest_id="Numer konkursu z panelu lub listy")
    async def end(self, interaction: discord.Interaction, contest_id: app_commands.Range[int, 1]):
        await self.finish(interaction, contest_id)

    @giveaway.command(name="reroll", description="Wylosuj osoby, które jeszcze nie wygrały")
    @app_commands.rename(contest_id="id")
    @app_commands.describe(contest_id="Numer zakończonego konkursu", zwyciezcy="Liczba dodatkowych zwycięzców")
    async def reroll(
        self, interaction: discord.Interaction, contest_id: app_commands.Range[int, 1],
        zwyciezcy: app_commands.Range[int, 1, 20] | None = None,
    ):
        await self.finish(interaction, contest_id, reroll=True, count=zwyciezcy)

    @giveaway.command(name="cancel", description="Anuluj trwający lub zaplanowany giveaway")
    @app_commands.rename(contest_id="id")
    @app_commands.describe(contest_id="Numer konkursu z panelu lub listy")
    async def cancel(self, interaction: discord.Interaction, contest_id: app_commands.Range[int, 1]):
        require_organizer(interaction)
        await defer(interaction)
        await self.service.cancel(
            interaction.guild_id, contest_id, interaction.user.id, lambda row: require_organizer(interaction, row),
        )
        published = await self.service.refresh(interaction.guild_id, contest_id)
        await reply(interaction, f"⚪ Giveaway **#{contest_id}** został anulowany." + ("" if published else " Bot ponowi publikację."))

    def visibility(self, interaction):
        if admin(interaction):
            return None
        return json.dumps([
            channel.id for channel in interaction.guild.text_channels
            if channel.permissions_for(interaction.user).view_channel
        ])

    @giveaway.command(name="list", description="Pokaż trwające i zaplanowane giveawaye")
    @app_commands.describe(strona="Numer strony wyników")
    async def list_active(self, interaction: discord.Interaction, strona: app_commands.Range[int, 1, 1_000_000] = 1):
        require_module(interaction, "giveaway")
        visible = self.visibility(interaction)
        rows = self.bot.db.execute(
            """SELECT * FROM gw_contests WHERE guild_id=? AND status IN ('active','scheduled')
               AND (? IS NULL OR channel_id IN (SELECT value FROM json_each(?)))
               ORDER BY ends_at,id LIMIT 6 OFFSET ?""",
            (interaction.guild_id, visible, visible, (strona - 1) * 5),
        ).fetchall()
        if not rows:
            await reply(interaction, "Na tej stronie nie ma aktywnych ani zaplanowanych giveawayów.")
            return
        embed = card("Giveawaye", title="🎁 Giveawaye na serwerze", description="Otwórz wybrany konkurs, aby zobaczyć zasady lub dołączyć.", colour=GIVEAWAY)
        now = self.service.now()
        for row in rows[:5]:
            destination = f"<#{row['channel_id']}>"
            if row["message_id"]:
                destination = f"[Otwórz konkurs](https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{row['message_id']})"
            embed.add_field(
                name=f"#{row['id']} · {discord.utils.escape_markdown(row['prize'])}",
                value=f"{STATES[current_status(row, now)]} · {destination}\n⏳ Koniec · {stamp(row['ends_at'])}",
                inline=False,
            )
        embed.set_footer(text=f"Strona {strona}" + (f" · następna {strona + 1}" if len(rows) == 6 else ""))
        await reply(interaction, embed=embed)

    @giveaway.command(name="history", description="Pokaż wyniki i historię działań")
    @app_commands.rename(contest_id="id")
    @app_commands.describe(contest_id="Opcjonalny numer konkursu", strona="Numer strony wyników")
    async def history(
        self, interaction: discord.Interaction, contest_id: app_commands.Range[int, 1] | None = None,
        strona: app_commands.Range[int, 1, 1_000_000] = 1,
    ):
        require_module(interaction, "giveaway")
        visible = self.visibility(interaction)
        rows = self.bot.db.execute(
            """SELECT a.*, c.prize, c.organizer_id, d.requested, d.entrants, d.winners
               FROM gw_actions a JOIN gw_contests c ON c.id=a.contest_id LEFT JOIN gw_draws d ON d.id=a.draw_id
               WHERE c.guild_id=? AND (? IS NULL OR c.id=?)
               AND (? IS NULL OR c.channel_id IN (SELECT value FROM json_each(?)))
               ORDER BY a.id DESC LIMIT 6 OFFSET ?""",
            (interaction.guild_id, contest_id, contest_id, visible, visible, (strona - 1) * 5),
        ).fetchall()
        if not rows:
            await reply(interaction, "Na tej stronie nie ma wpisów historii.")
            return
        embed = card("Giveawaye", title="🗂️ Historia giveawayów", colour=GIVEAWAY)
        for row in rows[:5]:
            actor = f"<@{row['actor_id']}>" if row["actor_id"] else "automat"
            outcome = f"\n{result_text(row)}" if row["draw_id"] is not None else ""
            prize = discord.utils.escape_markdown(row["prize"])
            embed.add_field(
                name=f"#{row['contest_id']} · {OPERATIONS[row['kind']]}",
                value=f"🎁 {prize}\n👤 Organizator <@{row['organizer_id']}> · Wykonał {actor}\n"
                      f"🗓️ {stamp(row['happened_at'])}{outcome}",
                inline=False,
            )
        embed.set_footer(text=f"Strona {strona}" + (f" · następna {strona + 1}" if len(rows) == 6 else ""))
        await reply(interaction, embed=embed)


async def setup(bot):
    await bot.add_cog(Giveaways(bot))
