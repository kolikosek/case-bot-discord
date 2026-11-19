"""Slash commands and scheduling for server tournaments."""
import asyncio
import json
import logging
from random import SystemRandom
from weakref import WeakValueDictionary

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.common import UserError, admin, defer, log_error, reply
from utils.style import card
from .giveaway import parse_date
from .tournament_bracket import TournamentBracket, parse_round_formats
from .tournament_defaults_ui import TournamentDefaultsView
from .tournament_draw import TournamentDrawView, draw_embed
from .tournament_info import team_roster_embed, tournament_info_embed, tournament_status
from .tournament_lobby import TournamentLobby
from .tournament_match import TournamentMatches
from .tournament_ready import REMINDER_SECONDS, TournamentReadiness
from .tournament_store import PUBLIC_PANELS, TournamentStore, parse_maps
from .tournament_teams import TournamentTeams
from .tournament_ui import (SECTION, TournamentAdminView, TournamentDetailsView, TournamentListView, TournamentPanel,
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
        self.draw_panel = TournamentDrawView(self)

    def lock(self, tournament_id):
        return self.locks.setdefault(tournament_id, asyncio.Lock())

    async def cog_load(self):
        self.bot.add_view(self.public_panel)
        self.bot.add_view(self.draw_panel)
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
        self.draw_panel.stop()
        self.teams.unload()
        self.match.unload()
        self.readiness.unload()

    def team_names(self, tournament_id):
        return dict(self.bot.db.execute("SELECT id,name FROM tournament_teams WHERE tournament_id=?", (tournament_id,)))

    def registered_teams(self, tournament_id):
        return self.bot.db.execute("""SELECT t.id,t.name,t.captain_id,COUNT(m.user_id) AS member_count
            FROM tournament_teams t LEFT JOIN tournament_team_members m ON m.team_id=t.id
            WHERE t.tournament_id=? GROUP BY t.id ORDER BY t.id""", (tournament_id,)).fetchall()

    def render_info(self, tournament):
        tournament_id = tournament["id"]
        teams = self.registered_teams(tournament_id)
        return tournament_info_embed(tournament, teams, now=self.store.now(),
                                     placements=self.bracket.placements(tournament_id),
                                     active_matches=self.bracket.active(tournament_id))

    def render_bracket(self, tournament):
        tournament_id = tournament["id"]
        matches = self.bracket.matches(tournament_id)
        public_match_ids = {
            match["id"] for match in matches if match["status"] in {"veto", "live"}
            and self.lobby.channel_id(tournament, match) == tournament["channel_id"]
        }
        return bracket_embed(tournament, matches, self.team_names(tournament_id),
                             placements=self.bracket.placements(tournament_id),
                             public_match_ids=public_match_ids)

    def render_public(self, tournament):
        tournament_id = tournament["id"]
        view = TournamentPanel(self)
        if tournament["status"] == "signup" or tournament["draw_status"] == "pending":
            view.remove_item(view.bracket)
        if tournament["bracket_message_id"]:
            view.add_item(discord.ui.Button(label="Przejdź do drabinki", url=link(tournament, tournament["bracket_message_id"])))
        if tournament["draw_message_id"]:
            draw_label = "Losowanie" if tournament["draw_status"] == "pending" else "Wynik losowania"
            view.add_item(discord.ui.Button(label=draw_label, url=link(tournament, tournament["draw_message_id"])))
        # The registered persistent view receives clicks even after a restart.
        view.stop()
        embed = tour_embed(tournament, self.team_names(tournament_id), self.teams.counts(tournament), self.store.now())
        return embed, view if view.children else None

    async def publish(self, tournament, *, kind, embed, view=None):
        column = PUBLIC_PANELS[kind]
        channel = self.bot.get_partial_messageable(tournament["channel_id"], guild_id=tournament["guild_id"])
        message_id = tournament[column]
        async with asyncio.timeout(8):
            if message_id is not None:
                try:
                    await channel.get_partial_message(message_id).edit(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
                    return
                except discord.NotFound:
                    pass
            nonce_prefix = {"signup": "tp", "bracket": "tb", "draw": "td"}[kind]
            nonce = f"tr{message_id}" if message_id else f"{nonce_prefix}{tournament['id']}"
            message = await channel.send(embed=embed, view=view, allowed_mentions=NO_MENTIONS, nonce=nonce)
            self.store.panel(tournament["id"], kind=kind, message_id=message.id)

    def render_draw(self, tournament):
        entries = len(self.teams.complete_teams(tournament))
        bye_count = (1 << (entries - 1).bit_length()) - entries if entries >= 2 else 0
        winners = json.loads(tournament["draw_byes_json"])
        names = self.team_names(tournament["id"]) if winners else {}
        embed = draw_embed(tournament, entries=entries, bye_count=bye_count,
                           bye_names=[names.get(team_id, f"Drużyna #{team_id}") for team_id in winners])
        view = None
        if tournament["status"] == "scheduled" and tournament["draw_status"] == "pending":
            view = TournamentDrawView(self)
            view.stop()  # The cog's persistent instance handles public clicks.
        return embed, view

    async def sync_public(self, tournament):
        tournament_id = tournament["id"]
        revision = tournament["revision"]
        try:
            if ((tournament["status"] in {"scheduled", "running", "finished"} and tournament["draw_status"] != "pending")
                    or tournament["bracket_message_id"]):
                await self.publish(tournament, kind="bracket", embed=self.render_bracket(tournament))
                tournament = self.store.by_id(tournament_id)
            if tournament["draw_needs_sync"] and (tournament["status"] != "cancelled" or tournament["draw_message_id"]):
                embed, view = self.render_draw(tournament)
                await self.publish(tournament, kind="draw", embed=embed, view=view)
                self.store.draw_synced(tournament_id, tournament["revision"])
                tournament = self.store.by_id(tournament_id)
            embed, view = self.render_public(tournament)
            await self.publish(tournament, kind="signup", embed=embed, view=view)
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
        with self.bot.db:
            if len(eligible) >= 2:
                if len(eligible) % 2:
                    self.store.request_draw(tournament_id)
                else:
                    SystemRandom().shuffle(eligible)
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

    async def draw_bracket(self, interaction, tournament_id):
        require_admin(interaction)
        async with self.lock(tournament_id):
            tournament = self.store.get(interaction.guild_id, tournament_id)
            if tournament["status"] != "scheduled" or tournament["draw_status"] != "pending":
                raise UserError("Ten turniej nie czeka już na losowanie.")
            team_ids = [team["id"] for team in self.teams.complete_teams(tournament)]
            SystemRandom().shuffle(team_ids)
            with self.bot.db:
                matches = self.bracket.generate(tournament, team_ids)
                bye_ids = [match["winner_id"] for match in matches if match["status"] == "bye"]
                self.store.complete_draw(tournament_id, interaction.user.id, bye_ids)
            return await self.sync_public(self.store.get(interaction.guild_id, tournament_id))

    async def start_match(self, guild_id, tournament_id, match_id):
        async with self.lock(tournament_id):
            tournament = self.store.get(guild_id, tournament_id)
            match = self.bracket.get(tournament_id, match_id)
            if tournament["status"] not in {"scheduled", "running"} or match["status"] != "ready":
                raise UserError("Wybierz gotowy mecz w otwartym turnieju.")
            self.bracket.check_start_capacity(match)
            await self.readiness.prepare(tournament, match, manual=True)
            result = await self.start_confirmed(tournament, match)
            await self.sync_public(self.store.get(guild_id, tournament_id))
            return result

    def upcoming(self, tournament_id):
        return sorted((match for match in self.bracket.matches(tournament_id) if match["status"] == "ready"),
                      key=lambda row: (not self.readiness.opened(row["id"]), row["scheduled_at"], row["id"]))

    async def start_confirmed(self, tournament, match):
        if (not (tournament["auto_next"] or self.readiness.opened(match["id"]))
                or not self.readiness.can_start(tournament, match, now=self.store.now())):
            return None
        try:
            self.bracket.check_start_capacity(match)
        except UserError:
            return None  # The confirmed check-in stays ready for a free slot.
        await self.lobby.ensure(tournament, match)
        result = await self.match.start(tournament["guild_id"], tournament["id"], match["id"])
        await self.readiness.close(tournament, match)
        return result

    async def try_ready(self, tournament_id, match_id):
        async with self.lock(tournament_id):
            tournament = self.store.by_id(tournament_id)
            if tournament is None or tournament["status"] not in {"scheduled", "running"}:
                return
            candidate = self.bracket.get(tournament_id, match_id)
            if await self.start_confirmed(tournament, candidate) is not None:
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
        now = self.store.now()
        started = False
        for match in self.upcoming(tournament_id):
            if match["scheduled_at"] <= now + CHECK_IN_SECONDS or self.readiness.opened(match["id"]):
                await self.readiness.prepare(tournament, match)
                if await self.start_confirmed(tournament, match) is not None:
                    started = True
        return started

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
            self.bot.db.execute("""UPDATE tournaments SET dirty=1,retry_at=0,revision=revision+1,
                  draw_needs_sync=CASE WHEN draw_message_id=? THEN 1 ELSE draw_needs_sync END
                WHERE guild_id=? AND channel_id=? AND status IN ('signup','scheduled','running')
                  AND (message_id=? OR bracket_message_id=? OR draw_message_id=?)""",
                                (message_id, guild_id, channel_id, message_id, message_id, message_id))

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
                           druzyny="Maksymalna liczba drużyn", odstep_min="Odstęp między blokami meczów",
                           kanal="Kanał paneli, domyślnie bieżący", auto="Uruchamiaj mecze po potwierdzeniu obu kapitanów",
                           rundy="Np. r1=BO1,polfinal=BO3,final=BO5",
                           trzecie_miejsce="Zaplanuj mecz przegranych półfinalistów", opis="Informacje lub zasady turnieju")
    @app_commands.choices(tryb=[app_commands.Choice(name=f"{i}v{i}", value=i) for i in range(1, 6)],
                          format=[app_commands.Choice(name=f"BO{i}", value=i) for i in (1, 3, 5)])
    async def create(self, interaction: discord.Interaction, nazwa: app_commands.Range[str, 1, 80], tryb: int,
                     format: int, start: app_commands.Range[str, 1, 40],
                     zapisy_do: app_commands.Range[str, 1, 40] | None = None,
                     druzyny: app_commands.Range[int, 2, 32] = 16, odstep_min: app_commands.Range[int, 5, 180] | None = None,
                     kanal: discord.TextChannel | None = None, auto: bool = True,
                     rundy: app_commands.Range[str, 1, 150] | None = None, trzecie_miejsce: bool = False,
                     opis: app_commands.Range[str, 1, 400] | None = None):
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
                                       round_formats=formats, third_place=trzecie_miejsce, description=opis or "")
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
        await self.show_list(interaction)

    async def show_list(self, interaction):
        lines, visible = [], []
        for tournament in self.store.recent(interaction.guild_id):
            channel = interaction.guild.get_channel(tournament["channel_id"])
            if channel is None or not channel.permissions_for(interaction.user).view_channel:
                continue
            visible.append(tournament)
            tournament_id, size = tournament["id"], tournament["team_size"]
            name = safe_name(tournament["name"], 42)
            state = tournament_status(tournament)[0]
            lines.append(f"**#{tournament_id} · {name}**\n{size}v{size} · BO{tournament['best_of']} · "
                         f"{state} · <t:{tournament['starts_at']}:f>")
        embed = card(SECTION, title="🏆 Turnieje serwera", description="\n\n".join(lines) or "Brak turniejów.")
        view = TournamentListView(self, interaction, visible) if visible or admin(interaction) else None
        await reply(interaction, embed=embed, view=view)

    @group.command(name="panel", description="Otwórz turniej, jego drabinkę i panel administracji")
    @app_commands.describe(numer="Numer turnieju. Puste pole otwiera wybór.")
    async def panel(self, interaction: discord.Interaction, numer: app_commands.Range[int, 1] | None = None):
        if numer is None:
            await self.show_list(interaction)
        else:
            await self.show_panel(interaction, numer)

    async def show_panel(self, interaction, numer):
        tournament = self.store.get(interaction.guild_id, numer)
        if admin(interaction):
            view = TournamentAdminView(self, interaction, numer)
            await reply(interaction, embed=view.render(), view=view)
            return
        await self.show_details(interaction, tournament)

    async def show_details(self, interaction, tournament, *, bracket=False, team_id=None, update=False):
        channel = interaction.guild.get_channel(tournament["channel_id"])
        if channel is None or not channel.permissions_for(interaction.user).view_channel:
            raise UserError("Nie masz dostępu do kanału tego turnieju.")
        numer = tournament["id"]
        teams = self.registered_teams(numer)
        selected = None
        if team_id is not None:
            selected = next((team for team in teams if team["id"] == team_id), None)
            if selected is None:
                raise UserError("Tej drużyny już nie ma w tym turnieju. Otwórz ponownie informacje.")
        view = TournamentDetailsView(self, interaction, tournament, teams=teams, bracket=bracket, team_id=team_id)
        if tournament["message_id"]:
            view.add_item(discord.ui.Button(label="Otwórz panel turnieju", url=link(tournament, tournament["message_id"])))
        team = self.teams.team_for(numer, interaction.user.id)
        if team is not None:
            for match in self.bracket.active(numer):
                if team["id"] not in (match["team_a_id"], match["team_b_id"]):
                    continue
                thread_id = self.lobby.thread_id(match["id"])
                if thread_id:
                    view.add_item(discord.ui.Button(label=f"Prywatne lobby · mecz #{match['id']}",
                        url=f"https://discord.com/channels/{tournament['guild_id']}/{thread_id}"))
                break
        if selected is not None:
            embed = team_roster_embed(tournament, selected, self.teams.members(team_id))
        else:
            embed = self.render_bracket(tournament) if bracket else self.render_info(tournament)
        if update:
            await interaction.response.edit_message(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
        else:
            await reply(interaction, embed=embed, view=view)

    async def edit_tournament(self, guild_id, tournament_id, *, name=None, description=None, starts_at=None,
                              signup_until=None, team_limit=None):
        async with self.lock(tournament_id):
            prior = self.store.get(guild_id, tournament_id)
            with self.bot.db:
                tournament = self.store.edit(prior, name=name, description=description, starts_at=starts_at,
                                             signup_until=signup_until, team_limit=team_limit)
                if tournament["revision"] == prior["revision"]:
                    return tournament
                delta = tournament["starts_at"] - prior["starts_at"]
                shifted = self.bracket.shift_schedule(tournament_id, delta, now=self.store.now()) if delta else []
                for match_id in shifted:
                    self.readiness.reset(match_id)
                if tournament["name"] != prior["name"]:
                    self.bot.db.execute("""UPDATE tournament_matches SET dirty=1,revision=revision+1
                        WHERE tournament_id=? AND status IN ('veto','live')""", (tournament_id,))
            await self.close_reset_checkins(tournament, shifted, reason="📅 Zmieniono start turnieju.")
            await self.sync_public(tournament)
            return self.store.get(guild_id, tournament_id)

    async def close_reset_checkins(self, tournament, matches, *, reason):
        for match_id in matches:
            current = self.readiness.get(match_id)
            if current and current["message_id"]:
                match = self.bracket.get(tournament["id"], match_id)
                if match["status"] == "ready":
                    await self.readiness.close(tournament, match, reason=f"{reason} Gotowość zostanie otwarta ponownie.")

    async def swap_teams(self, guild_id, tournament_id, match1, side1, match2, side2):
        async with self.lock(tournament_id):
            tournament = self.store.get(guild_id, tournament_id)
            if tournament["status"] != "scheduled":
                raise UserError("Pary zmienisz między zamknięciem zapisów a pierwszym meczem.")
            with self.bot.db:
                self.bracket.swap(tournament_id, match1, side1.lower(), match2, side2.lower())
                match_ids = [match["id"] for match in self.bracket.matches(tournament_id)]
                for match_id in match_ids:
                    self.readiness.reset(match_id)
            self.store.touch(tournament_id)
            await self.close_reset_checkins(tournament, match_ids, reason="🔁 Zmieniono pary w drabince.")
            await self.sync_public(self.store.get(guild_id, tournament_id))

    async def change_format(self, guild_id, tournament_id, *, best_of=None, rundy=None, bronze=None, mapy=None):
        async with self.lock(tournament_id):
            tournament = self.store.get(guild_id, tournament_id)
            if tournament["status"] not in {"signup", "scheduled"}:
                raise UserError("Format można zmienić do rozpoczęcia pierwszego meczu.")
            base = tournament["best_of"] if best_of is None else best_of
            prior_pool = json.loads(tournament["maps_json"])
            pool = prior_pool
            if mapy is not None:
                pool = self.store.maps(guild_id) if mapy.strip() == "-" else parse_maps(mapy)
            prior_overrides = json.loads(tournament["round_formats_json"])
            overrides = (parse_round_formats(rundy, pool, default=base) if rundy is not None else
                         prior_overrides)
            third_place = bool(tournament["third_place"]) if bronze is None else bronze
            if (base == tournament["best_of"] and pool == prior_pool and overrides == prior_overrides
                    and third_place == tournament["third_place"]):
                return tournament
            match_ids = []
            with self.bot.db:
                tournament = self.store.set_format(tournament_id, base, overrides, third_place, maps=pool)
                if tournament["status"] == "scheduled":
                    self.bracket.reconfigure(tournament)
                    match_ids = [match["id"] for match in self.bracket.matches(tournament_id)]
                    for match_id in match_ids:
                        self.readiness.reset(match_id)
            await self.close_reset_checkins(tournament, match_ids, reason="🗺️ Zmieniono ustawienia meczów.")
            await self.sync_public(tournament)
            return self.store.get(guild_id, tournament_id)

    async def forfeit(self, guild_id, tournament_id, match_id, winner_side, reason):
        reason = reason.strip()
        if not reason:
            raise UserError("Podaj powód walkowera.")
        side = winner_side.lower()
        if side not in {"a", "b"}:
            raise UserError("Wskaż stronę A lub B.")
        async with self.lock(tournament_id):
            tournament = self.store.get(guild_id, tournament_id)
            if tournament["status"] not in {"scheduled", "running"}:
                raise UserError("Walkower jest dostępny w otwartym turnieju.")
            async with self.match.lock(match_id):
                match = self.bracket.get(tournament_id, match_id)
                with self.bot.db:
                    champion = self.bracket.forfeit(match, match[f"team_{side}_id"], reason)
                    if champion is not None:
                        self.bot.db.execute("UPDATE tournaments SET champion_team_id=? WHERE id=?", (champion, tournament_id))
                    self.store.update_state(tournament_id, "finished" if champion is not None else "running")
            if match["started_at"]:
                await self.match.refresh(tournament_id, match_id)
            await self.readiness.close(tournament, match, reason="Mecz rozstrzygnięty walkowerem.")
        await self.after_result(tournament_id, match_id)

    async def send_connection(self, interaction, tournament_id, match_id, details):
        require_admin(interaction)
        if not details.strip():
            raise UserError("Podaj dane połączenia z serwerem.")
        async with self.lock(tournament_id):
            tournament = self.store.get(interaction.guild_id, tournament_id)
            match = self.bracket.get(tournament_id, match_id)
            if tournament["status"] != "running" or match["status"] not in {"veto", "live"}:
                raise UserError("Dane wyślesz po uruchomieniu meczu i utworzeniu prywatnego lobby.")
            return await self.lobby.connection(interaction, tournament, match, details.strip())

    async def show_defaults(self, interaction):
        require_admin(interaction)
        await reply(interaction, embed=self.render_defaults(interaction.guild_id),
                    view=TournamentDefaultsView(self, interaction))

    def set_default_maps(self, interaction, maps):
        require_admin(interaction)
        if maps is None:
            with self.bot.db:
                self.bot.db.execute("DELETE FROM tournament_settings WHERE guild_id=?", (interaction.guild_id,))
        else:
            self.store.set_maps(interaction.guild_id, parse_maps(maps))

    def set_default_category(self, interaction, category_id):
        require_admin(interaction)
        if category_id is not None and not isinstance(interaction.guild.get_channel(category_id), discord.CategoryChannel):
            raise UserError("Wybierz istniejącą kategorię z tego serwera.")
        self.lobby.set_category(interaction.guild_id, category_id)

    def render_defaults(self, guild_id):
        pool = self.store.maps(guild_id)
        embed = card(SECTION, title=f"⚙️ Turnieje · domyślna pula {len(pool)} map",
                     description="\n".join(safe_name(item, 40) for item in pool))
        category_id = self.lobby.category_id(guild_id)
        embed.add_field(name="Kategoria pokoi głosowych", value=f"<#{category_id}>" if category_id else
                        "Kategoria modułu głosowego lub kanału turnieju.", inline=False)
        embed.set_footer(text="Zmiana puli ma zastosowanie do nowo tworzonych turniejów.")
        return embed


async def setup(bot):
    await bot.add_cog(Tournaments(bot))
