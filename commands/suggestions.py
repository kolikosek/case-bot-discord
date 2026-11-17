import asyncio
import logging
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands

from utils.common import UserError, admin, defer, log_error, migrate, rate_check, reply, report_error
from utils.style import DANGER, SUCCESS, WARNING, card


LOG = logging.getLogger("discordbot.suggestions")
STATES = {
    "review": ("💬 Do rozważenia", None),
    "planned": ("📅 W planie", WARNING),
    "implemented": ("✅ Wdrożone", SUCCESS),
    "rejected": ("⛔ Odrzucone", DANGER),
}
CLOSED_STATES = {"implemented", "rejected"}
ARCHIVED_THREAD = 50083


class SuggestionVote(discord.ui.DynamicItem[discord.ui.Button], template=r"pomysl:(up|down):([0-9]{1,19})"):
    def __init__(self, suggestion_id, direction):
        super().__init__(discord.ui.Button(
            label="Za" if direction == "up" else "Przeciw",
            emoji="👍" if direction == "up" else "👎",
            style=discord.ButtonStyle.success if direction == "up" else discord.ButtonStyle.secondary,
            custom_id=f"pomysl:{direction}:{suggestion_id}",
        ))
        self.suggestion_id = suggestion_id
        self.direction = direction

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match[2]), match[1])

    async def callback(self, interaction):
        if not await rate_check(interaction):
            return
        try:
            cog = interaction.client.get_cog("Suggestions")
            if cog is None:
                raise UserError("Głosowanie jest chwilowo niedostępne.")
            await cog.vote(interaction, self.suggestion_id, self.direction)
        except Exception as error:
            await report_error(interaction, error)


def ballot(suggestion):
    if suggestion["status"] in CLOSED_STATES:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(SuggestionVote(suggestion["id"], "up"))
    view.add_item(SuggestionVote(suggestion["id"], "down"))
    return view


def suggestion_card(suggestion, up=0, down=0):
    label, colour = STATES[suggestion["status"]]
    embed = card("Pomysły", title=f"💡 #{suggestion['id']} · {suggestion['title']}",
                 description=suggestion["description"], colour=colour)
    embed.add_field(name="Autor", value=f"<@{suggestion['author_id']}>")
    embed.add_field(name="Status", value=label)
    embed.add_field(name="Głosy", value=f"👍 **{up}** · 👎 **{down}**")
    if suggestion["reason"]:
        embed.add_field(name="Decyzja administracji", value=suggestion["reason"], inline=False)
    embed.set_footer(text="Głosowanie zakończone" if suggestion["status"] in CLOSED_STATES
                     else "Możesz zmienić głos lub wycofać go tym samym przyciskiem.")
    return embed


def card_edit_problem(error):
    if isinstance(error, discord.NotFound):
        return "Wiadomość z pomysłem lub jej wątek nie istnieje."
    if getattr(error, "code", None) == ARCHIVED_THREAD:
        return "Wątek pomysłu jest w archiwum. Poproś administrację o jego ponowne otwarcie."
    if isinstance(error, discord.Forbidden):
        return "Bot utracił dostęp do wiadomości z pomysłem."
    return "Karty pomysłu chwilowo nie można odświeżyć."


class Suggestions(commands.GroupCog, group_name="pomysl", group_description="Pomysły i głosowania społeczności"):
    def __init__(self, bot):
        self.bot = bot
        self.locks = WeakValueDictionary()
        migrate(bot.db, "suggestions", 1, """
            CREATE TABLE suggestion_settings (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL
            );
            CREATE TABLE suggestions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER UNIQUE,
                author_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'review'
                    CHECK (status IN ('review', 'planned', 'implemented', 'rejected')),
                reason TEXT
            );
            CREATE TABLE suggestion_votes (
                suggestion_id INTEGER NOT NULL REFERENCES suggestions(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL,
                direction TEXT NOT NULL CHECK (direction IN ('up', 'down')),
                PRIMARY KEY (suggestion_id, user_id)
            );
        """)

    async def cog_load(self):
        self.bot.add_dynamic_items(SuggestionVote)

    async def cog_unload(self):
        self.bot.remove_dynamic_items(SuggestionVote)

    def find(self, guild_id, suggestion_id):
        row = self.bot.db.execute("SELECT * FROM suggestions WHERE guild_id=? AND id=?",
                                  (guild_id, suggestion_id)).fetchone()
        if row is None:
            raise UserError("Nie ma pomysłu o tym numerze na tym serwerze.")
        return row

    def render(self, suggestion):
        counts = dict(self.bot.db.execute(
            "SELECT direction, COUNT(*) FROM suggestion_votes WHERE suggestion_id=? GROUP BY direction",
            (suggestion["id"],),
        ))
        return suggestion_card(suggestion, up=counts.get("up", 0), down=counts.get("down", 0))

    def bind_message(self, suggestion, message):
        with self.bot.db:
            self.bot.db.execute("UPDATE suggestions SET channel_id=?, message_id=? WHERE id=?",
                                (message.channel.id, message.id, suggestion["id"]))

    def set_vote(self, suggestion_id, user_id, direction):
        db = self.bot.db
        with db:
            previous = db.execute("SELECT direction FROM suggestion_votes WHERE suggestion_id=? AND user_id=?",
                                  (suggestion_id, user_id)).fetchone()
            if previous is not None and previous["direction"] == direction:
                db.execute("DELETE FROM suggestion_votes WHERE suggestion_id=? AND user_id=?", (suggestion_id, user_id))
                return "Twój głos został wycofany."
            db.execute("""INSERT INTO suggestion_votes VALUES (?, ?, ?)
                          ON CONFLICT (suggestion_id, user_id) DO UPDATE SET direction=excluded.direction""",
                       (suggestion_id, user_id, direction))
        return "Twój głos za został zapisany." if direction == "up" else "Twój głos przeciw został zapisany."

    async def vote(self, interaction, suggestion_id, direction):
        if interaction.guild is None or interaction.message is None or interaction.user.bot:
            raise UserError("Zagłosuj jako członek serwera z karty pomysłu.")
        await defer(interaction)
        async with self.locks.setdefault(suggestion_id, asyncio.Lock()):
            suggestion = self.find(interaction.guild_id, suggestion_id)
            message = interaction.message
            if suggestion["message_id"] is None:
                # The card can survive a restart between Discord accepting it and saving its ID.
                parent_id = getattr(message.channel, "parent_id", None)
                if (message.author.id == self.bot.user.id
                        and suggestion["channel_id"] in (message.channel.id, parent_id)):
                    self.bind_message(suggestion, message)
                    suggestion = self.find(interaction.guild_id, suggestion_id)
            if (suggestion["channel_id"] != interaction.channel_id
                    or suggestion["message_id"] != message.id):
                raise UserError("Użyj przycisków pod oryginalną wiadomością z pomysłem.")
            if suggestion["status"] in CLOSED_STATES:
                raise UserError("Głosowanie w tym pomyśle jest zakończone.")
            notice = self.set_vote(suggestion_id, interaction.user.id, direction)
            try:
                await message.edit(embed=self.render(suggestion), allowed_mentions=discord.AllowedMentions.none())
            except (discord.HTTPException, OSError) as error:
                log_error(LOG, "Nie udało się odświeżyć głosowania", error)
                notice += "\n" + card_edit_problem(error)
        await reply(interaction, notice)

    @app_commands.command(name="kanal", description="Ustaw kanał tekstowy lub forum dla nowych pomysłów")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(kanal="Miejsce publikacji nowych pomysłów")
    async def configure(self, interaction: discord.Interaction, kanal: discord.TextChannel | discord.ForumChannel):
        if interaction.guild is None or not admin(interaction):
            raise UserError("Kanał pomysłów ustawia administrator serwera.")
        if isinstance(kanal, discord.ForumChannel) and kanal.flags.require_tag:
            raise UserError("Wybierz forum bez wymaganych tagów lub kanał tekstowy.")
        permissions = kanal.permissions_for(interaction.guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links
                and permissions.read_message_history):
            raise UserError("Bot potrzebuje na tym kanale dostępu, wysyłania wiadomości, osadzania linków i historii.")
        with self.bot.db:
            self.bot.db.execute("""INSERT INTO suggestion_settings VALUES (?, ?)
                                  ON CONFLICT (guild_id) DO UPDATE SET channel_id=excluded.channel_id""",
                                (interaction.guild_id, kanal.id))
        await reply(interaction, f"💡 Nowe pomysły będą publikowane na {kanal.mention}.")

    @app_commands.command(name="dodaj", description="Opublikuj pomysł i otwórz głosowanie")
    @app_commands.guild_only()
    @app_commands.describe(tytul="Krótka nazwa pomysłu", opis="Co proponujesz i dlaczego?")
    async def add(self, interaction: discord.Interaction, tytul: app_commands.Range[str, 1, 90],
                  opis: app_commands.Range[str, 1, 1500]):
        if interaction.guild is None:
            raise UserError("Pomysły można zgłaszać na serwerze.")
        title, description = tytul.strip(), opis.strip()
        if not title or not description:
            raise UserError("Podaj tytuł i opis pomysłu.")
        settings = self.bot.db.execute("SELECT channel_id FROM suggestion_settings WHERE guild_id=?",
                                       (interaction.guild_id,)).fetchone()
        channel = interaction.guild.get_channel(settings["channel_id"]) if settings else None
        if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
            raise UserError("Poproś administratora o wybranie kanału przez `/pomysl kanal`.")
        if not channel.permissions_for(interaction.user).view_channel:
            raise UserError("Potrzebujesz dostępu do kanału pomysłów, aby zgłosić propozycję.")
        await defer(interaction)
        with self.bot.db:
            suggestion_id = self.bot.db.execute(
                "INSERT INTO suggestions (guild_id, channel_id, author_id, title, description) VALUES (?, ?, ?, ?, ?)",
                (interaction.guild_id, channel.id, interaction.user.id, title, description),
            ).lastrowid
        suggestion = self.find(interaction.guild_id, suggestion_id)
        kwargs = {"embed": self.render(suggestion), "view": ballot(suggestion),
                  "allowed_mentions": discord.AllowedMentions.none()}
        try:
            if isinstance(channel, discord.ForumChannel):
                thread = await channel.create_thread(name=f"#{suggestion_id} · {title}"[:100], **kwargs)
                message = thread.message
            else:
                message = await channel.send(**kwargs)
        except discord.HTTPException as error:
            if 400 <= error.status < 500:
                with self.bot.db:
                    self.bot.db.execute("DELETE FROM suggestions WHERE id=? AND message_id IS NULL", (suggestion_id,))
            raise UserError("Discord nie potwierdził publikacji. Sprawdź kanał pomysłów przed ponowną próbą.") from error
        self.bind_message(suggestion, message)
        await reply(interaction, f"💡 Pomysł **#{suggestion_id}** opublikowany. [Przejdź do głosowania]({message.jump_url})")

    @app_commands.command(name="status", description="Zmień status pomysłu i zapisz powód decyzji")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(numer="Numer z nagłówka pomysłu", stan="Nowy status", powod="Krótkie uzasadnienie decyzji")
    @app_commands.choices(stan=[app_commands.Choice(name=label, value=key) for key, (label, _) in STATES.items()])
    async def status(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1],
                     stan: app_commands.Choice[str], powod: app_commands.Range[str, 1, 1000]):
        if interaction.guild is None or not admin(interaction):
            raise UserError("Status pomysłu zmienia administrator serwera.")
        reason = powod.strip()
        if not reason:
            raise UserError("Podaj krótkie uzasadnienie decyzji.")
        await defer(interaction)
        async with self.locks.setdefault(numer, asyncio.Lock()):
            suggestion = self.find(interaction.guild_id, numer)
            if suggestion["message_id"] is None:
                raise UserError("Karta nie jest jeszcze powiązana z wiadomością. Zagłosuj na niej, jeśli została opublikowana.")
            with self.bot.db:
                self.bot.db.execute("UPDATE suggestions SET status=?, reason=? WHERE id=?", (stan.value, reason, numer))
            suggestion = self.find(interaction.guild_id, numer)
            notice = f"💡 Pomysł **#{numer}** · {STATES[stan.value][0]}"
            try:
                channel = self.bot.get_partial_messageable(suggestion["channel_id"], guild_id=interaction.guild_id)
                message = channel.get_partial_message(suggestion["message_id"])
                await message.edit(embed=self.render(suggestion), view=ballot(suggestion),
                                   allowed_mentions=discord.AllowedMentions.none())
            except (discord.HTTPException, OSError) as error:
                log_error(LOG, "Nie udało się odświeżyć statusu pomysłu", error)
                notice += "\nZapisano decyzję. " + card_edit_problem(error)
                if not isinstance(error, discord.NotFound):
                    notice += " Gdy karta znów będzie dostępna, ponów komendę."
        await reply(interaction, notice)


async def setup(bot):
    await bot.add_cog(Suggestions(bot))
