"""Slash commands and scheduling for server tournaments."""
import asyncio
import json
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
from .tournament_bracket import TournamentBracket, parse_round_formats
from .tournament_lobby import TournamentLobby
from .tournament_match import TournamentMatches
from .tournament_ready import REMINDER_SECONDS, TournamentReadiness
from .tournament_store import TournamentStore, parse_maps
from .tournament_teams import TournamentTeams
from .tournament_ui import (SECTION, TOURNAMENT_STATUS, TournamentAdminView, TournamentPanel,
                            bracket_embed, link, safe_name, tour_embed)


LOG = logging.getLogger("discordbot.tournaments")
NO_MENTIONS = discord.AllowedMentions.none()
NETWORK_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, TimeoutError)
DEFAULT_MATCH_MINUTES = {1: 45, 3: 120, 5: 180}
CHECK_IN_SECONDS = REMINDER_SECONDS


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
        self.lobby = TournamentLobby(self)
        self.readiness = TournamentReadiness(self)
        self.match = TournamentMatches(self)
        self.locks = WeakValueDictionary()
        self.public_panel = TournamentPanel(self)

    def lock(self, tournament_id):
        return self.locks.setdefault(tournament_id, asyncio.Lock())

    async def cog_load(self):
        self.bot.add_view(self.public_panel)
        self.teams.load()
        self.match.load()
        self.readiness.load()
        self.poll.start()

    async def cog_unload(self):
        worker = self.poll.get_task()
        self.poll.cancel()
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)
        self.public_panel.stop()
        self.teams.unload()
        self.match.unload()
        self.readiness.unload()

    def team_names(self, tournament_id):
        return dict(self.bot.db.execute("SELECT id,name FROM tournament_teams WHERE tournament_id=?", (tournament_id,)))

    def render_bracket(self, tournament):
        tournament_id = tournament["id"]
        matches = self.bracket.matches(tournament_id)
        active = next((match for match in matches if match["status"] in {"veto", "live"}), None)
        channel_id = self.lobby.channel_id(tournament, active) if active else None
        return bracket_embed(tournament, matches, self.team_names(tournament_id),
                             placements=self.bracket.placements(tournament_id),
                             active_public=channel_id == tournament["channel_id"])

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
            tournament = self.store.get(guild_id, tournament_id)
            match = self.bracket.get(tournament_id, match_id)
            if tournament["status"] not in {"scheduled", "running"} or match["status"] != "ready":
                raise UserError("Wybierz gotowy mecz w otwartym turnieju.")
            candidate = self.upcoming(tournament_id)
            if self.active_match(tournament_id):
                raise UserError("Najpierw zakończ trwający mecz.")
            if candidate and candidate["id"] != match_id and self.readiness.opened(candidate["id"]):
                raise UserError("Inny mecz ma już ręcznie otwartą gotowość. Zmień jego termin albo dokończ odprawę.")
            await self.readiness.prepare(tournament, match, manual=True)
            result = None
            if self.readiness.can_start(tournament, match, now=self.store.now()):
                result = await self.begin_ready(tournament, match)
            await self.sync_public(self.store.get(guild_id, tournament_id))
            return result

    def active_match(self, tournament_id):
        return self.bot.db.execute("""SELECT * FROM tournament_matches
            WHERE tournament_id=? AND status IN ('veto','live')""", (tournament_id,)).fetchone()

    def upcoming(self, tournament_id):
        matches = self.bracket.matches(tournament_id)
        candidates = [match for match in matches if match["status"] == "ready"]
        return min(candidates, key=lambda row: (not self.readiness.opened(row["id"]), row["scheduled_at"], row["id"]),
                   default=None)

    async def begin_ready(self, tournament, match):
        await self.lobby.ensure(tournament, match)
        result = await self.match.start(tournament["guild_id"], tournament["id"], match["id"])
        await self.readiness.close(tournament, match)
        return result

    async def try_ready(self, tournament_id, match_id):
        async with self.lock(tournament_id):
            tournament = self.store.by_id(tournament_id)
            if tournament is None or tournament["status"] not in {"scheduled", "running"}:
                return
            candidate = self.upcoming(tournament_id)
            if not candidate or candidate["id"] != match_id or self.active_match(tournament_id):
                return
            if (tournament["auto_next"] or self.readiness.opened(match_id)) and self.readiness.can_start(
                tournament, candidate, now=self.store.now()
            ):
                await self.begin_ready(tournament, candidate)
                await self.sync_public(self.store.by_id(tournament_id))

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
                self.readiness.reset(match_id)
            match = self.bracket.get(tournament_id, match_id)
            if match["status"] == "ready":
                await self.readiness.close(tournament, match, reason="📅 Zmieniono termin. Kapitanowie otrzymają nową kartę.")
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
        if tournament["status"] not in {"scheduled", "running"}:
            return False
        tournament_id = tournament["id"]
        match = self.upcoming(tournament_id)
        now = self.store.now()
        if match is None or (match["scheduled_at"] > now + CHECK_IN_SECONDS and not self.readiness.opened(match["id"])):
            return False
        await self.readiness.prepare(tournament, match)
        enabled = tournament["auto_next"] or self.readiness.opened(match["id"])
        if not enabled or self.active_match(tournament_id) or not self.readiness.can_start(tournament, match, now=now):
            return False
        await self.begin_ready(tournament, match)
        return True

    async def after_result(self, tournament_id, match_id=None):
        async with self.lock(tournament_id):
            tournament = self.store.by_id(tournament_id)
            if tournament is None:
                return
            if match_id is not None:
                await self.lobby.close(tournament, self.bracket.get(tournament_id, match_id))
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
        try:
            await self.lobby.maintain()
        except Exception as error:
            log_error(LOG, "Nie udało się sprawdzić prywatnych lobby turnieju", error)

    @poll.before_loop
    async def before_poll(self):
        await self.bot.wait_until_ready()

    def panel_deleted(self, guild_id, channel_id, message_id):
        self.match.mark_deleted(guild_id, message_id)
        self.readiness.mark_deleted(guild_id, channel_id, message_id)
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
    async def on_raw_thread_delete(self, payload):
        await self.lobby.thread_deleted(payload.thread_id)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload):
        await self.teams.member_departed(payload.guild_id, payload.user.id)

    @group.command(name="utworz", description="Utwórz turniej i opublikuj panel zapisów")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(nazwa="Nazwa turnieju", tryb="Liczba graczy w drużynie", format="Długość serii map",
                           start="Np. 2h lub 2027-01-15T20:00+01:00", zapisy_do="Koniec zapisów, zwykle 10 minut przed startem",
                           druzyny="Maksymalna liczba drużyn", odstep_min="Odstęp między godzinami meczów",
                           kanal="Kanał paneli, domyślnie bieżący", auto="Uruchamiaj mecze po potwierdzeniu obu kapitanów",
                           rundy="Np. r1=BO1,polfinal=BO3,final=BO5",
                           trzecie_miejsce="Zaplanuj mecz przegranych półfinalistów")
    @app_commands.choices(tryb=[app_commands.Choice(name=f"{i}v{i}", value=i) for i in range(1, 6)],
                          format=[app_commands.Choice(name=f"BO{i}", value=i) for i in (1, 3, 5)])
    async def create(self, interaction: discord.Interaction, nazwa: app_commands.Range[str, 1, 80], tryb: int,
                     format: int, start: app_commands.Range[str, 1, 40],
                     zapisy_do: app_commands.Range[str, 1, 40] | None = None,
                     druzyny: app_commands.Range[int, 2, 32] = 16, odstep_min: app_commands.Range[int, 5, 180] | None = None,
                     kanal: discord.TextChannel | None = None, auto: bool = True,
                     rundy: app_commands.Range[str, 1, 150] | None = None, trzecie_miejsce: bool = False):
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
        deadline = parse_date(zapisy_do, now) if zapisy_do else max(now + 60, starts_at - CHECK_IN_SECONDS)
        formats = parse_round_formats(rundy or "", self.store.maps(interaction.guild_id), default=format)
        await defer(interaction)
        tournament = self.store.create(interaction.guild_id, channel.id, interaction.user.id, nazwa, tryb, format,
                                       starts_at, deadline, druzyny, 60 * (odstep_min or DEFAULT_MATCH_MINUTES[format]), auto,
                                       round_formats=formats, third_place=trzecie_miejsce)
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
        active = self.active_match(numer)
        thread_id = self.lobby.thread_id(active["id"]) if active else None
        if thread_id and self.bot.db.execute("""SELECT 1 FROM tournament_team_members
            WHERE tournament_id=? AND user_id=? AND team_id IN (?,?)""",
            (numer, interaction.user.id, active["team_a_id"], active["team_b_id"])).fetchone():
            view.add_item(discord.ui.Button(label="Otwórz prywatne lobby",
                url=f"https://discord.com/channels/{tournament['guild_id']}/{thread_id}"))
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
                for match in self.bracket.matches(numer):
                    self.readiness.reset(match["id"])
            self.store.touch(numer)
            await self.sync_public(self.store.by_id(numer))
        await reply(interaction, "✅ Drabinka została przeliczona po zamianie drużyn.")

    @group.command(name="format", description="Sprawdź lub zmień format rund przed pierwszym meczem")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(numer="Numer turnieju", seria="Domyślny format",
                           rundy="Np. r1=BO1,polfinal=BO3,final=BO5. Wpisz - aby wyczyścić wyjątki.",
                           trzecie_miejsce="Włącz lub wyłącz mecz o brąz")
    @app_commands.choices(seria=[app_commands.Choice(name=f"BO{i}", value=i) for i in (1, 3, 5)])
    async def format_command(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1],
                             seria: int | None = None, rundy: app_commands.Range[str, 1, 150] | None = None,
                             trzecie_miejsce: bool | None = None):
        require_admin(interaction)
        await defer(interaction)
        async with self.lock(numer):
            tournament = self.store.get(interaction.guild_id, numer)
            changed = any(value is not None for value in (seria, rundy, trzecie_miejsce))
            if changed:
                if tournament["status"] not in {"signup", "scheduled"}:
                    raise UserError("Format można zmienić do rozpoczęcia pierwszego meczu.")
                base = seria or tournament["best_of"]
                maps = json.loads(tournament["maps_json"])
                overrides = (parse_round_formats("" if rundy == "-" else rundy, maps, default=base)
                             if rundy is not None else json.loads(tournament["round_formats_json"]))
                bronze = bool(tournament["third_place"]) if trzecie_miejsce is None else trzecie_miejsce
                with self.bot.db:
                    self.store.set_format(numer, base, overrides, bronze)
                    tournament = self.store.by_id(numer)
                    if tournament["status"] == "scheduled":
                        self.bracket.reconfigure(tournament)
                        for match in self.bracket.matches(numer):
                            self.readiness.reset(match["id"])
                await self.sync_public(self.store.by_id(numer))
            overrides = json.loads(tournament["round_formats_json"])
            formats = " · ".join(f"{key.upper()} BO{value}" for key, value in overrides.items())
            embed = card(SECTION, title=f"🎛️ Format turnieju #{numer}", description=f"Domyślnie **BO{tournament['best_of']}**")
            if formats:
                embed.add_field(name="Wyjątki", value=formats, inline=False)
            embed.add_field(name="Mecz o brąz", value="Włączony przy co najmniej 4 pełnych drużynach"
                            if tournament["third_place"] else "Wyłączony", inline=False)
        await reply(interaction, embed=embed)

    @group.command(name="walkower", description="Przyznaj zwycięstwo walkowerem i zaktualizuj drabinkę")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(numer="Numer turnieju", mecz="Numer meczu", zwyciezca="Strona zwycięzcy z drabinki",
                           powod="Uzasadnienie walkowera")
    async def forfeit_command(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1],
                              mecz: app_commands.Range[int, 1], zwyciezca: Literal["A", "B"],
                              powod: app_commands.Range[str, 1, 200]):
        require_admin(interaction)
        reason = powod.strip()
        if not reason:
            raise UserError("Podaj powód walkowera.")
        await defer(interaction)
        async with self.lock(numer):
            tournament = self.store.get(interaction.guild_id, numer)
            if tournament["status"] not in {"scheduled", "running"}:
                raise UserError("Walkower jest dostępny w otwartym turnieju.")
            active = self.active_match(numer)
            if active and active["id"] != mecz:
                raise UserError("Najpierw zakończ obecnie rozgrywany mecz.")
            async with self.match.lock(mecz):
                match = self.bracket.get(numer, mecz)
                with self.bot.db:
                    champion = self.bracket.forfeit(match, match[f"team_{zwyciezca.lower()}_id"], reason)
                    if champion is not None:
                        self.bot.db.execute("UPDATE tournaments SET champion_team_id=? WHERE id=?", (champion, numer))
                    self.store.update_state(numer, "finished" if champion is not None else "running")
            if match["started_at"]:
                await self.match.refresh(numer, mecz)
            await self.readiness.close(tournament, match, reason="Mecz rozstrzygnięty walkowerem.")
        await self.after_result(numer, mecz)
        await reply(interaction, f"🏁 Zapisano walkower w meczu **#{mecz}**. Wygrywa strona **{zwyciezca}**.")

    @group.command(name="polaczenie", description="Wyślij dane serwera CS2 wyłącznie do prywatnego lobby")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(numer="Numer turnieju", mecz="Numer meczu", dane="Adres, hasło lub instrukcja połączenia")
    async def connection_command(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1],
                                 mecz: app_commands.Range[int, 1], dane: app_commands.Range[str, 1, 800]):
        require_admin(interaction)
        if not dane.strip():
            raise UserError("Podaj dane połączenia z serwerem.")
        await defer(interaction)
        async with self.lock(numer):
            tournament = self.store.get(interaction.guild_id, numer)
            match = self.bracket.get(numer, mecz)
            if tournament["status"] != "running" or match["status"] not in {"veto", "live"}:
                raise UserError("Dane wyślesz po uruchomieniu meczu i utworzeniu prywatnego lobby.")
            thread_id = await self.lobby.connection(interaction, tournament, match, dane.strip())
        await reply(interaction, f"🔐 Dane opublikowano w [prywatnym lobby](https://discord.com/channels/"
                                 f"{interaction.guild_id}/{thread_id}).")

    @app_commands.command(name="turniej-ustawienia", description="Ustaw pulę map i kategorię pokoi turniejowych")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(mapy="Nazwy map oddzielone przecinkami. Puste pole pokazuje pulę.",
                           domyslne="Przywróć przykładową pulę", kategoria="Kategoria tymczasowych pokoi głosowych")
    async def settings(self, interaction: discord.Interaction, mapy: app_commands.Range[str, 1, 640] | None = None,
                       domyslne: bool = False, kategoria: discord.CategoryChannel | None = None,
                       domyslna_kategoria: bool = False):
        require_admin(interaction)
        if mapy and domyslne:
            raise UserError("Wpisz własną pulę albo wybierz przywrócenie przykładowej.")
        if kategoria and domyslna_kategoria:
            raise UserError("Wybierz kategorię albo przywróć używanie kategorii kanału turnieju.")
        if domyslne:
            with self.bot.db:
                self.bot.db.execute("DELETE FROM tournament_settings WHERE guild_id=?", (interaction.guild_id,))
        elif mapy:
            self.store.set_maps(interaction.guild_id, parse_maps(mapy))
        if kategoria or domyslna_kategoria:
            self.lobby.set_category(interaction.guild_id, kategoria.id if kategoria else None)
        pool = self.store.maps(interaction.guild_id)
        embed = card(SECTION, title=f"🗺️ Pula map · {len(pool)}",
                     description="\n".join(safe_name(item, 40) for item in pool))
        category_id = self.lobby.category_id(interaction.guild_id)
        embed.add_field(name="Kategoria pokoi głosowych", value=f"<#{category_id}>" if category_id else
                        "Kategoria modułu głosowego lub kanału turnieju.", inline=False)
        embed.set_footer(text="Zmiana puli ma zastosowanie do nowo tworzonych turniejów.")
        await reply(interaction, embed=embed)


async def setup(bot):
    await bot.add_cog(Tournaments(bot))
