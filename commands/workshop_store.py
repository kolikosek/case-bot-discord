"""Atomic contracts and upgrades for fictional inventory skins."""
import hashlib
import json
import random
import secrets
import time

from utils.common import UserError, migrate
from .game_store import MAX_BALANCE


CONTRACT_POOL = ((60, 20), (80, 30), (100, 25), (130, 20), (180, 5))
UPGRADE_MULTIPLIERS = (150, 200, 300, 500)


class WorkshopStore:
    def __init__(self, core):
        self.core, self.db = core, core.db
        migrate(self.db, "workshop", 1, """
            CREATE TABLE workshop_consumed (
                item_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                action TEXT NOT NULL,reference TEXT NOT NULL,
                item_json TEXT NOT NULL,consumed_at REAL NOT NULL
            );
            CREATE INDEX workshop_consumed_owner ON workshop_consumed(guild_id,user_id,consumed_at);
        """)

    def _items(self, guild_id, user_id, ids, count):
        if not isinstance(ids, (tuple, list)) or len(ids) != count:
            raise UserError(f"Wybierz dokładnie {count} skinów.")
        if any(type(value) is not int or not 1 <= value <= 2**63 - 1 for value in ids) or len(set(ids)) != count:
            raise UserError("Podaj różne, prawidłowe numery skinów.")
        items = [self.core.item(guild_id, user_id, value) for value in sorted(ids)]
        if any(item["locked"] for item in items):
            raise UserError("Zablokowane skiny są chronione. Odblokuj je w plecaku przed użyciem w warsztacie.")
        return items

    @staticmethod
    def _fingerprint(items):
        return hashlib.sha256(json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def preview(self, guild_id, user_id, mode, ids, multiplier=None):
        if mode not in {"contract", "upgrade"}:
            raise UserError("Wybierz kontrakt albo ulepszanie.")
        items = self._items(guild_id, user_id, ids, 5 if mode == "contract" else 1)
        total = sum(item["value"] for item in items)
        result = {"mode": mode, "ids": [item["id"] for item in items], "items": items, "value": total,
                  "fingerprint": self._fingerprint(items)}
        if mode == "contract":
            pool = [{"percent": percent, "chance": chance, "value": max(1, total * percent // 100)}
                    for percent, chance in CONTRACT_POOL]
            if pool[-1]["value"] > MAX_BALANCE:
                raise UserError("Wartość kontraktu przekracza techniczny zakres przedmiotu. Wybierz tańsze skiny.")
            result["pool"] = pool
        else:
            if type(multiplier) is not int or multiplier not in UPGRADE_MULTIPLIERS:
                raise UserError("Wybierz mnożnik 1,5×, 2×, 3× albo 5×.")
            target = (total * multiplier + 99) // 100
            if target > MAX_BALANCE:
                raise UserError("Docelowy skin przekracza techniczny zakres wartości. Wybierz mniejszy mnożnik.")
            result.update(multiplier=multiplier, target_value=target, chance_bps=total * 9000 // target)
        return result

    def execute(self, guild_id, user_id, preview, request_id):
        mode = preview["mode"]
        if mode not in {"contract", "upgrade"}:
            raise UserError("Nieprawidłowy rodzaj operacji warsztatu.")
        payload = {"ids": preview["ids"], "fingerprint": preview["fingerprint"], "multiplier": preview.get("multiplier")}

        def exchange():
            current = self.preview(guild_id, user_id, mode, preview["ids"], preview.get("multiplier"))
            if current["fingerprint"] != preview["fingerprint"]:
                raise UserError("Skiny zmieniły się od podglądu. Otwórz nowy podgląd warsztatu.")
            seed = secrets.token_hex(32)
            rng = random.Random(int(seed, 16))
            if mode == "contract":
                roll = rng.randrange(100)
                cumulative = 0
                selected = None
                for outcome in current["pool"]:
                    cumulative += outcome["chance"]
                    if roll < cumulative:
                        selected = outcome
                        break
                value, success = selected["value"], True
                label = f"Kontrakt | {'Korona' if selected['percent'] >= 130 else 'Nowy rozdział'}"
            else:
                roll = rng.randrange(10000)
                success = roll < current["chance_bps"]
                value = current["target_value"]
                label = f"Ulepszenie | {current['items'][0]['name']}"[:180]
            stamp = time.time()
            for item in current["items"]:
                self.db.execute("INSERT INTO workshop_consumed VALUES (?,?,?,?,?,?,?)",
                                (item["id"], guild_id, user_id, mode, str(request_id), json.dumps(item, ensure_ascii=False), stamp))
                self.db.execute("DELETE FROM game_inventory WHERE id=? AND guild_id=? AND user_id=?",
                                (item["id"], guild_id, user_id))
            granted = None
            if success:
                drop = {"name": label, "rarity": "covert" if mode == "upgrade" else "classified", "wear": "FN",
                        "value": value, "stattrak": False, "float_value": 0.01, "pattern": rng.randrange(1000)}
                granted = self.core.grant_item(guild_id, user_id, drop, f"workshop_{mode}", str(request_id))
            return {**current, "success": success, "item": granted, "seed": seed, "roll": roll,
                    "consumed_ids": current["ids"], "request_id": str(request_id)}
        return self.core._operation(guild_id, user_id, request_id, f"workshop.{mode}", payload, exchange)
