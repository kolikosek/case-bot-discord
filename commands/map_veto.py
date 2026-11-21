"""Standalone, persistent map veto sessions."""
import asyncio
import json
import logging
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands

from utils.common import UserError, admin, defer, log_error, migrate, rate_check, reply, report_error
from utils.style import card
from .tournament_match import map_change, map_phase
from .tournament_store import DEFAULT_MAPS, parse_maps


LOG = logging.getLogger("discordbot.map_veto")
NO_MENTIONS = discord.AllowedMentions.none()
SCHEMA = """
CREATE TABLE standalone_map_veto (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER UNIQUE,
    creator_id INTEGER NOT NULL,
    captain_a_id INTEGER NOT NULL,
    captain_b_id INTEGER NOT NULL,
    best_of INTEGER NOT NULL CHECK(best_of IN (1,3,5)),
    maps_json TEXT NOT NULL DEFAULT '[]',
    remaining_maps_json TEXT NOT NULL,
    veto_json TEXT NOT NULL DEFAULT '[]',
    next_side INTEGER NOT NULL DEFAULT 0 CHECK(next_side IN (0,1)),
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','finished')),
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX standalone_map_veto_guild ON standalone_map_veto(guild_id,status,id);
"""


def render(session):
    maps = json.loads(session["maps_json"])
    remaining = json.loads(session["remaining_maps_json"])
    history = json.loads(session["veto_json"])
    best_of = session["best_of"]
    active = session["status"] == "active"
    phase, _ = map_phase(session, best_of) if active else (None, [])
    side = session["next_side"]
    embed = card("Veto map", title=f"🗺️ Veto map · BO{best_of}",
                 description="Samodzielna rozgrywka veto — bez tworzenia turnieju.",
                 colour=0xF5B942 if active else 0x2FBF87)
    embed.add_field(name="🔵 Strona A", value=f"Kapitan: <@{session['captain_a_id']}>", inline=True)
    embed.add_field(name="🔴 Strona B", value=f"Kapitan: <@{session['captain_b_id']}>", inline=True)
    if active:
        action = "banuje mapę" if phase == "ban" else "wybiera mapę"
        captain = session["captain_a_id"] if side == 0 else session["captain_b_id"]
        embed.add_field(name="🎯 Ruch", value=f"<@{captain}> {action} · strona **{'A' if side == 0 else 'B'}**", inline=False)
        embed.add_field(name="Dostępne mapy", value=" • ".join(discord.utils.escape_markdown(name) for name in remaining),
                        inline=False)
    else:
        embed.add_field(name="✅ Veto zakończone", value="Ustalona kolejność map:", inline=False)
    if maps:
        embed.add_field(name="Kolejność map", value="\n".join(f"`{i}.` **{discord.utils.escape_markdown(name)}**"
                                                                  for i, name in enumerate(maps, 1)), inline=False)
    if history:
        lines = [f"{'⛔ Ban' if move['phase'] == 'ban' else '✅ Wybór'} · strona **{'A' if move['side'] == 0 else 'B'}** · "
                 f"{discord.utils.escape_markdown(move['map'])}" for move in history[-8:]]
        embed.add_field(name="Przebieg", value="\n".join(lines), inline=False)
    embed.set_footer(text=f"Sesja veto #{session['id']} · ruchy zapisują się automatycznie")
    return embed


def controls(session):
    if session["status"] != "active":
        return None
    remaining = json.loads(session["remaining_maps_json"])
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Select(
        custom_id=f"mapveto:{session['guild_id']}:{session['revision']}",
        placeholder=f"Kapitan {'A' if session['next_side'] == 0 else 'B'} · wybierz mapę",
        options=[discord.SelectOption(label=name, value=name) for name in remaining],
    ))
    view.stop()
    return view


async def route(interaction, guild_id, revision, selected):
    if not await rate_check(interaction):
        return
    try:
        cog = interaction.client.get_cog("StandaloneMapVeto")
        if cog is None:
            raise UserError("Panel veto map jest chwilowo niedostępny.")
        await cog.choose(interaction, guild_id, revision, selected)
    except Exception as error:
        await report_error(interaction, error)


class MapVetoSelect(discord.ui.DynamicItem[discord.ui.Select],
                    template=r"mapveto:([0-9]{1,19}):([0-9]{1,19})"):
    def __init__(self, item, guild_id, revision):
        super().__init__(item)
        self.guild_id, self.revision = guild_id, revision

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(item, int(match[1]), int(match[2]))

    async def callback(self, interaction):
        if self.item.values:
            await route(interaction, self.guild_id, self.revision, self.item.values[0])


class StandaloneMapVeto(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.locks = WeakValueDictionary()
        migrate(self.db, "standalone_map_veto", 1, SCHEMA)

    async def cog_load(self):
        self.bot.add_dynamic_items(MapVetoSelect)

    async def cog_unload(self):
        self.bot.remove_dynamic_items(MapVetoSelect)

    def lock(self, message_id):
        return self.locks.setdefault(message_id, asyncio.Lock())

    @app_commands.command(name="veto", description="Uruchom samodzielne veto map poza turniejem")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.choices(seria=[app_commands.Choice(name=f"BO{i}", value=i) for i in (1, 3, 5)])
    @app_commands.describe(seria="Długość serii map", strona_a="Kapitan wybierający pierwszy",
                           strona_b="Kapitan drugiej strony", mapy="Opcjonalna pula; domyślnie pula serwera")
    async def start(self, interaction: discord.Interaction, seria: int, strona_a: discord.Member,
                    strona_b: discord.Member, mapy: app_commands.Range[str, 1, 400] | None = None):
        if interaction.guild_id is None or not admin(interaction):
            raise UserError("Samodzielne veto uruchamia administrator serwera.")
        if strona_a.bot or strona_b.bot or strona_a.id == strona_b.id:
            raise UserError("Wybierz dwóch różnych kapitanów, którzy nie są botami.")
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            raise UserError("Uruchom veto na kanale tekstowym.")
        permissions = channel.permissions_for(interaction.guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
            raise UserError("Bot potrzebuje dostępu do kanału, wysyłania wiadomości i osadzania linków.")
        if mapy:
            pool = parse_maps(mapy)
        else:
            row = self.db.execute("SELECT maps_json FROM tournament_settings WHERE guild_id=?",
                                  (interaction.guild_id,)).fetchone()
            pool = json.loads(row["maps_json"]) if row else list(DEFAULT_MAPS)
        if len(pool) < max(2, seria):
            raise UserError(f"Dla BO{seria} podaj co najmniej {max(2, seria)} map.")

        await defer(interaction)
        with self.db:
            cursor = self.db.execute("""INSERT INTO standalone_map_veto
                (guild_id,channel_id,creator_id,captain_a_id,captain_b_id,best_of,remaining_maps_json)
                VALUES (?,?,?,?,?,?,?)""",
                (interaction.guild_id, channel.id, interaction.user.id, strona_a.id, strona_b.id, seria,
                 json.dumps(pool, ensure_ascii=False)))
            session_id = cursor.lastrowid
        session = self.db.execute("SELECT * FROM standalone_map_veto WHERE id=?", (session_id,)).fetchone()
        try:
            message = await channel.send(embed=render(session), view=controls(session), allowed_mentions=NO_MENTIONS)
            with self.db:
                self.db.execute("UPDATE standalone_map_veto SET message_id=? WHERE id=?", (message.id, session_id))
        except (discord.HTTPException, OSError, TimeoutError) as error:
            with self.db:
                self.db.execute("DELETE FROM standalone_map_veto WHERE id=?", (session_id,))
            log_error(LOG, "Nie udało się opublikować samodzielnego veto map", error)
            await reply(interaction, "Nie udało się opublikować panelu. Sprawdź uprawnienia bota w tym kanale.")
            return
        await reply(interaction, f"🗺️ Uruchomiono veto **BO{seria}**. Panel: {message.jump_url}")

    async def choose(self, interaction, guild_id, revision, selected):
        if interaction.guild_id != guild_id or interaction.message is None or interaction.user.bot:
            raise UserError("Otwórz panel veto na tym serwerze.")
        message_id = interaction.message.id
        async with self.lock(message_id):
            session = self.db.execute("SELECT * FROM standalone_map_veto WHERE guild_id=? AND message_id=?",
                                      (guild_id, message_id)).fetchone()
            if session is None:
                raise UserError("Ta sesja veto nie jest już dostępna.")
            if session["status"] != "active":
                raise UserError("Veto zostało już zakończone.")
            if session["revision"] != revision:
                await interaction.message.edit(embed=render(session), view=controls(session),
                                               allowed_mentions=NO_MENTIONS)
                raise UserError("Panel został odświeżony. Wybierz mapę z aktualnej listy.")
            expected = session["captain_a_id"] if session["next_side"] == 0 else session["captain_b_id"]
            if interaction.user.id != expected:
                raise UserError(f"Teraz wybiera kapitan strony {'A' if session['next_side'] == 0 else 'B'}.")
            pseudo_match = {key: session[key] for key in ("best_of", "maps_json", "remaining_maps_json", "veto_json", "next_side")}
            maps, remaining, history, next_side = map_change(pseudo_match, session["best_of"], selected,
                                                             interaction.user.id)
            with self.db:
                self.db.execute("""UPDATE standalone_map_veto SET maps_json=?,remaining_maps_json=?,veto_json=?,
                    next_side=?,status=?,revision=revision+1 WHERE id=? AND revision=?""",
                    (json.dumps(maps, ensure_ascii=False), json.dumps(remaining, ensure_ascii=False),
                     json.dumps(history, ensure_ascii=False), next_side, "active" if remaining else "finished",
                     session["id"], revision))
            current = self.db.execute("SELECT * FROM standalone_map_veto WHERE id=?", (session["id"],)).fetchone()
            await defer(interaction)
            try:
                await interaction.message.edit(embed=render(current), view=controls(current),
                                               allowed_mentions=NO_MENTIONS)
            except discord.HTTPException as error:
                log_error(LOG, "Nie udało się odświeżyć panelu samodzielnego veto", error)
                await reply(interaction, "Zapisano wybór, ale Discord nie odświeżył karty. Kliknij ponownie po chwili.")
                return
            move = history[-1]
            action = "Zbanowano" if move["phase"] == "ban" else "Wybrano"
            await reply(interaction, f"{action} **{discord.utils.escape_markdown(selected)}**.")


async def setup(bot):
    await bot.add_cog(StandaloneMapVeto(bot))
