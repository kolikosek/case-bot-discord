"""Persistent captain check-ins and reminders before tournament matches."""
import asyncio
import hashlib
import logging
from weakref import WeakValueDictionary

import aiohttp
import discord

from utils.common import UserError, defer, log_error, migrate, rate_check, reply, report_error
from utils.style import MUTED, SUCCESS, WARNING, card
from .tournament_teams import check_channel_access


REMINDER_SECONDS = 10 * 60
RETRY_SECONDS = 90
NETWORK_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, TimeoutError)
NO_MENTIONS = discord.AllowedMentions.none()
LOG = logging.getLogger("discordbot.tournament.readiness")

SCHEMA = """
CREATE TABLE tournament_checkin (
    match_id INTEGER PRIMARY KEY REFERENCES tournament_matches(id) ON DELETE CASCADE,
    epoch INTEGER NOT NULL DEFAULT 1,
    scheduled_at INTEGER,
    captain_a INTEGER NOT NULL,
    captain_b INTEGER NOT NULL,
    confirmed_a INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_a IN (0,1)),
    confirmed_b INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_b IN (0,1)),
    manual INTEGER NOT NULL DEFAULT 0 CHECK (manual IN (0,1)),
    message_id INTEGER UNIQUE,
    dm_a INTEGER NOT NULL DEFAULT 0,
    dm_b INTEGER NOT NULL DEFAULT 0,
    public_retry INTEGER NOT NULL DEFAULT 0,
    dirty INTEGER NOT NULL DEFAULT 1 CHECK (dirty IN (0,1))
);
"""


class ReadyButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tournament-ready:([0-9]{1,19}):([0-9]{1,19}):([0-9]{1,19})",
):
    def __init__(self, tournament_id, match_id, epoch):
        super().__init__(discord.ui.Button(
            label="Gotowi", emoji="✅", style=discord.ButtonStyle.success,
            custom_id=f"tournament-ready:{tournament_id}:{match_id}:{epoch}",
        ))
        self.args = (tournament_id, match_id, epoch)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(*(int(value) for value in match.groups()))

    async def callback(self, interaction):
        if not await rate_check(interaction):
            return
        try:
            cog = interaction.client.get_cog("Tournaments")
            if cog is None:
                raise UserError("Potwierdzanie gotowości jest chwilowo niedostępne.")
            await cog.readiness.captain_press(interaction, *self.args)
        except Exception as error:
            await report_error(interaction, error)


def ready_view(tournament_id, match_id, epoch):
    view = discord.ui.View(timeout=None)
    view.add_item(ReadyButton(tournament_id, match_id, epoch))
    # DynamicItem routes clicks even when the process restarts.
    view.stop()
    return view


def nonce(prefix, match_id, epoch, recipient):
    digest = hashlib.blake2s(f"{match_id}:{epoch}:{recipient}".encode(), digest_size=8).hexdigest()
    return f"{prefix}{digest}"


class TournamentReadiness:
    def __init__(self, cog):
        self.cog, self.bot = cog, cog.bot
        self.db = cog.bot.db
        self.locks = WeakValueDictionary()
        migrate(self.db, "tournament_checkin", 1, SCHEMA)

    def load(self):
        self.bot.add_dynamic_items(ReadyButton)

    def unload(self):
        self.bot.remove_dynamic_items(ReadyButton)

    def lock(self, match_id):
        return self.locks.setdefault(match_id, asyncio.Lock())

    def get(self, match_id):
        return self.db.execute("SELECT * FROM tournament_checkin WHERE match_id=?", (match_id,)).fetchone()

    def confirmed(self, match_id):
        row = self.get(match_id)
        return (bool(row["confirmed_a"]), bool(row["confirmed_b"])) if row else (False, False)

    def opened(self, match_id):
        row = self.get(match_id)
        return bool(row and row["scheduled_at"] is not None and row["manual"])

    def reset(self, match_id):
        # Caller commits this with the schedule change so old buttons expire immediately.
        self.db.execute("""UPDATE tournament_checkin SET scheduled_at=NULL,epoch=epoch+1,manual=0,
                           confirmed_a=0,confirmed_b=0,dm_a=0,dm_b=0,dirty=1,public_retry=0 WHERE match_id=?""",
                        (match_id,))

    def matches_current(self, row, match):
        if row is None or row["scheduled_at"] is None or row["scheduled_at"] != match["scheduled_at"]:
            return False
        captains = tuple(team["captain_id"] for team in self.cog.match.teams(match))
        return (row["captain_a"], row["captain_b"]) == captains

    def can_start(self, tournament, match, now=None):
        if tournament["status"] not in ("scheduled", "running") or match["status"] != "ready":
            return False
        row = self.get(match["id"])
        if not self.matches_current(row, match) or not (row["confirmed_a"] and row["confirmed_b"]):
            return False
        now = self.cog.store.now() if now is None else now
        return bool(row["manual"] or row["scheduled_at"] <= now)

    def ensure_checkin(self, match, *, manual):
        match_id, scheduled_at = match["id"], match["scheduled_at"]
        row = self.get(match_id)
        current = self.matches_current(row, match)
        if not current and not manual and scheduled_at - self.cog.store.now() > REMINDER_SECONDS:
            return None
        with self.db:
            if not current:
                captain_a, captain_b = (team["captain_id"] for team in self.cog.match.teams(match))
                self.db.execute("""INSERT INTO tournament_checkin
                    (match_id,scheduled_at,captain_a,captain_b,manual) VALUES (?,?,?,?,?)
                    ON CONFLICT(match_id) DO UPDATE SET epoch=epoch+1, scheduled_at=excluded.scheduled_at,
                        captain_a=excluded.captain_a,captain_b=excluded.captain_b,manual=excluded.manual,
                        confirmed_a=0,confirmed_b=0,dm_a=0,dm_b=0,dirty=1,public_retry=0""",
                                (match_id, scheduled_at, captain_a, captain_b, manual))
            elif manual and not row["manual"]:
                self.db.execute("UPDATE tournament_checkin SET manual=1,dirty=1,public_retry=0 WHERE match_id=?",
                                (match_id,))
        return self.get(match_id)

    async def prepare(self, tournament, match, *, manual=False):
        match_id = match["id"]
        async with self.lock(match_id):
            tournament = self.cog.store.get(tournament["guild_id"], tournament["id"])
            match = self.cog.bracket.get(tournament["id"], match_id)
            if (tournament["status"] not in ("scheduled", "running") or match["status"] != "ready"
                    or match["scheduled_at"] is None):
                return False
            row = self.ensure_checkin(match, manual=manual)
            if row is None:
                return False
            await asyncio.gather(
                self.publish(tournament, match, row),
                self.notify(tournament, match, row, "a"),
                self.notify(tournament, match, row, "b"),
            )
            return True

    def build_card(self, tournament, match, row, *, reason=None):
        both = row["confirmed_a"] and row["confirmed_b"]
        if reason is not None:
            body, colour = reason, MUTED
        elif both:
            body, colour = "✅ Obie drużyny potwierdziły gotowość.", SUCCESS
        else:
            body, colour = "Kapitanowie potwierdzają gotowość przyciskiem **Gotowi**.", WARNING
        embed = card("Turnieje", title=f"📣 Gotowość · mecz #{match['id']}",
                     description=body, colour=colour)
        embed.add_field(name="Turniej", value=tournament["name"], inline=False)
        scheduled_at = row["scheduled_at"] or match["scheduled_at"]
        embed.add_field(name="Termin", value=f"<t:{scheduled_at}:F>", inline=False)
        for index, team in enumerate(self.cog.match.teams(match)):
            side = "a" if index == 0 else "b"
            state = "✅ Gotowi" if row[f"confirmed_{side}"] else "⏳ Oczekuje na kapitana"
            embed.add_field(name=team["name"], value=f"{state}\n<@{team['captain_id']}>", inline=True)
        return embed

    async def publish(self, tournament, match, row, *, reason=None):
        if reason is None and (not row["dirty"] or row["public_retry"] > self.cog.store.now()):
            return
        channel = self.bot.get_partial_messageable(tournament["channel_id"], guild_id=tournament["guild_id"])
        message_id = row["message_id"]
        payload = dict(embed=self.build_card(tournament, match, row, reason=reason),
                       view=None if reason else ready_view(tournament["id"], match["id"], row["epoch"]),
                       allowed_mentions=NO_MENTIONS)
        try:
            async with asyncio.timeout(8):
                if message_id is not None:
                    try:
                        await channel.get_partial_message(message_id).edit(**payload)
                    except discord.NotFound:
                        message_id = None
                if message_id is None and reason is None:
                    idem = nonce("tr", match["id"], row["epoch"], row["message_id"] or 0)
                    message_id = (await channel.send(nonce=idem, **payload)).id
        except NETWORK_ERRORS as error:
            with self.db:
                self.db.execute("""UPDATE tournament_checkin SET public_retry=? WHERE match_id=? AND epoch=?""",
                                (self.cog.store.now() + RETRY_SECONDS, match["id"], row["epoch"]))
            log_error(LOG, "Nie udało się odświeżyć karty gotowości", error)
            return
        with self.db:
            self.db.execute("""UPDATE tournament_checkin SET message_id=?,dirty=0,public_retry=0
                               WHERE match_id=? AND epoch=?""", (message_id, match["id"], row["epoch"]))

    async def notify(self, tournament, match, row, side):
        due = row[f"dm_{side}"]
        now = self.cog.store.now()
        if due < 0 or due > now or row[f"confirmed_{side}"]:
            return
        user_id = row[f"captain_{side}"]
        notice = card("Turnieje", title=f"🎮 Sprawdzenie gotowości · mecz #{match['id']}",
                      description=(f"Turniej **{discord.utils.escape_markdown(tournament['name'])}**.\n"
                                   f"Planowany start <t:{row['scheduled_at']}:F>. Kliknij **Gotowi**, "
                                   "gdy Twoja drużyna może zacząć."))
        result = -1
        try:
            async with asyncio.timeout(8):
                user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
                await user.send(embed=notice, view=ready_view(tournament["id"], match["id"], row["epoch"]),
                                nonce=nonce("td", match["id"], row["epoch"], user_id), allowed_mentions=NO_MENTIONS)
        except (discord.Forbidden, discord.NotFound):
            pass  # Public check-in remains available if the captain has closed DMs.
        except NETWORK_ERRORS as error:
            result = now + RETRY_SECONDS
            log_error(LOG, "Nie udało się wysłać przypomnienia kapitanowi", error)
        with self.db:
            self.db.execute(f"UPDATE tournament_checkin SET dm_{side}=? WHERE match_id=? AND epoch=?",
                            (result, match["id"], row["epoch"]))

    async def close(self, tournament, match, *, reason="🎮 Mecz został uruchomiony."):
        async with self.lock(match["id"]):
            row = self.get(match["id"])
            if row is not None and row["message_id"] is not None:
                await self.publish(tournament, match, row, reason=reason)

    def mark_deleted(self, guild_id, channel_id, message_id):
        with self.db:
            self.db.execute("""UPDATE tournament_checkin SET dirty=1,public_retry=0
                               WHERE message_id=? AND match_id IN (
                                 SELECT m.id FROM tournament_matches m JOIN tournaments t ON t.id=m.tournament_id
                                 WHERE t.guild_id=? AND t.channel_id=? AND m.status='ready'
                               )""", (message_id, guild_id, channel_id))

    async def captain_press(self, interaction, tournament_id, match_id, epoch):
        if interaction.message is None or interaction.user.bot:
            raise UserError("Użyj przycisku na karcie sprawdzenia gotowości.")
        await defer(interaction)
        async with self.lock(match_id):
            tournament = self.cog.store.by_id(tournament_id)
            if tournament is None or tournament["status"] not in ("scheduled", "running"):
                raise UserError("Turniej nie prowadzi już sprawdzenia gotowości.")
            match = self.cog.bracket.get(tournament_id, match_id)
            row = self.get(match_id)
            if (match["status"] != "ready" or not self.matches_current(row, match) or row["epoch"] != epoch):
                raise UserError("To sprawdzenie gotowości wygasło. Użyj aktualnej karty meczu.")
            if interaction.guild_id is not None and (
                interaction.guild_id != tournament["guild_id"] or interaction.channel_id != tournament["channel_id"]
                or interaction.message.id != row["message_id"]
            ):
                raise UserError("Otwórz aktualną kartę gotowości tego meczu.")
            side = next((side for side in ("a", "b") if row[f"captain_{side}"] == interaction.user.id), None)
            if side is None:
                raise UserError("Gotowość drużyny potwierdza jej kapitan.")
            if interaction.guild_id is None:
                if interaction.message.author.id != self.bot.user.id:
                    raise UserError("Użyj przypomnienia wysłanego na PV przez bota.")
                guild = self.bot.get_guild(tournament["guild_id"])
                async with asyncio.timeout(8):
                    member = await self.cog.teams.member(guild, interaction.user.id, confirm=True)
                check_channel_access(guild, tournament["channel_id"], member)
            if not row[f"confirmed_{side}"]:
                with self.db:
                    changed = self.db.execute(
                        f"""UPDATE tournament_checkin SET confirmed_{side}=1,dirty=1,public_retry=0
                            WHERE match_id=? AND epoch=? AND EXISTS (
                                SELECT 1 FROM tournament_matches WHERE id=? AND status='ready'
                            )""", (match_id, epoch, match_id)
                    ).rowcount
                    if not changed:
                        raise UserError("To sprawdzenie gotowości wygasło. Użyj aktualnej karty meczu.")
                row = self.get(match_id)
                await self.publish(tournament, match, row)
            both = row["confirmed_a"] and row["confirmed_b"]
        try:
            await reply(interaction, "✅ Obie drużyny są gotowe." if both else
                        "✅ Zapisano gotowość. Czekamy na drugiego kapitana.")
        finally:
            if both:
                await self.cog.try_ready(tournament_id, match_id)
