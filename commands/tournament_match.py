"""Persistent match cards, captain vetoes and administrator scoring."""
import asyncio
from datetime import datetime, timezone
import json
import logging
import time
from weakref import WeakValueDictionary

import discord

from utils.common import SafeModal, UserError, admin, defer, log_error, rate_check, reply, report_error
from utils.style import SUCCESS, WARNING, card
from .tournament_bracket import match_best_of


LOG = logging.getLogger("discordbot.tournaments.matches")
ACTIVE = ("veto", "live")
SIDES = ("A", "B")
MAX_ROUNDS = 99
NO_MENTIONS = discord.AllowedMentions.none()
HTTP_ERRORS = (discord.HTTPException, OSError, TimeoutError)


def clean(text):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(text))


def match_ref(tournament_id, match_id):
    return f"Turniej #{tournament_id} · mecz #{match_id}"


def match_controls_id(match, action):
    return f"tmatch:{match['tournament_id']}:{match['id']}:{match['revision']}:{action}"


async def route(interaction, tournament_id, match_id, revision, action, value=None):
    if not await rate_check(interaction):
        return
    try:
        cog = interaction.client.get_cog("Tournaments")
        if cog is None:
            raise UserError("Panel turnieju jest chwilowo niedostępny.")
        if action == "round_set":
            await cog.match.open_round_score(interaction, tournament_id, match_id, revision)
        else:
            await cog.match.handle(interaction, tournament_id, match_id, revision, action, value)
    except Exception as error:
        await report_error(interaction, error)


class MatchButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"tmatch:([0-9]{1,19}):([0-9]{1,19}):([0-9]{1,19}):(a|b|undo|finish|round_(?:a|b|set))"):
    def __init__(self, item, tournament_id, match_id, revision, action):
        super().__init__(item)
        self.args = (tournament_id, match_id, revision, action)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(item, int(match[1]), int(match[2]), int(match[3]), match[4])

    async def callback(self, interaction):
        await route(interaction, *self.args)


class RoundScoreModal(SafeModal, title="Wynik rund na aktualnej mapie"):
    def __init__(self, runtime, interaction, match, current):
        super().__init__(timeout=180)
        self.runtime, self.owner_id = runtime, interaction.user.id
        self.args = (match["tournament_id"], match["id"], match["revision"], "round_set")
        self.scores = [
            discord.ui.TextInput(label=f"Rundy wygrane przez {side}", default=str(score), min_length=1, max_length=2)
            for side, score in zip(SIDES, current, strict=True)
        ]
        for field in self.scores:
            self.add_item(field)

    async def on_submit(self, interaction):
        if interaction.user.id != self.owner_id:
            raise UserError("Otwórz własny formularz wyniku na karcie meczu.")
        values = [field.value.strip() for field in self.scores]
        if any(not (value.isascii() and value.isdecimal() and 1 <= len(value) <= 2) for value in values):
            raise UserError(f"Wpisz liczbę rund od 0 do {MAX_ROUNDS} dla każdej strony.")
        await self.runtime.handle(interaction, *self.args, tuple(map(int, values)))


class MatchSelect(discord.ui.DynamicItem[discord.ui.Select],
                  template=r"tmatch:([0-9]{1,19}):([0-9]{1,19}):([0-9]{1,19}):(map|map-admin)"):
    def __init__(self, item, tournament_id, match_id, revision, action):
        super().__init__(item)
        self.args = (tournament_id, match_id, revision, action)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(item, int(match[1]), int(match[2]), int(match[3]), match[4])

    async def callback(self, interaction):
        if self.item.values:
            await route(interaction, *self.args, self.item.values[0])


def map_phase(match, best_of):
    remaining = json.loads(match["remaining_maps_json"])
    return ("ban" if len(remaining) > best_of else "pick"), remaining


def map_change(match, best_of, selected, actor_id, *, replacement=False):
    phase, remaining = map_phase(match, best_of)
    if selected not in remaining:
        raise UserError("Tej mapy nie ma już w puli. Wybierz z aktualnej karty.")
    side = match["next_side"]
    remaining.remove(selected)
    maps, history = json.loads(match["maps_json"]), json.loads(match["veto_json"])
    history.append({"phase": phase, "side": side, "map": selected, "actor": actor_id, "replacement": replacement})
    if phase == "pick":
        maps.append(selected)
    if len(remaining) == 1:
        maps.extend(remaining)
        remaining.clear()
    return maps, remaining, history, 1 - side


def match_card(tournament, match, teams):
    best_of = match_best_of(tournament, match)
    maps = json.loads(match["maps_json"])
    results = json.loads(match["results_json"])
    round_scores = json.loads(match["round_scores_json"])
    target = best_of // 2 + 1
    clinched = max(match["score_a"], match["score_b"]) >= target
    embed = card("Turnieje", title=f"⚔️ Mecz #{match['id']} · BO{best_of}",
                 description=f"**{clean(tournament['name'])}** · Runda {match['round_no']}",
                 colour=WARNING if match["status"] == "veto" else SUCCESS)
    for side, team in enumerate(teams):
        embed.add_field(name=f"{SIDES[side]} · {clean(team['name'])}"[:256],
                        value=f"Kapitan <@{team['captain_id']}>", inline=True)
    embed.add_field(name="Wynik w mapach", value=f"**{match['score_a']} : {match['score_b']}**", inline=True)
    if match["status"] == "veto":
        phase, remaining = map_phase(match, best_of)
        side = match["next_side"]
        caption = "Banuje mapę" if phase == "ban" else "Wybiera kolejną mapę"
        embed.add_field(name=caption, value=f"<@{teams[side]['captain_id']}> · strona **{SIDES[side]}**", inline=False)
        pool = " • ".join(clean(name) for name in remaining)
        for offset in range(0, len(pool), 1000):
            embed.add_field(name="Dostępne mapy" if offset == 0 else "Dostępne mapy (cd.)",
                            value=pool[offset:offset + 1000], inline=False)
        embed.set_footer(text=f"{match_ref(tournament['id'], match['id'])} • ruch wskazanego kapitana")
    elif match["status"] == "finished":
        winner = next(team for team in teams if team["id"] == match["winner_id"])
        embed.add_field(name="🏆 Wygrana drużyna", value=clean(winner["name"]), inline=False)
        if match["forfeit_reason"]:
            embed.add_field(name="Walkower", value=clean(match["forfeit_reason"])[:1024], inline=False)
    elif clinched:
        embed.add_field(name="📝 Wynik do potwierdzenia", value="Administrator może zatwierdzić wynik lub cofnąć ostatnią mapę.",
                        inline=False)
    elif maps:
        left, right = round_scores.get(str(len(results)), (0, 0))
        embed.add_field(name=f"🎮 {clean(maps[len(results)])} · wynik rund",
                        value=f"🔵 A **{left} : {right}** B 🔴", inline=False)

    if maps:
        series = []
        for index, name in enumerate(maps):
            if index < len(results):
                result = f"✅ Wygrała {SIDES[results[index]]}"
            elif index == len(results) and match["status"] == "live" and not clinched:
                result = "🎮 W grze"
            elif match["status"] == "finished":
                result = "Nierozegrana"
            else:
                result = "Oczekuje"
            rounds = round_scores.get(str(index))
            spread = f" · rundy **{rounds[0]} : {rounds[1]}**" if rounds is not None and index < len(results) else ""
            series.append(f"`{index + 1}.` **{clean(name)}** · {result}{spread}")
        embed.add_field(name="Kolejność map", value="\n".join(series), inline=False)
    history = json.loads(match["veto_json"])
    if history:
        lines = [f"{'⛔ Ban' if move['phase'] == 'ban' else '✅ Wybór'} {SIDES[move['side']]} · {clean(move['map'])}"
                 + (" · Zastępstwo sędziego" if move.get("replacement") else "")
                 for move in history[-8:]]
        if len(history) > len(lines):
            lines.insert(0, f"*Ostatnie {len(lines)} z {len(history)} ruchów*")
        embed.add_field(name="Przebieg veto", value="\n".join(lines)[:1024], inline=False)
    if match["status"] != "veto":
        hint = "Wynik zatwierdzony" if match["status"] == "finished" else "wyniki wpisuje administrator"
        embed.set_footer(text=f"{match_ref(tournament['id'], match['id'])} • {hint}")
    return embed


def match_view(tournament, match):
    status = match["status"]
    view = discord.ui.View(timeout=None)
    if status == "veto":
        phase, remaining = map_phase(match, match_best_of(tournament, match))
        side = SIDES[match["next_side"]]
        view.add_item(discord.ui.Select(
            custom_id=match_controls_id(match, "map"),
            placeholder=f"Kapitan {side} · {'Zbanuj mapę' if phase == 'ban' else 'Wybierz mapę'}",
            options=[discord.SelectOption(label=name, value=name) for name in remaining],
        ))
        view.add_item(discord.ui.Select(
            custom_id=match_controls_id(match, "map-admin"),
            placeholder=f"Sędzia · Zastąp kapitana {side}",
            options=[discord.SelectOption(label=name, value=name) for name in remaining],
        ))
    elif status == "live":
        scored = match["score_a"] + match["score_b"] > 0
        clinched = max(match["score_a"], match["score_b"]) >= match_best_of(tournament, match) // 2 + 1
        for action, label, emoji, style in (
            ("round_a", "+1 runda A", "🔵", discord.ButtonStyle.primary),
            ("round_b", "+1 runda B", "🔴", discord.ButtonStyle.danger),
            ("round_set", "Ustaw wynik rund", "✏️", discord.ButtonStyle.secondary),
        ):
            view.add_item(discord.ui.Button(label=label, emoji=emoji, style=style, disabled=clinched,
                                           custom_id=match_controls_id(match, action), row=0))
        for action, label, emoji, style, disabled in (
            ("a", "A wygrywa mapę", "🔵", discord.ButtonStyle.primary, clinched),
            ("b", "B wygrywa mapę", "🔴", discord.ButtonStyle.danger, clinched),
            ("undo", "Cofnij mapę", "↩️", discord.ButtonStyle.secondary, not scored),
            ("finish", "Zatwierdź wynik", "🏁", discord.ButtonStyle.success, not clinched),
        ):
            view.add_item(discord.ui.Button(label=label, emoji=emoji, style=style, disabled=disabled,
                                           custom_id=match_controls_id(match, action), row=1))
    else:
        return None
    # Dispatch is registered once via DynamicItem, independent of this message.
    view.stop()
    return view


class TournamentMatches:
    def __init__(self, cog):
        self.cog = cog
        self.bot = cog.bot
        self.db = self.bot.db
        self.locks = WeakValueDictionary()

    def load(self):
        self.bot.add_dynamic_items(MatchButton, MatchSelect)

    def unload(self):
        self.bot.remove_dynamic_items(MatchButton, MatchSelect)

    def lock(self, match_id):
        return self.locks.setdefault(match_id, asyncio.Lock())

    def teams(self, match):
        ids = match["team_a_id"], match["team_b_id"]
        rows = self.db.execute("SELECT id,name,captain_id FROM tournament_teams WHERE tournament_id=? AND id IN (?,?)",
                               (match["tournament_id"], *ids))
        by_id = {row["id"]: row for row in rows}
        return tuple(by_id[team_id] for team_id in ids)

    def begin(self, guild_id, tournament_id, match_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            tournament = self.cog.store.get(guild_id, tournament_id)
            match = self.cog.bracket.get(tournament_id, match_id)
            if tournament["status"] not in ("scheduled", "running") or match["status"] != "ready":
                raise UserError("Ten mecz nie jest gotowy. Zaczekaj na zamknięcie zapisów i wyniki wcześniejszych spotkań.")
            if self.db.execute("SELECT 1 FROM tournament_matches WHERE tournament_id=? AND status IN ('veto','live')",
                               (tournament_id,)).fetchone():
                raise UserError("Najpierw zakończ lub zatwierdź wynik trwającego meczu.")
            pool = json.loads(tournament["maps_json"])
            best_of = match_best_of(tournament, match)
            if len(pool) < best_of:
                raise UserError(f"Pula BO{best_of} wymaga przynajmniej {best_of} map.")
            direct = len(pool) == best_of == 1
            self.db.execute("""UPDATE tournament_matches SET status=?, maps_json=?, remaining_maps_json=?, next_side=0,
                revision=revision+1, dirty=1, started_at=? WHERE id=?""",
                ("live" if direct else "veto", json.dumps(pool if direct else [], ensure_ascii=False),
                 json.dumps([] if direct else pool, ensure_ascii=False), int(time.time()), match_id))
            self.db.execute("UPDATE tournaments SET status='running', dirty=1, revision=revision+1 WHERE id=?",
                            (tournament_id,))

    async def start(self, guild_id, tournament_id, match_id):
        async with self.lock(match_id):
            self.begin(guild_id, tournament_id, match_id)
            tournament = self.cog.store.get(guild_id, tournament_id)
            await self.publish(tournament, self.cog.bracket.get(tournament_id, match_id), recover=False)
            return self.cog.bracket.get(tournament_id, match_id)

    async def refresh(self, tournament_id, match_id):
        async with self.lock(match_id):
            guild = self.db.execute("SELECT guild_id FROM tournaments WHERE id=?", (tournament_id,)).fetchone()
            if guild is None:
                return False
            match = self.cog.bracket.get(tournament_id, match_id)
            if not match["started_at"]:
                return False
            return await self.publish(self.cog.store.get(guild["guild_id"], tournament_id), match)

    def mark_deleted(self, guild_id, message_id):
        with self.db:
            self.db.execute("""UPDATE tournament_matches SET message_id=NULL, dirty=1, revision=revision+1
                WHERE message_id=? AND status IN ('veto','live') AND tournament_id IN (
                SELECT id FROM tournaments WHERE guild_id=?
                )""", (message_id, guild_id))

    async def find_card(self, channel, match):
        after = datetime.fromtimestamp(match["started_at"] - 5, timezone.utc)
        marker = f"{match_ref(match['tournament_id'], match['id'])} • "
        try:
            async for message in channel.history(limit=30, after=after, oldest_first=False):
                if message.author.id != self.bot.user.id:
                    continue
                if any((embed.footer.text or "").startswith(marker) for embed in message.embeds):
                    return message
        except discord.Forbidden:
            pass
        return None

    async def publish(self, tournament, match, *, recover=True):
        channel_id = self.cog.lobby.channel_id(tournament, match)
        channel = self.bot.get_partial_messageable(channel_id, guild_id=tournament["guild_id"])
        params = dict(embed=match_card(tournament, match, self.teams(match)), view=match_view(tournament, match),
                      allowed_mentions=NO_MENTIONS)
        message_id = match["message_id"]
        try:
            async with asyncio.timeout(10):
                message = channel.get_partial_message(message_id) if message_id else None
                if message is None and recover:
                    message = await self.find_card(channel, match)
                if message is not None:
                    try:
                        await message.edit(**params)
                        message_id = message.id
                    except discord.NotFound:
                        message = None
                if message is None:
                    if match["status"] != "finished":
                        message_id = (await channel.send(**params)).id
                    else:
                        message_id = None
        except HTTP_ERRORS as error:
            log_error(LOG, "Nie udało się opublikować karty meczu", error)
            return False
        with self.db:
            self.db.execute("UPDATE tournament_matches SET message_id=?, dirty=0 WHERE id=? AND revision=?",
                            (message_id, match["id"], match["revision"]))
            if message_id != match["message_id"]:
                self.db.execute("UPDATE tournaments SET dirty=1, revision=revision+1 WHERE id=?", (tournament["id"],))
        return True

    def current(self, interaction, tournament_id, match_id, revision):
        if interaction.guild_id is None or interaction.message is None or interaction.user.bot:
            raise UserError("Otwórz panel meczu na serwerze.")
        tournament = self.cog.store.get(interaction.guild_id, tournament_id)
        match = self.cog.bracket.get(tournament_id, match_id)
        if self.cog.lobby.channel_id(tournament, match) != interaction.channel_id or match["message_id"] != interaction.message.id:
            raise UserError("Użyj przycisków na aktualnej karcie meczu.")
        if tournament["status"] != "running" or match["status"] not in ACTIVE:
            raise UserError("Ten mecz nie jest aktywny.")
        if match["revision"] != revision:
            raise UserError("Karta meczu została zaktualizowana. Kliknij ponownie na najnowszej karcie.")
        return tournament, match

    def action(self, interaction, tournament_id, match_id, revision, action, value):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            tournament, match = self.current(interaction, tournament_id, match_id, revision)
            teams = self.teams(match)
            if action in {"map", "map-admin"}:
                detail = self.veto(interaction, tournament, match, teams, value, replacement=action == "map-admin")
            elif action in {"a", "b", "undo", "finish"}:
                detail = self.score(interaction, tournament, match, teams, action)
            elif action in {"round_a", "round_b", "round_set"}:
                detail = self.update_round_score(interaction, tournament, match, action, value)
            else:
                raise UserError("Ta akcja meczu jest niedostępna.")
            self.db.execute("UPDATE tournament_matches SET revision=revision+1, dirty=1 WHERE id=?", (match_id,))
            self.db.execute("UPDATE tournaments SET dirty=1, revision=revision+1 WHERE id=?", (tournament_id,))
        return detail

    def veto(self, interaction, tournament, match, teams, value, *, replacement):
        if match["status"] != "veto":
            raise UserError("Wybór map jest już zakończony.")
        user_id = interaction.user.id
        if replacement:
            if not admin(interaction):
                raise UserError("Zastępstwo kapitana jest dostępne dla administratora.")
            participant = self.db.execute(
                """SELECT 1 FROM tournament_team_members
                   WHERE tournament_id=? AND user_id=? AND team_id IN (?,?)""",
                (match["tournament_id"], user_id, match["team_a_id"], match["team_b_id"]),
            ).fetchone()
            if participant:
                raise UserError("Sędzia zastępujący kapitana nie może grać w tym meczu.")
        elif user_id != teams[match["next_side"]]["captain_id"]:
            raise UserError(f"Teraz wybiera kapitan strony {SIDES[match['next_side']]}.")
        maps, remaining, history, next_side = map_change(match, match_best_of(tournament, match), value, user_id,
                                                         replacement=replacement)
        self.db.execute("""UPDATE tournament_matches SET maps_json=?, remaining_maps_json=?, veto_json=?,
                        next_side=?, status=? WHERE id=?""",
                        (json.dumps(maps, ensure_ascii=False), json.dumps(remaining, ensure_ascii=False),
                         json.dumps(history, ensure_ascii=False), next_side, "veto" if remaining else "live", match["id"]))
        notice = f"⛔ Zbanowano **{clean(value)}**." if history[-1]["phase"] == "ban" else f"✅ Wybrano **{clean(value)}**."
        return f"{notice} Kolejność map jest gotowa." if not remaining else notice

    @staticmethod
    def check_scoring(interaction, match):
        if not admin(interaction):
            raise UserError("Wyniki wpisuje administrator serwera.")
        if match["status"] != "live":
            raise UserError("Najpierw zakończ wybór map.")

    def rounds_for_current_map(self, interaction, tournament, match):
        self.check_scoring(interaction, match)
        if max(match["score_a"], match["score_b"]) >= match_best_of(tournament, match) // 2 + 1:
            raise UserError("Seria jest rozstrzygnięta. Cofnij ostatnią mapę, aby poprawić rundy.")
        index = len(json.loads(match["results_json"]))
        scores = json.loads(match["round_scores_json"])
        return index, scores, list(scores.get(str(index), (0, 0)))

    async def open_round_score(self, interaction, tournament_id, match_id, revision):
        tournament, match = self.current(interaction, tournament_id, match_id, revision)
        _, _, score = self.rounds_for_current_map(interaction, tournament, match)
        await interaction.response.send_modal(RoundScoreModal(self, interaction, match, score))

    def update_round_score(self, interaction, tournament, match, action, value):
        index, scores, current = self.rounds_for_current_map(interaction, tournament, match)
        if action == "round_set":
            left, right = value
        else:
            current[0 if action == "round_a" else 1] += 1
            left, right = current
        if not (0 <= left <= MAX_ROUNDS and 0 <= right <= MAX_ROUNDS):
            raise UserError(f"Wynik rund musi mieścić się w zakresie od 0 do {MAX_ROUNDS} dla każdej strony.")
        if left or right:
            scores[str(index)] = [left, right]
        else:
            scores.pop(str(index), None)
        self.db.execute("UPDATE tournament_matches SET round_scores_json=? WHERE id=?",
                        (json.dumps(scores), match["id"]))
        name = json.loads(match["maps_json"])[index]
        return f"🎮 **{clean(name)}** · **{left} : {right}** w rundach."

    def score(self, interaction, tournament, match, teams, action):
        self.check_scoring(interaction, match)
        target = match_best_of(tournament, match) // 2 + 1
        clinched = max(match["score_a"], match["score_b"]) >= target
        if action == "finish":
            if not clinched:
                raise UserError(f"Do zatwierdzenia jedna drużyna musi wygrać {target} map.")
            winner = teams[0 if match["score_a"] > match["score_b"] else 1]
            champion = self.cog.bracket.advance(match, winner["id"])
            if champion is not None:
                self.db.execute("UPDATE tournaments SET status='finished', champion_team_id=? WHERE id=?",
                                (champion, tournament["id"]))
            return f"🏁 Zatwierdzono wynik. Wygrywa **{clean(winner['name'])}**."

        results, maps = json.loads(match["results_json"]), json.loads(match["maps_json"])
        if action == "undo":
            if not results:
                raise UserError("Nie ma jeszcze wyniku do cofnięcia.")
            results.pop()
            notice = f"↩️ Cofnięto wynik mapy **{clean(maps[len(results)])}**."
        else:
            if clinched:
                raise UserError("Seria jest rozstrzygnięta. Zatwierdź wynik lub cofnij ostatnią mapę.")
            side = 0 if action == "a" else 1
            rounds = json.loads(match["round_scores_json"]).get(str(len(results)))
            if rounds and rounds[side] <= rounds[1 - side]:
                raise UserError("Zapisane rundy nie wskazują tej drużyny jako zwycięzcy. Najpierw popraw wynik rund.")
            notice = f"✅ **{clean(maps[len(results)])}** — wygrywa strona **{SIDES[side]}**."
            results.append(side)
        self.db.execute("UPDATE tournament_matches SET results_json=?, score_a=?, score_b=? WHERE id=?",
                        (json.dumps(results), results.count(0), results.count(1), match["id"]))
        return notice

    async def handle(self, interaction, tournament_id, match_id, revision, action, value):
        if interaction.guild_id is None or interaction.message is None or interaction.user.bot:
            raise UserError("Otwórz panel meczu na serwerze.")
        await defer(interaction)
        async with self.lock(match_id):
            detail = self.action(interaction, tournament_id, match_id, revision, action, value)
            tournament = self.cog.store.get(interaction.guild_id, tournament_id)
            if not await self.publish(tournament, self.cog.bracket.get(tournament_id, match_id)):
                detail += " Zmianę zapisano. Bot ponowi odświeżanie karty."
        try:
            await reply(interaction, detail)
        finally:
            if action == "finish":
                await self.cog.after_result(tournament_id, match_id)
