"""Kalendarz serwera, zapisy, kolejka rezerwowa i przypomnienia."""

import asyncio
import logging
import time
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.common import SafeView, UserError, defer, log_error, migrate, reply
from utils.style import MUTED, SUCCESS, card
from .giveaway import DAY, parse_date


LOG = logging.getLogger(__name__)
ACTIVE_LIMIT = 20
WAIT_LIMIT = 50
REMIND_BEFORE = 15 * 60
SCHEMA = """
CREATE TABLE calendar_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER UNIQUE,
    owner_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    starts_at INTEGER NOT NULL,
    capacity INTEGER NOT NULL CHECK(capacity BETWEEN 1 AND 50),
    status TEXT NOT NULL DEFAULT 'scheduled' CHECK(status IN ('scheduled', 'started', 'cancelled')),
    created_at INTEGER NOT NULL,
    dirty INTEGER NOT NULL DEFAULT 0,
    retry_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX calendar_guild ON calendar_events(guild_id, status, starts_at);
CREATE INDEX calendar_due ON calendar_events(status, starts_at);
CREATE TABLE calendar_signups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES calendar_events(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    reserved INTEGER NOT NULL CHECK(reserved IN (0, 1)),
    promotion_pending INTEGER NOT NULL DEFAULT 0,
    reminder_sent INTEGER NOT NULL DEFAULT 0,
    UNIQUE (event_id, user_id)
);
CREATE INDEX calendar_signup_user ON calendar_signups(user_id, event_id);
"""


def message_link(event):
    return f"https://discord.com/channels/{event['guild_id']}/{event['channel_id']}/{event['message_id']}"


class CalendarStore:
    def __init__(self, db, clock=time.time):
        self.db = db
        self.clock = clock
        migrate(db, "calendar", 1, SCHEMA)

    def now(self):
        return int(self.clock())

    def find(self, guild_id, event_id):
        event = self.db.execute(
            "SELECT * FROM calendar_events WHERE guild_id=? AND id=?", (guild_id, event_id)
        ).fetchone()
        if event is None or event["message_id"] is None:
            raise UserError("Nie znaleziono wydarzenia o tym numerze na serwerze.")
        return event

    def from_message(self, guild_id, message_id):
        event = self.db.execute(
            "SELECT * FROM calendar_events WHERE guild_id=? AND message_id=?", (guild_id, message_id)
        ).fetchone()
        if event is None:
            raise UserError("Ta karta wydarzenia jest już niedostępna.")
        return event

    def create(self, guild_id, channel_id, owner_id, title, description, starts_at, capacity):
        now = self.now()
        title, description = title.strip(), description.strip()
        if not title or len(title) > 100 or len(description) > 750:
            raise UserError("Podaj nazwę do 100 znaków i opis do 750 znaków.")
        if not now + 60 <= starts_at <= now + 120 * DAY:
            raise UserError("Wybierz termin od minuty do 120 dni od teraz.")
        with self.db:
            count = self.db.execute(
                "SELECT count(*) FROM calendar_events WHERE guild_id=? AND status='scheduled' AND starts_at>?",
                (guild_id, now),
            ).fetchone()[0]
            if count >= ACTIVE_LIMIT:
                raise UserError(f"Na serwerze może być maksymalnie {ACTIVE_LIMIT} nadchodzących wydarzeń.")
            cursor = self.db.execute(
                """INSERT INTO calendar_events
                   (guild_id,channel_id,owner_id,title,description,starts_at,capacity,created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (guild_id, channel_id, owner_id, title, description, starts_at, capacity, now),
            )
        return self.db.execute("SELECT * FROM calendar_events WHERE id=?", (cursor.lastrowid,)).fetchone()

    def bind(self, event_id, message_id):
        with self.db:
            self.db.execute("UPDATE calendar_events SET message_id=? WHERE id=?", (message_id, event_id))

    def discard(self, event_id):
        with self.db:
            self.db.execute("DELETE FROM calendar_events WHERE id=? AND message_id IS NULL", (event_id,))

    def upcoming(self, guild_id):
        return self.db.execute(
            """SELECT * FROM calendar_events WHERE guild_id=? AND status='scheduled'
               AND starts_at>? AND message_id IS NOT NULL ORDER BY starts_at, id""",
            (guild_id, self.now()),
        ).fetchall()

    def upcoming_for_user(self, guild_id, user_id):
        return self.db.execute(
            """SELECT e.* FROM calendar_events e JOIN calendar_signups s ON s.event_id=e.id
               WHERE e.guild_id=? AND s.user_id=? AND e.status='scheduled'
               AND e.starts_at>? AND e.message_id IS NOT NULL""",
            (guild_id, user_id, self.now()),
        ).fetchall()

    def is_open(self, event):
        return event["status"] == "scheduled" and event["starts_at"] > self.now()

    def signups(self, event):
        rows = self.db.execute(
            "SELECT user_id, reserved FROM calendar_signups WHERE event_id=? ORDER BY id", (event["id"],)
        )
        confirmed, reserve = [], []
        for row in rows:
            (reserve if row["reserved"] else confirmed).append(row["user_id"])
        return confirmed, reserve

    def mark_dirty(self, event_id):
        self.db.execute("UPDATE calendar_events SET dirty=1, retry_at=0 WHERE id=?", (event_id,))

    def join(self, event, user_id):
        if not self.is_open(event):
            raise UserError("Zapisy na to wydarzenie są zamknięte.")
        event_id = event["id"]
        with self.db:
            confirmed, reserve = self.signups(event)
            if user_id in confirmed:
                return None, False
            if user_id in reserve:
                return reserve.index(user_id) + 1, False
            reserved = len(confirmed) >= event["capacity"]
            if reserved and len(reserve) >= WAIT_LIMIT:
                raise UserError("Lista rezerwowa jest pełna.")
            self.db.execute(
                "INSERT INTO calendar_signups(event_id,user_id,reserved) VALUES (?,?,?)", (event_id, user_id, reserved)
            )
            self.mark_dirty(event_id)
        return len(reserve) + 1 if reserved else None, True

    def leave(self, event, user_id):
        if not self.is_open(event):
            raise UserError("Zapisy na to wydarzenie są zamknięte.")
        event_id = event["id"]
        with self.db:
            removed = self.db.execute(
                "DELETE FROM calendar_signups WHERE event_id=? AND user_id=? RETURNING reserved", (event_id, user_id)
            ).fetchone()
            if removed is None:
                return False
            if not removed["reserved"]:
                self.db.execute(
                    """UPDATE calendar_signups SET reserved=0,promotion_pending=1
                       WHERE id=(SELECT id FROM calendar_signups WHERE event_id=? AND reserved=1 ORDER BY id LIMIT 1)""",
                    (event_id,),
                )
            self.mark_dirty(event_id)
        return True

    def cancel(self, event):
        if not self.is_open(event):
            raise UserError("Możesz odwołać wydarzenie tylko przed jego rozpoczęciem.")
        with self.db:
            self.db.execute("UPDATE calendar_events SET status='cancelled' WHERE id=?", (event["id"],))
            self.mark_dirty(event["id"])

    def panel_deleted(self, guild_id, channel_id, message_ids=None):
        query = """UPDATE calendar_events SET status='cancelled',dirty=0,retry_at=0
                   WHERE guild_id=? AND channel_id=? AND status='scheduled'"""
        args = (guild_id, channel_id)
        with self.db:
            if message_ids is None:
                self.db.execute(query, args)
            else:
                self.db.executemany(query + " AND message_id=?", ((*args, message_id) for message_id in message_ids))

    def advance(self):
        now = self.now()
        with self.db:
            self.db.execute(
                """UPDATE calendar_events SET status='started',dirty=1,retry_at=0
                   WHERE status='scheduled' AND starts_at<=? AND message_id IS NOT NULL""",
                (now,),
            )
            self.db.execute(
                """DELETE FROM calendar_events WHERE
                   (message_id IS NULL AND created_at<?) OR (status<>'scheduled' AND starts_at<?)""",
                (now - 30 * 60, now - 30 * DAY),
            )

    def dirty(self):
        return self.db.execute(
            """SELECT guild_id,id FROM calendar_events WHERE dirty=1 AND retry_at<=?
               ORDER BY retry_at,id LIMIT 12""",
            (self.now(),),
        ).fetchall()

    def panel_result(self, event_id, *, retry=False):
        with self.db:
            self.db.execute(
                "UPDATE calendar_events SET dirty=?, retry_at=? WHERE id=?",
                (int(retry), self.now() + 120 if retry else 0, event_id),
            )

    def pending(self):
        now = self.now()
        return self.db.execute(
            """SELECT e.*, s.id AS signup_id,s.user_id,s.promotion_pending,
                      (s.reminder_sent=0 AND e.starts_at<=?) AS reminder_pending
               FROM calendar_signups s JOIN calendar_events e ON e.id=s.event_id
               WHERE e.status='scheduled' AND e.message_id IS NOT NULL AND e.starts_at>? AND s.reserved=0
                 AND (s.promotion_pending=1 OR (s.reminder_sent=0 AND e.starts_at<=?))
               ORDER BY s.promotion_pending DESC,e.starts_at,s.id LIMIT 24""",
            (now + REMIND_BEFORE, now, now + REMIND_BEFORE),
        ).fetchall()

    def claim(self, notification):
        with self.db:
            return bool(self.db.execute(
                """UPDATE calendar_signups SET promotion_pending=0,reminder_sent=max(reminder_sent,?)
                   WHERE id=? AND reserved=0 AND (promotion_pending=1 OR (?=1 AND reminder_sent=0)) AND EXISTS (
                       SELECT 1 FROM calendar_events WHERE id=event_id AND status='scheduled' AND starts_at>?
                   )""",
                (notification["reminder_pending"], notification["signup_id"],
                 notification["reminder_pending"], self.now()),
            ).rowcount)


def event_embed(event, store):
    confirmed, reserve = store.signups(event)
    active = store.is_open(event)
    status = "🔴 Odwołane" if event["status"] == "cancelled" else ("🟢 Zapisy otwarte" if active else "🏁 Rozpoczęte")
    embed = card("Wydarzenia", colour=SUCCESS if active else MUTED, title=f"📅 {event['title']}",
                 description=event["description"] or None)
    embed.add_field(name="Start", value=f"<t:{event['starts_at']}:F> · <t:{event['starts_at']}:R>", inline=False)
    embed.add_field(name="Organizator", value=f"<@{event['owner_id']}>", inline=False)
    embed.add_field(name="Status", value=status)
    embed.add_field(name="Zapisani", value=f"**{len(confirmed)}/{event['capacity']}**")
    embed.add_field(name="Rezerwa", value=str(len(reserve)))
    if active and len(confirmed) == event["capacity"]:
        embed.add_field(name="Lista rezerwowa", value="Po zwolnieniu miejsca bot awansuje pierwszą osobę z kolejki.",
                        inline=False)
    embed.set_footer(text=f"Wydarzenie #{event['id']}")
    return embed


class CalendarPanel(SafeView):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Zapisz się", emoji="📅", style=discord.ButtonStyle.success, custom_id="calendar:join")
    async def join(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self.cog.signup(interaction, joining=True)

    @discord.ui.button(label="Wypisz się", style=discord.ButtonStyle.secondary, custom_id="calendar:leave")
    async def leave(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self.cog.signup(interaction, joining=False)


class Events(commands.Cog):
    group = app_commands.Group(name="wydarzenia", description="Kalendarz i zapisy na wydarzenia serwera", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.store = CalendarStore(bot.db)
        self.locks = WeakValueDictionary()
        self.panel = CalendarPanel(self)
        # Use one persistent dispatcher without retaining views per public message.
        self.panel_layout = CalendarPanel(self)
        self.panel_layout.stop()

    async def cog_load(self):
        self.bot.add_view(self.panel)
        self.tick.start()

    async def cog_unload(self):
        self.panel.stop()
        worker = self.tick.get_task()
        self.tick.cancel()
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)

    def lock(self, event_id):
        lock = self.locks.get(event_id)
        if lock is None:
            lock = self.locks[event_id] = asyncio.Lock()
        return lock

    async def refresh(self, event, message=None):
        try:
            async with asyncio.timeout(8):
                if message is None:
                    channel = self.bot.get_partial_messageable(event["channel_id"], guild_id=event["guild_id"])
                    message = channel.get_partial_message(event["message_id"])
                await message.edit(embed=event_embed(event, self.store),
                                   view=self.panel_layout if self.store.is_open(event) else None,
                                   allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            self.store.panel_deleted(event["guild_id"], event["channel_id"], (event["message_id"],))
            self.store.panel_result(event["id"])
        except discord.Forbidden as error:
            log_error(LOG, "Brak dostępu do karty wydarzenia", error)
            self.store.panel_result(event["id"])
        except (discord.HTTPException, OSError, TimeoutError) as error:
            log_error(LOG, "Nie udało się odświeżyć karty wydarzenia", error)
            self.store.panel_result(event["id"], retry=True)
        else:
            self.store.panel_result(event["id"])

    async def signup(self, interaction, *, joining):
        if interaction.guild_id is None or interaction.message is None or interaction.user.bot:
            raise UserError("Zapisy są dostępne dla użytkowników tego serwera.")
        await defer(interaction)
        event = self.store.from_message(interaction.guild_id, interaction.message.id)
        async with self.lock(event["id"]):
            event = self.store.find(interaction.guild_id, event["id"])
            if joining:
                position, changed = self.store.join(event, interaction.user.id)
                if position:
                    response = f"⏳ Jesteś na liście rezerwowej. Twoje miejsce w kolejce to **{position}**."
                else:
                    response = "✅ Masz miejsce. Bot spróbuje przypomnieć Ci o wydarzeniu w wiadomości prywatnej."
            else:
                changed = self.store.leave(event, interaction.user.id)
                response = "Wypisano Cię z wydarzenia." if changed else "Nie masz zapisu na to wydarzenie."
            if changed:
                await self.refresh(event, interaction.message)
        await reply(interaction, response)

    @group.command(name="utworz", description="Opublikuj kartę nadchodzącego wydarzenia")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(nazwa="Nazwa wydarzenia", termin="Np. 2h albo 2027-01-15T20:00:00+01:00",
                           miejsca="Liczba miejsc", opis="Krótki opis wydarzenia", kanal="Kanał publikacji karty")
    async def create_event(self, interaction: discord.Interaction, nazwa: app_commands.Range[str, 1, 100],
                           termin: app_commands.Range[str, 1, 40], miejsca: app_commands.Range[int, 1, 50],
                           opis: app_commands.Range[str, 1, 750] | None = None, kanal: discord.TextChannel | None = None):
        channel = kanal or interaction.channel
        if not isinstance(channel, discord.TextChannel):
            raise UserError("Wybierz kanał tekstowy do publikacji.")
        if not channel.permissions_for(interaction.user).view_channel:
            raise UserError("Wybierz kanał, do którego masz dostęp.")
        permissions = channel.permissions_for(interaction.guild.me)
        if not all((permissions.view_channel, permissions.send_messages, permissions.embed_links)):
            raise UserError("Bot potrzebuje w tym kanale dostępu, wysyłania wiadomości i osadzania linków.")
        await defer(interaction)
        start = parse_date(termin, self.store.now())
        event = self.store.create(interaction.guild_id, channel.id, interaction.user.id, nazwa, opis or "", start, miejsca)
        try:
            message = await channel.send(embed=event_embed(event, self.store), view=self.panel_layout,
                                         allowed_mentions=discord.AllowedMentions.none())
        except (Exception, asyncio.CancelledError):
            self.store.discard(event["id"])
            raise
        self.store.bind(event["id"], message.id)
        await reply(interaction, f"📅 Opublikowano wydarzenie **#{event['id']}**. [Przejdź do zapisów]({message.jump_url})")

    @group.command(name="lista", description="Zobacz nadchodzące wydarzenia dostępne dla Ciebie")
    async def calendar(self, interaction: discord.Interaction):
        lines = []
        for event in self.store.upcoming(interaction.guild_id):
            channel = interaction.guild.get_channel(event["channel_id"])
            if channel is None:
                continue
            permissions = channel.permissions_for(interaction.user)
            if not (permissions.view_channel and permissions.read_message_history):
                continue
            name = " ".join(event["title"].split())
            if len(name) > 60:
                name = name[:59] + "…"
            name = discord.utils.escape_markdown(discord.utils.escape_mentions(name))
            lines.append(f"**#{event['id']} · {name}**\n<t:{event['starts_at']}:F> · [Zapisy]({message_link(event)})")
        if not lines:
            lines.append("Brak nadchodzących wydarzeń.")
        embeds = [card("Wydarzenia", title="📅 Kalendarz serwera",
                       description="\n\n".join(lines[index:index + 10]))
                  for index in range(0, len(lines), 10)]
        await reply(interaction, embeds=embeds)

    @group.command(name="odwolaj", description="Odwołaj zaplanowane wydarzenie")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(numer="Numer z karty wydarzenia lub kalendarza")
    async def cancel_event(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        await defer(interaction)
        async with self.lock(numer):
            event = self.store.find(interaction.guild_id, numer)
            self.store.cancel(event)
            await self.refresh(self.store.find(interaction.guild_id, numer))
        await reply(interaction, f"Odwołano wydarzenie **#{numer}**.")

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent):
        guild_id, user_id = payload.guild_id, payload.user.id
        for row in self.store.upcoming_for_user(guild_id, user_id):
            async with self.lock(row["id"]):
                event = self.store.find(guild_id, row["id"])
                if self.store.is_open(event):
                    self.store.leave(event, user_id)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if payload.guild_id is not None:
            self.store.panel_deleted(payload.guild_id, payload.channel_id, (payload.message_id,))

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        if payload.guild_id is not None:
            self.store.panel_deleted(payload.guild_id, payload.channel_id, payload.message_ids)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        self.store.panel_deleted(channel.guild.id, channel.id)

    async def deliver(self, notification):
        # Consume before sending so a restart immediately after delivery cannot send the same DM again.
        if not self.store.claim(notification):
            return
        promoted = notification["promotion_pending"]
        text = "Zwolniło się dla Ciebie miejsce" if promoted else "Przypomnienie o wydarzeniu"
        details = f"**{discord.utils.escape_markdown(notification['title'])}**\n<t:{notification['starts_at']}:F>"
        embed = card("Wydarzenia", title=f"📅 {text}",
                     description=f"{details}\n[Otwórz kartę wydarzenia]({message_link(notification)})")
        user_id = notification["user_id"]
        try:
            async with asyncio.timeout(8):
                user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
                await user.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            if promoted:
                try:
                    async with asyncio.timeout(8):
                        channel = self.bot.get_partial_messageable(notification["channel_id"], guild_id=notification["guild_id"])
                        member = discord.Object(id=user_id)
                        await channel.send(f"<@{user_id}> ✅ Zwolniło się dla Ciebie miejsce. "
                                           f"[Otwórz kartę wydarzenia]({message_link(notification)})",
                                           allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False))
                except (discord.HTTPException, OSError, TimeoutError) as error:
                    log_error(LOG, "Nie udało się powiadomić osoby z rezerwy", error)
        except (discord.HTTPException, OSError, TimeoutError) as error:
            log_error(LOG, "Nie udało się dostarczyć przypomnienia o wydarzeniu", error)

    @tasks.loop(seconds=30)
    async def tick(self):
        self.store.advance()
        pending = self.store.pending()
        for offset in range(0, len(pending), 6):
            await asyncio.gather(*(self.deliver(row) for row in pending[offset:offset + 6]))
        for row in self.store.dirty():
            async with self.lock(row["id"]):
                event = self.store.find(row["guild_id"], row["id"])
                if event["dirty"] and event["retry_at"] <= self.store.now():
                    await self.refresh(event)

    @tick.before_loop
    async def before_tick(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Events(bot))
