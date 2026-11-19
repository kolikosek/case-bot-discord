"""Public tournament cards and the administrator's match controls."""
import json
from itertools import groupby

import discord

from utils.common import SafeModal, SafeView, UserError, admin, reply
from utils.style import card
from .giveaway import parse_date
from .tournament_bracket import MAX_ACTIVE_MATCHES, match_best_of, share_team
from .tournament_info import MATCH_STATUS, SECTION, tournament_status


def link(tournament, message_id, *, channel_id=None):
    channel_id = channel_id or tournament["channel_id"]
    return f"https://discord.com/channels/{tournament['guild_id']}/{channel_id}/{message_id}"


def short_name(value, limit=45):
    clean = " ".join(value.split())
    return clean if len(clean) <= limit else f"{clean[:limit - 1]}…"


def safe_name(value, limit=45):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(short_name(value, limit)))


def tour_embed(tournament, names, counts, now):
    status, colour = tournament_status(tournament)
    size = tournament["team_size"]
    embed = card(SECTION, title=f"🏆 {tournament['name']}", description=status, colour=colour)
    mode = " · format wg rund" if json.loads(tournament["round_formats_json"]) else ""
    embed.add_field(name="Format", value=f"**{size}v{size} · BO{tournament['best_of']}**{mode}")
    embed.add_field(name="Start turnieju", value=f"<t:{tournament['starts_at']}:F>")
    if tournament["status"] == "signup":
        registered, complete = counts
        embed.add_field(name="Drużyny", value=f"**{registered}/{tournament['team_limit']}** · gotowe: **{complete}**")
        deadline = tournament["signup_until"]
        embed.add_field(name="Koniec zapisów", value=f"<t:{deadline}:F> · <t:{deadline}:R>", inline=False)
        if deadline > now:
            embed.add_field(name="Jak dołączyć", value=(
                "Kliknij **Moja drużyna** i zgłoś swój udział." if size == 1 else
                f"Kliknij **Moja drużyna**, załóż skład i zaproś graczy przez PV. "
                f"Do drabinki trafiają składy z kompletem **{size} osób**."
            ), inline=False)
    if tournament["champion_team_id"]:
        embed.add_field(name="Zwycięzca", value=f"🥇 {safe_name(names.get(tournament['champion_team_id'], 'Drużyna'))}",
                        inline=False)
    if tournament["cancel_reason"]:
        embed.add_field(name="Powód", value=tournament["cancel_reason"], inline=False)
    embed.set_footer(text=f"Turniej #{tournament['id']} · pojedyncza eliminacja")
    return embed


def participant(match, side, names, limit=45):
    team = match[f"team_{side}_id"]
    if team is not None:
        return short_name(names.get(team, f"Drużyna #{team}"), limit)
    source = match[f"source_{side}_id"]
    source_name = "Przegrany" if match["kind"] == "bronze" else "Wygrany"
    return f"{source_name} #{source}" if source is not None else "Wolny los"


def bracket_embed(tournament, matches, names, *, placements, public_match_ids=()):
    status, colour = tournament_status(tournament)
    embed = card(SECTION, title=f"🗓️ Drabinka · {tournament['name']}", description=status, colour=colour)
    if not matches:
        embed.description = ("Drabinka pojawi się po publicznym losowaniu." if tournament["draw_status"] == "pending" else
                             "Drabinka pojawi się po zakończeniu zapisów.")
        return embed
    last_round = matches[-1]["round_no"]
    for (round_no, kind), entries in groupby(matches, lambda row: (row["round_no"], row["kind"])):
        if kind == "bronze":
            label = "🥉 Mecz o trzecie miejsce"
        else:
            label = "🏆 Finał" if round_no == last_round else f"Runda {round_no}"
        lines = []
        rendered = list(entries)
        for match in rendered:
            left = safe_name(participant(match, "a", names, 16), 18)
            right = safe_name(participant(match, "b", names, 16), 18)
            state = match["status"]
            start = match["scheduled_at"]
            if match["forfeit_reason"]:
                winner = "A" if match["team_a_id"] == match["winner_id"] else "B"
                timing = f"Wygrywa {winner} · walkower ({safe_name(match['forfeit_reason'], 24)})"
            elif state in {"finished", "live", "veto"}:
                timing = f"**{match['score_a']}:{match['score_b']}** · {MATCH_STATUS[state]}"
            elif state == "bye":
                timing = "Awans"
            else:
                timing = f"<t:{start}:f>" if start else MATCH_STATUS[state]
            lines.append(f"`#{match['id']}` {left} **–** {right} · BO{match_best_of(tournament, match)} · {timing}")
        for offset in range(0, len(lines), 4):
            embed.add_field(name=label if offset == 0 else f"{label} · cd.",
                            value="\n".join(lines[offset:offset + 4]), inline=False)
    active_lines = []
    for match in matches:
        if match["status"] not in {"veto", "live"}:
            continue
        label = f"Mecz #{match['id']}"
        if match["id"] in public_match_ids and match["message_id"]:
            label = f"[{label}]({link(tournament, match['message_id'])})"
        active_lines.append(f"{label} · {MATCH_STATUS[match['status']]}")
    if active_lines:
        embed.add_field(name="🎮 Aktywne mecze", value="\n".join(active_lines), inline=False)
    podium = [f"{medal} {safe_name(names.get(team_id, 'Drużyna'))}"
              for medal, team_id in zip(("🥇", "🥈", "🥉"), placements, strict=True) if team_id]
    if podium:
        embed.add_field(name="Podium", value="\n".join(podium), inline=False)
    embed.set_footer(text=f"Turniej #{tournament['id']} · godziny w Twojej strefie")
    return embed


class TournamentPanel(SafeView):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    def tournament(self, interaction):
        if interaction.guild_id is None or interaction.message is None:
            raise UserError("Otwórz panel na serwerze.")
        row = self.cog.store.from_message(interaction.guild_id, interaction.message.id)
        if row["message_id"] != interaction.message.id or row["channel_id"] != interaction.channel_id:
            raise UserError("Otwórz aktualny panel turnieju.")
        return row

    @discord.ui.button(label="Moja drużyna", emoji="👥", custom_id="tournament:teams:v1",
                       style=discord.ButtonStyle.primary)
    async def team(self, interaction, button):
        await self.cog.teams.open(interaction, self.tournament(interaction))

    @discord.ui.button(label="Drabinka", emoji="🗓️", custom_id="tournament:bracket:v1")
    async def bracket(self, interaction, button):
        tournament = self.tournament(interaction)
        await reply(interaction, embed=self.cog.render_bracket(tournament))

    @discord.ui.button(label="Informacje", emoji="ℹ️", custom_id="tournament:info:v1")
    async def info(self, interaction, button):
        tournament = self.tournament(interaction)
        await self.cog.show_details(interaction, tournament)


class TournamentDetailsView(SafeView):
    def __init__(self, cog, interaction, tournament, *, teams, bracket=False, team_id=None):
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.owner_id = cog, interaction.guild_id, interaction.user.id
        self.tournament_id = tournament["id"]
        self.info.disabled = not bracket and team_id is None
        self.bracket.disabled = bracket or tournament["status"] == "signup" or tournament["draw_status"] == "pending"
        for offset in range(0, len(teams), 20):
            self.add_item(TournamentTeamSelect(teams[offset:offset + 20], tournament["team_size"],
                                               team_id, row=1 + offset // 20))

    async def interaction_check(self, interaction):
        if interaction.guild_id != self.guild_id or interaction.user.id != self.owner_id:
            raise UserError("Otwórz własny panel turnieju.")
        return await super().interaction_check(interaction)

    @discord.ui.button(label="Informacje", emoji="ℹ️", style=discord.ButtonStyle.primary)
    async def info(self, interaction, button):
        tournament = self.cog.store.get(self.guild_id, self.tournament_id)
        await self.cog.show_details(interaction, tournament, update=True)

    @discord.ui.button(label="Drabinka", emoji="🗓️")
    async def bracket(self, interaction, button):
        tournament = self.cog.store.get(self.guild_id, self.tournament_id)
        await self.cog.show_details(interaction, tournament, bracket=True, update=True)


class TournamentTeamSelect(discord.ui.Select):
    def __init__(self, teams, size, selected, *, row):
        super().__init__(placeholder="Sprawdź skład drużyny" if row == 1 else "Sprawdź kolejne drużyny",
                         row=row, options=[
                             discord.SelectOption(label=f"#{team['id']} · {short_name(team['name'], 80)}",
                                                  description=f"Gracze {team['member_count']}/{size}",
                                                  value=str(team["id"]), default=team["id"] == selected)
                             for team in teams
                         ])

    async def callback(self, interaction):
        view = self.view
        tournament = view.cog.store.get(view.guild_id, view.tournament_id)
        await view.cog.show_details(interaction, tournament, team_id=int(self.values[0]), update=True)


class TournamentListSelect(discord.ui.Select):
    def __init__(self, rows):
        super().__init__(placeholder="Wybierz turniej", options=[
            discord.SelectOption(label=f"#{row['id']} · {short_name(row['name'], 74)}", value=str(row["id"]),
                                 description=tournament_status(row)[0])
            for row in rows
        ])

    async def callback(self, interaction):
        await self.view.cog.show_panel(interaction, int(self.values[0]))


class TournamentListView(SafeView):
    def __init__(self, cog, interaction, rows):
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.owner_id = cog, interaction.guild_id, interaction.user.id
        if rows:
            self.add_item(TournamentListSelect(rows))
        if not admin(interaction):
            self.remove_item(self.defaults)

    async def interaction_check(self, interaction):
        if interaction.guild_id != self.guild_id or interaction.user.id != self.owner_id:
            raise UserError("Otwórz własną listę turniejów.")
        return await super().interaction_check(interaction)

    @discord.ui.button(label="Ustawienia serwera", emoji="⚙️", row=1)
    async def defaults(self, interaction, button):
        await self.cog.show_defaults(interaction)


class MatchSelect(discord.ui.Select):
    def __init__(self, rows, names, selected, row):
        super().__init__(placeholder="Wybierz mecz" if not row else "Wybierz mecz z kolejnych rund", row=row,
                         options=[
                            discord.SelectOption(label=(f"#{match['id']} · O brąz" if match["kind"] == "bronze"
                                                        else f"#{match['id']} · Runda {match['round_no']}"),
                                                 description=(f"{participant(match, 'a', names, 30)} – "
                                                              f"{participant(match, 'b', names, 30)} · "
                                                              f"{MATCH_STATUS[match['status']]}"),
                                                 value=str(match["id"]), default=match["id"] == selected)
                            for match in rows
                         ])

    async def callback(self, interaction):
        view = self.view
        view.selected = int(self.values[0])
        embed = view.render()
        await interaction.response.edit_message(embed=embed, view=view)


class TournamentAdminView(SafeView):
    def __init__(self, cog, interaction, tournament_id):
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.owner_id = cog, interaction.guild_id, interaction.user.id
        self.tournament_id = tournament_id
        self.selected = None

    def check_access(self, interaction):
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id or not admin(interaction):
            raise UserError("Otwórz własny panel jako administrator tego serwera.")

    async def interaction_check(self, interaction):
        self.check_access(interaction)
        return await super().interaction_check(interaction)

    def selected_match(self):
        if self.selected is None:
            raise UserError("Najpierw wybierz mecz.")
        return self.selected

    def render(self):
        tournament = self.cog.store.get(self.guild_id, self.tournament_id)
        matches = self.cog.bracket.matches(self.tournament_id)
        names = self.cog.team_names(self.tournament_id)
        selectable = [row for row in matches if row["status"] in {"waiting", "ready", "veto", "live"}]
        selected = next((row for row in selectable if row["id"] == self.selected), None)
        if selected is None:
            selected = next((row for row in selectable if row["status"] == "ready"), next(iter(selectable), None))
            self.selected = selected["id"] if selected else None
        status = tournament["status"]
        active = [row for row in matches if row["status"] in {"veto", "live"}]
        open_bracket = status in {"scheduled", "running"}
        selected_status = selected["status"] if selected else None
        embed = card(SECTION, title=f"🎛️ Zarządzaj turniejem #{self.tournament_id}",
                     description=f"**{safe_name(tournament['name'], 80)}**\n{tournament_status(tournament)[0]}")
        self.close_signup.disabled = status != "signup"
        self.start_match.disabled = (
            not open_bracket or len(active) >= MAX_ACTIVE_MATCHES or selected_status != "ready"
            or any(share_team(selected, match) for match in active)
        )
        self.edit_time.disabled = not open_bracket or selected_status not in {"waiting", "ready"}
        self.forfeit_match.disabled = not open_bracket or selected_status not in {"ready", "veto", "live"}
        self.connection.disabled = status != "running" or selected_status not in {"veto", "live"}
        self.swap.disabled = status != "scheduled" or not matches
        self.settings.disabled = status not in {"signup", "scheduled", "running"}
        self.format.disabled = status not in {"signup", "scheduled"}
        self.toggle_auto.disabled = not open_bracket
        self.toggle_auto.label = "Auto-start kolejnych: włączony" if tournament["auto_next"] else "Auto-start kolejnych: wyłączony"
        self.cancel.disabled = status not in {"signup", "scheduled"}
        for item in tuple(self.children):
            if isinstance(item, MatchSelect) or isinstance(item, discord.ui.Button) and item.url is not None:
                self.remove_item(item)
        if open_bracket:
            for offset in range(0, len(selectable), 20):
                self.add_item(MatchSelect(selectable[offset:offset + 20], names, self.selected, offset // 20))
        if selected:
            left = safe_name(participant(selected, "a", names))
            right = safe_name(participant(selected, "b", names))
            term = f"<t:{selected['scheduled_at']}:F>" if selected["scheduled_at"] else "Bez terminu"
            embed.add_field(name=f"Mecz #{self.selected} · BO{match_best_of(tournament, selected)}",
                            value=f"**A** {left} · **B** {right}\n{term}", inline=False)
            if selected["status"] == "ready":
                a_ready, b_ready = self.cog.readiness.confirmed(self.selected)
                embed.add_field(name="Gotowość kapitanów", value=f"A {'✅' if a_ready else '⏳'} · B {'✅' if b_ready else '⏳'}")
        if open_bracket:
            active_lines = []
            for match in active:
                channel_id = self.cog.lobby.channel_id(tournament, match)
                label = f"Mecz #{match['id']}"
                if match["message_id"]:
                    label = f"[{label}]({link(tournament, match['message_id'], channel_id=channel_id)})"
                name = f"{participant(match, 'a', names)} – {participant(match, 'b', names)}"
                active_lines.append(f"{label} · {safe_name(name, 92)} · {MATCH_STATUS[match['status']]}")
            embed.add_field(name=f"🎮 Aktywne mecze · {len(active)}/{MAX_ACTIVE_MATCHES}",
                            value="\n".join(active_lines) or "Obecnie żaden mecz nie trwa.", inline=False)
        if tournament["bracket_message_id"]:
            self.add_item(discord.ui.Button(label="Publiczna drabinka", url=link(tournament, tournament["bracket_message_id"]), row=4))
        elif tournament["draw_status"] == "pending" and tournament["draw_message_id"]:
            self.add_item(discord.ui.Button(label="Przejdź do losowania", url=link(tournament, tournament["draw_message_id"]), row=4))
        return embed

    async def update(self, interaction, content=None):
        await interaction.edit_original_response(content=content, embed=self.render(), view=self,
                                                 allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Zamknij zapisy", emoji="🔒", style=discord.ButtonStyle.primary, row=3)
    async def close_signup(self, interaction, button):
        await interaction.response.defer()
        published = await self.cog.close_signup(self.guild_id, self.tournament_id)
        tournament = self.cog.store.get(self.guild_id, self.tournament_id)
        if tournament["draw_status"] == "pending":
            notice = ("Zapisy zamknięte. Uruchom losowanie przyciskiem w ogłoszeniu na kanale turnieju." if published else
                      "Zapisy zamknięte. Bot ponowi publikację karty losowania.")
        else:
            notice = "Zapisy zakończone. Drabinka jest gotowa." if published else "Drabinka została zapisana. Bot ponowi publikację."
        await self.update(interaction, notice)

    @discord.ui.button(label="Otwórz gotowość", emoji="▶️", style=discord.ButtonStyle.success, row=2)
    async def start_match(self, interaction, button):
        match_id = self.selected_match()
        await interaction.response.defer()
        result = await self.cog.start_match(self.guild_id, self.tournament_id, match_id)
        await self.update(interaction, "Ruszył mecz." if result else "Bot czeka na potwierdzenie obu kapitanów.")

    @discord.ui.button(label="Zmień termin", emoji="🗓️", row=2)
    async def edit_time(self, interaction, button):
        await interaction.response.send_modal(Reschedule(self, self.selected_match()))

    @discord.ui.button(label="Walkower", style=discord.ButtonStyle.danger, row=2)
    async def forfeit_match(self, interaction, button):
        await interaction.response.send_modal(ForfeitMatch(self, self.selected_match()))

    @discord.ui.button(label="Dane połączenia", emoji="🔐", row=2)
    async def connection(self, interaction, button):
        await interaction.response.send_modal(ConnectionDetails(self, self.selected_match()))

    @discord.ui.button(label="Zamień drużyny", emoji="🔁", row=2)
    async def swap(self, interaction, button):
        await interaction.response.send_modal(SwapTeams(self))

    @discord.ui.button(label="Edytuj turniej", emoji="⚙️", row=3)
    async def settings(self, interaction, button):
        tournament = self.cog.store.get(self.guild_id, self.tournament_id)
        await interaction.response.send_modal(EditTournament(self, tournament))

    @discord.ui.button(label="Format i mapy", emoji="🗺️", row=3)
    async def format(self, interaction, button):
        tournament = self.cog.store.get(self.guild_id, self.tournament_id)
        await interaction.response.send_modal(EditFormat(self, tournament))

    @discord.ui.button(label="Auto-start kolejnych", emoji="⏭️", row=3)
    async def toggle_auto(self, interaction, button):
        await interaction.response.defer()
        await self.cog.toggle_auto(self.guild_id, self.tournament_id)
        await self.update(interaction)

    @discord.ui.button(label="Informacje", emoji="ℹ️", row=4)
    async def info(self, interaction, button):
        tournament = self.cog.store.get(self.guild_id, self.tournament_id)
        await self.cog.show_details(interaction, tournament)

    @discord.ui.button(label="Ustawienia serwera", emoji="⚙️", row=4)
    async def defaults(self, interaction, button):
        await self.cog.show_defaults(interaction)

    @discord.ui.button(label="Odśwież", emoji="🔄", row=4)
    async def refresh(self, interaction, button):
        await interaction.response.edit_message(content=None, embed=self.render(), view=self)

    @discord.ui.button(label="Anuluj turniej", style=discord.ButtonStyle.danger, row=3)
    async def cancel(self, interaction, button):
        await interaction.response.send_modal(CancelTournament(self))


class Reschedule(SafeModal, title="🗓️ Zmień godzinę meczu"):
    term = discord.ui.TextInput(label="Nowy termin", placeholder="Np. 2h albo 2027-01-15T20:00+01:00", max_length=40)

    def __init__(self, view, match_id):
        super().__init__(timeout=180)
        self.view, self.match_id = view, match_id

    async def on_submit(self, interaction):
        self.view.check_access(interaction)
        await interaction.response.defer()
        now = self.view.cog.store.now()
        await self.view.cog.reschedule(self.view.guild_id, self.view.tournament_id,
                                       self.match_id, parse_date(self.term.value, now))
        await self.view.update(interaction, "Zapisano nowy termin.")


class CancelTournament(SafeModal, title="Anulowanie turnieju"):
    reason = discord.ui.TextInput(label="Powód widoczny na panelu", min_length=1, max_length=300)

    def __init__(self, view):
        super().__init__(timeout=180)
        self.view = view

    async def on_submit(self, interaction):
        self.view.check_access(interaction)
        if not self.reason.value.strip():
            raise UserError("Podaj powód odwołania.")
        await interaction.response.defer()
        await self.view.cog.cancel(self.view.guild_id, self.view.tournament_id, self.reason.value.strip())
        await self.view.update(interaction, "Turniej odwołany.")


class TournamentEditModal(SafeModal):
    def __init__(self, view):
        super().__init__(timeout=180)
        self.view = view

    async def acknowledge(self, interaction):
        self.view.check_access(interaction)
        await interaction.response.defer()


class EditTournament(TournamentEditModal, title="Edytuj turniej"):
    def __init__(self, view, tournament):
        super().__init__(view)
        self.before = tournament
        self.name = discord.ui.TextInput(label="Nazwa", default=tournament["name"], max_length=80)
        self.description = discord.ui.TextInput(label="Opis", default=tournament["description"], required=False,
                                                style=discord.TextStyle.paragraph, max_length=400)
        self.start = discord.ui.TextInput(label="Nowy start", placeholder="np. 2h lub data ISO z offsetem",
                                          required=False, max_length=40)
        self.signup = discord.ui.TextInput(label="Nowy koniec zapisów", placeholder="Puste pole zachowa dotychczasowy termin",
                                           required=False, max_length=40)
        self.cap = discord.ui.TextInput(label="Limit drużyn (2–32)", default=str(tournament["team_limit"]),
                                        required=False, max_length=2)
        self.add_item(self.name)
        self.add_item(self.description)
        if tournament["status"] in {"signup", "scheduled"}:
            self.add_item(self.start)
        if tournament["status"] == "signup":
            self.add_item(self.signup)
            self.add_item(self.cap)

    async def on_submit(self, interaction):
        now = self.view.cog.store.now()
        name = self.name.value.strip()
        description = self.description.value.strip()
        start = self.start.value.strip() if self.start in self.children else ""
        signup = self.signup.value.strip() if self.signup in self.children else ""
        cap = self.cap.value.strip() if self.cap in self.children else ""
        if cap and (not cap.isascii() or not cap.isdecimal() or not 2 <= int(cap) <= 32):
            raise UserError("Wpisz limit od 2 do 32 drużyn.")
        await self.acknowledge(interaction)
        await self.view.cog.edit_tournament(
            self.view.guild_id, self.view.tournament_id,
            name=name if name != self.before["name"] else None,
            description=description if description != self.before["description"] else None,
            starts_at=parse_date(start, now) if start else None,
            signup_until=parse_date(signup, now) if signup else None,
            team_limit=int(cap) if cap and int(cap) != self.before["team_limit"] else None,
        )
        await self.view.update(interaction, "✅ Zapisano ustawienia turnieju.")


class EditFormat(TournamentEditModal, title="Format rund i mapy"):
    def __init__(self, view, tournament):
        super().__init__(view)
        self.before = (
            f"BO{tournament['best_of']}",
            ", ".join(f"{key}=BO{value}" for key, value in json.loads(tournament["round_formats_json"]).items()),
            "tak" if tournament["third_place"] else "nie",
            ", ".join(json.loads(tournament["maps_json"])),
        )
        self.base = discord.ui.TextInput(label="Domyślny format BO1 / BO3 / BO5", default=self.before[0], max_length=3)
        self.rounds = discord.ui.TextInput(label="Formaty rund, minus usuwa wyjątki", required=False,
                                           default=self.before[1], placeholder="r1=BO1,polfinal=BO3,final=BO5",
                                           max_length=150)
        self.bronze = discord.ui.TextInput(label="Mecz o 3. miejsce, tak lub nie", default=self.before[2], max_length=3)
        self.maps = discord.ui.TextInput(label="Mapy, minus przywraca pulę serwera", default=self.before[3], required=False,
                                         style=discord.TextStyle.paragraph, max_length=640)
        for item in (self.base, self.rounds, self.bronze, self.maps):
            self.add_item(item)

    async def on_submit(self, interaction):
        base = self.base.value.strip().upper()
        bronze = self.bronze.value.strip().casefold()
        if base not in {"BO1", "BO3", "BO5", "1", "3", "5"}:
            raise UserError("Wpisz BO1, BO3 albo BO5.")
        if bronze not in {"tak", "nie"}:
            raise UserError("Przy meczu o trzecie miejsce wpisz „tak” albo „nie”.")
        rounds = self.rounds.value.strip()
        maps = self.maps.value.strip()
        await self.acknowledge(interaction)
        await self.view.cog.change_format(
            self.view.guild_id, self.view.tournament_id,
            best_of=int(base[-1]) if base[-1] != self.before[0][-1] else None,
            rundy=rounds if rounds and rounds != self.before[1] else None,
            bronze=(bronze == "tak") if bronze != self.before[2] else None,
            mapy=maps if maps and maps != self.before[3] else None,
        )
        await self.view.update(interaction, "✅ Zapisano format i pulę map.")


class SwapTeams(TournamentEditModal, title="Zamień drużyny pierwszej rundy"):
    first = discord.ui.TextInput(label="Pierwszy mecz (A lewa, B prawa)", placeholder="np. 12 A", max_length=24)
    second = discord.ui.TextInput(label="Drugi mecz i strona", placeholder="np. 14 B", max_length=24)

    @staticmethod
    def position(text):
        value = "".join(text.upper().split()).lstrip("#")
        match_id, side = value[:-1], value[-1:]
        if (side not in {"A", "B"} or not match_id.isascii() or not match_id.isdecimal()
                or not 1 <= int(match_id) <= 2**63 - 1):
            raise UserError("Podaj numer meczu i stronę A albo B, np. `12 A`.")
        return int(match_id), side

    async def on_submit(self, interaction):
        first = self.position(self.first.value)
        second = self.position(self.second.value)
        await self.acknowledge(interaction)
        await self.view.cog.swap_teams(self.view.guild_id, self.view.tournament_id, *first, *second)
        await self.view.update(interaction, "✅ Zamieniono drużyny w drabince.")


class ForfeitMatch(TournamentEditModal, title="Przyznaj walkower"):
    winner = discord.ui.TextInput(label="Zwycięska strona, A lub B", max_length=1)
    reason = discord.ui.TextInput(label="Powód", style=discord.TextStyle.paragraph, max_length=200)

    def __init__(self, view, match_id):
        super().__init__(view)
        self.match_id = match_id

    async def on_submit(self, interaction):
        winner = self.winner.value.strip().upper()
        if winner not in {"A", "B"}:
            raise UserError("Wpisz zwycięską stronę A lub B.")
        await self.acknowledge(interaction)
        await self.view.cog.forfeit(self.view.guild_id, self.view.tournament_id, self.match_id,
                                    winner, self.reason.value.strip())
        await self.view.update(interaction, f"🏁 Zapisano walkower w meczu **#{self.match_id}**. Wygrywa strona **{winner}**.")


class ConnectionDetails(TournamentEditModal, title="Dane do prywatnego lobby"):
    details = discord.ui.TextInput(label="Dane połączenia", style=discord.TextStyle.paragraph,
                                    placeholder="Adres, hasło lub instrukcja połączenia", max_length=800)

    def __init__(self, view, match_id):
        super().__init__(view)
        self.match_id = match_id

    async def on_submit(self, interaction):
        await self.acknowledge(interaction)
        thread_id = await self.view.cog.send_connection(interaction, self.view.tournament_id, self.match_id,
                                                         self.details.value.strip())
        url = f"https://discord.com/channels/{self.view.guild_id}/{thread_id}"
        await self.view.update(interaction, f"🔐 Opublikowano dane w [prywatnym lobby]({url}).")
