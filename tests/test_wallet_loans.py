from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import discord

from commands.economy import AmountModal, Economy, WalletView
from commands.game_store import GameStore, MAX_BALANCE
from commands.loan_store import LoanStore, TERM_SECONDS
from commands.loans import LoanAmountModal, LoanConfirmation, LoanView, loan_embed
from utils.common import UserError
from utils.config import open_database


class LoanTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.loans = LoanStore(self.core)

    def test_borrow_partial_and_full_repay_are_atomic_and_idempotent(self):
        loan = self.loans.borrow(1, 10, 5000, "borrow", now=1000)
        self.assertEqual((loan["balance"], loan["fee"], loan["remaining"]), (6000, 500, 5500))
        self.assertEqual(loan["due_at"], 1000 + TERM_SECONDS)
        self.assertEqual(self.loans.borrow(1, 10, 5000, "borrow", now=1001), loan)
        paid = self.loans.repay(1, 10, 1000, "partial", now=1002)
        self.assertEqual((paid["balance"], paid["remaining"]), (5000, 4500))
        self.assertEqual(self.loans.repay(1, 10, 1000, "partial", now=1003), paid)
        final = self.loans.repay(1, 10, None, "full", now=1004)
        self.assertEqual((final["balance"], final["remaining"]), (500, 0))
        self.assertIsNone(self.loans.status(1, 10)["loan"])
        self.assertEqual(self.loans.repay(1, 10, None, "full", now=1005), final)

    def test_one_active_loan_and_guild_user_isolation(self):
        self.loans.borrow(1, 10, 100, "first", now=1000)
        with self.assertRaisesRegex(UserError, "aktywną"):
            self.loans.borrow(1, 10, 100, "second", now=1001)
        self.loans.borrow(2, 10, 100, "first", now=1000)
        self.loans.borrow(1, 11, 100, "third", now=1000)
        self.assertEqual(self.loans.status(1, 10)["loan"]["remaining"], 110)

    def test_invalid_amount_and_reused_request_are_rejected(self):
        for amount in (0, -1, 99, 5001, 1.5, True):
            with self.subTest(amount=amount), self.assertRaises(UserError):
                self.loans.borrow(1, 10, amount, f"bad-{amount}")
        self.loans.borrow(1, 10, 100, "same", now=1000)
        with self.assertRaisesRegex(UserError, "innej operacji"):
            self.loans.borrow(1, 10, 200, "same", now=1000)

    def test_repayment_cannot_overspend_or_take_more_than_debt(self):
        self.loans.borrow(1, 10, 5000, "borrow", now=1000)
        self.core.adjust(1, 10, -5900, 900, "spent")
        with self.assertRaisesRegex(UserError, "Brakuje"):
            self.loans.repay(1, 10, None, "failed")
        self.assertEqual(self.loans.status(1, 10)["loan"]["remaining"], 5500)
        self.assertEqual(self.core.account(1, 10)["balance"], 100)
        self.core.adjust(1, 10, 6000, 900, "income")
        result = self.loans.repay(1, 10, 999999, "repay")
        self.assertEqual(result["paid"], 5500)
        self.assertEqual(result["balance"], 600)

    def test_cap_failure_does_not_create_loan(self):
        self.core.adjust(1, 10, MAX_BALANCE - 1000, 900, "cap")
        with self.assertRaises(UserError):
            self.loans.borrow(1, 10, 100, "failed", now=1000)
        self.assertIsNone(self.loans.status(1, 10)["loan"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM economy_loans").fetchone()[0], 0)

    def test_next_day_cooldown_and_fixed_fee_after_due_date(self):
        self.loans.borrow(1, 10, 101, "borrow", now=1000)
        self.assertEqual(self.loans.status(1, 10, now=1001)["loan"]["fee"], 11)
        late = self.loans.status(1, 10, now=1000 + TERM_SECONDS + 999999)
        self.assertTrue(late["overdue"])
        self.assertEqual(late["loan"]["remaining"], 112)
        self.loans.repay(1, 10, None, "repay", now=1001)
        with self.assertRaisesRegex(UserError, "Kolejna"):
            self.loans.borrow(1, 10, 100, "too-soon", now=1002)
        self.loans.borrow(1, 10, 100, "next-day", now=87400)

    def test_actual_database_restart_keeps_outstanding_debt(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "loans.sqlite3")
            db = open_database(path)
            LoanStore(GameStore(db)).borrow(7, 70, 1200, "borrow", now=1000)
            db.close()
            db = open_database(path)
            try:
                store = LoanStore(GameStore(db))
                self.assertEqual(store.status(7, 70)["loan"]["remaining"], 1320)
                store.repay(7, 70, 320, "partial")
                self.assertEqual(store.status(7, 70)["loan"]["remaining"], 1000)
            finally:
                db.close()

    def test_repayment_is_bound_to_confirmed_loan_and_retry_payload(self):
        first = self.loans.borrow(1, 10, 100, "first", now=1000)
        paid = self.loans.repay(1, 10, None, "paid", expected_loan_id=first["loan_id"])
        second = self.loans.borrow(1, 10, 1000, "second", now=87400)
        self.assertEqual(self.loans.repay(1, 10, None, "paid", expected_loan_id=first["loan_id"]), paid)
        with self.assertRaisesRegex(UserError, "wcześniejszej"):
            self.loans.repay(1, 10, 50, "stale", expected_loan_id=first["loan_id"])
        with self.assertRaisesRegex(UserError, "innej operacji"):
            self.loans.repay(1, 10, None, "paid", expected_loan_id=second["loan_id"])
        self.assertEqual(self.loans.status(1, 10)["loan"]["remaining"], 1100)


class Response:
    def __init__(self):
        self.done, self.type = False, None
        self.send_modal = AsyncMock()
        self.send_message = AsyncMock()

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done, self.type = True, discord.InteractionResponseType.deferred_channel_message


class WalletTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.flags = {"economy_enabled": True, "cases_enabled": True}
        self.core = GameStore(self.db)
        self.bot = SimpleNamespace(game_store=self.core, settings=lambda _: self.flags, get_cog=lambda _: None)
        self.cog = Economy(self.bot)
        self.target = SimpleNamespace(id=11, bot=False, guild=SimpleNamespace(id=1))

    def interaction(self, *, user=10, guild=1, administrator=False, request=100):
        return SimpleNamespace(id=request, user=SimpleNamespace(id=user, bot=False), guild_id=guild,
                               guild=SimpleNamespace(get_member=lambda _: self.target), client=self.bot,
                               permissions=SimpleNamespace(administrator=administrator), response=Response(),
                               edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()))

    async def test_wallet_panel_has_games_loans_and_authority_guards(self):
        view = WalletView(self.cog, 1, 10)
        self.addCleanup(view.stop)
        self.assertFalse(any(item.label == "Korekta salda" for item in view.children))
        self.assertTrue({"Kasyno", "Pożyczki", "Plecak", "Przelew"} <= {item.label for item in view.children})
        with self.assertRaises(UserError):
            await view.interaction_check(self.interaction(user=99))
        with self.assertRaises(UserError):
            await view.interaction_check(self.interaction(guild=2))
        self.flags["economy_enabled"] = False
        with self.assertRaisesRegex(UserError, "wyłączony"):
            await view.interaction_check(self.interaction())

    async def test_transfer_modal_debits_actor_once_and_checks_admin_again(self):
        modal = AmountModal(self.cog, 1, 10, self.target)
        modal.amount._value = "250"
        self.addCleanup(modal.stop)
        interaction = self.interaction()
        await modal.on_submit(interaction)
        self.assertEqual(self.core.account(1, 10)["balance"], 750)
        self.assertEqual(self.core.account(1, 11)["balance"], 1250)
        with self.assertRaisesRegex(UserError, "wykorzystany"):
            await modal.on_submit(interaction)
        correction = AmountModal(self.cog, 1, 10, self.target, correction=True)
        self.addCleanup(correction.stop)
        correction.amount._value = "1000"
        with self.assertRaisesRegex(UserError, "administrator"):
            await correction.on_submit(self.interaction(administrator=False))
        self.assertEqual(self.core.account(1, 11)["balance"], 1250)

    async def test_loan_modal_validates_actor_and_delivers_persistent_loan(self):
        modal = LoanAmountModal(self.cog, 1, 10, "borrow")
        self.addCleanup(modal.stop)
        modal.amount._value = "1000"
        with self.assertRaises(UserError):
            await modal.on_submit(self.interaction(user=12))
        preview = self.interaction()
        await modal.on_submit(preview)
        self.assertIsNone(self.cog.loans.status(1, 10)["loan"])
        confirmation = preview.response.send_message.call_args.kwargs["view"]
        self.assertIsInstance(confirmation, LoanConfirmation)
        self.addCleanup(confirmation.stop)
        await confirmation.confirm.callback(self.interaction(request=101))
        self.assertEqual(self.cog.loans.status(1, 10)["loan"]["remaining"], 1100)
        view = LoanView(self.cog, 1, 10)
        self.addCleanup(view.stop)
        self.assertTrue(view.borrow.disabled)
        self.assertFalse(view.repay_all.disabled)
        self.assertLessEqual(len(loan_embed(self.cog.loans.status(1, 10))), 6000)

    async def test_stale_repayment_modal_and_panel_do_not_repay_next_loan(self):
        self.cog.loans.borrow(1, 10, 100, "first", now=1000)
        modal = LoanAmountModal(self.cog, 1, 10, "repay")
        modal.amount._value = "50"
        self.addCleanup(modal.stop)
        view = LoanView(self.cog, 1, 10)
        self.addCleanup(view.stop)
        self.cog.loans.repay(1, 10, None, "paid")
        self.cog.loans.borrow(1, 10, 1000, "second", now=87400)
        with self.assertRaisesRegex(UserError, "wcześniejszej"):
            await modal.on_submit(self.interaction(request=101))
        with self.assertRaisesRegex(UserError, "wcześniejszej"):
            await view.repay_all.callback(self.interaction(request=102))
        self.assertEqual(self.cog.loans.status(1, 10)["loan"]["remaining"], 1100)
