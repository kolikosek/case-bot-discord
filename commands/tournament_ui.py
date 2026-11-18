"""Public tournament cards and the administrator's match controls."""
import json
from itertools import groupby

import discord

from utils.common import SafeModal, SafeView, UserError, admin, reply
from utils.style import DANGER, SUCCESS, WARNING, card
from .giveaway import parse_date
from .tournament_bracket import MAX_ACTIVE_MATCHES, match_best_of, share_team


SECTION = "Turnieje"
TOURNAMENT_STATUS = {
    "signup": ("🟢 Trwają zapisy", SUCCESS),
    "scheduled": ("📅 Drabinka rozpisana", None),
    "running": ("🎮 W trakcie", WARNING),
    "finished": ("🏆 Zakończony", SUCCESS),
    "cancelled": ("⛔ Odwołany", DANGER),
}
MATCH_STATUS = {
    "waiting": "Czeka na zwycięzcę", "ready": "Gotowy", "veto": "Veto map",
    "live": "Trwa", "finished": "Zakończony", "bye": "Wolny los",
}


def link(tournament, message_id, *, channel_id=None):
    channel_id = channel_id or tournament["channel_id"]
    return f"https://discord.com/channels/{tournament['guild_id']}/{channel_id}/{message_id}"


def short_name(value, limit=45):
    clean = " ".join(value.split())
    return clean if len(clean) <= limit else f"{clean[:limit - 1]}…"


def safe_name(value, limit=45):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(short_name(value, limit)))


def tour_embed(tournament, names, counts, now):
    status, colour = TOURNAMENT_STATUS[tournament["status"]]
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
    status, colour = TOURNAMENT_STATUS[tournament["status"]]
    embed = card(SECTION, title=f"🗓️ Drabinka · {tournament['name']}", description=status, colour=colour)
    if not matches:
        embed.description = "Drabinka pojawi się po zakończeniu zapisów."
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


class MatchSelect(discord.ui.Select):
    def __init__(self, rows, names, selected, row):
        super().__init__(placeholder="Wybierz mecz" if not row else "Wybierz mecz z kolejnych rund", row=row,
                         options=[
                            discord.SelectOption(label=(f"#{match['id']} · O brąz" if match["kind"] == "bronze"
                                                        else f"#{match['id']} · Runda {match['round_no']}"),
                                                 description=(f"{participant(match, 'a', names, 30)} – "
                                                              f"{participant(match, 'b', names, 30)}"),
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

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id or not admin(interaction):
            raise UserError("Otwórz własny panel jako administrator tego serwera.")
        return await super().interaction_check(interaction)

    def render(self):
        tournament = self.cog.store.get(self.guild_id, self.tournament_id)
        matches = self.cog.bracket.matches(self.tournament_id)
        names = self.cog.team_names(self.tournament_id)
        editable = [row for row in matches if row["status"] in {"waiting", "ready"}]
        selected = next((row for row in editable if row["id"] == self.selected), None)
        if selected is None:
            selected = next((row for row in editable if row["status"] == "ready"), next(iter(editable), None))
            self.selected = selected["id"] if selected else None
        status = tournament["status"]
        active = [row for row in matches if row["status"] in {"veto", "live"}]
        embed = card(SECTION, title=f"🎛️ Zarządzaj turniejem #{self.tournament_id}",
                     description=f"**{safe_name(tournament['name'], 80)}**\n{TOURNAMENT_STATUS[status][0]}")
        self.close_signup.disabled = status != "signup"
        self.start_match.disabled = (
            status not in {"scheduled", "running"} or len(active) >= MAX_ACTIVE_MATCHES
            or selected is None or selected["status"] != "ready"
            or any(share_team(selected, match) for match in active)
        )
        self.edit_time.disabled = selected is None or status not in {"scheduled", "running"}
        self.toggle_auto.disabled = status not in {"scheduled", "running"}
        self.toggle_auto.label = "Auto-start kolejnych: włączony" if tournament["auto_next"] else "Auto-start kolejnych: wyłączony"
        self.cancel.disabled = status not in {"signup", "scheduled"}
        if status in {"signup", "scheduled"}:
            embed.add_field(name="Format rund i mecz o brąz",
                            value=f"`/turniej format numer:{self.tournament_id}`", inline=False)
        for item in tuple(self.children):
            if isinstance(item, MatchSelect) or isinstance(item, discord.ui.Button) and item.url is not None:
                self.remove_item(item)
        for offset in range(0, len(editable), 20):
            self.add_item(MatchSelect(editable[offset:offset + 20], names, self.selected, offset // 20))
        if selected:
            name = f"{participant(selected, 'a', names)} – {participant(selected, 'b', names)}"
            term = f"<t:{selected['scheduled_at']}:F>" if selected["scheduled_at"] else "Bez terminu"
            embed.add_field(name=f"Mecz #{self.selected} · BO{match_best_of(tournament, selected)}",
                            value=f"{safe_name(name, 92)}\n{term}", inline=False)
            if selected["status"] == "ready":
                a_ready, b_ready = self.cog.readiness.confirmed(self.selected)
                embed.add_field(name="Gotowość kapitanów", value=f"A {'✅' if a_ready else '⏳'} · B {'✅' if b_ready else '⏳'}")
        if status in {"scheduled", "running"}:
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
        return embed

    async def update(self, interaction, content=None):
        await interaction.edit_original_response(content=content, embed=self.render(), view=self,
                                                 allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Zamknij zapisy", emoji="🔒", style=discord.ButtonStyle.primary, row=2)
    async def close_signup(self, interaction, button):
        await interaction.response.defer()
        published = await self.cog.close_signup(self.guild_id, self.tournament_id)
        await self.update(interaction, "Zapisy zakończone. Drabinka jest gotowa." if published else
                          "Drabinka została zapisana. Bot ponowi publikację.")

    @discord.ui.button(label="Otwórz gotowość", emoji="▶️", style=discord.ButtonStyle.success, row=2)
    async def start_match(self, interaction, button):
        if self.selected is None:
            raise UserError("Najpierw wybierz gotowy mecz.")
        await interaction.response.defer()
        result = await self.cog.start_match(self.guild_id, self.tournament_id, self.selected)
        await self.update(interaction, "Ruszył mecz." if result else "Bot czeka na potwierdzenie obu kapitanów.")

    @discord.ui.button(label="Zmień termin", emoji="🗓️", row=2)
    async def edit_time(self, interaction, button):
        if self.selected is None:
            raise UserError("Najpierw wybierz mecz.")
        await interaction.response.send_modal(Reschedule(self, self.selected))

    @discord.ui.button(label="Auto-start kolejnych", emoji="⏭️", row=3)
    async def toggle_auto(self, interaction, button):
        await interaction.response.defer()
        await self.cog.toggle_auto(self.guild_id, self.tournament_id)
        await self.update(interaction)

    @discord.ui.button(label="Odśwież", emoji="🔄", row=3)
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
        if interaction.guild_id != self.view.guild_id or interaction.user.id != self.view.owner_id or not admin(interaction):
            raise UserError("Terminy zmienia administrator z własnego panelu.")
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
        if interaction.guild_id != self.view.guild_id or interaction.user.id != self.view.owner_id or not admin(interaction):
            raise UserError("Turniej odwołuje administrator z własnego panelu.")
        if not self.reason.value.strip():
            raise UserError("Podaj powód odwołania.")
        await interaction.response.defer()
        await self.view.cog.cancel(self.view.guild_id, self.view.tournament_id, self.reason.value.strip())
        await self.view.update(interaction, "Turniej odwołany.")
