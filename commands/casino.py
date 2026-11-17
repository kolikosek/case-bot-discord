"""Private casino panels. Game settlement always precedes cosmetic animation."""
import asyncio
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.common import SafeModal, UserError, defer, log_error, reply, require_module
from utils.style import ACCENT, SUCCESS, WARNING, card
from .casino_store import (CasinoStore, IDLE_SECONDS, RED, SLOT_SYMBOLS, SLOT_MULTIPLIERS,
                           PLINKO_NUMERATORS, COIN_CHOICES, DICE_CHOICES, BACCARAT_CHOICES,
                           KENO_CHOICES, RACE_CHOICES, WHEEL_NUMERATORS, score)
from .game_animation import AnimationFrame, NETWORK_ERRORS, animate_frames
from .game_ui import OwnedView, action_embed, coins


LOG = logging.getLogger("discordbot.casino")
OUTCOMES = {"win": "🏆 Wygrana", "blackjack": "🃏 Blackjack!", "lose": "🎲 Wygrywa krupier", "bust": "💥 Ponad 21", "push": "🤝 Zwrot stawki", "partial": "↩️ Częściowy zwrot", "active": "🃏 Twoja decyzja"}
CHOICES = {"red": "🔴 Czerwone", "black": "⚫ Czarne", "even": "2️⃣ Parzyste", "odd": "1️⃣ Nieparzyste", "number": "🎯 Pojedynczy numer"}
GAME_NAMES = {"blackjack": "🃏 Blackjack", "roulette": "🎡 Ruletka", "slots": "🎰 Automaty",
              "coinflip": "🪙 Rzut monetą", "dice": "🎲 Kości", "plinko": "🔮 Plinko",
              "baccarat": "🎴 Bakarat", "keno": "🔢 Keno", "race": "🏁 Wyścigi", "wheel": "🎯 Koło fortuny"}
GAME_CHOICES = {"coinflip": COIN_CHOICES, "dice": DICE_CHOICES, "baccarat": BACCARAT_CHOICES,
                "keno": KENO_CHOICES, "race": RACE_CHOICES}
EXTRA_RULES = {
    "baccarat": "Gracz i bankier dostają po 2 karty z jednej talii. As daje 1 punkt, dziesiątki i figury 0, "
                "a pozostałe karty mają wartość z karty. Wygrywa wyższa ostatnia cyfra sumy. "
                "Trafienie strony wypłaca **2×**, a trafienie remisu **8×**. Przy remisie zakłady na strony są zwracane.",
    "keno": "Wybierz jedną liczbę od 1 do 20. Losują się 3 różne liczby. Trafienie ma **15% szansy** i wypłaca **6×**.",
    "race": "Wybierz jednego z 4 zawodników. Każdy ma **25% szansy** na wygraną. Trafienie zwycięzcy wypłaca **3,5×**.",
    "wheel": "Koło ma 12 równych pól. Sześć daje **0×**, dwa dają **0,5×**, dwa dają **1×**, jedno **3×**, a jedno **5×**.",
}


def multiplier_text(numerator):
    return str(numerator // 2) if numerator % 2 == 0 else f"{numerator // 2},5"


def plinko_board(path, steps=8):
    """Only reveal the committed path through the requested animation step."""
    visible = path[:steps]
    position = sum(visible)
    rows = ["　　　　　🔮"]
    for depth in range(1, len(visible) + 1):
        slot = sum(visible[:depth])
        cells = ["🔮" if index == slot else "·" for index in range(depth + 1)]
        rows.append("　" * ((8 - depth) // 2) + " ".join(cells))
    if steps >= 8:
        rows.append(" ".join(f"**[{multiplier_text(value)}×]**" if slot == position else f"{multiplier_text(value)}×"
                             for slot, value in enumerate(PLINKO_NUMERATORS)))
    return "\n".join(rows)


def baccarat_hand(cards, visible):
    return "  ".join([f"`{card}`" for card in cards[:visible]] + ["`🂠`"] * (len(cards) - visible))


def race_board(positions, selected, step=7):
    lines = []
    for runner, name in RACE_CHOICES.items():
        distance = (10 - positions.index(runner)) * step // 7
        lane = "🟦" * distance + "▫️" * (10 - distance)
        lines.append(f"{name}{' 🎯' if runner == selected else ''}\n{lane} 🏁")
    return "\n".join(lines)


def wheel_strip(slot):
    values = [f"{multiplier_text(WHEEL_NUMERATORS[(slot + offset) % len(WHEEL_NUMERATORS)])}×" for offset in range(-2, 3)]
    values[2] = f"**[{values[2]}]**"
    return "  ┃  ".join(values)


def guard(interaction, guild_id, owner_id):
    require_module(interaction, "economy")
    if interaction.guild_id != guild_id or interaction.user.id != owner_id:
        raise UserError("Ta gra należy do innej osoby lub innego serwera. Otwórz własne `/kasyno`.")


def game_embed(game):
    active = game["status"] == "active"
    state = OUTCOMES[game["outcome"]]
    if game["game"] != "blackjack" and game["outcome"] == "lose":
        state = "🎲 Tym razem bez wygranej"
    embed = card("Kasyno", title=f"{GAME_NAMES[game['game']]} · #{game['id']}", description=f"**{state}**", colour=ACCENT if active else SUCCESS if game["payout"] > game["stake"] else WARNING)
    if game["game"] == "blackjack":
        embed.add_field(name=f"👤 Twoja ręka · {game.get('player_score', score(game['player']))}", value="  ".join(f"`{card}`" for card in game["player"]), inline=False)
        cards = "  ".join(f"`{card}`" for card in game["dealer"]) + ("  `🂠`" if active else "")
        embed.add_field(name="🎩 Krupier" + (" · ?" if active else f" · {game['dealer_score']}"), value=cards, inline=False)
        if active:
            embed.add_field(name="⏱️ Czas na decyzję", value=f"<t:{int(game['last_action'] + IDLE_SECONDS)}:R> · później automatyczny Pas", inline=False)
    elif game["game"] == "roulette":
        number = game["number"]
        colour = "🟢" if number == 0 else "🔴" if number in RED else "⚫"
        embed.add_field(name="🎡 Wylosowany numer", value=f"{colour} **{number}**")
        choice = game["choice"]
        embed.add_field(name="🎯 Twój zakład", value=CHOICES.get(choice, f"Numer {choice.partition(':')[2]}"))
    elif game["game"] == "slots":
        embed.add_field(name="🎰 Bębny", value="┃  " + "  ┃  ".join(game["symbols"]) + "  ┃", inline=False)
    elif game["game"] == "coinflip":
        embed.add_field(name="🪙 Wypadło", value=f"**{COIN_CHOICES[game['side']]}**")
        embed.add_field(name="🎯 Twój zakład", value=COIN_CHOICES[game["choice"]])
    elif game["game"] == "dice":
        embed.add_field(name="🎲 Wynik rzutu", value=f"**{game['dice'][0]} + {game['dice'][1]} = {game['total']}**")
        embed.add_field(name="🎯 Twój zakład", value=DICE_CHOICES[game["choice"]])
    elif game["game"] == "plinko":
        embed.add_field(name="🔮 Droga kulki", value=plinko_board(game["path"]), inline=False)
        embed.add_field(name="🎯 Mnożnik pola", value=f"**{multiplier_text(game['multiplier_numerator'])}×** · pole {game['slot'] + 1}/9")
    elif game["game"] == "baccarat":
        embed.add_field(name=f"👤 Gracz · {game['player_score']}", value=baccarat_hand(game["player"], 2))
        embed.add_field(name=f"🎩 Bankier · {game['banker_score']}", value=baccarat_hand(game["banker"], 2))
        embed.add_field(name="🎴 Wynik rozdania", value=BACCARAT_CHOICES[game["winner"]])
        embed.add_field(name="🎯 Twój zakład", value=BACCARAT_CHOICES[game["choice"]])
    elif game["game"] == "keno":
        embed.add_field(name="🔢 Wylosowane liczby", value=" · ".join(f"**{number}**" for number in game["numbers"]))
        embed.add_field(name="🎯 Twój numer", value=game["choice"])
    elif game["game"] == "race":
        embed.add_field(name="🏁 Tor", value=race_board(game["positions"], game["choice"]), inline=False)
        embed.add_field(name="🏆 Zwycięzca", value=RACE_CHOICES[game["positions"][0]])
        embed.add_field(name="🎯 Twój zakład", value=RACE_CHOICES[game["choice"]])
    elif game["game"] == "wheel":
        embed.add_field(name="🎯 Mnożnik pola", value=f"**{multiplier_text(game['multiplier_numerator'])}×** · pole {game['slot'] + 1}/12")
    embed.add_field(name="🪙 Stawka", value=coins(game["stake"]))
    if not active:
        embed.add_field(name="💰 Wypłata ze stawką", value=coins(game["payout"]))
        difference = game["payout"] - game["stake"]
        embed.add_field(name="📊 Wynik netto", value=f"{'+' if difference >= 0 else '−'}{coins(abs(difference))}")
        embed.add_field(name="👛 Saldo po grze", value=coins(game["balance"]))
        embed.add_field(name="🔎 Zapis losowania", value=f"`{game['seed']}`", inline=False)
    embed.set_footer(text="Wirtualne monety serwera • zapisana gra nie jest losowana drugi raz")
    return embed


def game_frames(game):
    frames = []
    for index in range(7):
        if game["game"] == "roulette":
            values = [(game["id"] * 11 + index * 7 + step) % 37 for step in range(5)]
            if index == 6:
                values[2] = game["number"]
            rows = "  ┃  ".join(f"{'🟢' if number == 0 else '🔴' if number in RED else '⚫'} {number}" for number in values)
            title, content = "🎡 Koło ruletki", f"**　　　　　　　　▼**\n{rows}\n**　　　　　　　　▲**"
        elif game["game"] == "slots":
            symbols = game["symbols"] if index == 6 else [SLOT_SYMBOLS[(game["id"] + index + step) % 5] for step in range(3)]
            title, content = "🎰 Bębny zwalniają…", "┃  " + "  ┃  ".join(symbols) + "  ┃"
        elif game["game"] == "coinflip":
            side = game["side"] if index == 6 else ("heads", "tails")[(game["id"] + index) % 2]
            title = "🪙 Moneta opada…" if index >= 4 else "🪙 Moneta w powietrzu"
            content = f"## {COIN_CHOICES[side]}\n\nTwój wybór · **{COIN_CHOICES[game['choice']]}**"
        elif game["game"] == "dice":
            dice = game["dice"] if index == 6 else [(game["id"] + index * 3 + step * 2) % 6 + 1 for step in range(2)]
            title, content = "🎲 Kości się toczą…", f"## 🎲 {dice[0]}　＋　{dice[1]} 🎲\n\nTwój zakład · **{DICE_CHOICES[game['choice']]}**"
        elif game["game"] == "plinko":
            title = "🔮 Kulka szuka swojego pola…"
            content = plinko_board(game["path"], steps=min(8, index + 2))
        elif game["game"] == "baccarat":
            title = "🎴 Bakarat · odkrywanie kart"
            dealt = (index + 2) // 2
            content = (f"👤 Gracz　{baccarat_hand(game['player'], (dealt + 1) // 2)}\n"
                       f"🎩 Bankier　{baccarat_hand(game['banker'], dealt // 2)}\n\n"
                       f"Twój zakład · **{BACCARAT_CHOICES[game['choice']]}**")
        elif game["game"] == "keno":
            title = "🔢 Keno · losowanie kul"
            visible = min(3, (index + 1) // 2)
            balls = [f"**{number:02d}**" for number in game["numbers"][:visible]] + ["⚪"] * (3 - visible)
            content = "## " + "　".join(balls) + f"\n\nTwój numer · **{game['choice']}**"
        elif game["game"] == "race":
            title = "🏁 Finisz" if index == 6 else "🏎️ Zawodnicy na torze"
            content = race_board(game["positions"], game["choice"], step=index + 1)
        elif game["game"] == "wheel":
            slot = (game["slot"] - (27, 21, 16, 11, 7, 3, 0)[index]) % len(WHEEL_NUMERATORS)
            title = "🎯 Koło fortuny zwalnia…" if index >= 4 else "🎯 Koło fortuny w ruchu"
            content = wheel_strip(slot)
        else:
            shown = min(len(game["player"]), max(1, (len(game["player"]) * (index + 1) + 6) // 7))
            content = "  ".join(f"`{card}`" for card in game["player"][:shown]) + ("  `🂠`" if shown < len(game["player"]) else "")
            title = "🃏 Rozdawanie kart"
        frame = AnimationFrame(section="Kasyno", duration=(0.8, 0.8, 1.0, 1.1, 1.3, 1.5, 1.8)[index], title=title, description=content, colour=ACCENT)
        if game["game"] == "blackjack":
            visible = 1 if game["status"] == "active" else min(len(game["dealer"]), max(1, index // 2))
            cards = "  ".join(f"`{card}`" for card in game["dealer"][:visible])
            if game["status"] == "active" or visible < len(game["dealer"]):
                cards += "  `🂠`"
            frame.add_field(name="🎩 Karty krupiera", value=cards, inline=False)
        frame.add_field(name="🪙 Stawka", value=coins(game["stake"]))
        frame.add_field(name="⏳ Odkrywanie wyniku", value="🟪" * (index + 1) + "⬛" * (6 - index), inline=False)
        frame.set_footer(text="Za chwilę wynik gry i podsumowanie portfela")
        frames.append(frame)
    return frames


class BetModal(SafeModal):
    def __init__(self, cog, guild_id, owner_id, game, choice=None, *, previous_stake=100):
        super().__init__(title=GAME_NAMES[game] + " · stawka", timeout=180)
        previous_number = None
        if game == "roulette" and isinstance(choice, str) and choice.startswith("number:"):
            previous_number = choice.partition(":")[2]
            choice = "number"
        self.cog, self.guild_id, self.owner_id, self.game, self.choice = cog, guild_id, owner_id, game, choice
        self.used = False
        self.stake = discord.ui.TextInput(label="Stawka lub „all” — całe saldo", default=str(previous_stake), min_length=1, max_length=19,
                                         placeholder="Dowolna dodatnia kwota, all, max lub wszystko")
        self.add_item(self.stake)
        self.number = None
        if choice == "number":
            self.number = discord.ui.TextInput(label="Twój numer od 0 do 36", default=previous_number, min_length=1, max_length=2)
            self.add_item(self.number)

    async def on_submit(self, interaction):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        if self.used:
            raise UserError("Ten zakład został już wysłany. Otwórz nowy z panelu.")
        raw = self.stake.value.strip().replace(" ", "")
        if raw.casefold() in {"all", "max", "wszystko"}:
            stake = "all"
        elif len(raw) <= 19 and raw.isascii() and raw.isdecimal():
            stake = int(raw)
            self.cog.store.validate_stake(stake)
        else:
            raise UserError("Wpisz dodatnią, całkowitą liczbę monet albo all, max lub wszystko.")
        choice = self.choice
        if self.number is not None:
            raw_number = self.number.value.strip()
            if not 1 <= len(raw_number) <= 2 or not raw_number.isascii() or not raw_number.isdecimal() or not 0 <= int(raw_number) <= 36:
                raise UserError("W ruletce wybierz numer od 0 do 36.")
            choice = f"number:{int(raw_number)}"
        self.used = True
        await self.cog.play(interaction, self.game, stake=stake, choice=choice)


class RouletteSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(placeholder="Wybierz rodzaj zakładu", options=[discord.SelectOption(label=label, value=key) for key, label in CHOICES.items()])

    async def callback(self, interaction):
        view = self.view
        guard(interaction, view.guild_id, view.owner_id)
        view.cog.ensure_open()
        if view.cog.store.active(interaction.guild_id, interaction.user.id):
            return await view.cog.show(interaction)
        await interaction.response.send_modal(BetModal(view.cog, view.guild_id, view.owner_id, "roulette", self.values[0]))


class RouletteView(OwnedView):
    def __init__(self, cog, guild_id, owner_id):
        super().__init__(owner_id, guild_id=guild_id, module="economy", timeout=180)
        self.cog = cog
        self.add_item(RouletteSelect())


class GameChoiceSelect(discord.ui.Select):
    def __init__(self, game):
        self.game = game
        choices = GAME_CHOICES[game]
        super().__init__(placeholder="Wybierz swój zakład", options=[discord.SelectOption(label=label, value=value)
                                                                  for value, label in choices.items()])

    async def callback(self, interaction):
        view = self.view
        guard(interaction, view.guild_id, view.owner_id)
        view.cog.ensure_open()
        if view.cog.store.active(interaction.guild_id, interaction.user.id):
            return await view.cog.show(interaction)
        await interaction.response.send_modal(BetModal(view.cog, view.guild_id, view.owner_id, self.game, self.values[0]))


class GameChoiceView(OwnedView):
    def __init__(self, cog, guild_id, owner_id, game):
        super().__init__(owner_id, guild_id=guild_id, module="economy", timeout=180)
        self.cog = cog
        self.add_item(GameChoiceSelect(game))


class CasinoView(OwnedView):
    def __init__(self, cog, guild_id, owner_id, active_id=None, *, previous_game=None):
        super().__init__(owner_id, guild_id=guild_id, module="economy", timeout=600)
        self.cog, self.active_id, self.previous_game = cog, active_id, previous_game
        if previous_game is None or active_id is not None:
            self.remove_item(self.replay)
        if active_id is None:
            self.remove_item(self.hit)
            self.remove_item(self.stand)
            for game in EXTRA_RULES:
                emoji, label = GAME_NAMES[game].split(" ", 1)
                button = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.primary, row=2)

                async def select(interaction, game=game):
                    await self.start_extra(interaction, game)

                button.callback = select
                self.add_item(button)
        else:
            self.remove_item(self.blackjack)
            self.remove_item(self.roulette)
            self.remove_item(self.slots)
            self.remove_item(self.coinflip)
            self.remove_item(self.dice)
            self.remove_item(self.plinko)

    async def start_extra(self, interaction, game):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        if self.cog.store.active(self.guild_id, self.owner_id):
            return await self.cog.show(interaction)
        if game not in GAME_CHOICES:
            return await interaction.response.send_modal(BetModal(self.cog, self.guild_id, self.owner_id, game))
        embed = action_embed("Kasyno", GAME_NAMES[game], EXTRA_RULES[game] + " Wypłata zawiera zwrot stawki.", colour=ACCENT)
        await reply(interaction, embed=embed, view=GameChoiceView(self.cog, self.guild_id, self.owner_id, game))

    @discord.ui.button(label="Blackjack", emoji="🃏", style=discord.ButtonStyle.primary, row=0)
    async def blackjack(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        if self.cog.store.active(interaction.guild_id, interaction.user.id):
            return await self.cog.show(interaction)
        await interaction.response.send_modal(BetModal(self.cog, self.guild_id, self.owner_id, "blackjack"))

    @discord.ui.button(label="Ruletka", emoji="🎡", style=discord.ButtonStyle.primary, row=0)
    async def roulette(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        if self.cog.store.active(interaction.guild_id, interaction.user.id):
            return await self.cog.show(interaction)
        embed = action_embed("Kasyno", "🎡 Ruletka europejska", "37 pól: 0–36. Zero przegrywa zakłady na kolor i parzystość.\n"
                             "Kolor / parzystość: wypłata **2× stawka**. Numer: **36× stawka**. Wypłaty zawierają zwrot stawki.", colour=ACCENT)
        await reply(interaction, embed=embed, view=RouletteView(self.cog, self.guild_id, self.owner_id))

    @discord.ui.button(label="Automaty", emoji="🎰", style=discord.ButtonStyle.primary, row=0)
    async def slots(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        if self.cog.store.active(interaction.guild_id, interaction.user.id):
            return await self.cog.show(interaction)
        await interaction.response.send_modal(BetModal(self.cog, self.guild_id, self.owner_id, "slots"))

    @discord.ui.button(label="Rzut monetą", emoji="🪙", style=discord.ButtonStyle.primary, row=1)
    async def coinflip(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        if self.cog.store.active(interaction.guild_id, interaction.user.id):
            return await self.cog.show(interaction)
        embed = action_embed("Kasyno", "🪙 Orzeł czy reszka?", "Wybierz stronę monety, a następnie stawkę. Każda strona ma **50% szansy**. "
                             "Trafienie wypłaca **2× stawkę**, łącznie z jej zwrotem.", colour=ACCENT)
        await reply(interaction, embed=embed, view=GameChoiceView(self.cog, self.guild_id, self.owner_id, "coinflip"))

    @discord.ui.button(label="Kości", emoji="🎲", style=discord.ButtonStyle.primary, row=1)
    async def dice(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        if self.cog.store.active(interaction.guild_id, interaction.user.id):
            return await self.cog.show(interaction)
        embed = action_embed("Kasyno", "🎲 Dwie kości, jeden zakład", "Każda kość ma 6 równych ścian. Obstaw sumę **poniżej 7**, "
                             "**dokładnie 7** albo **powyżej 7**.\nPoniżej/powyżej: **2×**. Dokładnie 7: **5×**. "
                             "Wypłata zawiera zwrot stawki. Suma 7 przegrywa zakłady poniżej i powyżej.", colour=ACCENT)
        await reply(interaction, embed=embed, view=GameChoiceView(self.cog, self.guild_id, self.owner_id, "dice"))

    @discord.ui.button(label="Plinko", emoji="🔮", style=discord.ButtonStyle.primary, row=1)
    async def plinko(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        if self.cog.store.active(interaction.guild_id, interaction.user.id):
            return await self.cog.show(interaction)
        await interaction.response.send_modal(BetModal(self.cog, self.guild_id, self.owner_id, "plinko"))

    @discord.ui.button(label="Dobierz", emoji="➕", style=discord.ButtonStyle.success, row=0)
    async def hit(self, interaction, button):
        await self.cog.play(interaction, "blackjack", game_id=self.active_id, action="hit")

    @discord.ui.button(label="Pas", emoji="✋", style=discord.ButtonStyle.primary, row=0)
    async def stand(self, interaction, button):
        await self.cog.play(interaction, "blackjack", game_id=self.active_id, action="stand")

    @discord.ui.button(label="Zasady", emoji="📜", style=discord.ButtonStyle.secondary, row=3)
    async def rules(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        payouts = " · ".join(f"{symbol}{symbol}{symbol} **{value}×**" for symbol, value in zip(SLOT_SYMBOLS, SLOT_MULTIPLIERS))
        extra_rules = "\n\n".join(f"**{GAME_NAMES[game]}** · {description}" for game, description in EXTRA_RULES.items())
        embed = action_embed("Kasyno", "📜 Zasady kasyna", "**Blackjack** · Najbliżej 21 bez przekroczenia. As to 1 lub 11. Krupier stoi na 17, także z miękkim asem. "
                             "Wygrana: 2×, remis: 1×, naturalny blackjack: 2,5× stawki. Brak splitu, podwojenia i ubezpieczenia. Po 5 min bezczynności automatyczny Pas.\n\n"
                             "**Ruletka** · Każde pole 0–36 ma 1/37 szansy. Kolor i parzystość: 2×, pojedynczy numer: 36×. Zero przegrywa kolor/parzystość.\n\n"
                             f"**Automaty** · Każdy z 3 bębnów ma 5 równych symboli. Wygrywają tylko 3 identyczne (1/125 dla konkretnego zestawu).\n{payouts}\n\n"
                             "**Rzut monetą** · Orzeł albo reszka, po 50% szansy. Trafienie: 2×.\n\n"
                             "**Kości** · Dwie uczciwe kości d6. Suma poniżej/powyżej 7: 2×; dokładnie 7: 5×. "
                             "Suma 7 przegrywa zakłady poniżej i powyżej.\n\n"
                             "**Plinko** · 8 kroków, każdy w lewo albo prawo z szansą 50%. Pola od lewej: "
                             "5× · 2× · 1× · 0,5× · 0× · 0,5× · 1× · 2× · 5×.\n\n"
                             f"{extra_rules}\n\n"
                             "Stawka od 1 monety, bez ustalonego maksimum — do posiadanego salda. Wpisz **all**, **max** lub **wszystko**, "
                             "aby postawić całe saldo. Pozostaje ochrona przed technicznym przepełnieniem zapisu monet. "
                             "Wypłaty zawierają zwrot stawki i są zaokrąglane w dół do pełnych monet, także przy nieparzystej stawce blackjacka. "
                             "Monety są wirtualną walutą tego serwera.", colour=ACCENT)
        await reply(interaction, embed=embed)

    @discord.ui.button(label="Historia gier", emoji="🧾", style=discord.ButtonStyle.secondary, row=3)
    async def history(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        rows = self.cog.store.history(self.guild_id, self.owner_id)
        lines = []
        for row in rows:
            net = row["payout"] - row["stake"]
            lines.append(f"**#{row['id']} · {GAME_NAMES[row['game']]}**\n"
                         f"Stawka {coins(row['stake'])} · netto **{'+' if net >= 0 else '−'}{coins(abs(net))}**")
        await reply(interaction, embed=action_embed("Kasyno", "🧾 Twoje ostatnie gry", "\n\n".join(lines) or "Jeszcze nie rozegrano żadnej gry.", colour=ACCENT))

    @discord.ui.button(label="Zagraj ponownie", emoji="🎲", style=discord.ButtonStyle.primary, row=3)
    async def replay(self, interaction, button):
        guard(interaction, self.guild_id, self.owner_id)
        self.cog.ensure_open()
        if self.cog.store.active(self.guild_id, self.owner_id):
            return await self.cog.show(interaction)
        game = self.previous_game
        await interaction.response.send_modal(
            BetModal(self.cog, self.guild_id, self.owner_id, game["game"], game.get("choice"),
                     previous_stake=game["stake"]),
        )

    @discord.ui.button(label="Kasyno / aktywna gra", emoji="🔄", style=discord.ButtonStyle.secondary, row=3)
    async def refresh(self, interaction, button):
        await self.cog.show(interaction)


class Casino(commands.Cog):
    def __init__(self, bot):
        self.bot, self.store = bot, CasinoStore(bot.game_store)
        self.busy = set()
        self.animations = set()
        self.closing = False

    def ensure_open(self):
        if self.closing:
            raise UserError("Kasyno jest wyłączane. Zapisane gry pozostają dostępne po restarcie.")

    async def cog_load(self):
        self.expire_games.start()

    async def cog_unload(self):
        self.closing = True
        timer = self.expire_games.get_task()
        self.expire_games.cancel()
        if timer:
            await asyncio.gather(timer, return_exceptions=True)
        running = tuple(self.animations)
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)

    @tasks.loop(seconds=60)
    async def expire_games(self):
        if self.closing:
            return
        try:
            self.store.expire()
        except Exception as error:
            log_error(LOG, "Nie udało się rozliczyć nieaktywnych gier kasyna", error)

    @expire_games.before_loop
    async def wait_ready(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="kasyno", description="Otwórz dziesięć gier kasyna na serwerowe monety")
    @app_commands.guild_only()
    async def casino(self, interaction: discord.Interaction):
        await self.show(interaction)

    async def show(self, interaction):
        self.ensure_open()
        require_module(interaction, "economy")
        await defer(interaction)
        self.ensure_open()
        active = self.store.active(interaction.guild_id, interaction.user.id)
        if active and active["last_action"] <= time.time() - IDLE_SECONDS:
            active = self.store.blackjack_action(interaction.guild_id, interaction.user.id, active["id"], "stand", f"casino:auto:{active['id']}")
        if active:
            return await self.final(interaction, active)
        balance = self.bot.game_store.account(interaction.guild_id, interaction.user.id)["balance"]
        embed = action_embed("Kasyno", "🎲 Kasyno serwera", f"Portfel · **{coins(balance)}**\n\n🃏 Blackjack · dobierz lub spasuj\n"
                             "🎡 Ruletka · kolor, parzystość lub numer\n🎰 Automaty · trzy identyczne symbole\n"
                             "🪙 Rzut monetą · orzeł albo reszka\n🎲 Kości · obstaw sumę dwóch kości\n🔮 Plinko · kulka i pola z mnożnikami\n"
                             "🎴 Bakarat · gracz, bankier lub remis\n🔢 Keno · wybierz liczbę\n🏁 Wyścigi · obstaw zawodnika\n"
                             "🎯 Koło fortuny · zakręć po mnożnik\n\n"
                             "Stawka od **1 monety**, do posiadanego salda, bez stałego limitu. Wpisz **all**, aby postawić wszystko. "
                             "Przed grą sprawdź przycisk **Zasady**.", colour=ACCENT)
        await reply(interaction, embed=embed, view=CasinoView(self, interaction.guild_id, interaction.user.id))

    async def final(self, interaction, game, *, timeout=8):
        async with asyncio.timeout(timeout):
            active = game["status"] == "active"
            view = CasinoView(self, interaction.guild_id, interaction.user.id,
                              game["id"] if active else None, previous_game=None if active else game)
            await reply(interaction, embed=game_embed(game), view=view)

    async def present(self, interaction, game):
        try:
            await animate_frames(interaction.edit_original_response, game_frames(game))
        finally:
            try:
                current = self.store.get(interaction.guild_id, interaction.user.id, game["id"])
                await self.final(interaction, current, timeout=2 if self.closing else 8)
            except NETWORK_ERRORS as error:
                log_error(LOG, "Nie udało się pokazać zapisanego wyniku kasyna", error)

    async def play(self, interaction, game, *, stake=None, choice=None, game_id=None, action=None):
        require_module(interaction, "economy")
        self.ensure_open()
        key = (interaction.guild_id, interaction.user.id)
        if key in self.busy:
            raise UserError("Twoja gra właśnie odkrywa wynik. Zaczekaj na zakończenie animacji.")
        self.busy.add(key)
        try:
            await defer(interaction)
            self.ensure_open()
            if game == "roulette":
                result = self.store.roulette(*key, stake, choice, str(interaction.id))
            elif game in GAME_CHOICES:
                result = getattr(self.store, game)(*key, stake, choice, str(interaction.id))
            elif game in {"slots", "plinko", "wheel"}:
                result = getattr(self.store, game)(*key, stake, str(interaction.id))
            elif game == "blackjack":
                result = self.store.blackjack_action(*key, game_id, action, str(interaction.id)) if game_id is not None else self.store.blackjack_start(*key, stake, str(interaction.id))
            else:
                raise UserError("Nie ma takiej gry kasyna.")
            task = asyncio.create_task(self.present(interaction, result))
            self.animations.add(task)
            try:
                await task
            finally:
                self.animations.discard(task)
        finally:
            self.busy.discard(key)


async def setup(bot):
    await bot.add_cog(Casino(bot))
