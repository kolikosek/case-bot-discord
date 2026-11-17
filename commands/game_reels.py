"""Cosmetic reels built from already committed opening and battle snapshots."""
import hashlib

from utils.style import ACCENT, CASES, SUCCESS, WARNING
from .case_catalog import get_case
from .battle_store import MODES, MODE_RULES, RUSH_MODES, JACKPOT_MODES
from .game_animation import AnimationFrame, progress_bar
from .game_ui import coins, item_name, rarity_data, safe


CASE_FRAME_DELAYS = (0.8, 0.8, 0.9, 1.0, 1.1, 1.2, 1.4, 1.6, 1.8)
BATTLE_INTRO_DELAY = 1.2
BATTLE_SPIN_DELAYS = (0.8, 1.0, 1.3, 1.6)
BATTLE_REVEAL_DELAY = 2.2
TEAM_MARKERS = ("🔵", "🟣", "🟠", "🟢")


def _offset(value):
    return int.from_bytes(hashlib.sha256(str(value).encode("utf-8")).digest()[:4], "big")


def _skin_label(item, limit=76):
    return f"{rarity_data(item['rarity'])['emoji']} {safe(item_name(item), limit)}"


def _reel_lines(items, *, limit, landed=False):
    middle = len(items) // 2
    lines = []
    for slot, item in enumerate(items):
        label = _skin_label(item, limit)
        if slot == middle:
            lines.append(f"**➤ {label} ◀**")
        else:
            lines.append(f"{'·' if landed else '▫️'} {label}")
    return "\n".join(lines)


def opening_frames(result):
    """A slowing five-item reel lands on the best actual item in the batch."""
    case = get_case(result["case_id"])
    drops = case["drops"]
    items = result["items"]
    best = max(items, key=lambda item: item["value"])
    rarity = rarity_data(best["rarity"])
    value = sum(item["value"] for item in items)
    net = value - result["cost"]
    offset = _offset(result["request_id"])
    # Smaller strides make the last part of the reel visibly settle.
    strides = (0, 5, 10, 14, 17, 19, 20, 21, 21)
    frames = []
    for index, (stride, duration) in enumerate(zip(strides, CASE_FRAME_DELAYS)):
        landed = index >= len(CASE_FRAME_DELAYS) - 2
        final = index == len(CASE_FRAME_DELAYS) - 1
        reel = [drops[(offset + stride + slot) % len(drops)] for slot in range(5)]
        if landed:
            reel[2] = best
        phase = "Przewijanie" if index < 5 else "Zwalnianie"
        if landed:
            phase = "Wynik otwarcia" if final else "Drop zatrzymany"
        colour = rarity["color"] if landed else CASES
        embed = AnimationFrame(section="Skrzynki", duration=duration,
                               title=f"{rarity['emoji'] if landed else '🎰'} {case['name']}",
                               description=f"**{phase}**\n\n{_reel_lines(reel, limit=76, landed=landed)}", colour=colour)
        embed.add_field(name="📦 Otwierany zestaw", value=f"**{result['count']} × {case['name']}**")
        embed.add_field(name="🪙 Koszt", value=coins(result["cost"]))
        if landed:
            embed.add_field(name="✨ Twój drop" if result["count"] == 1 else "✨ Najlepszy drop z zestawu",
                            value=f"**{safe(item_name(best), 120)}**\n"
                            f"{rarity['name']} · {best['wear']} · {coins(best['value'])}", inline=False)
        if final:
            sign = "+" if net > 0 else "−" if net < 0 else ""
            embed.add_field(name="💰 Szacowany bilans po sprzedaży", value=f"**{sign}{coins(abs(net))}**")
        embed.add_field(name="Postęp otwarcia",
                        value=f"{progress_bar(index + 1, len(CASE_FRAME_DELAYS))} · **{index + 1}/{len(CASE_FRAME_DELAYS)}**",
                        inline=False)
        embed.set_footer(text=("Za chwilę pełne podsumowanie i przyciski plecaka" if landed else
                               "Środkowa pozycja pokazuje, gdzie zatrzyma się taśma"))
        frames.append(embed)
    return frames


def battle_frames(battle, *, reveal_round, participant, money):
    """Reveal every stored round with a slowing reel and a readable score hold."""
    rounds = battle["result"]["rounds"]
    mode = battle["mode"]
    terminal = mode in {"terminal", "under_terminal"}
    intro = AnimationFrame(section="Bitwy", duration=BATTLE_INTRO_DELAY, title=f"⚔️ Bitwa #{battle['id']} · Gotowi?",
                           description=f"**{battle['format']} · {MODES[mode]}**\n{MODE_RULES[mode]}\n\n"
                           f"📦 **{len(rounds)} rund** · dropy odkrywamy po kolei", colour=ACCENT)
    intro.set_footer(text=f"Za chwilę otwieramy pierwszą skrzynkę • battle:{battle['id']}")
    frames = [intro]
    totals = {team: 0 for team in range(1, battle["team_count"] + 1)}
    for round_result in rounds:
        number = round_result["number"]
        case = get_case(round_result["case_id"])
        catalog = case["drops"]
        actual = {entry["seat"]: entry for entry in round_result["drops"]}
        best = max(round_result["drops"], key=lambda entry: entry["item"]["value"])["item"]
        round_progress = progress_bar(number, len(rounds))
        for step, duration in enumerate(BATTLE_SPIN_DELAYS):
            landed = step == len(BATTLE_SPIN_DELAYS) - 1
            phase = ("Dropy zatrzymane" if landed else "Wskaźniki zwalniają" if step == 2 else "Przewijanie skinów")
            embed = AnimationFrame(section="Bitwy", duration=duration, title=f"{'🎯' if landed else '🎰'} Bitwa #{battle['id']} · Runda {number}/{len(rounds)}",
                                   description=f"{case['emoji']} **{case['name']}** · {phase}\n"
                                   f"{progress_bar(step + 1, len(BATTLE_SPIN_DELAYS), width=4)}",
                                   colour=rarity_data(best["rarity"])["color"] if landed else CASES)
            for player in battle["players"]:
                offset = _offset(f"{battle['id']}:{number}:{player['seat']}")
                stride = (0, 4, 6, 7)[step]
                reel = [catalog[(offset + stride + slot) % len(catalog)] for slot in range(3)]
                if landed:
                    reel[1] = actual[player["seat"]]["item"]
                strip = _reel_lines(reel, limit=52, landed=landed)
                if landed:
                    drop = actual[player["seat"]]["item"]
                    strip += f"\n**{money(drop['value'])}** · {drop['wear']}"
                who = participant(player["user_id"], player.get("is_bot", False), player.get("bot_name"))
                embed.add_field(name=f"Drużyna {player['team']} · miejsce {player['seat'] + 1}", value=f"{who}\n{strip}", inline=True)
            if terminal:
                embed.add_field(name="🏁 Zasada tego trybu", value="O zwycięstwie rozstrzygnie ostatnia runda.", inline=False)
            elif mode in RUSH_MODES:
                embed.add_field(name="🏁 Walka o punkt", value=(
                    "1 pkt za najwyższą wartość drużyny w tej rundzie." if mode == "point_rush" else
                    "1 pkt za najniższą wartość drużyny w tej rundzie."), inline=False)
            elif mode in JACKPOT_MODES:
                embed.add_field(name="🎟️ Walka o szansę", value=(
                    "Większa suma dropów zwiększa szansę w finałowym losowaniu." if mode == "jackpot" else
                    "Mniejsza suma dropów zwiększa szansę w finałowym losowaniu."), inline=False)
            next_phase = "podsumowanie rundy" if landed else "odkrycie dropów"
            embed.set_footer(text=f"Runda {number}/{len(rounds)} • {next_phase} • battle:{battle['id']}")
            frames.append(embed)
        reveal = AnimationFrame.from_embed(reveal_round(battle, number), duration=BATTLE_REVEAL_DELAY)
        reveal.description = f"{reveal.description}\n{round_progress} · **{number}/{len(rounds)} rund odkrytych**"
        round_scores = {team: 0 for team in totals}
        for entry in round_result["drops"]:
            totals[entry["team"]] += entry["item"]["value"]
            round_scores[entry["team"]] += entry["item"]["value"]
        if mode not in RUSH_MODES | JACKPOT_MODES:
            shown = round_scores if terminal else totals
            title = "🏁 Wynik tej rundy" if terminal else "📊 Suma po tej rundzie"
            reveal.add_field(name=title, value="\n".join(f"Drużyna {team} · **{money(value)}**" for team, value in shown.items()), inline=False)
        if terminal and number < len(rounds):
            reveal.add_field(name="⏳ To jeszcze nie finał", value="Cała pula pozostaje w grze. O wygranej zdecyduje ostatnia runda.", inline=False)
        next_phase = "następna skrzynka"
        if number == len(rounds):
            next_phase = "finałowe losowanie" if mode in JACKPOT_MODES else "podział nagród"
        reveal.set_footer(text=f"Odkryto rundę {number}/{len(rounds)} • {next_phase} • battle:{battle['id']}")
        frames.append(reveal)
    if mode in JACKPOT_MODES:
        frames.extend(_jackpot_frames(battle["result"]["jackpot"], MODES[mode]))
    return frames


def _jackpot_frames(lottery, mode_name):
    entries = lottery["entries"]
    total, final_ticket = lottery["total_weight"], lottery["ticket"]
    spacing = max(1, total // 13)

    def team_for(ticket):
        return next(entry["team"] for entry in entries if entry["range_start"] <= ticket < entry["range_end"])

    for duration, distance, phase in ((0.8, 7, "Przewijanie biletów"), (1.2, 2, "Wskaźnik zwalnia"), (1.8, 0, "Wynik losowania")):
        landed = distance == 0
        # The wheel follows the saved ranges and stops on the committed ticket.
        pointer = (final_ticket - spacing * distance) % total
        cells = []
        for offset in range(-3, 4):
            ticket = (pointer + offset * spacing) % total
            team = team_for(ticket)
            chip = f"{TEAM_MARKERS[team - 1]} D{team}"
            cells.append(f"**▸ {chip} ◂**" if offset == 0 else chip)
        outcome = (f"🏆 **Drużyna {team_for(pointer)}** · bilet **{pointer}**" if landed
                   else f"Bilet pod wskaźnikiem **{pointer}**")
        frame = AnimationFrame(section="Bitwy", duration=duration, title=f"🎰 Finałowe losowanie · {mode_name}",
                               description=f"**{phase}**\n\n{'  '.join(cells)}\n\n{outcome}", colour=SUCCESS if landed else ACCENT)
        frame.add_field(name="🎟️ Szanse drużyn", value="\n".join(
            f"{TEAM_MARKERS[entry['team'] - 1]} Drużyna {entry['team']} · **{entry['percent']}**"
            for entry in entries), inline=False)
        frame.set_footer(text="Taśma pokazuje zapisane przedziały biletów")
        yield frame
