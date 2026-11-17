"""Slash commands and scheduling for server tournaments."""
import asyncio
import logging
from random import SystemRandom
from typing import Literal
from weakref import WeakValueDictionary

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.common import UserError, admin, defer, log_error, reply
from utils.style import card
from .giveaway import parse_date
from .tournament_bracket import TournamentBracket
from .tournament_match import TournamentMatches
from .tournament_store import TournamentStore, parse_maps
from .tournament_teams import TournamentTeams
from .tournament_ui import (SECTION, TOURNAMENT_STATUS, TournamentAdminView, TournamentPanel,
                            bracket_embed, link, safe_name, tour_embed)


LOG = logging.getLogger("discordbot.tournaments")
NO_MENTIONS = discord.AllowedMentions.none()
NETWORK_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, TimeoutError)
DEFAULT_MATCH_MINUTES = {1: 45, 3: 120, 5: 180}


def require_admin(interaction):
    if not admin(interaction):
        raise UserError("Turniejem zarządza administrator serwera.")


class Tournaments(commands.Cog):
    group = app_commands.Group(name="turniej", description="Turnieje, drużyny, terminarz i mecze", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.store = TournamentStore(bot.db)
        self.teams = TournamentTeams(bot)
        self.bracket = TournamentBracket(bot.db)
        self.match = TournamentMatches(self)
        self.locks = WeakValueDictionary()
        self.public_panel = TournamentPanel(self)

    def lock(self, tournament_id):
        return self.locks.setdefault(tournament_id, asyncio.Lock())

    async def cog_load(self):
        self.bot.add_view(self.public_panel)
        self.teams.load()
        self.match.load()
        self.poll.start()

    async def cog_unload(self):
        worker = self.poll.get_task()
        self.poll.cancel()
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)
        self.public_panel.stop()
        self.teams.unload()
        self.match.unload()

    def team_names(self, tournament_id):
        return dict(self.bot.db.execute("SELECT id,name FROM tournament_teams WHERE tournament_id=?", (tournament_id,)))

    def render_bracket(self, tournament):
        tournament_id = tournament["id"]
        return bracket_embed(tournament, self.bracket.matches(tournament_id), self.team_names(tournament_id))

    def render_public(self, tournament):
        tournament_id = tournament["id"]
        view = TournamentPanel(self)
        if tournament["status"] == "signup":
            view.remove_item(view.bracket)
        if tournament["bracket_message_id"]:
            view.add_item(discord.ui.Button(label="Przejdź do drabinki", url=link(tournament, tournament["bracket_message_id"])))
        # The single persistent view receives clicks even after a restart.
        view.stop()
        embed = tour_embed(tournament, self.team_names(tournament_id), self.teams.counts(tournament), self.store.now())
        return embed, view if view.children else None

    async def publish(self, tournament, *, schedule, embed, view=None):
        column = "bracket_message_id" if schedule else "message_id"
        channel = self.bot.get_partial_messageable(tournament["channel_id"], guild_id=tournament["guild_id"])
        message_id = tournament[column]
        async with asyncio.timeout(8):
            if message_id is not None:
                try:
                    await channel.get_partial_message(message_id).edit(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
                    return
                except discord.NotFound:
                    pass
            nonce = f"tr{message_id}" if message_id else f"t{'b' if schedule else 'p'}{tournament['id']}"
            message = await channel.send(embed=embed, view=view, allowed_mentions=NO_MENTIONS, nonce=nonce)
            self.store.panel(tournament["id"], bracket=schedule, message_id=message.id)

    async def sync_public(self, tournament):
        tournament_id = tournament["id"]
        revision = tournament["revision"]
        try:
            if tournament["status"] in {"scheduled", "running", "finished"} or tournament["bracket_message_id"]:
                await self.publish(tournament, schedule=True, embed=self.render_bracket(tournament))
                tournament = self.store.by_id(tournament_id)
            embed, view = self.render_public(tournament)
            await self.publish(tournament, schedule=False, embed=embed, view=view)
        except NETWORK_ERRORS as error:
            self.store.sync_result(tournament_id, revision, retry=True)
            log_error(LOG, f"Nie udało się odświeżyć panelu turnieju #{tournament_id}", error)
            return False
        self.store.sync_result(tournament_id, revision)
        return True

    async def refresh_signup(self, tournament_id):
        async with self.lock(tournament_id):
            tournament = self.store.by_id(tournament_id)
            if tournament is not None and tournament["status"] == "signup":
                self.store.touch(tournament_id)
                await self.sync_public(tournament)

    def finish_signup(self, tournament, *, automatic):
        tournament_id = tournament["id"]
        if tournament["status"] != "signup":
            raise UserError("Zapisy zostały już zakończone.")
        eligible = [team["id"] for team in self.teams.complete_teams(tournament)]
        if len(eligible) < 2 and not automatic:
            raise UserError("Do zamknięcia zapisów potrzebujesz co najmniej dwóch kompletnych drużyn.")
        SystemRandom().shuffle(eligible)
        with self.bot.db:
            if len(eligible) >= 2:
                self.bracket.generate(tournament, eligible)
                self.store.update_state(tournament_id, "scheduled")
            else:
                self.store.update_state(tournament_id, "cancelled", reason="Zgłosiło się mniej niż dwie kompletne drużyny.")
        return self.store.by_id(tournament_id)

    async def close_signup(self, guild_id, tournament_id):
        async with self.lock(tournament_id):
            tournament = self.store.get(guild_id, tournament_id)
            updated = self.finish_signup(tournament, automatic=False)
            return await self.sync_public(updated)

    async def start_match(self, guild_id, tournament_id, match_id):
        async with self.lock(tournament_id):
            self.store.get(guild_id, tournament_id)
            result = await self.match.start(guild_id, tournament_id, match_id)
            await self.sync_public(self.store.get(guild_id, tournament_id))
            return result

    async def reschedule(self, guild_id, tournament_id, match_id, scheduled_at):
        async with self.lock(tournament_id):
            tournament = self.store.get(guild_id, tournament_id)
            now = self.store.now()
            if tournament["status"] not in {"scheduled", "running"}:
                raise UserError("Terminarz można zmieniać po przygotowaniu drabinki, przed zakończeniem turnieju.")
            if not now <= scheduled_at <= now + 120 * 86400:
                raise UserError("Wybierz przyszły termin do 120 dni od teraz.")
            with self.bot.db:
                self.bracket.reschedule(tournament_id, match_id, scheduled_at)
            self.store.touch(tournament_id)
            await self.sync_public(self.store.by_id(tournament_id))

    async def cancel(self, guild_id, tournament_id, reason):
        async with self.lock(tournament_id):
            tournament = self.store.get(guild_id, tournament_id)
            if tournament["status"] not in {"signup", "scheduled"}:
                raise UserError("Turniej można odwołać przed rozpoczęciem pierwszego meczu.")
            with self.bot.db:
                self.store.update_state(tournament_id, "cancelled", reason=reason)
            await self.sync_public(self.store.by_id(tournament_id))

    async def toggle_auto(self, guild_id, tournament_id):
        async with self.lock(tournament_id):
            tournament = self.store.get(guild_id, tournament_id)
            if tournament["status"] not in {"scheduled", "running"}:
                raise UserError("Tryb można zmieniać w turnieju z otwartą drabinką.")
            self.store.auto_next(tournament_id, not tournament["auto_next"])

    async def start_due(self, tournament):
        if tournament["status"] != "running" or not tournament["auto_next"]:
            return False
        tournament_id = tournament["id"]
        active = self.bot.db.execute("""SELECT 1 FROM tournament_matches
            WHERE tournament_id=? AND status IN ('veto','live')""", (tournament_id,)).fetchone()
        if active:
            return False
        match = self.bracket.next_ready(tournament_id, now=self.store.now())
        if match is None:
            return False
        await self.match.start(tournament["guild_id"], tournament_id, match["id"])
        return True

    async def after_result(self, tournament_id):
        async with self.lock(tournament_id):
            tournament = self.store.by_id(tournament_id)
            if tournament is None:
                return
            await self.start_due(tournament)
            await self.sync_public(self.store.by_id(tournament_id))

    @tasks.loop(seconds=20)
    async def poll(self):
        for previous in self.store.active():
            tournament_id = previous["id"]
            if self.bot.get_guild(previous["guild_id"]) is None:
                continue
            try:
                async with self.lock(tournament_id):
                    tournament = self.store.by_id(tournament_id)
                    now = self.store.now()
                    if tournament["status"] == "signup" and tournament["signup_until"] <= now:
                        tournament = self.finish_signup(tournament, automatic=True)
                    if await self.start_due(tournament):
                        tournament = self.store.by_id(tournament_id)
                    if tournament["dirty"] and tournament["retry_at"] <= now:
                        await self.sync_public(tournament)
            except Exception as error:
                log_error(LOG, f"Nie udało się przetworzyć turnieju #{tournament_id}", error)
        pending = self.bot.db.execute("""SELECT m.tournament_id,m.id,t.guild_id
            FROM tournament_matches m JOIN tournaments t ON t.id=m.tournament_id
            WHERE m.dirty=1 AND m.started_at IS NOT NULL AND m.status IN ('veto','live','finished')
            ORDER BY m.id LIMIT 16""").fetchall()
        for match in pending:
            if self.bot.get_guild(match["guild_id"]) is None:
                continue
            try:
                await self.match.refresh(match["tournament_id"], match["id"])
            except Exception as error:
                log_error(LOG, f"Nie udało się odświeżyć meczu #{match['id']}", error)

    @poll.before_loop
    async def before_poll(self):
        await self.bot.wait_until_ready()

    def panel_deleted(self, guild_id, channel_id, message_id):
        self.match.mark_deleted(guild_id, channel_id, message_id)
        with self.bot.db:
            self.bot.db.execute("""UPDATE tournaments SET dirty=1,retry_at=0,revision=revision+1
                WHERE guild_id=? AND channel_id=? AND status IN ('signup','scheduled','running')
                  AND (message_id=? OR bracket_message_id=?)""",
                                (guild_id, channel_id, message_id, message_id))

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        if payload.guild_id is not None:
            self.panel_deleted(payload.guild_id, payload.channel_id, payload.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        if payload.guild_id is not None:
            for message_id in payload.message_ids:
                self.panel_deleted(payload.guild_id, payload.channel_id, message_id)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload):
        await self.teams.member_departed(payload.guild_id, payload.user.id)

    @group.command(name="utworz", description="Utwórz turniej i opublikuj panel zapisów")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(nazwa="Nazwa turnieju", tryb="Liczba graczy w drużynie", format="Długość serii map",
                           start="Np. 2h lub 2027-01-15T20:00+01:00", zapisy_do="Koniec zapisów, domyślnie w godzinie startu",
                           druzyny="Maksymalna liczba drużyn", odstep_min="Odstęp między godzinami meczów",
                           kanal="Kanał paneli, domyślnie bieżący", auto="Uruchamiaj kolejne gotowe mecze w ich terminie")
    @app_commands.choices(tryb=[app_commands.Choice(name=f"{i}v{i}", value=i) for i in range(1, 6)],
                          format=[app_commands.Choice(name=f"BO{i}", value=i) for i in (1, 3, 5)])
    async def create(self, interaction: discord.Interaction, nazwa: app_commands.Range[str, 1, 80], tryb: int,
                     format: int, start: app_commands.Range[str, 1, 40],
                     zapisy_do: app_commands.Range[str, 1, 40] | None = None,
                     druzyny: app_commands.Range[int, 2, 32] = 16, odstep_min: app_commands.Range[int, 5, 180] | None = None,
                     kanal: discord.TextChannel | None = None, auto: bool = True):
        require_admin(interaction)
        channel = kanal or interaction.channel
        if not isinstance(channel, discord.TextChannel) or not channel.permissions_for(interaction.user).view_channel:
            raise UserError("Wybierz kanał tekstowy, do którego masz dostęp.")
        permissions = channel.permissions_for(interaction.guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links
                and permissions.read_message_history):
            raise UserError("Bot potrzebuje dostępu do kanału, wysyłania wiadomości, historii i osadzania linków.")
        if tryb not in range(1, 6) or format not in (1, 3, 5):
            raise UserError("Wybierz tryb od 1v1 do 5v5 i serię BO1, BO3 lub BO5.")
        now = self.store.now()
        starts_at = parse_date(start, now)
        deadline = parse_date(zapisy_do, now) if zapisy_do else starts_at
        await defer(interaction)
        tournament = self.store.create(interaction.guild_id, channel.id, interaction.user.id, nazwa, tryb, format,
                                       starts_at, deadline, druzyny, 60 * (odstep_min or DEFAULT_MATCH_MINUTES[format]), auto)
        tournament_id = tournament["id"]
        async with self.lock(tournament_id):
            await self.sync_public(self.store.by_id(tournament_id))
        tournament = self.store.by_id(tournament_id)
        message_id = tournament["message_id"]
        status = (f"[Otwórz zapisy]({link(tournament, message_id)})." if message_id else
                  "Discord nie potwierdził publikacji panelu. Bot ponowi próbę.")
        await reply(interaction, f"🏆 Turniej **#{tournament_id}** zapisany. {status}\n"
                    f"Panel administracji — `/turniej panel numer:{tournament_id}`.")

    @group.command(name="lista", description="Zobacz turnieje na serwerze")
    async def list_tournaments(self, interaction: discord.Interaction):
        lines = []
        for tournament in self.store.recent(interaction.guild_id):
            channel = interaction.guild.get_channel(tournament["channel_id"])
            if channel is None or not channel.permissions_for(interaction.user).view_channel:
                continue
            tournament_id, size = tournament["id"], tournament["team_size"]
            name = safe_name(tournament["name"], 42)
            state = TOURNAMENT_STATUS[tournament["status"]][0]
            message_id = tournament["bracket_message_id"] or tournament["message_id"]
            source = f" · [Panel]({link(tournament, message_id)})" if message_id else ""
            lines.append(f"**#{tournament_id} · {name}**\n{size}v{size} · BO{tournament['best_of']} · "
                         f"{state} · <t:{tournament['starts_at']}:f>{source}")
        embed = card(SECTION, title="🏆 Turnieje serwera", description="\n\n".join(lines) or "Brak turniejów.")
        await reply(interaction, embed=embed)

    @group.command(name="panel", description="Otwórz turniej, jego drabinkę i panel administracji")
    @app_commands.describe(numer="Numer turnieju z publicznego panelu lub listy")
    async def panel(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1]):
        tournament = self.store.get(interaction.guild_id, numer)
        if admin(interaction):
            view = TournamentAdminView(self, interaction, numer)
            await reply(interaction, embed=view.render(), view=view)
            return
        channel = interaction.guild.get_channel(tournament["channel_id"])
        if channel is None or not channel.permissions_for(interaction.user).view_channel:
            raise UserError("Nie masz dostępu do kanału tego turnieju.")
        view = discord.ui.View()
        if tournament["message_id"]:
            view.add_item(discord.ui.Button(label="Otwórz panel turnieju", url=link(tournament, tournament["message_id"])))
        embed = self.render_bracket(tournament) if tournament["status"] != "signup" else self.render_public(tournament)[0]
        await reply(interaction, embed=embed, view=view if view.children else None)

    @group.command(name="zamien", description="Zamień dwie drużyny w parach pierwszej rundy przed startem")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(numer="Numer turnieju", mecz1="Pierwszy numer meczu z drabinki",
                           strona1="A to drużyna po lewej, B po prawej",
                           mecz2="Drugi numer meczu z drabinki", strona2="A to drużyna po lewej, B po prawej")
    async def swap_command(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1],
                           mecz1: app_commands.Range[int, 1], strona1: Literal["A", "B"],
                           mecz2: app_commands.Range[int, 1], strona2: Literal["A", "B"]):
        require_admin(interaction)
        await defer(interaction)
        async with self.lock(numer):
            tournament = self.store.get(interaction.guild_id, numer)
            if tournament["status"] != "scheduled":
                raise UserError("Pary zmienisz między zamknięciem zapisów a pierwszym meczem.")
            with self.bot.db:
                self.bracket.swap(numer, mecz1, strona1.lower(), mecz2, strona2.lower())
            self.store.touch(numer)
            await self.sync_public(self.store.by_id(numer))
        await reply(interaction, "✅ Drabinka została przeliczona po zamianie drużyn.")

    @app_commands.command(name="turniej-ustawienia", description="Ustaw pulę map dla nowych turniejów")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(mapy="Nazwy map oddzielone przecinkami. Puste pole pokazuje pulę.",
                           domyslne="Przywróć przykładową pulę")
    async def settings(self, interaction: discord.Interaction, mapy: app_commands.Range[str, 1, 640] | None = None,
                       domyslne: bool = False):
        require_admin(interaction)
        if mapy and domyslne:
            raise UserError("Wpisz własną pulę albo wybierz przywrócenie przykładowej.")
        if domyslne:
            with self.bot.db:
                self.bot.db.execute("DELETE FROM tournament_settings WHERE guild_id=?", (interaction.guild_id,))
        elif mapy:
            self.store.set_maps(interaction.guild_id, parse_maps(mapy))
        pool = self.store.maps(interaction.guild_id)
        embed = card(SECTION, title=f"🗺️ Pula map · {len(pool)}",
                     description="\n".join(safe_name(item, 40) for item in pool))
        embed.set_footer(text="Zmiana puli ma zastosowanie do nowo tworzonych turniejów.")
        await reply(interaction, embed=embed)


async def setup(bot):
    await bot.add_cog(Tournaments(bot))
