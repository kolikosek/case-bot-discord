"""Transactional case battles. No Discord I/O happens while funds are reserved."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from math import prod
import random
import re
import secrets
import time

from utils.common import UserError, migrate
from .case_catalog import get_case, roll_drop


LOG = logging.getLogger("discordbot.battles")
FORMATS = {"1v1": (2, 1), "1v1v1": (3, 1), "1v1v1v1": (4, 1),
           "2v2": (2, 2), "3v3": (2, 3), "2v2v2": (3, 2)}
MODES = {"standard": "Standard", "underdog": "Underdog", "terminal": "Terminal", "under_terminal": "Under Terminal",
         "point_rush": "Point Rush", "crazy_rush": "Crazy Rush",
         "jackpot": "Jackpot", "under_jackpot": "Under Jackpot"}
RUSH_MODES = frozenset({"point_rush", "crazy_rush"})
JACKPOT_MODES = frozenset({"jackpot", "under_jackpot"})
MODE_RULES = {
    "standard": "Wygrywa drużyna z najwyższą sumą ze wszystkich rund.",
    "underdog": "Wygrywa drużyna z najniższą sumą ze wszystkich rund.",
    "terminal": "O zwycięstwie decyduje najwyższa suma ostatniej rundy.",
    "under_terminal": "O zwycięstwie decyduje najniższa suma ostatniej rundy.",
    "point_rush": "Wygrywa najwięcej punktów: 1 pkt za najwyższą wartość drużyny w rundzie. Remis rundy daje punkt każdej remisującej drużynie.",
    "crazy_rush": "Wygrywa najwięcej punktów: 1 pkt za najniższą wartość drużyny w rundzie. Remis rundy daje punkt każdej remisującej drużynie.",
    "jackpot": "Finałowe losowanie: większa łączna wartość dropów drużyny daje większą szansę na całą pulę.",
    "under_jackpot": "Finałowe losowanie: mniejsza łączna wartość dropów drużyny daje większą szansę, proporcjonalnie do odwrotności wartości.",
}
LOBBY_SECONDS = 15 * 60
SCHEMA = """
CREATE TABLE case_battles (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 guild_id INTEGER NOT NULL,
 owner_id INTEGER NOT NULL,
 channel_id INTEGER,
 message_id INTEGER,
 format TEXT NOT NULL,
 mode TEXT NOT NULL,
 cases_json TEXT NOT NULL,
 cost INTEGER NOT NULL CHECK(cost>0),
 status TEXT NOT NULL CHECK(status IN ('waiting','finished','cancelled','expired')),
 seed TEXT NOT NULL,
 seed_commit TEXT NOT NULL,
 created_at INTEGER NOT NULL,
 expires_at INTEGER NOT NULL,
 finished_at INTEGER,
 result_json TEXT,
 dirty INTEGER NOT NULL DEFAULT 1,
 revision INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX case_battles_waiting ON case_battles(status, expires_at);
CREATE INDEX case_battles_guild ON case_battles(guild_id, id);
CREATE TABLE case_battle_players (
 battle_id INTEGER NOT NULL REFERENCES case_battles(id),
 user_id INTEGER NOT NULL,
 seat INTEGER NOT NULL,
 team INTEGER NOT NULL,
 refunded INTEGER NOT NULL DEFAULT 0 CHECK(refunded IN (0,1)),
 PRIMARY KEY(battle_id,user_id), UNIQUE(battle_id,seat)
);
CREATE TABLE case_battle_operations (
 guild_id INTEGER NOT NULL,
 request_id TEXT NOT NULL,
 descriptor TEXT NOT NULL,
 result_json TEXT NOT NULL,
 PRIMARY KEY(guild_id,request_id)
);
"""


def parse_cases(value):
    """Accept `starter*3,neon*2`, with at most ten total rounds."""
    if not isinstance(value, str) or not value.strip() or len(value) > 300:
        raise UserError("Wpisz ID skrzynek, np. `starter*3,neon*2`. Maksymalnie 10 rund.")
    cases = []
    for part in value.lower().split(","):
        match = re.fullmatch(r"\s*([a-z0-9_-]{1,40})(?:\s*\*\s*([1-9]|10))?\s*", part)
        if not match:
            raise UserError("Użyj ID skrzynki i opcjonalnie liczby, np. `starter*3,neon*2`.")
        case_id, count = match.groups()
        case = get_case(case_id)
        cases.extend([case["id"]] * int(count or 1))
        if len(cases) > 10:
            raise UserError("Bitwa może zawierać od 1 do 10 rund.")
    return tuple(cases)


def seeded_rng(seed, label):
    digest = hmac.new(bytes.fromhex(seed), label.encode("utf-8"), hashlib.sha256).digest()
    return random.Random(int.from_bytes(digest, "big"))


def jackpot_distribution(totals, mode):
    """Exact positive integer tickets, including reciprocal Under weights."""
    product = prod(totals.values()) if mode == "under_jackpot" else None
    weights = {team: product // value if product is not None else value for team, value in totals.items()}
    total = sum(weights.values())
    entries, start = [], 0
    for team, weight in weights.items():
        # Four decimal places of percent for display only; lottery uses integers.
        units = (weight * 1_000_000 + total // 2) // total
        percent = f"{units // 10000},{units % 10000:04d}%" if units else "<0,0001%"
        entries.append({"team": team, "value": totals[team], "weight": weight,
                        "range_start": start, "range_end": start + weight,
                        "chance_numerator": weight, "chance_denominator": total, "percent": percent})
        start += weight
    return {"total_weight": total, "entries": entries}


class BattleStore:
    def __init__(self, core):
        self.core = core
        self.db = core.db
        migrate(self.db, "case_battles", 1, SCHEMA)
        migrate(self.db, "case_battles", 2, """
            ALTER TABLE case_battle_players ADD COLUMN is_bot INTEGER NOT NULL DEFAULT 0 CHECK(is_bot IN (0,1));
            ALTER TABLE case_battle_players ADD COLUMN bot_name TEXT NOT NULL DEFAULT '';
        """)

    @staticmethod
    def now(value=None):
        return int(time.time() if value is None else value)

    def _row(self, guild_id, battle_id):
        row = self.db.execute("SELECT * FROM case_battles WHERE guild_id=? AND id=?", (guild_id, battle_id)).fetchone()
        if row is None:
            raise UserError("Nie znaleziono bitwy na tym serwerze.")
        return row

    def get(self, guild_id, battle_id):
        row = dict(self._row(guild_id, battle_id))
        row["case_ids"] = json.loads(row.pop("cases_json"))
        result_json = row.pop("result_json")
        row["result"] = json.loads(result_json) if result_json else None
        # A waiting lobby must never expose its seed, even through a saved retry.
        seed = row.pop("seed")
        row["seed_reveal"] = seed if row["status"] == "finished" else None
        row["players"] = [dict(player) for player in self.db.execute(
            "SELECT user_id,seat,team,refunded,is_bot,bot_name FROM case_battle_players WHERE battle_id=? ORDER BY seat", (battle_id,))]
        for player in row["players"]:
            player["is_bot"] = bool(player["is_bot"])
        row["bot_count"] = sum(player["is_bot"] for player in row["players"])
        row["human_count"] = len(row["players"]) - row["bot_count"]
        teams, size = FORMATS[row["format"]]
        row["team_count"], row["team_size"], row["capacity"] = teams, size, teams * size
        return row

    def _operation(self, guild_id, request_id, descriptor, action):
        if not isinstance(request_id, (str, int)) or not str(request_id) or len(str(request_id)) > 120:
            raise UserError("Nieprawidłowy identyfikator operacji.")
        descriptor = json.dumps(descriptor, sort_keys=True, separators=(",", ":"))
        with self.core.transaction():
            previous = self.db.execute("SELECT * FROM case_battle_operations WHERE guild_id=? AND request_id=?",
                                       (guild_id, str(request_id))).fetchone()
            if previous:
                if previous["descriptor"] != descriptor:
                    raise UserError("Ta operacja została już użyta do innej akcji.")
                # A durable reference avoids duplicating a large result payload
                # on retries and prevents an old lobby snapshot being displayed.
                return self.get(guild_id, json.loads(previous["result_json"])["battle_id"])
            result = action()
            self.db.execute("INSERT INTO case_battle_operations VALUES (?,?,?,?)",
                            (guild_id, str(request_id), descriptor, json.dumps({"battle_id": result["id"]})))
            return result

    def _waiting(self, guild_id, battle_id, now):
        row = self._row(guild_id, battle_id)
        if row["status"] != "waiting":
            raise UserError("Ta bitwa jest już zakończona albo anulowana.")
        if row["expires_at"] <= now:
            raise UserError("Czas zapisów minął. Zwrot monet nastąpi automatycznie w ciągu minuty.")
        return row

    def _join(self, row, user_id, team):
        teams, size = FORMATS[row["format"]]
        if type(team) is not int or not 1 <= team <= teams:
            raise UserError(f"Wybierz drużynę od 1 do {teams}.")
        current = self.db.execute("SELECT * FROM case_battle_players WHERE battle_id=? ORDER BY seat", (row["id"],)).fetchall()
        if any(player["user_id"] == user_id for player in current):
            raise UserError("Masz już miejsce w tej bitwie.")
        occupied = {player["seat"] for player in current}
        seat = next((seat for seat in range((team - 1) * size, team * size) if seat not in occupied), None)
        if seat is None:
            raise UserError("Ta drużyna jest już pełna. Wybierz inną.")
        joined = self.db.execute("""SELECT COUNT(*) FROM case_battle_players p JOIN case_battles b ON b.id=p.battle_id
            WHERE b.guild_id=? AND p.user_id=? AND b.status='waiting'""", (row["guild_id"], user_id)).fetchone()[0]
        if joined >= 3:
            raise UserError("Możesz czekać maksymalnie w trzech bitwach naraz.")
        self.core.ensure_account(row["guild_id"], user_id)
        self.core.change_balance(row["guild_id"], user_id, -row["cost"], "battle_entry", f"battle:{row['id']}:seat:{seat}", actor=user_id)
        self.db.execute("INSERT INTO case_battle_players(battle_id,user_id,seat,team) VALUES (?,?,?,?)",
                        (row["id"], user_id, seat, team))
        self.db.execute("UPDATE case_battles SET dirty=1,revision=revision+1 WHERE id=?", (row["id"],))

    @staticmethod
    def _manage_bots(row, actor_id, administrator):
        if type(actor_id) is not int or actor_id <= 0:
            raise UserError("Botami zarządza organizator lub administrator serwera.")
        if row["owner_id"] != actor_id and not administrator:
            raise UserError("Boty dodaje i usuwa organizator lub administrator serwera.")

    def _add_bots(self, row, *, team=None, count=None):
        teams, size = FORMATS[row["format"]]
        if team is not None and (type(team) is not int or not 1 <= team <= teams):
            raise UserError(f"Wybierz drużynę od 1 do {teams}.")
        if count is not None and (type(count) is not int or not 1 <= count <= teams * size):
            raise UserError("Wybierz dodatnią liczbę botów mieszczącą się w formacie bitwy.")
        occupied = {player[0] for player in self.db.execute("SELECT seat FROM case_battle_players WHERE battle_id=?", (row["id"],))}
        candidates = [seat for seat in range(teams * size) if seat not in occupied
                      and (team is None or seat // size + 1 == team)]
        if not candidates:
            raise UserError("Nie ma wolnych miejsc w wybranej drużynie lub bitwie. Najpierw usuń bota albo wybierz inne lobby.")
        count = len(candidates) if count is None else count
        if count > len(candidates):
            raise UserError("Wybrana liczba botów przekracza liczbę wolnych miejsc.")
        for seat in candidates[:count]:
            self.db.execute("""INSERT INTO case_battle_players
                (battle_id,user_id,seat,team,is_bot,bot_name) VALUES (?,?,?,?,1,?)""",
                (row["id"], -(seat + 1), seat, seat // size + 1, f"Bot {seat + 1}"))
        self.db.execute("UPDATE case_battles SET dirty=1,revision=revision+1 WHERE id=?", (row["id"],))

    def add_bots(self, guild_id, actor_id, battle_id, request_id, *, team=None, count=None, administrator=False, now=None):
        now = self.now(now)

        def action():
            row = self._waiting(guild_id, battle_id, now)
            self._manage_bots(row, actor_id, administrator)
            self._add_bots(row, team=team, count=count)
            LOG.info("battle.bots.add guild=%s battle=%s actor=%s team=%s count=%s", guild_id, battle_id, actor_id, team, count)
            return self.get(guild_id, battle_id)
        return self._operation(guild_id, request_id, ["add_bots", actor_id, battle_id, team, count], action)

    def remove_bots(self, guild_id, actor_id, battle_id, request_id, *, team=None, administrator=False, now=None):
        now = self.now(now)

        def action():
            row = self._waiting(guild_id, battle_id, now)
            self._manage_bots(row, actor_id, administrator)
            teams, _ = FORMATS[row["format"]]
            if team is not None and (type(team) is not int or not 1 <= team <= teams):
                raise UserError(f"Wybierz drużynę od 1 do {teams}.")
            sql = "DELETE FROM case_battle_players WHERE battle_id=? AND is_bot=1"
            args = [battle_id]
            if team is not None:
                sql += " AND team=?"
                args.append(team)
            removed = self.db.execute(sql, args).rowcount
            if not removed:
                raise UserError("W wybranej drużynie lub bitwie nie ma botów do usunięcia.")
            self.db.execute("UPDATE case_battles SET dirty=1,revision=revision+1 WHERE id=?", (battle_id,))
            LOG.info("battle.bots.remove guild=%s battle=%s actor=%s removed=%s", guild_id, battle_id, actor_id, removed)
            return self.get(guild_id, battle_id)
        return self._operation(guild_id, request_id, ["remove_bots", actor_id, battle_id, team], action)

    def create(self, guild_id, user_id, case_ids, format, mode, request_id, *, channel_id=None, now=None, bots=False):
        if type(bots) is not bool:
            raise UserError("Opcja botów musi mieć wartość włączoną lub wyłączoną.")
        if format not in FORMATS or mode not in MODES:
            raise UserError("Wybierz dostępny format i tryb bitwy.")
        case_ids = parse_cases(case_ids) if isinstance(case_ids, str) else tuple(case_ids)
        if not 1 <= len(case_ids) <= 10:
            raise UserError("Wybierz od 1 do 10 rund.")
        cases = [get_case(key) for key in case_ids]
        cost = sum(case["price"] for case in cases)
        now = self.now(now)

        def action():
            count = self.db.execute("SELECT COUNT(*) FROM case_battles WHERE guild_id=? AND status='waiting'", (guild_id,)).fetchone()[0]
            if count >= 10:
                raise UserError("Na tym serwerze czeka już 10 bitew. Zakończ lub anuluj jedną z nich.")
            seed = secrets.token_hex(32)
            cursor = self.db.execute("""INSERT INTO case_battles
                (guild_id,owner_id,channel_id,format,mode,cases_json,cost,status,seed,seed_commit,created_at,expires_at)
                VALUES (?,?,?,?,?,?,?,'waiting',?,?,?,?)""",
                (guild_id, user_id, channel_id, format, mode, json.dumps(case_ids), cost, seed,
                 hashlib.sha256(bytes.fromhex(seed)).hexdigest(), now, now + LOBBY_SECONDS))
            battle_id = cursor.lastrowid
            self._join(self._row(guild_id, battle_id), user_id, 1)
            if bots:
                self._add_bots(self._row(guild_id, battle_id))
            LOG.info("battle.create guild=%s battle=%s owner=%s cost=%s format=%s mode=%s", guild_id, battle_id, user_id, cost, format, mode)
            return self.get(guild_id, battle_id)
        descriptor = ["create", user_id, case_ids, format, mode, channel_id]
        if bots:
            descriptor.append(True)
        return self._operation(guild_id, request_id, descriptor, action)

    def join(self, guild_id, user_id, battle_id, team, request_id, *, now=None):
        now = self.now(now)

        def action():
            self._join(self._waiting(guild_id, battle_id, now), user_id, team)
            LOG.info("battle.join guild=%s battle=%s user=%s team=%s", guild_id, battle_id, user_id, team)
            return self.get(guild_id, battle_id)
        return self._operation(guild_id, request_id, ["join", user_id, battle_id, team], action)

    def leave(self, guild_id, user_id, battle_id, request_id, *, now=None):
        now = self.now(now)

        def action():
            row = self._waiting(guild_id, battle_id, now)
            if row["owner_id"] == user_id:
                raise UserError("Organizator opuszcza lobby przez anulowanie bitwy. Wszyscy otrzymają zwrot.")
            player = self.db.execute("SELECT * FROM case_battle_players WHERE battle_id=? AND user_id=?", (battle_id, user_id)).fetchone()
            if player is None or player["is_bot"]:
                raise UserError("Nie uczestniczysz w tej bitwie.")
            self.db.execute("DELETE FROM case_battle_players WHERE battle_id=? AND user_id=?", (battle_id, user_id))
            self.core.change_balance(guild_id, user_id, row["cost"], "battle_refund", f"battle:{battle_id}:leave:{request_id}", actor=user_id)
            self.db.execute("UPDATE case_battles SET dirty=1,revision=revision+1 WHERE id=?", (battle_id,))
            LOG.info("battle.leave guild=%s battle=%s user=%s", guild_id, battle_id, user_id)
            return self.get(guild_id, battle_id)
        return self._operation(guild_id, request_id, ["leave", user_id, battle_id], action)

    def _cancel(self, row, status, actor_id):
        for player in self.db.execute("SELECT user_id FROM case_battle_players WHERE battle_id=? AND refunded=0 AND is_bot=0", (row["id"],)).fetchall():
            self.db.execute("UPDATE case_battle_players SET refunded=1 WHERE battle_id=? AND user_id=?", (row["id"], player["user_id"]))
            self.core.change_balance(row["guild_id"], player["user_id"], row["cost"], "battle_refund", f"battle:{row['id']}:{status}", actor=actor_id)
        self.db.execute("UPDATE case_battles SET status=?,finished_at=?,dirty=1,revision=revision+1 WHERE id=?", (status, self.now(), row["id"]))
        LOG.info("battle.%s guild=%s battle=%s", status, row["guild_id"], row["id"])

    def cancel(self, guild_id, actor_id, battle_id, request_id, *, administrator=False, now=None):
        def action():
            row = self._row(guild_id, battle_id)
            if row["owner_id"] != actor_id and not administrator:
                raise UserError("Bitwę anuluje organizator lub administrator.")
            if row["status"] == "finished":
                raise UserError("Zakończona bitwa ma już rozdzielone nagrody.")
            if row["status"] == "waiting":
                self._cancel(row, "cancelled", actor_id)
            return self.get(guild_id, battle_id)
        return self._operation(guild_id, request_id, ["cancel", actor_id, battle_id], action)

    def start(self, guild_id, actor_id, battle_id, request_id, *, administrator=False, now=None):
        now = self.now(now)

        def action():
            row = self._row(guild_id, battle_id)
            if row["owner_id"] != actor_id and not administrator:
                raise UserError("Bitwę uruchamia organizator lub administrator.")
            if row["status"] == "finished":
                return self.get(guild_id, battle_id)
            row = self._waiting(guild_id, battle_id, now)
            players = [dict(player) for player in self.db.execute("SELECT * FROM case_battle_players WHERE battle_id=? ORDER BY seat", (battle_id,))]
            teams, size = FORMATS[row["format"]]
            if len(players) != teams * size:
                raise UserError("Do startu potrzebny jest komplet graczy we wszystkich drużynach.")
            case_ids = json.loads(row["cases_json"])
            rounds, pool = [], []
            totals, final = {team: 0 for team in range(1, teams + 1)}, {team: 0 for team in range(1, teams + 1)}
            points = {team: 0 for team in totals}
            for round_index, case_id in enumerate(case_ids):
                drops = []
                round_scores = {team: 0 for team in totals}
                for player in players:
                    drop = roll_drop(case_id, seeded_rng(row["seed"], f"battle:{battle_id}:round:{round_index}:seat:{player['seat']}"))
                    entry = {"round": round_index + 1, "seat": player["seat"], "roller_id": player["user_id"], "team": player["team"],
                             "is_bot": bool(player["is_bot"]), "bot_name": player["bot_name"], "item": drop}
                    totals[player["team"]] += drop["value"]
                    round_scores[player["team"]] += drop["value"]
                    if round_index == len(case_ids) - 1:
                        final[player["team"]] += drop["value"]
                    drops.append(entry)
                    pool.append(entry)
                round_best = (min if row["mode"] in {"underdog", "under_terminal", "crazy_rush"} else max)(round_scores.values())
                round_winners = [team for team, value in round_scores.items() if value == round_best]
                for team in round_winners:
                    points[team] += 1
                round_result = {"number": round_index + 1, "case_id": case_id, "drops": drops,
                               "winning_teams": round_winners,
                               "scores": [{"team": team, "value": round_scores[team], "point": int(team in round_winners),
                                           "points": points[team]} for team in totals]}
                if row["mode"] in JACKPOT_MODES:
                    round_result["jackpot"] = jackpot_distribution(totals, row["mode"])
                rounds.append(round_result)
            scores = points if row["mode"] in RUSH_MODES else final if row["mode"] in {"terminal", "under_terminal"} else totals
            lottery = None
            if row["mode"] in JACKPOT_MODES:
                lottery = jackpot_distribution(totals, row["mode"])
                lottery["seed_label"] = f"battle:{battle_id}:jackpot"
                lottery["ticket"] = seeded_rng(row["seed"], lottery["seed_label"]).randrange(lottery["total_weight"])
                winner = next(entry["team"] for entry in lottery["entries"]
                              if entry["range_start"] <= lottery["ticket"] < entry["range_end"])
                lottery["winning_team"] = winner
                scores = {entry["team"]: entry["weight"] for entry in lottery["entries"]}
                tied = []
            else:
                best = (min if row["mode"] in {"underdog", "under_terminal"} else max)(scores.values())
                tied = [team for team, score in scores.items() if score == best]
                winner = seeded_rng(row["seed"], f"battle:{battle_id}:tie").choice(tied)
            winners = [player for player in players if player["team"] == winner]
            allocations = {player["user_id"]: {"user_id": player["user_id"], "count": 0, "value": 0, "item_ids": [],
                                               "is_bot": bool(player["is_bot"]), "bot_name": player["bot_name"]} for player in winners}
            # Whole items are assigned greedily to the teammate with the smallest
            # current reward. No fractional skins, duplicate grants or coin minting.
            has_bots = any(player["is_bot"] for player in players)
            for index in sorted(range(len(pool)), key=lambda key: (-pool[key]["item"]["value"], key)):
                lowest = min(allocations[player["user_id"]]["value"] for player in winners)
                eligible = sorted((player for player in winners if allocations[player["user_id"]]["value"] == lowest),
                                  key=lambda player: player["seat"])
                # A free bot teammate must have the same chance to receive the
                # first expensive skin. Always choosing seat zero favors its owner.
                receiver = seeded_rng(row["seed"], f"battle:{battle_id}:allocation:{index}").choice(eligible) if has_bots else eligible[0]
                user_id = receiver["user_id"]
                allocations[user_id]["count"] += 1
                allocations[user_id]["value"] += pool[index]["item"]["value"]
                if receiver["is_bot"]:
                    inventory_id = None
                else:
                    granted = self.core.grant_item(guild_id, user_id, pool[index]["item"], "battle", f"battle:{battle_id}:drop:{index}")
                    inventory_id = granted["id"]
                    allocations[user_id]["item_ids"].append(inventory_id)
                pool[index]["winner_id"], pool[index]["inventory_id"] = user_id, inventory_id
                pool[index]["discarded"] = bool(receiver["is_bot"])
            # Keep every original skin intact, then add the exact missing value
            # as a separate collectible. Bot seats participate in the same rule
            # but their compensation is discarded rather than granting accounts.
            target_value = max(allocation["value"] for allocation in allocations.values())
            equalization = []
            for player in winners:
                allocation = allocations[player["user_id"]]
                allocation["original_value"] = allocation["value"]
                allocation["bonus_value"] = target_value - allocation["value"]
                allocation["bonus_item_ids"] = []
                if not allocation["bonus_value"]:
                    continue
                item = {
                    "name": f"Skin wyrównujący | Triumf w bitwie #{battle_id}",
                    "rarity": "classified", "wear": "FT", "value": allocation["bonus_value"],
                    "stattrak": False, "float_value": 0.25,
                    "pattern": seeded_rng(row["seed"], f"battle:{battle_id}:equalization:{player['seat']}").randrange(1000),
                }
                inventory_id = None
                if not player["is_bot"]:
                    granted = self.core.grant_item(guild_id, player["user_id"], item, "battle_equalization",
                                                   f"battle:{battle_id}:equalization:{player['seat']}")
                    inventory_id = granted["id"]
                    allocation["item_ids"].append(inventory_id)
                    allocation["bonus_item_ids"].append(inventory_id)
                allocation["count"] += 1
                allocation["value"] += item["value"]
                equalization.append({"winner_id": player["user_id"], "is_bot": bool(player["is_bot"]),
                                     "bot_name": player["bot_name"], "item": item,
                                     "inventory_id": inventory_id, "discarded": bool(player["is_bot"])})
            original_pool_value = sum(entry["item"]["value"] for entry in pool)
            bonus_value = sum(entry["item"]["value"] for entry in equalization)
            result = {
                "winning_team": winner, "tied_teams": tied,
                "teams": [{"team": team, "users": [p["user_id"] for p in players if p["team"] == team],
                           "total": totals[team], "final": final[team], "points": points[team], "score": scores[team], "winner": team == winner}
                          for team in range(1, teams + 1)],
                "rounds": rounds, "pool": pool, "pool_value": original_pool_value,
                "bonus_value": bonus_value, "total_awarded_value": original_pool_value + bonus_value,
                "human_awarded_value": sum(allocation["value"] for allocation in allocations.values() if not allocation["is_bot"]),
                "equal_target_value": target_value, "equalization": equalization,
                "allocations": list(allocations.values()),
                "discarded_count": sum(entry["discarded"] for entry in [*pool, *equalization]),
                "discarded_value": sum(entry["item"]["value"] for entry in [*pool, *equalization] if entry["discarded"]),
                "algorithm": "HMAC-SHA256(seed, battle:<id>:round:<zero-based>:seat:<zero-based>) -> random.Random(int digest). Rush awards 1 point to every tied round winner; Point Rush uses highest round team value and Crazy Rush lowest, then most points wins without a value tiebreak. Final tie uses battle:<id>:tie. Mixed bot allocations break equal-value ties with battle:<id>:allocation:<pool-index>. Every winning seat is topped up with a separate skin to the highest original allocation value.",
            }
            if lottery is not None:
                result["jackpot"] = lottery
                result["algorithm"] += " Jackpot uses total team values as exact integer weights; Under Jackpot uses product(other team totals), equivalent to 1/own total. Ticket is randrange(total_weight) from the committed seed with battle:<id>:jackpot; ranges are zero-based, end-exclusive."
            self.db.execute("UPDATE case_battles SET status='finished',finished_at=?,result_json=?,dirty=1,revision=revision+1 WHERE id=?",
                            (now, json.dumps(result, separators=(",", ":")), battle_id))
            LOG.info("battle.finish guild=%s battle=%s team=%s pool=%s", guild_id, battle_id, winner, result["pool_value"])
            return self.get(guild_id, battle_id)
        return self._operation(guild_id, request_id, ["start", actor_id, battle_id], action)

    def expire(self, now=None):
        now = self.now(now)
        expired = []
        with self.core.transaction():
            for row in self.db.execute("SELECT * FROM case_battles WHERE status='waiting' AND expires_at<=?", (now,)).fetchall():
                self._cancel(row, "expired", None)
                expired.append((row["guild_id"], row["id"]))
        return expired

    def list_open(self, guild_id, limit=10):
        return [self.get(guild_id, row["id"]) for row in self.db.execute(
            "SELECT id FROM case_battles WHERE guild_id=? AND status='waiting' ORDER BY id DESC LIMIT ?", (guild_id, min(10, max(1, limit)))).fetchall()]

    def history(self, guild_id, user_id, limit=10):
        return [self.get(guild_id, row["id"]) for row in self.db.execute("""SELECT b.id FROM case_battles b
            JOIN case_battle_players p ON p.battle_id=b.id
            WHERE b.guild_id=? AND p.user_id=? AND b.status<>'waiting' ORDER BY b.id DESC LIMIT ?""",
            (guild_id, user_id, min(10, max(1, limit)))).fetchall()]

    def bind_message(self, guild_id, battle_id, channel_id, message_id, *, revision=None):
        with self.core.transaction():
            row = self._row(guild_id, battle_id)
            revision = row["revision"] if revision is None else revision
            self.db.execute("""UPDATE case_battles SET channel_id=?,message_id=?,
                dirty=CASE WHEN revision=? THEN 0 ELSE 1 END WHERE id=?""", (channel_id, message_id, revision, battle_id))

    def from_message(self, guild_id, message_id):
        row = self.db.execute("SELECT id FROM case_battles WHERE guild_id=? AND message_id=?", (guild_id, message_id)).fetchone()
        if row is None:
            raise UserError("Ten panel nie jest już przypisany do bitwy. Otwórz ją przez `/skrzynki bitwy lista` lub historię bitew.")
        return self.get(guild_id, row["id"])

    def panels_to_refresh(self, after_id=0, limit=100):
        return [self.get(row["guild_id"], row["id"]) for row in self.db.execute(
            "SELECT guild_id,id FROM case_battles WHERE (status='waiting' OR dirty=1) AND id>? ORDER BY id LIMIT ?",
            (after_id, min(100, max(1, limit)))).fetchall()]

    def mark_published(self, guild_id, battle_id, *, revision=None):
        with self.core.transaction():
            row = self._row(guild_id, battle_id)
            revision = row["revision"] if revision is None else revision
            self.db.execute("UPDATE case_battles SET dirty=CASE WHEN revision=? THEN 0 ELSE 1 END WHERE id=?", (revision, battle_id))
