"""Small fictional server-coin loans, independent from real financial services."""
import time

from utils.common import UserError, migrate


MIN_LOAN = 100
MAX_LOAN = 5000
TERM_SECONDS = 7 * 86400
COOLDOWN_SECONDS = 86400


class LoanStore:
    def __init__(self, core):
        self.core, self.db = core, core.db
        migrate(self.db, "loans", 1, """
            CREATE TABLE economy_loans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                principal INTEGER NOT NULL CHECK(principal>0),
                fee INTEGER NOT NULL CHECK(fee>0),
                remaining INTEGER NOT NULL CHECK(remaining>=0),
                borrowed_at INTEGER NOT NULL, due_at INTEGER NOT NULL, paid_at INTEGER
            );
            CREATE UNIQUE INDEX economy_loan_active ON economy_loans(guild_id,user_id) WHERE remaining>0;
            CREATE INDEX economy_loan_history ON economy_loans(guild_id,user_id,id DESC);
        """)

    def status(self, guild_id, user_id, *, now=None):
        now = int(time.time() if now is None else now)
        wallet = self.core.account(guild_id, user_id)
        row = self.db.execute("SELECT * FROM economy_loans WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 1",
                              (guild_id, user_id)).fetchone()
        loan = dict(row) if row else None
        active = loan if loan and loan["remaining"] > 0 else None
        next_at = loan["borrowed_at"] + COOLDOWN_SECONDS if loan else 0
        return {"balance": wallet["balance"], "loan": active, "next_at": next_at if next_at > now else 0,
                "overdue": bool(active and now > active["due_at"]), "min": MIN_LOAN, "max": MAX_LOAN}

    @staticmethod
    def amount(value):
        if type(value) is not int or value <= 0:
            raise UserError("Kwota musi być dodatnią liczbą całkowitą monet.")
        return value

    @classmethod
    def fee(cls, amount):
        cls.amount(amount)
        if not MIN_LOAN <= amount <= MAX_LOAN:
            raise UserError(f"Pożyczka może wynosić od {MIN_LOAN} do {MAX_LOAN} monet.")
        return (amount + 9) // 10

    def borrow(self, guild_id, user_id, amount, request_id, *, now=None):
        fee = self.fee(amount)
        stamp = int(time.time() if now is None else now)

        def issue():
            previous = self.db.execute("SELECT * FROM economy_loans WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 1",
                                       (guild_id, user_id)).fetchone()
            if previous and previous["remaining"]:
                raise UserError("Masz już aktywną pożyczkę. Spłać ją przed zaciągnięciem kolejnej.")
            if previous and stamp < previous["borrowed_at"] + COOLDOWN_SECONDS:
                raise UserError(f"Kolejna pożyczka będzie dostępna <t:{previous['borrowed_at'] + COOLDOWN_SECONDS}:R>.")
            balance = self.core.change_balance(guild_id, user_id, amount, "loan_credit", request_id)
            cursor = self.db.execute("""INSERT INTO economy_loans
                (guild_id,user_id,principal,fee,remaining,borrowed_at,due_at) VALUES (?,?,?,?,?,?,?)""",
                (guild_id, user_id, amount, fee, amount + fee, stamp, stamp + TERM_SECONDS))
            return {"loan_id": cursor.lastrowid, "amount": amount, "fee": fee, "remaining": amount + fee,
                    "due_at": stamp + TERM_SECONDS, "balance": balance}
        return self.core._operation(guild_id, user_id, request_id, "loan.borrow", {"amount": amount}, issue)

    def repay(self, guild_id, user_id, amount, request_id, *, now=None, expected_loan_id=None):
        if amount is not None:
            self.amount(amount)
        stamp = int(time.time() if now is None else now)

        def settle():
            row = self.db.execute("SELECT * FROM economy_loans WHERE guild_id=? AND user_id=? AND remaining>0",
                                  (guild_id, user_id)).fetchone()
            if row is None:
                raise UserError("Nie masz pożyczki do spłaty.")
            if expected_loan_id is not None and row["id"] != expected_loan_id:
                raise UserError("Ten panel dotyczy wcześniejszej pożyczki. Otwórz aktualny panel pożyczek.")
            paid = min(amount, row["remaining"]) if amount is not None else row["remaining"]
            balance = self.core.change_balance(guild_id, user_id, -paid, "loan_repayment", request_id)
            remaining = row["remaining"] - paid
            self.db.execute("UPDATE economy_loans SET remaining=?,paid_at=? WHERE id=?",
                            (remaining, stamp if remaining == 0 else None, row["id"]))
            return {"paid": paid, "remaining": remaining, "balance": balance, "due_at": row["due_at"]}
        payload = {"amount": amount}
        if expected_loan_id is not None:
            payload["loan_id"] = expected_loan_id
        return self.core._operation(guild_id, user_id, request_id, "loan.repay", payload, settle)
