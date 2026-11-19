"""Public settings, roster counts and results for a tournament."""

import json

import discord

from utils.style import DANGER, SUCCESS, WARNING, card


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
ROUND_LABELS = {
    "r1": "Runda 1", "r2": "Runda 2", "r3": "Runda 3", "r4": "Runda 4", "r5": "Runda 5",
    "polfinal": "Półfinał", "final": "Finał", "braz": "O brąz",
}


def tournament_status(tournament):
    if tournament["status"] == "scheduled" and tournament["draw_status"] == "pending":
        return "🎲 Oczekuje na losowanie drabinki", WARNING
    return TOURNAMENT_STATUS[tournament["status"]]


def escape_text(value):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(value), ignore_links=False)


def team_label(value, limit=32):
    title = " ".join(value.split())
    if len(title) > limit:
        title = f"{title[:limit - 1]}…"
    return escape_text(title)


def team_roster_embed(tournament, team, member_ids):
    members = list(member_ids)
    captain_id = team["captain_id"]
    size = tournament["team_size"]
    complete = len(members) == size
    embed = card(SECTION, title=f"👥 {team_label(team['name'], 80)}",
                 description=f"Turniej **{escape_text(tournament['name'])}**",
                 colour=SUCCESS if complete else WARNING)
    embed.add_field(name="Kapitan", value=f"👑 <@{captain_id}>")
    embed.add_field(name="Skład", value=f"**{len(members)}/{size}** · " + ("Kompletny" if complete else "Niepełny"))
    players = [f"{'👑' if user_id == captain_id else '🎮'} <@{user_id}>"
               + (" · kapitan" if user_id == captain_id else "") for user_id in members]
    embed.add_field(name="Zawodnicy", value="\n".join(players) or "Brak zapisanych zawodników.", inline=False)
    embed.set_footer(text=f"Turniej #{tournament['id']} · drużyna #{team['id']}")
    return embed


def tournament_info_embed(tournament, teams, *, now, placements, active_matches):
    size = tournament["team_size"]
    status, colour = tournament_status(tournament)
    subtitle = escape_text(tournament["description"]).strip()
    description = f"{status}\n\n{subtitle}" if subtitle else status
    embed = card(SECTION, title=f"ℹ️ {escape_text(tournament['name'])}", description=description, colour=colour)

    ready = sum(team["member_count"] == size for team in teams)
    embed.add_field(name="Tryb i seria", value=f"**{size}v{size} · BO{tournament['best_of']}**")
    embed.add_field(name="Drużyny", value=f"**{len(teams)}/{tournament['team_limit']}** · pełne **{ready}**")
    embed.add_field(name="Auto-start meczów", value="Włączony" if tournament["auto_next"] else "Wyłączony")

    deadline = tournament["signup_until"]
    registration_open = tournament["status"] == "signup" and deadline > now
    registration = f"<t:{deadline}:F>\n<t:{deadline}:R>" if registration_open else "Zamknięte"
    embed.add_field(name="Start turnieju", value=f"<t:{tournament['starts_at']}:F>")
    embed.add_field(name="Zapisy do" if registration_open else "Zapisy", value=registration)
    embed.add_field(name="Mecz o brąz", value="Włączony dla 4 lub więcej pełnych drużyn" if tournament["third_place"] else "Wyłączony")
    if tournament["cancel_reason"]:
        embed.add_field(name="Powód odwołania", value=escape_text(tournament["cancel_reason"])[:800], inline=False)

    formats = json.loads(tournament["round_formats_json"])
    if formats:
        summary = " · ".join(f"{label} **BO{formats[key]}**" for key, label in ROUND_LABELS.items() if key in formats)
        embed.add_field(name="Formaty rund", value=summary, inline=False)
    maps = json.loads(tournament["maps_json"])
    for index in range(0, len(maps), 10):
        map_names = " · ".join(escape_text(name) for name in maps[index:index + 10])
        embed.add_field(name="Pula map" if not index else "Pula map · cd.", value=map_names, inline=False)

    names = {team["id"]: team["name"] for team in teams}
    if active_matches:
        games = []
        for match in active_matches:
            first = team_label(names.get(match["team_a_id"], "Drużyna A"), 24)
            second = team_label(names.get(match["team_b_id"], "Drużyna B"), 24)
            games.append(f"`#{match['id']}` {first} – {second} · {MATCH_STATUS[match['status']]}")
        embed.add_field(name="Aktywne mecze", value="\n".join(games), inline=False)

    if any(placements):
        podium = [f"{medal} {team_label(names.get(team_id, 'Drużyna'))}"
                  for medal, team_id in zip(("🥇", "🥈", "🥉"), placements, strict=True) if team_id]
        embed.add_field(name="Podium", value="\n".join(podium), inline=False)

    for index in range(0, len(teams), 10):
        roster = "\n".join(f"{team_label(team['name'])} · {team['member_count']}/{size}"
                           for team in teams[index:index + 10])
        embed.add_field(name="Lista drużyn" if not index else "Lista drużyn · cd.", value=roster, inline=False)
    embed.set_footer(text=f"Turniej #{tournament['id']} · godziny w Twojej strefie")
    return embed
