"""Atomic server economy and collectible inventory stored in the bot's SQLite DB."""
from contextlib import contextmanager
import hashlib
import json
import random
import secrets
import sqlite3
import time

from utils.common import UserError, migrate
from .case_catalog import get_case, roll_drop


# SQLite's exact signed-integer range; casino has no separate stake ceiling.
MAX_BALANCE = 2**63 - 1
START_BALANCE = 1000
SHOP_RESTRICTED_KINDS = {"transfer_in", "transfer", "admin", "adjust"}
SCHEMA = """
CREATE TABLE game_accounts (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    balance INTEGER NOT NULL DEFAULT 0 CHECK(balance >= 0 AND balance <= 9000000000000),
    daily_at REAL, daily_streak INTEGER NOT NULL DEFAULT 0,
    work_at REAL, created_at REAL NOT NULL,
    PRIMARY KEY(guild_id, user_id)
);
CREATE TABLE game_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    kind TEXT NOT NULL, amount INTEGER NOT NULL, balance_after INTEGER NOT NULL,
    reference TEXT NOT NULL, actor INTEGER, created_at REAL NOT NULL,
    FOREIGN KEY(guild_id,user_id) REFERENCES game_accounts(guild_id,user_id)
);
CREATE INDEX game_ledger_owner ON game_ledger(guild_id,user_id,id DESC);
CREATE TABLE game_inventory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    name TEXT NOT NULL, rarity TEXT NOT NULL, wear TEXT NOT NULL,
    value INTEGER NOT NULL CHECK(value > 0), stattrak INTEGER NOT NULL CHECK(stattrak IN (0,1)),
    float_value REAL NOT NULL, pattern INTEGER NOT NULL,
    locked INTEGER NOT NULL DEFAULT 0 CHECK(locked IN (0,1)),
    source TEXT NOT NULL, reference TEXT NOT NULL, created_at REAL NOT NULL, sold_at REAL,
    FOREIGN KEY(guild_id,user_id) REFERENCES game_accounts(guild_id,user_id)
);
CREATE INDEX game_inventory_owner ON game_inventory(guild_id,user_id,sold_at,id DESC);
CREATE TABLE game_operations (
    guild_id INTEGER NOT NULL, request_id TEXT NOT NULL,
    actor INTEGER NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL, result TEXT NOT NULL,
    created_at REAL NOT NULL, PRIMARY KEY(guild_id,request_id)
);
CREATE TABLE game_openings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    request_id TEXT NOT NULL, case_id TEXT NOT NULL, count INTEGER NOT NULL,
    cost INTEGER NOT NULL, total_value INTEGER NOT NULL,
    seed TEXT NOT NULL, seed_hash TEXT NOT NULL, created_at REAL NOT NULL,
    UNIQUE(guild_id,request_id)
);
"""


def _integer(value, minimum, maximum, message):
    if type(value) is not int or not minimum <= value <= maximum:
        raise UserError(message)
    return value


def _identity(guild_id, user_id):
    _integer(guild_id, 1, 2**63 - 1, "Nieprawidłowy identyfikator serwera.")
    _integer(user_id, 1, 2**63 - 1, "Nieprawidłowy identyfikator użytkownika.")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _battle_reference_id(reference):
    parts = str(reference).split(":", 2)
    return parts[1] if len(parts) == 3 and parts[0] == "battle" and parts[1].isdigit() else None


def _inventory_id_set(values):
    ids = set()
    try:
        for value in values:
            if type(value) is not int or not 1 <= value <= 2**63 - 1:
                raise UserError("Nieprawidłowa lista przedmiotów.")
            ids.add(value)
    except TypeError as error:
        raise UserError("Nieprawidłowa lista przedmiotów.") from error
    return ids


class GameStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        migrate(db, "game", 1, SCHEMA)
        self._expand_balance_range()
        self._separate_shop_balance()

    def _expand_balance_range(self):
        if self.db.execute("SELECT 1 FROM schema_migrations WHERE module='game' AND version=2").fetchone():
            return
        # Rebuild only the account table, preserving references from the ledger
        # and inventory. Disabling foreign keys must happen outside a transaction.
        if self.db.in_transaction:
            raise RuntimeError("Migracja sald wymaga osobnej transakcji.")
        foreign_keys = int(self.db.execute("PRAGMA foreign_keys").fetchone()[0])
        self.db.execute("PRAGMA foreign_keys=OFF")
        try:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM schema_migrations WHERE module='game' AND version=2").fetchone():
                self.db.commit()
                return
            self.db.execute("""CREATE TABLE game_accounts_expanded (
                    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                    balance INTEGER NOT NULL DEFAULT 0
                        CHECK(typeof(balance)='integer' AND balance >= 0 AND balance <= 9223372036854775807),
                    daily_at REAL, daily_streak INTEGER NOT NULL DEFAULT 0,
                    work_at REAL, created_at REAL NOT NULL,
                    PRIMARY KEY(guild_id,user_id)
                )""")
            self.db.execute("INSERT INTO game_accounts_expanded SELECT * FROM game_accounts")
            self.db.execute("DROP TABLE game_accounts")
            self.db.execute("ALTER TABLE game_accounts_expanded RENAME TO game_accounts")
            if self.db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise RuntimeError("Migracja wykryła niespójne powiązania w bazie ekonomii.")
            self.db.execute("INSERT INTO schema_migrations VALUES ('game',2)")
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self.db.execute(f"PRAGMA foreign_keys={foreign_keys}")

    def _separate_shop_balance(self):
        if self.db.execute("SELECT 1 FROM schema_migrations WHERE module='game' AND version=3").fetchone():
            return
        with self.transaction():
            if self.db.execute("SELECT 1 FROM schema_migrations WHERE module='game' AND version=3").fetchone():
                return
            self.db.execute("""ALTER TABLE game_accounts ADD COLUMN shop_eligible INTEGER NOT NULL DEFAULT 0
                CHECK(typeof(shop_eligible)='integer' AND shop_eligible>=0 AND shop_eligible<=balance)""")
            self.db.execute("""ALTER TABLE game_ledger ADD COLUMN shop_delta INTEGER NOT NULL DEFAULT 0
                CHECK(typeof(shop_delta)='integer')""")
            refunds = {}
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shop_purchases'").fetchone():
                refunds = {(row["guild_id"], row["user_id"], f"shop:{row['id']}"): row["request_id"]
                           for row in self.db.execute("SELECT id,guild_id,user_id,request_id FROM shop_purchases")}
            eligible = {}
            purchases = {}
            battle_entries = {}
            for row in self.db.execute("SELECT * FROM game_ledger ORDER BY id"):
                key = (row["guild_id"], row["user_id"])
                amount, balance = row["amount"], row["balance_after"]
                previous = min(eligible.get(key, 0), max(0, balance - amount))
                kind = row["kind"].casefold()
                if amount > 0:
                    credit = 0 if kind in SHOP_RESTRICTED_KINDS else amount
                    if kind == "shop_refund":
                        original = refunds.get((*key, row["reference"]))
                        credit = min(amount, purchases.get((*key, original), 0))
                    elif kind == "battle_refund":
                        battle_id = _battle_reference_id(row["reference"])
                        credit = min(amount, battle_entries.pop((*key, battle_id), 0))
                    current = min(balance, previous + credit)
                elif kind == "shop_purchase":
                    current = max(0, previous + amount)
                    purchases[(*key, row["reference"])] = previous - current
                else:
                    # Ordinary spending consumes restricted coins first.
                    current = min(previous, balance)
                    if kind == "battle_entry":
                        battle_id = _battle_reference_id(row["reference"])
                        battle_entries[(*key, battle_id)] = previous - current
                eligible[key] = current
                self.db.execute("UPDATE game_ledger SET shop_delta=? WHERE id=?", (current - previous, row["id"]))
            for row in self.db.execute("SELECT guild_id,user_id,balance FROM game_accounts"):
                key = (row["guild_id"], row["user_id"])
                self.db.execute("UPDATE game_accounts SET shop_eligible=? WHERE guild_id=? AND user_id=?",
                                (min(row["balance"], eligible.get(key, 0)), *key))
            self.db.execute("INSERT INTO schema_migrations VALUES ('game',3)")

    @contextmanager
    def transaction(self):
        if self.db.in_transaction:
            raise RuntimeError("Transakcja ekonomii nie może być zagnieżdżona.")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def ensure_account(self, guild_id, user_id):
        _identity(guild_id, user_id)
        if not self.db.in_transaction:
            raise RuntimeError("ensure_account wymaga aktywnej transakcji.")
        now = time.time()
        inserted = self.db.execute("""INSERT OR IGNORE INTO game_accounts
            (guild_id,user_id,balance,shop_eligible,created_at) VALUES (?,?,?,?,?)""",
            (guild_id, user_id, START_BALANCE, START_BALANCE, now)).rowcount
        if inserted:
            self.db.execute("""INSERT INTO game_ledger
                (guild_id,user_id,kind,amount,balance_after,reference,created_at,shop_delta)
                VALUES (?,?,'start',?,?,?,?,?)""",
                (guild_id, user_id, START_BALANCE, START_BALANCE, "welcome", now, START_BALANCE))
        return dict(self.db.execute("SELECT * FROM game_accounts WHERE guild_id=? AND user_id=?",
                                    (guild_id, user_id)).fetchone())

    def account(self, guild_id, user_id):
        with self.transaction():
            return self.ensure_account(guild_id, user_id)

    def battle_held_balance(self, guild_id, user_id):
        total = 0
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='case_battle_players'").fetchone():
            total += self.db.execute("""SELECT COALESCE(SUM(b.cost),0)
                FROM case_battle_players p JOIN case_battles b ON b.id=p.battle_id
                WHERE b.guild_id=? AND p.user_id=? AND b.status='waiting' AND p.refunded=0""",
                (guild_id, user_id)).fetchone()[0]
        return total

    def held_balance(self, guild_id, user_id):
        # Future refunds and active-game payouts retain room below the balance cap.
        total = self.battle_held_balance(guild_id, user_id)
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='casino_games'").fetchone():
            # Python integers preserve exactness even for a hypothetical return
            # beyond SQLite's range; SQL multiplication could turn it into REAL.
            total += sum(row[0] * 2 for row in self.db.execute("""SELECT stake FROM casino_games
                WHERE guild_id=? AND user_id=? AND status='active'""", (guild_id, user_id)))
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shop_purchases'").fetchone():
            total += sum(row[0] for row in self.db.execute("""SELECT price FROM shop_purchases
                WHERE guild_id=? AND user_id=? AND status='pending'""", (guild_id, user_id)))
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='heist_rounds'").fetchone():
            row = self.db.execute("""SELECT payout FROM heist_rounds
                WHERE guild_id=? AND user_id=? AND status='active'""", (guild_id, user_id)).fetchone()
            if row is not None:
                total += row[0]
        return total

    def change_balance(self, guild_id, user_id, delta, kind, reference, actor=None, *, shop_delta=None):
        _integer(delta, -MAX_BALANCE, MAX_BALANCE, "Kwota wykracza poza zakres ekonomii.")
        account = self.ensure_account(guild_id, user_id)
        result = account["balance"] + delta
        if result < 0:
            raise UserError(f"Brakuje monet. Masz {account['balance']:,}, a potrzebujesz {-delta:,}.".replace(",", " "))
        if result + self.held_balance(guild_id, user_id) > MAX_BALANCE:
            raise UserError("Ta operacja przekroczyłaby techniczny zakres zapisu monet po rozliczeniu gier i zwrotów.")
        eligible = account["shop_eligible"]
        classified_kind = str(kind).casefold()
        if delta < 0 and classified_kind == "shop_purchase" and eligible < -delta:
            raise UserError(f"Na zakupy masz {eligible:,} monet. Przelewy i dodatnie korekty administracji nie są dostępne w sklepie.".replace(",", " "))
        if shop_delta is None:
            if delta > 0:
                if classified_kind == "battle_refund":
                    battle_id = _battle_reference_id(reference)
                    entry = self.db.execute("""SELECT shop_delta FROM game_ledger
                        WHERE guild_id=? AND user_id=? AND kind='battle_entry' AND reference LIKE ?
                        ORDER BY id DESC LIMIT 1""", (guild_id, user_id, f"battle:{battle_id}:seat:%")).fetchone()
                    shop_delta = min(delta, max(0, -entry["shop_delta"])) if entry else 0
                else:
                    shop_delta = 0 if classified_kind in SHOP_RESTRICTED_KINDS else delta
            elif classified_kind == "shop_purchase":
                shop_delta = delta
            else:
                shop_delta = min(eligible, result) - eligible
        else:
            _integer(shop_delta, min(0, delta), max(0, delta), "Nieprawidłowe rozliczenie monet sklepowych.")
        eligible += shop_delta
        if not 0 <= eligible <= result:
            raise UserError("Rozliczenie monet sklepowych przekracza dostępne saldo.")
        self.db.execute("UPDATE game_accounts SET balance=?,shop_eligible=? WHERE guild_id=? AND user_id=?",
                        (result, eligible, guild_id, user_id))
        self.db.execute("""INSERT INTO game_ledger
            (guild_id,user_id,kind,amount,balance_after,reference,actor,created_at,shop_delta)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (guild_id, user_id, str(kind), delta, result, str(reference), actor, time.time(), shop_delta))
        return result

    def grant_item(self, guild_id, user_id, drop, source, reference):
        self.ensure_account(guild_id, user_id)
        _integer(drop.get("value"), 1, MAX_BALANCE, "Nieprawidłowa wartość przedmiotu.")
        cursor = self.db.execute("""INSERT INTO game_inventory
            (guild_id,user_id,name,rarity,wear,value,stattrak,float_value,pattern,source,reference,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (guild_id, user_id, drop["name"], drop["rarity"], drop["wear"], drop["value"],
             int(bool(drop["stattrak"])), drop["float_value"], drop["pattern"], str(source), str(reference), time.time()))
        return dict(self.db.execute("SELECT * FROM game_inventory WHERE id=?", (cursor.lastrowid,)).fetchone())

    def _operation(self, guild_id, user_id, request_id, action, payload, callback):
        _identity(guild_id, user_id)
        request_id = str(request_id)
        if not 1 <= len(request_id) <= 160:
            raise UserError("Nieprawidłowy identyfikator operacji.")
        payload = _json(payload)
        with self.transaction():
            previous = self.db.execute("SELECT * FROM game_operations WHERE guild_id=? AND request_id=?",
                                       (guild_id, request_id)).fetchone()
            if previous:
                if previous["actor"] != user_id or previous["action"] != action or previous["payload"] != payload:
                    raise UserError("Ta interakcja została już użyta do innej operacji. Uruchom nową komendę.")
                return json.loads(previous["result"])
            result = callback()
            self.db.execute("INSERT INTO game_operations VALUES (?,?,?,?,?,?,?)",
                            (guild_id, request_id, user_id, action, payload, _json(result), time.time()))
            return result

    @staticmethod
    def _now(now):
        return time.time() if now is None else float(now)

    def daily(self, guild_id, user_id, request_id, now=None):
        now = self._now(now)

        def claim():
            account = self.ensure_account(guild_id, user_id)
            previous = account["daily_at"]
            if previous is not None and now < previous + 86400:
                raise UserError(f"Dzienna nagroda będzie dostępna <t:{int(previous + 86400)}:R>.")
            streak = account["daily_streak"] + 1 if previous is not None and now <= previous + 172800 else 1
            amount = 500 + min(streak - 1, 6) * 50
            balance = self.change_balance(guild_id, user_id, amount, "daily", request_id)
            self.db.execute("UPDATE game_accounts SET daily_at=?,daily_streak=? WHERE guild_id=? AND user_id=?",
                            (now, streak, guild_id, user_id))
            return {"amount": amount, "balance": balance, "streak": streak, "next_at": now + 86400}
        return self._operation(guild_id, user_id, request_id, "daily", {}, claim)

    def work(self, guild_id, user_id, request_id, now=None):
        now = self._now(now)

        def claim():
            account = self.ensure_account(guild_id, user_id)
            if account["work_at"] is not None and now < account["work_at"] + 3600:
                raise UserError(f"Kolejna praca będzie dostępna <t:{int(account['work_at'] + 3600)}:R>.")
            amount = 75 + secrets.randbelow(101)
            balance = self.change_balance(guild_id, user_id, amount, "work", request_id)
            self.db.execute("UPDATE game_accounts SET work_at=? WHERE guild_id=? AND user_id=?", (now, guild_id, user_id))
            return {"amount": amount, "balance": balance, "next_at": now + 3600}
        return self._operation(guild_id, user_id, request_id, "work", {}, claim)

    def transfer(self, guild_id, sender, recipient, amount, request_id):
        _identity(guild_id, recipient)
        _integer(amount, 1, MAX_BALANCE, "Przelew musi mieć dodatnią, całkowitą kwotę.")
        if sender == recipient:
            raise UserError("Wybierz inną osobę jako odbiorcę przelewu.")

        def send():
            balance = self.change_balance(guild_id, sender, -amount, "transfer_out", request_id, sender)
            received = self.change_balance(guild_id, recipient, amount, "transfer_in", request_id, sender)
            return {"amount": amount, "balance": balance, "recipient_balance": received, "sender": sender, "recipient": recipient}
        return self._operation(guild_id, sender, request_id, "transfer", {"recipient": recipient, "amount": amount}, send)

    def adjust(self, guild_id, target, amount, actor, request_id):
        _identity(guild_id, target)
        _integer(amount, -MAX_BALANCE, MAX_BALANCE, "Kwota wykracza poza zakres ekonomii.")
        if amount == 0:
            raise UserError("Podaj kwotę różną od zera.")

        def apply():
            return {"amount": amount, "balance": self.change_balance(guild_id, target, amount, "admin", request_id, actor), "target": target}
        return self._operation(guild_id, actor, request_id, "adjust", {"target": target, "amount": amount}, apply)

    def leaderboard(self, guild_id, limit=10):
        _integer(limit, 1, 25, "Nieprawidłowy limit rankingu.")
        return [dict(row) for row in self.db.execute("""SELECT user_id,balance FROM game_accounts
            WHERE guild_id=? ORDER BY balance DESC,user_id LIMIT ?""", (guild_id, limit))]

    def history(self, guild_id, user_id, limit=10):
        _identity(guild_id, user_id)
        _integer(limit, 1, 25, "Nieprawidłowy limit historii.")
        return [dict(row) for row in self.db.execute("""SELECT * FROM game_ledger
            WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT ?""", (guild_id, user_id, limit))]

    def inventory(self, guild_id, user_id, page=1, page_size=8, locked=None, *, order="newest"):
        _identity(guild_id, user_id)
        _integer(page, 1, 1_000_000, "Nieprawidłowa strona ekwipunku.")
        _integer(page_size, 1, 25, "Nieprawidłowy rozmiar strony.")
        where, values = "guild_id=? AND user_id=? AND sold_at IS NULL", [guild_id, user_id]
        if locked is not None:
            where += " AND locked=?"
            values.append(int(bool(locked)))
        total = self.db.execute(f"SELECT COUNT(*) FROM game_inventory WHERE {where}", values).fetchone()[0]
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        ordering = {"newest": "id DESC", "highest": "value DESC, id DESC", "lowest": "value ASC, id DESC"}.get(order)
        if ordering is None:
            raise UserError("Wybierz jeden z dostępnych sposobów sortowania.")
        items = [dict(row) for row in self.db.execute(
            f"SELECT * FROM game_inventory WHERE {where} ORDER BY {ordering} LIMIT ? OFFSET ?",
            (*values, page_size, (page - 1) * page_size))]
        return {"items": items, "total": total, "pages": pages, "page": page}

    def item(self, guild_id, user_id, item_id):
        _identity(guild_id, user_id)
        _integer(item_id, 1, 2**63 - 1, "Nieprawidłowy numer przedmiotu.")
        result = self.db.execute("""SELECT * FROM game_inventory
            WHERE id=? AND guild_id=? AND user_id=? AND sold_at IS NULL""", (item_id, guild_id, user_id)).fetchone()
        if not result:
            raise UserError("Nie masz tego przedmiotu w ekwipunku na tym serwerze.")
        return dict(result)

    def set_locked(self, guild_id, user_id, item_id, locked, request_id):
        def change():
            item = self.item(guild_id, user_id, item_id)
            self.db.execute("UPDATE game_inventory SET locked=? WHERE id=?", (int(bool(locked)), item_id))
            return {**item, "locked": int(bool(locked))}
        return self._operation(guild_id, user_id, request_id, "lock", {"item_id": item_id, "locked": bool(locked)}, change)

    def sale_preview(self, guild_id, user_id, item_ids=None):
        _identity(guild_id, user_id)
        allowed = _inventory_id_set(item_ids) if item_ids is not None else None
        owned = self.db.execute("""SELECT id,value FROM game_inventory
            WHERE guild_id=? AND user_id=? AND sold_at IS NULL AND locked=0 ORDER BY id""", (guild_id, user_id))
        ids, amount = [], 0
        for row in owned:
            if allowed is None or row["id"] in allowed:
                ids.append(row["id"])
                amount += row["value"]
        return {"ids": ids, "count": len(ids), "value": amount}

    def sell(self, guild_id, user_id, item_id, request_id, *, expected_ids=None):
        if expected_ids is not None:
            expected_ids = sorted(_inventory_id_set(expected_ids))

        def exchange():
            if item_id is not None:
                item = self.item(guild_id, user_id, item_id)
                if item["locked"]:
                    raise UserError("Ten skin jest zablokowany. Odblokuj go przed sprzedażą.")
                ids, amount = [item_id], item["value"]
            else:
                preview = self.sale_preview(guild_id, user_id, expected_ids)
                ids, amount = preview["ids"], preview["value"]
                if expected_ids is not None and ids != expected_ids:
                    raise UserError("Ekwipunek zmienił się od potwierdzenia. Sprawdź go i rozpocznij sprzedaż ponownie.")
            if not ids:
                raise UserError("Nie masz odblokowanych skinów do sprzedaży.")
            balance = self.change_balance(guild_id, user_id, amount, "sale", request_id)
            now = time.time()
            # Each execution binds only two values, regardless of snapshot size.
            # All executions remain inside _operation's single transaction.
            self.db.executemany("UPDATE game_inventory SET sold_at=? WHERE id=?", ((now, item) for item in ids))
            return {"count": len(ids), "amount": amount, "balance": balance, "ids": ids}
        return self._operation(guild_id, user_id, request_id, "sell",
                               {"item_id": item_id, "expected_ids": expected_ids}, exchange)

    def open_cases(self, guild_id, user_id, case_id, count, request_id):
        case = get_case(case_id)
        _integer(count, 1, 10, "Możesz otworzyć od 1 do 10 skrzynek jednocześnie.")

        def opening():
            cost = case["price"] * count
            balance = self.change_balance(guild_id, user_id, -cost, "case_open", request_id)
            seed = secrets.token_hex(32)
            seed_hash = hashlib.sha256(seed.encode("ascii")).hexdigest()
            rng = random.Random(int(seed, 16))
            items = [self.grant_item(guild_id, user_id, roll_drop(case, rng), f"case:{case['id']}", request_id) for _ in range(count)]
            total = sum(item["value"] for item in items)
            self.db.execute("""INSERT INTO game_openings
                (guild_id,user_id,request_id,case_id,count,cost,total_value,seed,seed_hash,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (guild_id, user_id, str(request_id), case["id"], count, cost, total, seed, seed_hash, time.time()))
            return {"case_id": case["id"], "case_name": case["name"], "count": count, "cost": cost, "balance": balance,
                    "items": items, "total_value": total, "seed": seed, "seed_hash": seed_hash, "request_id": str(request_id)}
        return self._operation(guild_id, user_id, request_id, "open", {"case_id": case["id"], "count": count}, opening)

    def stats(self, guild_id, user_id):
        account = self.account(guild_id, user_id)
        # Lifetime totals may exceed a single wallet's range. Sum exact Python
        # integers rather than overflowing SQLite SUM or using inexact floats.
        inventory = {"count": 0, "value": 0, "locked": 0}
        sold = {"count": 0, "value": 0}
        for row in self.db.execute("SELECT value,locked,sold_at FROM game_inventory WHERE guild_id=? AND user_id=?",
                                   (guild_id, user_id)):
            totals = inventory if row["sold_at"] is None else sold
            totals["count"] += 1
            totals["value"] += row["value"]
            if row["sold_at"] is None:
                inventory["locked"] += row["locked"]
        opened = {"count": 0, "cost": 0}
        for row in self.db.execute("SELECT count,cost FROM game_openings WHERE guild_id=? AND user_id=?", (guild_id, user_id)):
            opened["count"] += row["count"]
            opened["cost"] += row["cost"]
        return {"balance": account["balance"], "inventory_value": inventory["value"], "inventory_count": inventory["count"],
                "locked_count": inventory["locked"], "opened": opened["count"], "spent_cases": opened["cost"],
                "sold_items": sold["count"], "sales_income": sold["value"], "daily_streak": account["daily_streak"]}
