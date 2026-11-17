"""Cosmetic reels built from already committed opening and battle snapshots."""
import hashlib

from utils.style import ACCENT, CASES, WARNING
from .case_catalog import get_case
from .battle_store import MODES, MODE_RULES, RUSH_MODES, JACKPOT_MODES
from .game_animation import AnimationFrame
from .game_ui import coins, item_name, rarity_data, safe


CASE_FRAME_DELAYS = (0.8, 0.8, 0.9, 1.0, 1.1, 1.2, 1.4, 1.6, 1.8)
BATTLE_INTRO_DELAY = 1.2
BATTLE_SPIN_DELAYS = (0.8, 1.0, 1.3, 1.6)
BATTLE_REVEAL_DELAY = 2.2


def _offset(value):
    return int.from_bytes(hashlib.sha256(str(value).encode("utf-8")).digest()[:4], "big")


def _progress(done, total, width=12):
    filled = max(0, min(width, round(done / total * width)))
    return "🟪" * filled + "⬛" * (width - filled)


def _skin_label(item, limit=76):
    return f"{rarity_data(item['rarity'])['emoji']} {safe(item_name(item), limit)}"


def opening_frames(result):
    """A slowing five-item reel lands on the best actual item in the batch."""
    case = get_case(result["case_id"])
    drops = case["drops"]
    best = max(result["items"], key=lambda item: item["value"])
    offset = _offset(result["request_id"])
    # Smaller strides make the last part of the reel visibly settle.
    strides = (0, 5, 10, 14, 17, 19, 20, 21, 21)
    frames = []
    for index, (stride, duration) in enumerate(zip(strides, CASE_FRAME_DELAYS)):
        landed = index >= len(CASE_FRAME_DELAYS) - 2
        reel = [drops[(offset + stride + slot) % len(drops)] for slot in range(5)]
        if landed:
            reel[2] = best
        rows = []
        for slot, item in enumerate(reel):
            label = _skin_label(item)
            rows.append(f"**➤ {label} ◀**" if slot == 2 else f"▫️ {label}")
        phase = ("Drop odkryty!" if landed else "Zwalniamy…" if index >= 5 else "Skrzynka się otwiera…")
        colour = rarity_data(best["rarity"])["color"] if landed else CASES
        embed = AnimationFrame(section="Skrzynki", duration=duration, title=f"{'🎯' if landed else '🎰'} {case['name']}",
                               description="\n\n".join(rows), colour=colour)
        embed.add_field(name="📦 Otwierany zestaw", value=f"**{result['count']} × {case['name']}**")
        embed.add_field(name="🪙 Koszt", value=coins(result["cost"]))
        if landed:
            embed.add_field(name="✨ Twój drop" if result["count"] == 1 else "✨ Najlepszy drop z zestawu",
                            value=f"**{safe(item_name(best), 120)}**\n"
                            f"{best['wear']} · {coins(best['value'])}", inline=False)
        embed.add_field(name=f"⏳ {phase}", value=_progress(index + 1, len(CASE_FRAME_DELAYS)), inline=False)
        embed.set_footer(text=("Za chwilę pełne podsumowanie i przyciski plecaka" if landed else
                               "Wskaźnik zatrzyma się na Twoim dropie • wszystkie przedmioty pokażemy w podsumowaniu"))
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
        for step, duration in enumerate(BATTLE_SPIN_DELAYS):
            landed = step == len(BATTLE_SPIN_DELAYS) - 1
            embed = AnimationFrame(section="Bitwy", duration=duration, title=f"{'🎯' if landed else '🎰'} Bitwa #{battle['id']} · Runda {number}/{len(rounds)}",
                                   description=f"{case['emoji']} **{case['name']}**\n"
                                   f"{'Wskaźniki zatrzymane — odkrywamy wartości…' if landed else 'Skrzynki się otwierają…'}\n"
                                   f"{_progress(step + 1, len(BATTLE_SPIN_DELAYS))}",
                                   colour=CASES if landed else WARNING)
            for player in battle["players"]:
                offset = _offset(f"{battle['id']}:{number}:{player['seat']}")
                stride = (0, 4, 6, 7)[step]
                reel = [catalog[(offset + stride + slot) % len(catalog)] for slot in range(3)]
                if landed:
                    reel[1] = actual[player["seat"]]["item"]
                strip = "\n".join(f"**➤ {_skin_label(item, 52)} ◀**" if slot == 1 else f"▫️ {_skin_label(item, 52)}"
                                  for slot, item in enumerate(reel))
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
            embed.set_footer(text=f"Runda {number}/{len(rounds)} • za chwilę wycena dropów • battle:{battle['id']}")
            frames.append(embed)
        reveal = AnimationFrame.from_embed(reveal_round(battle, number), duration=BATTLE_REVEAL_DELAY)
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
        reveal.set_footer(text=f"Odkryto rundę {number}/{len(rounds)} • {'za chwilę zwycięzcy' if number == len(rounds) else 'przygotowujemy następną skrzynkę'} • battle:{battle['id']}")
        frames.append(reveal)
    if mode in JACKPOT_MODES:
        lottery = battle["result"]["jackpot"]
        candidates = [entry["team"] for entry in lottery["entries"]]
        for index, duration in enumerate((0.8, 1.2, 1.8)):
            landed = index == 2
            shown = lottery["winning_team"] if landed else candidates[(_offset(battle["id"]) + index) % len(candidates)]
            frame = AnimationFrame(section="Bitwy", duration=duration, title="🎰 Finałowe losowanie Jackpot",
                                   description=f"**➤ Drużyna {shown} ◀**\n"
                                   + ("🏆 Wylosowano zwycięzców!" if landed else "Wskaźnik zwalnia…"), colour=ACCENT)
            frame.add_field(name="🎟️ Ostateczne szanse", value="\n".join(
                f"Drużyna {entry['team']} · **{entry['percent']}**" for entry in lottery["entries"]), inline=False)
            frame.set_footer(text="Wynik zapisany w bazie • za chwilę podział nagród")
            frames.append(frame)
    return frames
