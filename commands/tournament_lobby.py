"""Private Discord match threads and temporary voice channels."""
import asyncio
import logging
import secrets
import time
from weakref import WeakValueDictionary

import aiohttp
import discord

from utils.common import UserError, admin, log_error, migrate
from utils.style import card


LOG = logging.getLogger("discordbot.tournaments.lobby")
NO_MENTIONS = discord.AllowedMentions.none()
NETWORK_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, TimeoutError)
THREAD_PERMISSIONS = (
    "view_channel", "create_private_threads", "manage_threads", "send_messages_in_threads",
    "embed_links", "read_message_history",
)
LOBBY_MATCH_STATES = ("ready", "veto", "live")
RETRY_SECONDS = 90


def voice_overwrites(guild, players):
    bot = guild.me
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False, connect=False),
        bot: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, manage_channels=True),
    }
    for player_id in players:
        player = guild.get_member(player_id) or discord.Object(player_id, type=discord.Member)
        overwrites[player] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
    return overwrites


class TournamentLobby:
    def __init__(self, cog):
        self.cog, self.bot = cog, cog.bot
        self.db = self.bot.db
        self.locks = WeakValueDictionary()
        migrate(self.db, "tournament_lobby", 1, """
            CREATE TABLE tournament_lobby_settings (
                guild_id INTEGER PRIMARY KEY,
                category_id INTEGER NOT NULL
            );
            CREATE TABLE tournament_lobbies (
                match_id INTEGER PRIMARY KEY REFERENCES tournament_matches(id) ON DELETE CASCADE,
                team_a_id INTEGER NOT NULL,
                team_b_id INTEGER NOT NULL,
                token TEXT NOT NULL UNIQUE,
                thread_id INTEGER UNIQUE,
                previous_thread_id INTEGER,
                access_ready INTEGER NOT NULL DEFAULT 0 CHECK(access_ready IN (0,1)),
                voice_a_id INTEGER,
                voice_b_id INTEGER,
                intro_message_id INTEGER,
                connection_message_id INTEGER,
                retry_at INTEGER NOT NULL DEFAULT 0,
                closed INTEGER NOT NULL DEFAULT 0 CHECK(closed IN (0,1))
            );
        """)

    def lock(self, match_id):
        return self.locks.setdefault(match_id, asyncio.Lock())

    def category_id(self, guild_id):
        row = self.db.execute("SELECT category_id FROM tournament_lobby_settings WHERE guild_id=?", (guild_id,)).fetchone()
        return row["category_id"] if row else None

    def set_category(self, guild_id, category_id):
        with self.db:
            if category_id is None:
                self.db.execute("DELETE FROM tournament_lobby_settings WHERE guild_id=?", (guild_id,))
            else:
                self.db.execute("""INSERT INTO tournament_lobby_settings VALUES (?,?)
                    ON CONFLICT(guild_id) DO UPDATE SET category_id=excluded.category_id""",
                                (guild_id, category_id))

    def get(self, match_id):
        return self.db.execute("SELECT * FROM tournament_lobbies WHERE match_id=?", (match_id,)).fetchone()

    def thread_id(self, match_id):
        row = self.db.execute("""SELECT l.thread_id FROM tournament_lobbies l
            JOIN tournament_matches m ON m.id=l.match_id
            WHERE l.match_id=? AND l.access_ready=1 AND l.team_a_id=m.team_a_id AND l.team_b_id=m.team_b_id""",
                              (match_id,)).fetchone()
        return row["thread_id"] if row else None

    def channel_id(self, tournament, match):
        row = self.get(match["id"])
        if row and (row["team_a_id"], row["team_b_id"]) == (match["team_a_id"], match["team_b_id"]):
            if row["access_ready"]:
                return row["thread_id"]
            if row["previous_thread_id"]:
                return row["previous_thread_id"]
        return tournament["channel_id"]

    def contains_thread(self, guild_id, channel_id):
        return self.db.execute("""SELECT 1 FROM tournament_lobbies l
            JOIN tournament_matches m ON m.id=l.match_id JOIN tournaments t ON t.id=m.tournament_id
            WHERE t.guild_id=? AND (l.thread_id=? OR l.previous_thread_id=?)""",
                               (guild_id, channel_id, channel_id)).fetchone() is not None

    def update(self, match_id, **fields):
        keys = ",".join(f"{field}=?" for field in fields)
        with self.db:
            self.db.execute(f"UPDATE tournament_lobbies SET {keys} WHERE match_id=?", (*fields.values(), match_id))

    def players(self, match):
        rosters = {match["team_a_id"]: [], match["team_b_id"]: []}
        for row in self.db.execute("""SELECT team_id,user_id FROM tournament_team_members
            WHERE tournament_id=? AND team_id IN (?,?) ORDER BY user_id""",
                                   (match["tournament_id"], *rosters)):
            rosters[row["team_id"]].append(row["user_id"])
        return tuple(rosters.values())

    async def find_channel(self, guild, channel_id):
        if not channel_id:
            return None
        if channel := guild.get_channel_or_thread(channel_id):
            return channel
        try:
            async with asyncio.timeout(8):
                return await guild.fetch_channel(channel_id)
        except discord.NotFound:
            return None

    def is_private_thread(self, thread, tournament):
        return (getattr(thread, "type", None) == discord.ChannelType.private_thread
                and thread.guild.id == tournament["guild_id"]
                and thread.parent_id == tournament["channel_id"]
                and thread.owner_id == self.bot.user.id)

    def choose_category(self, guild, parent):
        category_id = self.category_id(guild.id)
        if not category_id:
            voice_cog = self.bot.get_cog("TempVoice")
            if voice_cog:
                category_id = voice_cog.service.store.settings(guild.id)["category_id"]
        category = guild.get_channel(category_id) if category_id else None
        return category or parent.category

    async def private_thread(self, guild, parent, tournament, row, players):
        match_id = row["match_id"]
        thread = await self.find_channel(guild, row["thread_id"])
        if row["thread_id"] and thread is None:
            self.clear_thread(row)
            row = self.get(match_id)
        if thread is None:
            name = f"mecz-{match_id}-lobby-{row['token']}"
            # A deterministic name recovers a request accepted before the process saved its ID.
            async with asyncio.timeout(8):
                thread = next((item for item in await guild.active_threads()
                               if item.name == name and self.is_private_thread(item, tournament)), None)
            if thread is None:
                async with asyncio.timeout(8):
                    thread = await parent.create_thread(name=name, type=discord.ChannelType.private_thread,
                                                        auto_archive_duration=1440, invitable=False,
                                                        reason=f"Prywatne lobby meczu #{match_id}")
            if not self.is_private_thread(thread, tournament):
                return None
            self.update(match_id, thread_id=thread.id)
        if not self.is_private_thread(thread, tournament) or thread.invitable:
            return None
        if thread.archived:
            async with asyncio.timeout(8):
                thread = await thread.edit(archived=False, locked=False)
        if not row["access_ready"]:
            for player_id in players[0] + players[1]:
                async with asyncio.timeout(8):
                    try:
                        await thread.add_user(discord.Object(player_id))
                    except discord.NotFound as error:
                        if error.code not in (10007, 10013):
                            raise
            self.update(match_id, access_ready=1, previous_thread_id=None)
        return thread

    async def team_voice(self, guild, category, row, side, player_ids):
        field = f"voice_{side}_id"
        if channel_id := row[field]:
            if getattr(await self.find_channel(guild, channel_id), "type", None) == discord.ChannelType.voice:
                return channel_id
            self.update(row["match_id"], **{field: None})
        name = f"Mecz {row['match_id']} · {side.upper()} · {row['token']}"
        overwrites = voice_overwrites(guild, player_ids)
        expected = {target.id: rule.pair() for target, rule in overwrites.items()}
        channel = next((item for item in guild.voice_channels if item.name == name
                        and {target.id: rule.pair() for target, rule in item.overwrites.items()} == expected), None)
        if channel is None:
            async with asyncio.timeout(8):
                channel = await guild.create_voice_channel(name, category=category,
                                                           overwrites=overwrites,
                                                           reason=f"Pokój meczowy #{row['match_id']} · {side.upper()}")
        self.update(row["match_id"], **{field: channel.id})
        return channel.id

    async def announce(self, thread, row, *, update):
        if row["intro_message_id"] and not update:
            return
        voice = []
        for side in ("a", "b"):
            channel_id = row[f"voice_{side}_id"]
            label = f"<#{channel_id}>" if channel_id else "jeszcze niedostępny"
            voice.append(f"**Drużyna {side.upper()}** · {label}")
        embed = card("Turnieje", title=f"🎮 Lobby meczu #{row['match_id']}",
                     description="Karta meczu i dane do połączenia pojawią się w tym wątku.")
        embed.add_field(name="Rozmowy drużyn", value="\n".join(voice), inline=False)
        async with asyncio.timeout(8):
            if message_id := row["intro_message_id"]:
                try:
                    await thread.get_partial_message(message_id).edit(embed=embed, allowed_mentions=NO_MENTIONS)
                    return
                except discord.NotFound:
                    pass
            message = await thread.send(embed=embed, allowed_mentions=NO_MENTIONS, nonce=f"tl{thread.id}")
        self.update(row["match_id"], intro_message_id=message.id)

    async def ensure(self, tournament, match, *, force=False):
        # Administrators can already access the private thread through Manage Threads.
        match_id = match["id"]
        async with self.lock(match_id):
            tournament = self.cog.store.get(tournament["guild_id"], tournament["id"])
            match = self.cog.bracket.get(tournament["id"], match_id)
            if (tournament["status"] not in ("scheduled", "running") or match["status"] not in LOBBY_MATCH_STATES
                    or not match["team_a_id"] or not match["team_b_id"]):
                return None
            row = self.get(match_id)
            guild = self.bot.get_guild(tournament["guild_id"])
            if guild is None or guild.me is None:
                return None
            if row and (row["team_a_id"], row["team_b_id"]) != (match["team_a_id"], match["team_b_id"]):
                if not await self.close_resources(guild, tournament, row):
                    return None
                with self.db:
                    self.db.execute("DELETE FROM tournament_lobbies WHERE match_id=?", (match_id,))
                row = None
            if (row is None or not row["access_ready"]) and match["message_id"]:
                return None
            parent = guild.get_channel(tournament["channel_id"])
            if getattr(parent, "type", None) != discord.ChannelType.text:
                return None
            thread_permissions = parent.permissions_for(guild.me)
            if not all(getattr(thread_permissions, key) for key in THREAD_PERMISSIONS):
                return None
            if row and row["retry_at"] > int(time.time()) and not force:
                return self.thread_id(match_id)
            if row is None:
                with self.db:
                    self.db.execute("""INSERT INTO tournament_lobbies(match_id,team_a_id,team_b_id,token)
                        VALUES (?,?,?,?)""", (match_id, match["team_a_id"], match["team_b_id"], secrets.token_hex(4)))
                row = self.get(match_id)
            self.update(match_id, retry_at=int(time.time()) + RETRY_SECONDS)
            players = self.players(match)
            try:
                thread = await self.private_thread(guild, parent, tournament, row, players)
            except NETWORK_ERRORS as error:
                log_error(LOG, f"Nie udało się przygotować wątku meczu #{match_id}", error)
                return None
            if thread is None:
                return None
            row = self.get(match_id)
            category = self.choose_category(guild, parent)
            permissions = category.permissions_for(guild.me) if category else guild.me.guild_permissions
            previous_voices = (row["voice_a_id"], row["voice_b_id"])
            if permissions.manage_channels and permissions.manage_roles and permissions.connect and permissions.speak:
                for side, player_ids in zip(("a", "b"), players, strict=True):
                    try:
                        await self.team_voice(guild, category, row, side, player_ids)
                    except NETWORK_ERRORS as error:
                        log_error(LOG, f"Nie udało się przygotować rozmowy dla meczu #{match_id}", error)
            row = self.get(match_id)
            try:
                await self.announce(thread, row, update=previous_voices != (row["voice_a_id"], row["voice_b_id"]))
            except NETWORK_ERRORS as error:
                log_error(LOG, f"Nie udało się opublikować wprowadzenia do lobby #{match_id}", error)
            return thread.id

    async def connection(self, interaction, tournament, match, details):
        if interaction.guild_id != tournament["guild_id"] or not admin(interaction):
            raise UserError("Dane do połączenia udostępnia administrator serwera.")
        details = details.strip()
        if not details or len(details) > 1000:
            raise UserError("Podaj dane do połączenia o długości od 1 do 1000 znaków.")
        match_id = match["id"]
        if not await self.ensure(tournament, match, force=True):
            raise UserError("Prywatne lobby meczu jest niedostępne. Sprawdź uprawnienia bota i spróbuj ponownie.")
        async with self.lock(match_id):
            match = self.cog.bracket.get(tournament["id"], match_id)
            guild = interaction.guild
            row = self.get(match_id)
            if match["status"] not in LOBBY_MATCH_STATES or not row or row["closed"] or not row["access_ready"]:
                raise UserError("Dane można wysłać do lobby nadchodzącego lub rozgrywanego meczu.")
            try:
                async with asyncio.timeout(8):
                    # Fetch fresh privacy flags before publishing anything confidential.
                    thread = await guild.fetch_channel(row["thread_id"])
                    if not self.is_private_thread(thread, tournament) or thread.invitable or thread.archived:
                        raise UserError("Użyj aktywnego prywatnego wątku lobby utworzonego przez bota.")
                    embed = card("Turnieje", title="🔑 Dane do połączenia z serwerem CS2",
                                 description=discord.utils.escape_markdown(details, ignore_links=False))
                    if message_id := row["connection_message_id"]:
                        try:
                            await thread.get_partial_message(message_id).edit(embed=embed, allowed_mentions=NO_MENTIONS)
                            return thread.id
                        except discord.NotFound:
                            pass
                    message = await thread.send(embed=embed, allowed_mentions=NO_MENTIONS)
            except NETWORK_ERRORS as error:
                log_error(LOG, f"Nie udało się udostępnić danych w lobby meczu #{match_id}", error)
                raise UserError("Discord nie przyjął wiadomości w prywatnym lobby. Spróbuj ponownie.") from None
            self.update(match_id, connection_message_id=message.id)
            return thread.id

    async def close_resources(self, guild, tournament, row):
        match_id = row["match_id"]
        try:
            async with asyncio.timeout(16):
                for side in ("a", "b"):
                    key = f"voice_{side}_id"
                    channel = await self.find_channel(guild, row[key])
                    if getattr(channel, "type", None) == discord.ChannelType.voice:
                        try:
                            await channel.delete(reason=f"Zakończono mecz #{match_id}")
                        except discord.NotFound:
                            pass
                    if row[key]:
                        self.update(match_id, **{key: None})
                thread = await self.find_channel(guild, row["thread_id"])
                if self.is_private_thread(thread, tournament):
                    if thread.archived and (row["connection_message_id"] or not thread.locked):
                        thread = await thread.edit(archived=False, locked=False)
                    if row["connection_message_id"]:
                        try:
                            await thread.get_partial_message(row["connection_message_id"]).delete()
                        except discord.NotFound:
                            pass
                        self.update(match_id, connection_message_id=None)
                    if not (thread.archived and thread.locked):
                        await thread.edit(archived=True, locked=True, reason=f"Zakończono mecz #{match_id}")
        except NETWORK_ERRORS as error:
            self.update(match_id, retry_at=int(time.time()) + RETRY_SECONDS)
            log_error(LOG, f"Nie udało się zamknąć lobby meczu #{match_id}", error)
            return False
        self.update(match_id, closed=1, retry_at=0)
        return True

    async def close(self, tournament, match):
        match_id = match["id"]
        async with self.lock(match_id):
            live = self.cog.bracket.get(tournament["id"], match_id)
            row = self.get(match_id)
            if (not row or row["closed"] or (live["started_at"] and live["dirty"])
                    or (live["status"] not in ("finished", "bye") and tournament["status"] not in ("finished", "cancelled"))):
                return
            guild = self.bot.get_guild(tournament["guild_id"])
            if guild:
                await self.close_resources(guild, tournament, row)

    async def maintain(self):
        rows = self.db.execute("""SELECT l.match_id,m.tournament_id
            FROM tournament_lobbies l JOIN tournament_matches m ON m.id=l.match_id
            JOIN tournaments t ON t.id=m.tournament_id
            WHERE l.closed=0 AND l.retry_at<=?
                AND (m.status IN ('finished','bye') OR t.status IN ('finished','cancelled'))
                AND (m.started_at IS NULL OR m.dirty=0)
            ORDER BY l.retry_at LIMIT 8""", (int(time.time()),)).fetchall()
        for row in rows:
            tournament = self.cog.store.by_id(row["tournament_id"])
            match = self.cog.bracket.get(row["tournament_id"], row["match_id"])
            await self.close(tournament, match)
        active = self.db.execute("""SELECT l.match_id,m.tournament_id
            FROM tournament_lobbies l JOIN tournament_matches m ON m.id=l.match_id
            JOIN tournaments t ON t.id=m.tournament_id
            WHERE l.closed=0 AND l.retry_at<=? AND t.status='running'
                AND m.status IN ('veto','live') AND (l.access_ready=1 OR l.previous_thread_id IS NOT NULL)
            ORDER BY l.retry_at LIMIT 8""", (int(time.time()),)).fetchall()
        for row in active:
            tournament = self.cog.store.by_id(row["tournament_id"])
            match = self.cog.bracket.get(row["tournament_id"], row["match_id"])
            await self.ensure(tournament, match)

    def clear_thread(self, row):
        with self.db:
            self.db.execute("""UPDATE tournament_lobbies SET thread_id=NULL,access_ready=0,intro_message_id=NULL,
                previous_thread_id=COALESCE(previous_thread_id, CASE WHEN access_ready=1 THEN thread_id END),
                connection_message_id=NULL,retry_at=0 WHERE match_id=?""", (row["match_id"],))
            if row["access_ready"]:
                self.db.execute("""UPDATE tournament_matches SET message_id=NULL,dirty=1,revision=revision+1
                    WHERE id=? AND status IN ('veto','live')""", (row["match_id"],))

    async def thread_deleted(self, thread_id):
        row = self.db.execute("""SELECT l.*,m.tournament_id FROM tournament_lobbies l
            JOIN tournament_matches m ON m.id=l.match_id WHERE l.thread_id=? AND l.closed=0""", (thread_id,)).fetchone()
        if row is None:
            return
        match_id = row["match_id"]
        async with self.lock(match_id):
            current = self.get(match_id)
            if current is None or current["thread_id"] != thread_id:
                return
            self.clear_thread(current)
        tournament = self.cog.store.by_id(row["tournament_id"])
        match = self.cog.bracket.get(row["tournament_id"], match_id)
        await self.ensure(tournament, match)
