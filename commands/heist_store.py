"""Persistent fictional heist minigames using the shared economy."""

import json
from random import SystemRandom

from utils.common import UserError, migrate
from .game_store import MAX_BALANCE, _integer
from .heist_catalog import LOCATIONS, PUZZLE_NAMES, build_puzzle


# Rounds saved before the multi-stage format all had the same time limit.
ROUND_SECONDS = 90
LEGACY_KINDS = {"shop": "symbol", "museum": "sequence", "bank": "number"}
SCHEMA = """
CREATE TABLE heist_rounds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    location TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','success','failed','abandoned','expired')),
    step INTEGER NOT NULL DEFAULT 0,
    cost INTEGER NOT NULL,
    payout INTEGER NOT NULL,
    expires_at REAL NOT NULL,
    cooldown_until REAL NOT NULL,
    puzzle TEXT NOT NULL,
    FOREIGN KEY(guild_id,user_id) REFERENCES game_accounts(guild_id,user_id)
);
CREATE UNIQUE INDEX heist_one_active ON heist_rounds(guild_id,user_id) WHERE status='active';
CREATE INDEX heist_cooldowns ON heist_rounds(guild_id,user_id,location,cooldown_until);
"""


class HeistStore:
    def __init__(self, core):
        self.core, self.db = core, core.db
        self.rng = SystemRandom()
        migrate(self.db, "heists", 1, SCHEMA)

    @staticmethod
    def _route(row):
        saved = json.loads(row["puzzle"])
        if isinstance(saved, dict):
            return [dict(saved, kind=LEGACY_KINDS[row["location"]], seconds=ROUND_SECONDS)]
        return saved

    @staticmethod
    def _stage(route, step):
        offset = 0
        for index, puzzle in enumerate(route):
            stage_steps = len(puzzle["answers"])
            if step < offset + stage_steps:
                return index, step - offset, puzzle
            offset += stage_steps
        # Completed runs show progress through the last stage.
        return len(route) - 1, len(route[-1]["answers"]), route[-1]

    def _expire(self, guild_id, user_id, now):
        self.db.execute("""UPDATE heist_rounds SET status='expired'
            WHERE guild_id=? AND user_id=? AND status='active' AND expires_at<=?""", (guild_id, user_id, now))

    def _active_row(self, guild_id, user_id):
        return self.db.execute("""SELECT * FROM heist_rounds
            WHERE guild_id=? AND user_id=? AND status='active'""", (guild_id, user_id)).fetchone()

    def _row(self, guild_id, user_id, heist_id):
        row = self.db.execute("SELECT * FROM heist_rounds WHERE id=? AND guild_id=? AND user_id=?",
                              (heist_id, guild_id, user_id)).fetchone()
        if row is None:
            raise UserError("Nie znaleziono tego napadu w Twoim portfelu.")
        return row

    def _public(self, row, balance):
        route = self._route(row)
        stage, stage_step, puzzle = self._stage(route, row["step"])
        result = {key: row[key] for key in ("id", "location", "status", "step", "expires_at", "cost", "payout")}
        result.update({key: puzzle[key] for key in ("preview", "prompt", "options")})
        result.update(total_steps=sum(len(item["answers"]) for item in route), balance=balance,
                      stage=stage, total_stages=len(route), stage_step=stage_step,
                      stage_steps=len(puzzle["answers"]), kind=puzzle["kind"],
                      puzzle_name=PUZZLE_NAMES[puzzle["kind"]], seconds=route[0]["seconds"],
                      reward=row["payout"] if row["status"] == "success" else 0)
        return result

    def _result(self, guild_id, user_id, heist_id, now):
        with self.core.transaction():
            self._expire(guild_id, user_id, now)
            row = self._row(guild_id, user_id, heist_id)
            balance = self.core.ensure_account(guild_id, user_id)["balance"]
            return self._public(row, balance)

    def overview(self, guild_id, user_id, *, now=None):
        now = self.core._now(now)
        with self.core.transaction():
            balance = self.core.ensure_account(guild_id, user_id)["balance"]
            self._expire(guild_id, user_id, now)
            row = self._active_row(guild_id, user_id)
            cooldowns = dict.fromkeys(LOCATIONS, 0)
            for location, until in self.db.execute("""SELECT location, MAX(cooldown_until) FROM heist_rounds
                    WHERE guild_id=? AND user_id=? AND cooldown_until>? GROUP BY location""", (guild_id, user_id, now)):
                cooldowns[location] = until
            return {"active": self._public(row, balance) if row else None, "cooldowns": cooldowns, "balance": balance}

    def history(self, guild_id, user_id):
        with self.core.transaction():
            self._expire(guild_id, user_id, self.core._now(None))
            return [dict(row) for row in self.db.execute("""SELECT id,location,status,cost,payout
                FROM heist_rounds WHERE guild_id=? AND user_id=? AND status<>'active'
                ORDER BY id DESC LIMIT 8""", (guild_id, user_id))]

    def start(self, guild_id, user_id, location, request_id, *, now=None):
        if not isinstance(location, str) or location not in LOCATIONS:
            raise UserError("Wybierz miejsce napadu z panelu.")
        spec = LOCATIONS[location]
        now = self.core._now(now)

        def play():
            self._expire(guild_id, user_id, now)
            if self._active_row(guild_id, user_id) is not None:
                raise UserError("Dokończ lub porzuć trwający napad.")
            waiting = self.db.execute("""SELECT MAX(cooldown_until) FROM heist_rounds
                WHERE guild_id=? AND user_id=? AND location=? AND cooldown_until>?""",
                                      (guild_id, user_id, location, now)).fetchone()[0]
            if waiting is not None:
                raise UserError(f"W tym miejscu możesz spróbować ponownie <t:{int(waiting)}:R>.")
            balance = self.core.ensure_account(guild_id, user_id)["balance"]
            cost, payout = spec["cost"], spec["payout"]
            if balance - cost + payout + self.core.held_balance(guild_id, user_id) > MAX_BALANCE:
                raise UserError("Możliwa nagroda nie zmieściłaby się w portfelu.")
            self.core.change_balance(guild_id, user_id, -cost, "heist_entry", request_id)
            route = [build_puzzle(kind, self.rng) for kind in spec["games"]]
            route[0]["seconds"] = spec["seconds"]
            cursor = self.db.execute("""INSERT INTO heist_rounds
                (guild_id,user_id,location,status,cost,payout,expires_at,cooldown_until,puzzle)
                VALUES (?,?,?,'active',?,?,?,?,?)""", (guild_id, user_id, location, cost, payout,
                    now + spec["seconds"], now + spec["cooldown"], json.dumps(route, ensure_ascii=False)))
            return {"id": cursor.lastrowid}

        result = self.core._operation(guild_id, user_id, request_id, "heist.start", {"location": location}, play)
        return self._result(guild_id, user_id, result["id"], now)

    def answer(self, guild_id, user_id, heist_id, step, choice, request_id, *, now=None):
        _integer(choice, 0, MAX_BALANCE, "Wybierz odpowiedź z aktualnego etapu.")
        return self._act(guild_id, user_id, heist_id, step, choice, request_id, now)

    def abandon(self, guild_id, user_id, heist_id, step, request_id, *, now=None):
        return self._act(guild_id, user_id, heist_id, step, None, request_id, now)

    def _act(self, guild_id, user_id, heist_id, step, choice, request_id, now):
        _integer(heist_id, 1, MAX_BALANCE, "Nieprawidłowy numer napadu.")
        _integer(step, 0, MAX_BALANCE, "Nieprawidłowy etap napadu.")
        now = self.core._now(now)

        def play():
            self._expire(guild_id, user_id, now)
            row = self._row(guild_id, user_id, heist_id)
            if row["status"] != "active":
                return {"id": heist_id}
            if row["step"] != step:
                raise UserError("Ten etap został już rozliczony. Wróć do aktualnego panelu napadu.")

            route = self._route(row)
            stage, stage_step, puzzle = self._stage(route, step)
            answers = puzzle["answers"]
            if choice is None:
                status = "abandoned"
                next_step = step
            elif choice >= len(puzzle["options"]):
                raise UserError("Wybierz odpowiedź z aktualnego etapu.")
            elif choice != answers[stage_step]:
                status = "failed"
                next_step = step
            else:
                next_step = step + 1
                last_answer = stage == len(route) - 1 and stage_step == len(answers) - 1
                status = "success" if last_answer else "active"

            self.db.execute("UPDATE heist_rounds SET status=?,step=? WHERE id=?", (status, next_step, heist_id))
            if status == "success":
                self.core.change_balance(guild_id, user_id, row["payout"], "heist_payout", request_id)
            return {"id": heist_id}

        action = "heist.abandon" if choice is None else "heist.answer"
        payload = {"id": heist_id, "step": step, "choice": choice}
        result = self.core._operation(guild_id, user_id, request_id, action, payload, play)
        return self._result(guild_id, user_id, result["id"], now)
