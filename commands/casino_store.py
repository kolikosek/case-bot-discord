"""Transactional games using fictional server coins."""
import hashlib
import json
import random
import secrets
import time

from utils.common import UserError, migrate
from .game_store import MAX_BALANCE


RED = frozenset({1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36})
SLOT_SYMBOLS = ("🍒", "🍋", "🔔", "⭐", "💎")
SLOT_MULTIPLIERS = (10, 15, 20, 25, 30)
PLINKO_NUMERATORS = (10, 4, 2, 1, 0, 1, 2, 4, 10)
COIN_CHOICES = {"heads": "🦅 Orzeł", "tails": "🪙 Reszka"}
DICE_CHOICES = {"under": "⬇️ Poniżej 7", "seven": "🎯 Dokładnie 7", "over": "⬆️ Powyżej 7"}
BACCARAT_CHOICES = {"player": "👤 Gracz", "banker": "🎩 Bankier", "tie": "🤝 Remis"}
KENO_CHOICES = {str(number): str(number) for number in range(1, 21)}
RACE_CHOICES = {"bolt": "⚡ Błyskawica", "comet": "☄️ Kometa", "spark": "🔥 Iskra", "wind": "🌪️ Wicher"}
WHEEL_NUMERATORS = (0, 2, 0, 6, 0, 1, 0, 10, 0, 2, 0, 1)
CARDS = tuple(f"{rank}{suit}" for suit in "♠♥♦♣" for rank in ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"))
IDLE_SECONDS = 300
SCHEMA = """
CREATE TABLE casino_games (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
 game TEXT NOT NULL,stake INTEGER NOT NULL CHECK(stake>=1),
 status TEXT NOT NULL CHECK(status IN ('active','finished')),
 state_json TEXT NOT NULL,created_at REAL NOT NULL,last_action REAL NOT NULL
);
CREATE UNIQUE INDEX casino_one_active ON casino_games(guild_id,user_id) WHERE status='active';
CREATE INDEX casino_history ON casino_games(guild_id,user_id,id DESC);
"""


def score(cards):
    values = [card[:-1] for card in cards]
    total = sum(11 if value == "A" else 10 if value in {"J", "Q", "K"} else int(value) for value in values)
    aces = values.count("A")
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total


def _deck(seed):
    cards = list(CARDS)
    random.Random(int(seed, 16)).shuffle(cards)
    return cards


def baccarat_score(cards):
    ranks = [card[:-1] for card in cards]
    return sum(1 if rank == "A" else 0 if rank in {"J", "Q", "K"} else int(rank) for rank in ranks) % 10


class CasinoStore:
    def __init__(self, core):
        self.core, self.db = core, core.db
        migrate(self.db, "casino", 1, SCHEMA)
        migrate(self.db, "casino", 2, """
            CREATE TABLE casino_games_updated (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
             game TEXT NOT NULL,stake INTEGER NOT NULL CHECK(stake>=1),
             status TEXT NOT NULL CHECK(status IN ('active','finished')),
             state_json TEXT NOT NULL,created_at REAL NOT NULL,last_action REAL NOT NULL
            );
            INSERT INTO casino_games_updated SELECT * FROM casino_games;
            DROP TABLE casino_games;
            ALTER TABLE casino_games_updated RENAME TO casino_games;
            CREATE UNIQUE INDEX casino_one_active ON casino_games(guild_id,user_id) WHERE status='active';
            CREATE INDEX casino_history ON casino_games(guild_id,user_id,id DESC);
        """)

    @staticmethod
    def validate_stake(stake, *, blackjack=False):
        if type(stake) is not int or stake < 1:
            raise UserError("Stawka musi być dodatnią, całkowitą liczbą monet.")

    @classmethod
    def validate_bet(cls, stake):
        if stake != "all":
            cls.validate_stake(stake)

    def _stake_operation(self, guild_id, user_id, stake, request_id, action, payload, callback):
        """Keep an all-in request's meaning and its first resolved stake durable."""
        self.validate_bet(stake)

        def play():
            amount = self.core.ensure_account(guild_id, user_id)["balance"] if stake == "all" else stake
            self.validate_stake(amount)
            return callback(amount)
        return self.core._operation(guild_id, user_id, request_id, action, {"stake": stake, **payload}, play)

    def _admit(self, guild_id, user_id, stake, maximum_return):
        if self.active(guild_id, user_id):
            raise UserError("Dokończ aktywnego blackjacka, zanim zaczniesz kolejną grę.")
        account = self.core.ensure_account(guild_id, user_id)
        if account["balance"] < stake:
            raise UserError("Brakuje monet na tę stawkę. Sprawdź portfel.")
        if account["balance"] - stake + maximum_return + self.core.held_balance(guild_id, user_id) > MAX_BALANCE:
            raise UserError("Możliwa wygrana przekroczyłaby techniczny zakres zapisu monet. Zmniejsz stawkę lub saldo.")

    def _insert(self, guild_id, user_id, game, stake, state, now, *, active=False):
        cursor = self.db.execute("INSERT INTO casino_games(guild_id,user_id,game,stake,status,state_json,created_at,last_action) VALUES (?,?,?,?,?,?,?,?)",
                                 (guild_id, user_id, game, stake, "active" if active else "finished", json.dumps(state), now, now))
        return cursor.lastrowid

    def _row(self, guild_id, user_id, game_id):
        row = self.db.execute("SELECT * FROM casino_games WHERE id=? AND guild_id=? AND user_id=?", (game_id, guild_id, user_id)).fetchone()
        if row is None:
            raise UserError("Nie znaleziono Twojej gry na tym serwerze.")
        return row

    def get(self, guild_id, user_id, game_id):
        row = dict(self._row(guild_id, user_id, game_id))
        state = json.loads(row.pop("state_json"))
        if row["status"] == "active":
            state = {"player": state["player"], "dealer": [state["dealer"][0]], "player_score": score(state["player"]),
                     "outcome": "active", "payout": None, "seed_hash": hashlib.sha256(state["seed"].encode()).hexdigest()}
        else:
            state.pop("deck", None)
        return {**row, **state}

    def active(self, guild_id, user_id):
        row = self.db.execute("SELECT id FROM casino_games WHERE guild_id=? AND user_id=? AND status='active'", (guild_id, user_id)).fetchone()
        return self.get(guild_id, user_id, row["id"]) if row else None

    def history(self, guild_id, user_id):
        return [self.get(guild_id, user_id, row["id"]) for row in self.db.execute(
            "SELECT id FROM casino_games WHERE guild_id=? AND user_id=? AND status='finished' ORDER BY id DESC LIMIT 8", (guild_id, user_id)).fetchall()]

    def roulette(self, guild_id, user_id, stake, choice, request_id):
        self.validate_bet(stake)
        if not isinstance(choice, str):
            raise UserError("Wybierz dostępny zakład ruletki.")
        valid = choice in {"red", "black", "even", "odd"}
        if isinstance(choice, str) and choice.startswith("number:"):
            number = choice[7:]
            valid = 1 <= len(number) <= 2 and number.isascii() and number.isdecimal() and 0 <= int(number) <= 36
            if valid:
                choice = f"number:{int(number)}"
        if not valid:
            raise UserError("Wybierz czerwone, czarne, parzyste, nieparzyste lub numer 0–36.")
        multiplier = 36 if choice.startswith("number:") else 2

        def play(stake):
            self._admit(guild_id, user_id, stake, stake * multiplier)
            self.core.change_balance(guild_id, user_id, -stake, "casino_bet", request_id)
            seed = secrets.token_hex(32)
            number = random.Random(int(seed, 16)).randrange(37)
            won = (choice == f"number:{number}" or number != 0 and (
                choice == "red" and number in RED or choice == "black" and number not in RED or
                choice == "even" and number % 2 == 0 or choice == "odd" and number % 2 == 1))
            payout = stake * multiplier if won else 0
            balance = self.core.change_balance(guild_id, user_id, payout, "casino_payout", request_id) if payout else self.core.ensure_account(guild_id, user_id)["balance"]
            state = {"number": number, "choice": choice, "payout": payout, "balance": balance,
                     "outcome": "win" if won else "lose", "seed": seed}
            game_id = self._insert(guild_id, user_id, "roulette", stake, state, time.time())
            return self.get(guild_id, user_id, game_id)
        return self._stake_operation(guild_id, user_id, stake, request_id, "casino.roulette", {"choice": choice}, play)

    def slots(self, guild_id, user_id, stake, request_id):
        self.validate_bet(stake)

        def play(stake):
            self._admit(guild_id, user_id, stake, stake * 30)
            self.core.change_balance(guild_id, user_id, -stake, "casino_bet", request_id)
            seed = secrets.token_hex(32)
            rng = random.Random(int(seed, 16))
            reels = [rng.randrange(5) for _ in range(3)]
            multiplier = SLOT_MULTIPLIERS[reels[0]] if len(set(reels)) == 1 else 0
            payout = stake * multiplier
            balance = self.core.change_balance(guild_id, user_id, payout, "casino_payout", request_id) if payout else self.core.ensure_account(guild_id, user_id)["balance"]
            state = {"symbols": [SLOT_SYMBOLS[index] for index in reels], "payout": payout, "balance": balance,
                     "outcome": "win" if payout else "lose", "seed": seed}
            game_id = self._insert(guild_id, user_id, "slots", stake, state, time.time())
            return self.get(guild_id, user_id, game_id)
        return self._stake_operation(guild_id, user_id, stake, request_id, "casino.slots", {}, play)

    def _instant(self, guild_id, user_id, stake, request_id, game, choice, maximum_numerator, draw):
        """Commit stake, recorded draw and payout in the same retry-safe operation."""
        self.validate_bet(stake)

        def play(stake):
            self._admit(guild_id, user_id, stake, stake * maximum_numerator // 2)
            self.core.change_balance(guild_id, user_id, -stake, "casino_bet", request_id)
            seed = secrets.token_hex(32)
            state, payout = draw(random.Random(int(seed, 16)), stake)
            balance = (self.core.change_balance(guild_id, user_id, payout, "casino_payout", request_id)
                       if payout else self.core.ensure_account(guild_id, user_id)["balance"])
            outcome = "win" if payout > stake else "push" if payout == stake else "partial" if payout else "lose"
            state.update(payout=payout, balance=balance, outcome=outcome, seed=seed)
            if choice is not None:
                state["choice"] = choice
            game_id = self._insert(guild_id, user_id, game, stake, state, time.time())
            return self.get(guild_id, user_id, game_id)
        return self._stake_operation(guild_id, user_id, stake, request_id, f"casino.{game}", {"choice": choice}, play)

    def coinflip(self, guild_id, user_id, stake, choice, request_id):
        self.validate_bet(stake)
        if not isinstance(choice, str) or choice not in COIN_CHOICES:
            raise UserError("Wybierz orła albo reszkę.")

        def draw(rng, stake):
            side = ("heads", "tails")[rng.randrange(2)]
            return {"side": side}, stake * 2 if side == choice else 0
        return self._instant(guild_id, user_id, stake, request_id, "coinflip", choice, 4, draw)

    def dice(self, guild_id, user_id, stake, choice, request_id):
        self.validate_bet(stake)
        if not isinstance(choice, str) or choice not in DICE_CHOICES:
            raise UserError("Wybierz sumę poniżej 7, dokładnie 7 lub powyżej 7.")
        multiplier = 5 if choice == "seven" else 2

        def draw(rng, stake):
            dice = [rng.randrange(6) + 1 for _ in range(2)]
            total = sum(dice)
            won = choice == "under" and total < 7 or choice == "over" and total > 7 or choice == "seven" and total == 7
            return {"dice": dice, "total": total}, stake * multiplier if won else 0
        return self._instant(guild_id, user_id, stake, request_id, "dice", choice, multiplier * 2, draw)

    def plinko(self, guild_id, user_id, stake, request_id):
        self.validate_bet(stake)

        def draw(rng, stake):
            path = [rng.randrange(2) for _ in range(8)]
            slot = sum(path)
            numerator = PLINKO_NUMERATORS[slot]
            return {"path": path, "slot": slot, "multiplier_numerator": numerator}, stake * numerator // 2
        return self._instant(guild_id, user_id, stake, request_id, "plinko", None, 10, draw)

    def baccarat(self, guild_id, user_id, stake, choice, request_id):
        if not isinstance(choice, str) or choice not in BACCARAT_CHOICES:
            raise UserError("Wybierz gracza, bankiera lub remis.")
        multiplier = 8 if choice == "tie" else 2

        def draw(rng, stake):
            cards = rng.sample(CARDS, 4)
            player, banker = cards[::2], cards[1::2]
            player_score, banker_score = baccarat_score(player), baccarat_score(banker)
            winner = "player" if player_score > banker_score else "banker" if banker_score > player_score else "tie"
            payout = stake * multiplier if winner == choice else stake if winner == "tie" else 0
            return {"player": player, "banker": banker, "player_score": player_score,
                    "banker_score": banker_score, "winner": winner}, payout
        return self._instant(guild_id, user_id, stake, request_id, "baccarat", choice, multiplier * 2, draw)

    def keno(self, guild_id, user_id, stake, choice, request_id):
        if not isinstance(choice, str) or choice not in KENO_CHOICES:
            raise UserError("Wybierz liczbę od 1 do 20.")

        def draw(rng, stake):
            numbers = rng.sample(range(1, 21), 3)
            return {"numbers": numbers}, stake * 6 if int(choice) in numbers else 0
        return self._instant(guild_id, user_id, stake, request_id, "keno", choice, 12, draw)

    def race(self, guild_id, user_id, stake, choice, request_id):
        if not isinstance(choice, str) or choice not in RACE_CHOICES:
            raise UserError("Wybierz zawodnika z listy.")

        def draw(rng, stake):
            positions = rng.sample(tuple(RACE_CHOICES), len(RACE_CHOICES))
            return {"positions": positions}, stake * 7 // 2 if positions[0] == choice else 0
        return self._instant(guild_id, user_id, stake, request_id, "race", choice, 7, draw)

    def wheel(self, guild_id, user_id, stake, request_id):
        def draw(rng, stake):
            slot = rng.randrange(len(WHEEL_NUMERATORS))
            numerator = WHEEL_NUMERATORS[slot]
            return {"slot": slot, "multiplier_numerator": numerator}, stake * numerator // 2
        return self._instant(guild_id, user_id, stake, request_id, "wheel", None, max(WHEEL_NUMERATORS), draw)

    def _finish_blackjack(self, row, state, request_id, now):
        player, dealer = score(state["player"]), score(state["dealer"])
        natural_player = len(state["player"]) == 2 and player == 21
        natural_dealer = len(state["dealer"]) == 2 and dealer == 21
        if player > 21:
            outcome, payout = "bust", 0
        elif natural_player and not natural_dealer:
            outcome, payout = "blackjack", row["stake"] * 5 // 2
        elif natural_dealer and not natural_player:
            outcome, payout = "lose", 0
        elif player == dealer:
            outcome, payout = "push", row["stake"]
        elif dealer > 21 or player > dealer:
            outcome, payout = "win", row["stake"] * 2
        else:
            outcome, payout = "lose", 0
        state.update(player_score=player, dealer_score=dealer, outcome=outcome, payout=payout)
        # Release the potential-return reservation before crediting the payout.
        self.db.execute("UPDATE casino_games SET status='finished',state_json=?,last_action=? WHERE id=?", (json.dumps(state), now, row["id"]))
        balance = self.core.change_balance(row["guild_id"], row["user_id"], payout, "casino_payout", request_id) if payout else self.core.ensure_account(row["guild_id"], row["user_id"])["balance"]
        state["balance"] = balance
        self.db.execute("UPDATE casino_games SET state_json=? WHERE id=?", (json.dumps(state), row["id"]))
        return self.get(row["guild_id"], row["user_id"], row["id"])

    def blackjack_start(self, guild_id, user_id, stake, request_id, *, now=None):
        self.validate_bet(stake)
        now = time.time() if now is None else now

        def play(stake):
            self._admit(guild_id, user_id, stake, stake * 5 // 2)
            self.core.change_balance(guild_id, user_id, -stake, "casino_bet", request_id)
            seed = secrets.token_hex(32)
            deck = _deck(seed)
            state = {"deck": deck, "player": [], "dealer": [], "seed": seed}
            for _ in range(2):
                state["player"].append(deck.pop())
                state["dealer"].append(deck.pop())
            game_id = self._insert(guild_id, user_id, "blackjack", stake, state, now, active=True)
            row = self._row(guild_id, user_id, game_id)
            if score(state["player"]) == 21 or score(state["dealer"]) == 21:
                return self._finish_blackjack(row, state, request_id, now)
            return self.get(guild_id, user_id, game_id)
        result = self._stake_operation(guild_id, user_id, stake, request_id, "casino.blackjack.start", {}, play)
        return self.get(guild_id, user_id, result["id"])

    def blackjack_action(self, guild_id, user_id, game_id, action, request_id, *, now=None):
        if action not in {"hit", "stand"}:
            raise UserError("Wybierz Dobierz albo Pas.")
        now = time.time() if now is None else now

        def play():
            row = self._row(guild_id, user_id, game_id)
            if row["status"] != "active":
                return self.get(guild_id, user_id, game_id)
            state = json.loads(row["state_json"])
            effective_action = "stand" if row["last_action"] <= now - IDLE_SECONDS else action
            if effective_action == "hit":
                state["player"].append(state["deck"].pop())
            if effective_action == "hit" and score(state["player"]) < 21:
                self.db.execute("UPDATE casino_games SET state_json=?,last_action=? WHERE id=?", (json.dumps(state), now, game_id))
                return self.get(guild_id, user_id, game_id)
            if score(state["player"]) <= 21:
                while score(state["dealer"]) < 17:
                    state["dealer"].append(state["deck"].pop())
            return self._finish_blackjack(row, state, request_id, now)
        result = self.core._operation(guild_id, user_id, request_id, "casino.blackjack.action", {"game_id": game_id, "action": action}, play)
        return self.get(guild_id, user_id, result["id"])

    def expire(self, *, now=None):
        now = time.time() if now is None else now
        rows = self.db.execute("SELECT id,guild_id,user_id FROM casino_games WHERE status='active' AND last_action<=?", (now - IDLE_SECONDS,)).fetchall()
        return [self.blackjack_action(row["guild_id"], row["user_id"], row["id"], "stand", f"casino:auto:{row['id']}", now=now) for row in rows]
