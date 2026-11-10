"""Durable coin purchases; Discord role delivery is reconciled outside transactions."""
import time

from utils.common import UserError, migrate
from .game_store import MAX_BALANCE


class ShopStore:
    def __init__(self, core):
        self.core, self.db = core, core.db
        migrate(self.db, "shop", 1, """
            CREATE TABLE shop_offers (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('reward','role')),
                name TEXT NOT NULL, description TEXT NOT NULL,
                price INTEGER NOT NULL CHECK(price>0), reward TEXT NOT NULL,
                role_id INTEGER, enabled INTEGER NOT NULL DEFAULT 1,
                revision INTEGER NOT NULL DEFAULT 1
            );
            CREATE INDEX shop_offer_guild ON shop_offers(guild_id,id);
            CREATE TABLE shop_purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL, offer_id INTEGER NOT NULL,
                request_id TEXT NOT NULL, revision INTEGER NOT NULL,
                kind TEXT NOT NULL, name TEXT NOT NULL, description TEXT NOT NULL,
                reward TEXT NOT NULL, role_id INTEGER, price INTEGER NOT NULL CHECK(price>0),
                status TEXT NOT NULL CHECK(status IN ('pending','claim','delivered','refunded')),
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, next_at INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '', fulfilled_by INTEGER,
                UNIQUE(guild_id,request_id)
            );
            CREATE UNIQUE INDEX shop_pending_role ON shop_purchases(guild_id,user_id,role_id) WHERE status='pending';
            CREATE INDEX shop_pending_delivery ON shop_purchases(status,next_at);
        """)

    def offer(self, guild_id, offer_id):
        row = self.db.execute("SELECT * FROM shop_offers WHERE guild_id=? AND id=?", (guild_id, offer_id)).fetchone()
        if row is None:
            raise UserError("Ta oferta nie jest dostępna na tym serwerze.")
        return dict(row)

    def offers(self, guild_id, *, page=0, admin=False):
        page = max(0, int(page))
        where = "guild_id=?" + ("" if admin else " AND enabled=1")
        total = self.db.execute(f"SELECT COUNT(*) FROM shop_offers WHERE {where}", (guild_id,)).fetchone()[0]
        pages = max(1, (total + 19) // 20)
        page = min(page, pages - 1)
        rows = [dict(row) for row in self.db.execute(f"SELECT * FROM shop_offers WHERE {where} ORDER BY id LIMIT 20 OFFSET ?", (guild_id, page * 20))]
        return rows, page, pages

    def save(self, guild_id, actor, request, *, kind, name, description, price, reward="", role_id=None, offer_id=None, revision=None):
        name, description, reward = name.strip(), description.strip(), reward.strip()
        if kind not in {"reward", "role"} or not 1 <= len(name) <= 80 or len(description) > 500:
            raise UserError("Podaj nazwę do 80 znaków i opis do 500 znaków.")
        if type(price) is not int or not 1 <= price <= MAX_BALANCE:
            raise UserError("Cena musi być dodatnią, całkowitą liczbą monet w zakresie zapisu.")
        if kind == "role" and (type(role_id) is not int or role_id <= 0):
            raise UserError("Najpierw wybierz rangę do kupienia.")
        if kind == "reward" and not 1 <= len(reward) <= 500:
            raise UserError("Opisz nagrodę oraz sposób jej odbioru (do 500 znaków).")
        role_id, reward = (role_id, "") if kind == "role" else (None, reward)
        payload = dict(kind=kind, name=name, description=description, price=price, reward=reward,
                       role_id=role_id, offer_id=offer_id, revision=revision)

        def change():
            if offer_id is None:
                cursor = self.db.execute("""INSERT INTO shop_offers(guild_id,kind,name,description,price,reward,role_id)
                    VALUES(?,?,?,?,?,?,?)""", (guild_id, kind, name, description, price, reward, role_id))
                return {"offer_id": cursor.lastrowid}
            current = self.offer(guild_id, offer_id)
            if current["revision"] != revision:
                raise UserError("Oferta została zmieniona. Otwórz jej aktualną wersję.")
            self.db.execute("""UPDATE shop_offers SET kind=?,name=?,description=?,price=?,reward=?,role_id=?,revision=revision+1 WHERE id=?""",
                            (kind, name, description, price, reward, role_id, offer_id))
            return {"offer_id": offer_id}
        result = self.core._operation(guild_id, actor, request, "shop.save", payload, change)
        return self.offer(guild_id, result["offer_id"])

    def toggle(self, guild_id, actor, offer_id, revision, request):
        def change():
            offer = self.offer(guild_id, offer_id)
            if offer["revision"] != revision:
                raise UserError("Oferta zmieniła się. Odśwież sklep.")
            self.db.execute("UPDATE shop_offers SET enabled=?,revision=revision+1 WHERE id=?", (not offer["enabled"], offer_id))
            return {"offer_id": offer_id}
        result = self.core._operation(guild_id, actor, request, "shop.toggle", {"offer_id": offer_id, "revision": revision}, change)
        return self.offer(guild_id, result["offer_id"])

    def get(self, guild_id, purchase_id):
        row = self.db.execute("SELECT * FROM shop_purchases WHERE guild_id=? AND id=?", (guild_id, purchase_id)).fetchone()
        if row is None:
            raise UserError("Nie znaleziono tego zakupu.")
        return dict(row)

    def by_request(self, guild_id, request):
        row = self.db.execute("SELECT * FROM shop_purchases WHERE guild_id=? AND request_id=?", (guild_id, str(request))).fetchone()
        return dict(row) if row else None

    def reserve(self, guild_id, user_id, offer_id, revision, request, *, owned=False):
        def buy():
            offer = self.offer(guild_id, offer_id)
            if offer["revision"] != revision or not offer["enabled"]:
                raise UserError("Oferta została zmieniona lub wyłączona. Odśwież sklep.")
            if offer["kind"] == "role":
                if owned:
                    raise UserError("Masz już tę rangę. Monety nie zostały pobrane.")
                if self.db.execute("SELECT 1 FROM shop_purchases WHERE guild_id=? AND user_id=? AND role_id=? AND status='pending'",
                                   (guild_id, user_id, offer["role_id"])).fetchone():
                    raise UserError("Zakup tej rangi oczekuje już na realizację. Nie płacisz ponownie.")
            self.core.change_balance(guild_id, user_id, -offer["price"], "shop_purchase", request)
            now = int(time.time())
            status = "pending" if offer["kind"] == "role" else "claim"
            cursor = self.db.execute("""INSERT INTO shop_purchases
                (guild_id,user_id,offer_id,request_id,revision,kind,name,description,reward,role_id,price,status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (guild_id, user_id, offer_id, str(request), revision, offer["kind"], offer["name"], offer["description"],
                 offer["reward"], offer["role_id"], offer["price"], status, now, now))
            return {"purchase_id": cursor.lastrowid}
        result = self.core._operation(guild_id, user_id, request, "shop.buy", {"offer_id": offer_id, "revision": revision}, buy)
        return self.get(guild_id, result["purchase_id"])

    def finish(self, guild_id, purchase_id, *, refund=False, actor=None):
        with self.core.transaction():
            purchase = self.get(guild_id, purchase_id)
            if purchase["status"] not in {"pending", "claim"}:
                return purchase
            if purchase["status"] == "claim" and actor is None:
                raise UserError("Nagrodę oznacza jako wydaną administrator.")
            state = "refunded" if refund else "delivered"
            self.db.execute("UPDATE shop_purchases SET status=?,updated_at=?,fulfilled_by=? WHERE id=?",
                            (state, int(time.time()), actor, purchase_id))
            # Release the pending hold before crediting the refund.
            if refund:
                ledger = self.db.execute("""SELECT shop_delta FROM game_ledger
                    WHERE guild_id=? AND user_id=? AND kind='shop_purchase' AND reference=? ORDER BY id LIMIT 1""",
                    (guild_id, purchase["user_id"], purchase["request_id"])).fetchone()
                eligible_refund = min(purchase["price"], max(0, -ledger["shop_delta"])) if ledger else 0
                self.core.change_balance(guild_id, purchase["user_id"], purchase["price"], "shop_refund", f"shop:{purchase_id}", actor,
                                         shop_delta=eligible_refund)
            return self.get(guild_id, purchase_id)

    def retry_later(self, guild_id, purchase_id, error):
        with self.core.transaction():
            row = self.get(guild_id, purchase_id)
            if row["status"] == "pending":
                delay = min(3600, 60 * 2 ** min(row["attempts"], 6))
                self.db.execute("UPDATE shop_purchases SET attempts=attempts+1,next_at=?,last_error=? WHERE id=?",
                                (int(time.time()) + delay, type(error).__name__, purchase_id))

    def pending(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM shop_purchases WHERE status='pending' AND next_at<=? ORDER BY id LIMIT 20", (int(time.time()),))]

    def claims(self, guild_id):
        return [dict(row) for row in self.db.execute("SELECT * FROM shop_purchases WHERE guild_id=? AND status='claim' ORDER BY id LIMIT 25", (guild_id,))]

    def history(self, guild_id, user_id):
        return [dict(row) for row in self.db.execute("SELECT * FROM shop_purchases WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 10", (guild_id, user_id))]
